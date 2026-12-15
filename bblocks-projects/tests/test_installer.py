"""Tests for component installation, focused on post-install hint substitution."""

import dataclasses
import io
import subprocess
import tomllib
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml
from rich.console import Console as RichConsole

from bblocks.projects.components import COMPONENTS_REGISTRY
from bblocks.projects.config import MIN_PYTHON_VERSION
from bblocks.projects.installer import (
    _add_dependencies,
    _parse_dep_name,
    can_install_component,
    get_conflicts,
    install_component,
    rendered_template_for,
    repo_level_files,
    show_config_diff,
)
from bblocks.projects.project import Project
from tests._helpers import make_bblocks_project


@pytest.fixture
def fake_uv_project(tmp_path: Path) -> Path:
    """Create a minimal uv-style project (pyproject + uv.lock) at tmp_path."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n'
        '[build-system]\nrequires = ["setuptools>=68"]\n'
        'build-backend = "setuptools.build_meta"\n',
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    (tmp_path / "src").mkdir()
    return tmp_path


def _make_no_render_stub(tmp_path: Path) -> Any:
    def _no_render(**kwargs: Any) -> None:
        dst = Path(kwargs["dst_path"])
        (dst / "pyproject.toml").write_text(
            '[build-system]\nrequires = ["setuptools>=68"]\n'
            'build-backend = "setuptools.build_meta"\n',
            encoding="utf-8",
        )

    return _no_render


def test_pypi_publish_substitutes_github_username(
    fake_uv_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (fake_uv_project / ".copier-answers.yml").write_text(
        "github_username: testuser\n", encoding="utf-8"
    )
    buf = io.StringIO()
    test_console = RichConsole(file=buf, force_terminal=False, width=200)
    monkeypatch.setattr("bblocks.projects.installer.console", test_console)

    project = Project(fake_uv_project)
    component = COMPONENTS_REGISTRY["pypi-publish"]

    with patch(
        "bblocks.projects.installer._copier_run_copy",
        side_effect=_make_no_render_stub(fake_uv_project),
    ):
        result = install_component(component, project, force=True, interactive=False)

    assert result is True
    output = buf.getvalue()
    assert "testuser/<your-repo>" in output
    assert "{github_username}" not in output
    assert "<YOUR-GITHUB-USERNAME>" not in output


def test_pypi_publish_falls_back_when_no_copier_answers(
    fake_uv_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    buf = io.StringIO()
    test_console = RichConsole(file=buf, force_terminal=False, width=200)
    monkeypatch.setattr("bblocks.projects.installer.console", test_console)

    project = Project(fake_uv_project)
    component = COMPONENTS_REGISTRY["pypi-publish"]

    with patch(
        "bblocks.projects.installer._copier_run_copy",
        side_effect=_make_no_render_stub(fake_uv_project),
    ):
        result = install_component(component, project, force=True, interactive=False)

    assert result is True
    output = buf.getvalue()
    assert "<YOUR-GITHUB-USERNAME>/<your-repo>" in output
    assert "{github_username}" not in output


def test_rendered_template_for_renders_once_for_multiple_installs(
    fake_uv_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hoisting the render context manager around a batch of installs causes a
    single render call even when multiple components are installed."""
    buf = io.StringIO()
    test_console = RichConsole(file=buf, force_terminal=False, width=200)
    monkeypatch.setattr("bblocks.projects.installer.console", test_console)

    project = Project(fake_uv_project)
    components = [
        COMPONENTS_REGISTRY["ruff"],
        COMPONENTS_REGISTRY["pre-commit"],
        COMPONENTS_REGISTRY["pytest"],
    ]

    with (
        patch(
            "bblocks.projects.installer._copier_run_copy",
            side_effect=_make_no_render_stub(fake_uv_project),
        ) as mock_render,
        rendered_template_for(project) as rendered_dir,
    ):
        for comp in components:
            install_component(
                comp,
                project,
                force=True,
                interactive=False,
                rendered_template_dir=rendered_dir,
            )

    assert mock_render.call_count == 1


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("ruff", "ruff"),
        ("ruff>=0.8.0", "ruff"),
        ("ruff==0.8.0", "ruff"),
        ("pkg~=1.0", "pkg"),
        ("pkg!=1.5", "pkg"),
        ("pkg<2", "pkg"),
        ("pkg<=2", "pkg"),
        ("pkg>1", "pkg"),
        ("pkg[extra]", "pkg"),
        ("pkg[extra]>=1.0", "pkg"),
        ("pkg ; python_version>='3.10'", "pkg"),
        ("  pkg>=1  ", "pkg"),
    ],
)
def test_parse_dep_name(spec: str, expected: str) -> None:
    assert _parse_dep_name(spec) == expected


def test_install_component_renders_internally_when_no_dir_passed(
    fake_uv_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When no rendered_template_dir is passed, install_component renders for itself."""
    buf = io.StringIO()
    test_console = RichConsole(file=buf, force_terminal=False, width=200)
    monkeypatch.setattr("bblocks.projects.installer.console", test_console)

    project = Project(fake_uv_project)
    component = COMPONENTS_REGISTRY["ruff"]

    with patch(
        "bblocks.projects.installer._copier_run_copy",
        side_effect=_make_no_render_stub(fake_uv_project),
    ) as mock_render:
        install_component(component, project, force=True, interactive=False)

    assert mock_render.call_count == 1


type PatchRendered = Callable[[dict[str, str]], None]


@pytest.fixture
def patch_rendered(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> PatchRendered:
    """Return a function that stubs `rendered_template_for` to yield `files`."""

    def _patch(files: dict[str, str]) -> None:
        rendered = tmp_path_factory.mktemp("rendered")
        for relpath, content in files.items():
            target = rendered / relpath
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        @contextmanager
        def _fake(_project: Any) -> Generator[Path]:
            yield rendered

        monkeypatch.setattr("bblocks.projects.installer.rendered_template_for", _fake)

    return _patch


def test_install_component_yes_installs_dev_deps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patch_rendered: PatchRendered,
) -> None:
    """Non-interactive install must call _add_dependencies with the component's dev_deps."""
    make_bblocks_project(tmp_path, with_components=())

    buf = io.StringIO()
    test_console = RichConsole(file=buf, force_terminal=False, width=200)
    monkeypatch.setattr("bblocks.projects.installer.console", test_console)

    project = Project(tmp_path)
    comp = COMPONENTS_REGISTRY["pre-commit"]

    add_deps_mock = MagicMock()
    monkeypatch.setattr("bblocks.projects.installer._add_dependencies", add_deps_mock)
    patch_rendered({".pre-commit-config.yaml": ""})

    result = install_component(comp, project, interactive=False)

    assert result is True
    add_deps_mock.assert_called_once_with(project, comp.dev_deps, dev=True)


def test_install_component_message_renders_build_system_literal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patch_rendered: PatchRendered,
) -> None:
    """[build-system] must appear literally in console output, not as a Rich tag."""
    make_bblocks_project(
        tmp_path,
        with_components=(),
        project_type="package",
        github_username="testuser",
    )

    buf = io.StringIO()
    test_console = RichConsole(file=buf, force_terminal=False, width=200)
    monkeypatch.setattr("bblocks.projects.installer.console", test_console)

    project = Project(tmp_path)
    comp = COMPONENTS_REGISTRY["pypi-publish"]

    monkeypatch.setattr("bblocks.projects.installer._add_dependencies", MagicMock())
    patch_rendered(
        {
            ".github/workflows/release.yml": "",
            "pyproject.toml": (
                '[build-system]\nrequires = ["uv_build"]\nbuild-backend = "uv_build"\n'
            ),
        },
    )

    install_component(comp, project, interactive=False, force=True)

    output = buf.getvalue()
    assert "[build-system]" in output
    assert "  section" not in output


def test_install_pytest_keeps_an_existing_ini_options_table(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patch_rendered: PatchRendered,
) -> None:
    """pytest errors on [tool.pytest] beside [tool.pytest.ini_options]."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.12"\n'
        '[tool.pytest.ini_options]\naddopts = "-q"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "bblocks.projects.installer.console", RichConsole(file=io.StringIO())
    )
    monkeypatch.setattr("bblocks.projects.installer._add_dependencies", MagicMock())
    patch_rendered(
        {
            "pyproject.toml": (
                '[tool.pytest]\ntestpaths = ["tests"]\naddopts = ["-v"]\n'
                "[tool.coverage.run]\nbranch = true\n"
            ),
        },
    )

    project = Project(tmp_path)
    install_component(
        COMPONENTS_REGISTRY["pytest"], project, interactive=False, force=True
    )

    tool = tomllib.loads((tmp_path / "pyproject.toml").read_text())["tool"]
    assert tool["pytest"] == {"ini_options": {"addopts": "-q"}}
    assert tool["coverage"]["run"]["branch"] is True


@pytest.fixture
def package_in_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Project:
    """A package in `python/` of a git work tree, with a silenced console."""
    (tmp_path / ".git").mkdir()
    package = tmp_path / "python"
    package.mkdir()
    make_bblocks_project(package, with_components=())
    monkeypatch.setattr(
        "bblocks.projects.installer.console",
        RichConsole(file=io.StringIO(), force_terminal=False, width=200),
    )
    monkeypatch.setattr("bblocks.projects.installer._add_dependencies", MagicMock())
    return Project(package)


_REPO_LEVEL_COMPONENTS = [
    ("pre-commit", ".pre-commit-config.yaml"),
    ("ci", ".github/workflows/ci.yml"),
    ("pypi-publish", ".github/workflows/release.yml"),
]


def _snapshot(root: Path) -> dict[str, str | None]:
    """Every path under `root`, with the text of each file."""
    return {
        path.relative_to(root).as_posix(): path.read_text() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


def _capture_console(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    buf = io.StringIO()
    monkeypatch.setattr(
        "bblocks.projects.installer.console",
        RichConsole(file=buf, force_terminal=False, width=500),
    )
    return buf


@pytest.mark.parametrize(("component", "relpath"), _REPO_LEVEL_COMPONENTS)
@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("root_file_exists", [False, True])
def test_install_component_installs_the_package_part_below_the_git_root(
    package_in_repo: Project,
    monkeypatch: pytest.MonkeyPatch,
    *,
    component: str,
    relpath: str,
    force: bool,
    root_file_exists: bool,
    patch_rendered: PatchRendered,
) -> None:
    """A repo-level file is shared by every language, so `add` never writes it."""
    comp = COMPONENTS_REGISTRY[component]
    patch_rendered(
        {
            relpath: "rendered\n",
            "pyproject.toml": '[build-system]\nrequires = ["uv_build"]\n',
        },
    )
    buf = _capture_console(monkeypatch)
    add_dependencies = MagicMock()
    monkeypatch.setattr(
        "bblocks.projects.installer._add_dependencies", add_dependencies
    )
    if root_file_exists:
        for name in repo_level_files(comp):
            root_file = package_in_repo.repo_root / name
            root_file.parent.mkdir(parents=True, exist_ok=True)
            root_file.write_text("root\n")
    before = _snapshot(package_in_repo.repo_root)

    installed = install_component(comp, package_in_repo, interactive=False, force=force)

    assert installed is True
    assert _snapshot(package_in_repo.repo_root) == before
    if comp.dev_deps:
        add_dependencies.assert_called_once_with(
            package_in_repo, comp.dev_deps, dev=True
        )
    else:
        add_dependencies.assert_not_called()
    output = buf.getvalue()
    assert f"Skipped {relpath}" in output
    assert ("where it exists" in output) is root_file_exists
    assert ("by hand" in output) is not root_file_exists
    assert ("a-package-in-a-multi-language-repo" in output) is not root_file_exists


def test_install_component_installs_several_components_below_the_git_root(
    package_in_repo: Project,
    monkeypatch: pytest.MonkeyPatch,
    patch_rendered: PatchRendered,
) -> None:
    """`add ruff pre-commit` installs the package-side part of both."""
    patch_rendered(
        {
            ".pre-commit-config.yaml": "rendered\n",
            "pyproject.toml": "[tool.ruff]\nline-length = 88\n",
        },
    )
    _capture_console(monkeypatch)
    add_dependencies = MagicMock()
    monkeypatch.setattr(
        "bblocks.projects.installer._add_dependencies", add_dependencies
    )
    ruff = COMPONENTS_REGISTRY["ruff"]
    pre_commit = COMPONENTS_REGISTRY["pre-commit"]

    with rendered_template_for(package_in_repo) as rendered:
        results = [
            install_component(
                comp,
                package_in_repo,
                interactive=False,
                rendered_template_dir=rendered,
            )
            for comp in (ruff, pre_commit)
        ]

    assert results == [True, True]
    assert [call.args[1] for call in add_dependencies.call_args_list] == [
        ruff.dev_deps,
        pre_commit.dev_deps,
    ]
    assert package_in_repo.has_config_section("tool.ruff")
    assert not (package_in_repo.repo_root / ".pre-commit-config.yaml").exists()
    assert not (package_in_repo.path / ".pre-commit-config.yaml").exists()


def test_install_component_installs_a_non_repo_level_component_below_the_git_root(
    package_in_repo: Project,
) -> None:
    ok, _ = can_install_component(COMPONENTS_REGISTRY["ruff"], package_in_repo)
    assert ok is True


@pytest.mark.parametrize(("component", "relpath"), _REPO_LEVEL_COMPONENTS)
def test_install_component_writes_repo_level_files_for_a_package_at_the_git_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    component: str,
    relpath: str,
    patch_rendered: PatchRendered,
) -> None:
    (tmp_path / ".git").mkdir()
    make_bblocks_project(tmp_path, with_components=(), github_username="octo")
    buf = io.StringIO()
    monkeypatch.setattr(
        "bblocks.projects.installer.console",
        RichConsole(file=buf, force_terminal=False, width=200),
    )
    monkeypatch.setattr("bblocks.projects.installer._add_dependencies", MagicMock())
    patch_rendered({relpath: "rendered\n"})

    installed = install_component(
        COMPONENTS_REGISTRY[component], Project(tmp_path), interactive=False
    )

    assert installed is True
    assert (tmp_path / relpath).read_text() == "rendered\n"
    assert f"Created: {relpath}" in buf.getvalue()
    assert "../" not in buf.getvalue()


@pytest.mark.parametrize("filename", ["dependabot.yml", "dependabot.yaml"])
@pytest.mark.parametrize("force", [False, True])
def test_add_ci_keeps_an_existing_dependabot_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patch_rendered: PatchRendered,
    force: bool,
    filename: str,
) -> None:
    """A repo's own Dependabot config, under either extension, is no conflict,
    survives --force, and gets no second config written beside it."""
    make_bblocks_project(tmp_path, with_components=())
    dependabot = tmp_path / ".github" / filename
    dependabot.parent.mkdir(parents=True)
    dependabot.write_text("custom\n")
    buf = _capture_console(monkeypatch)
    patch_rendered(
        {
            ".github/workflows/ci.yml": "rendered\n",
            ".github/dependabot.yml": "rendered\n",
        }
    )
    project = Project(tmp_path)
    comp = COMPONENTS_REGISTRY["ci"]

    assert get_conflicts(comp, project) == []
    installed = install_component(comp, project, interactive=False, force=force)

    assert installed is True
    assert dependabot.read_text() == "custom\n"
    assert sorted(p.name for p in (tmp_path / ".github").glob("dependabot.*")) == [
        filename
    ]
    assert (tmp_path / ".github" / "workflows" / "ci.yml").read_text() == "rendered\n"
    assert f"Keeping existing file: .github/{filename}" in buf.getvalue()


def test_get_conflicts_ignores_repo_level_files_below_the_git_root(
    package_in_repo: Project,
) -> None:
    """`add` writes no repo-level file there, so none can conflict."""
    comp = COMPONENTS_REGISTRY["pre-commit"]
    (package_in_repo.repo_root / ".pre-commit-config.yaml").write_text("root\n")
    (package_in_repo.path / ".pre-commit-config.yaml").write_text("stray\n")
    assert get_conflicts(comp, package_in_repo) == []


def test_install_component_places_tooling_in_a_package_outside_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patch_rendered: PatchRendered,
) -> None:
    make_bblocks_project(tmp_path, with_components=())
    monkeypatch.setattr("bblocks.projects.installer._add_dependencies", MagicMock())
    monkeypatch.setattr(
        "bblocks.projects.installer.console",
        RichConsole(file=io.StringIO(), force_terminal=False, width=200),
    )
    project = Project(tmp_path)
    comp = COMPONENTS_REGISTRY["pre-commit"]
    assert get_conflicts(comp, project) == []
    patch_rendered({".pre-commit-config.yaml": "x\n"})

    install_component(comp, project, interactive=False)

    assert (tmp_path / ".pre-commit-config.yaml").read_text() == "x\n"
    assert get_conflicts(comp, project) == ["File exists: .pre-commit-config.yaml"]


def test_render_passes_the_module_name_to_the_template(
    fake_uv_project: Path,
) -> None:
    """`[tool.uv.build-backend] module-name` reaches copier, and the slug does when it is unset."""
    pyproject = fake_uv_project / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text() + '[tool.uv.build-backend]\nmodule-name = "dfo"\n'
    )
    seen: list[dict[str, Any]] = []

    def _capture(**kwargs: Any) -> None:
        seen.append(kwargs["data"])

    with patch("bblocks.projects.installer._copier_run_copy", side_effect=_capture):
        with rendered_template_for(Project(fake_uv_project)):
            pass
        pyproject.write_text(pyproject.read_text().split("[tool.uv")[0])
        with rendered_template_for(Project(fake_uv_project)):
            pass

    assert [data["module_name"] for data in seen] == ["dfo", "demo"]


_COPIER_YML = Path(__file__).resolve().parents[2] / "copier.yml"


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def test_min_python_version_is_the_lowest_template_choice() -> None:
    copier_yml = yaml.safe_load(_COPIER_YML.read_text())
    choices = copier_yml["python_version"]["choices"]
    assert min(choices, key=_version_key) == MIN_PYTHON_VERSION
    # The classifiers and CI matrix loop over this list. A missing entry
    # renders a project with no matrix row for that version.
    assert copier_yml["supported_python_versions"]["default"] == choices


@pytest.fixture
def upstream_template(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Resolve the template to the CLI default, whatever the machine's config says."""
    monkeypatch.delenv("BBLOCKS_PROJECTS_TEMPLATE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


def _render_data(project_dir: Path, requires_python: str) -> dict[str, Any]:
    """The Copier data `add` renders the template with, for `requires_python`."""
    pyproject = project_dir / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text().replace('">=3.11"', f'"{requires_python}"')
    )
    seen: list[dict[str, Any]] = []

    def _capture(**kwargs: Any) -> None:
        seen.append(kwargs["data"])

    with (
        patch("bblocks.projects.installer._copier_run_copy", side_effect=_capture),
        rendered_template_for(Project(project_dir)),
    ):
        pass
    return seen[0]


@pytest.mark.usefixtures("upstream_template")
@pytest.mark.parametrize(
    ("requires_python", "rendered", "warned"),
    [
        (">=3.13", "3.13", False),
        (f">={MIN_PYTHON_VERSION}", MIN_PYTHON_VERSION, False),
        (">=3.11", MIN_PYTHON_VERSION, True),
        # "3.9" sorts after "3.12" as a string, so the clamp must compare numbers.
        (">=3.9", MIN_PYTHON_VERSION, True),
    ],
)
def test_render_clamps_an_unsupported_python_floor(
    fake_uv_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    requires_python: str,
    rendered: str,
    warned: bool,
) -> None:
    """A floor below the template's choices renders at the lowest choice."""
    buf = _capture_console(monkeypatch)

    data = _render_data(fake_uv_project, requires_python)

    assert data["python_version"] == rendered
    assert ("Warning:" in buf.getvalue()) is warned


@pytest.mark.parametrize(
    ("requires_python", "expected"),
    [
        (">=3.12,<3.15", ["3.12", "3.13", "3.14"]),
        ("<3.14,>=3.11", ["3.11", "3.12", "3.13"]),
        (">=3.12.4,!=3.13.*,<3.16", ["3.12", "3.14", "3.15"]),
        ("==3.11.*", ["3.11"]),
        (">=3.98", ["3.98", "3.99"]),
        # Not a specifier: warn, and the matrix starts at the floor.
        ("3.12", None),
    ],
)
def test_render_passes_the_python_versions_requires_python_allows(
    fake_uv_project: Path, requires_python: str, expected: list[str] | None
) -> None:
    data = _render_data(fake_uv_project, requires_python)

    assert data["python_versions_allowed"] == expected


def test_render_passes_a_custom_template_the_project_floor(
    fake_uv_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clamp mirrors the upstream copier.yml, which a fork may not share."""
    monkeypatch.setenv("BBLOCKS_PROJECTS_TEMPLATE", "gh:someone/fork")
    buf = _capture_console(monkeypatch)

    data = _render_data(fake_uv_project, ">=3.11,<3.15")

    assert data["python_version"] == "3.11"
    assert data["python_versions_allowed"] == ["3.11", "3.12", "3.13", "3.14"]
    assert "Warning:" not in buf.getvalue()


def test_add_ci_refuses_when_the_rendered_matrix_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patch_rendered: PatchRendered
) -> None:
    """The template leaves a matrix empty when requires-python allows none of its versions."""
    make_bblocks_project(tmp_path, with_components=())
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text().replace(
            'requires-python = ">=3.12"', 'requires-python = "==3.11.*"'
        )
    )
    assert "==3.11.*" in pyproject.read_text()
    buf = _capture_console(monkeypatch)
    patch_rendered(
        {
            ".github/workflows/ci.yml": (
                "jobs:\n  lint: {}\n  test:\n    strategy:\n      matrix:\n"
                "        python-version:\n"
            ),
            ".github/dependabot.yml": "d\n",
        }
    )

    result = install_component(
        COMPONENTS_REGISTRY["ci"], Project(tmp_path), force=True, interactive=False
    )

    assert result is False
    assert not (tmp_path / ".github").exists()
    assert "allows none of the Python versions" in buf.getvalue()


@pytest.mark.parametrize("existing", [{}, {"ruff": {"line-length": 100}}])
def test_show_config_diff_prints_the_section_name(
    monkeypatch: pytest.MonkeyPatch, existing: dict[str, Any]
) -> None:
    """`[tool.ruff]` must print literally, not vanish as an unknown Rich tag."""
    buf = _capture_console(monkeypatch)

    show_config_diff("ruff", existing, {"ruff": {"line-length": 88}})

    assert "[tool.ruff]" in buf.getvalue()


def test_install_component_prints_dev_dep_extras(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patch_rendered: PatchRendered
) -> None:
    """A dev dependency's `[extra]` must print, not vanish as a Rich tag."""
    make_bblocks_project(tmp_path, with_components=())
    buf = _capture_console(monkeypatch)
    monkeypatch.setattr("bblocks.projects.installer._add_dependencies", MagicMock())
    patch_rendered({".pre-commit-config.yaml": ""})
    comp = dataclasses.replace(
        COMPONENTS_REGISTRY["pre-commit"], dev_deps=["pytest-cov[toml]>=7"]
    )

    install_component(comp, Project(tmp_path), interactive=False)

    assert "pytest-cov[toml]>=7" in buf.getvalue()


_PYTEST_DEPS = COMPONENTS_REGISTRY[
    "pytest"
].dev_deps  # pytest>=9.2.0, pytest-cov>=7.1.0
_DEMO_PROJECT = '[project]\nname = "demo"\nrequires-python = ">=3.12"\n'


@pytest.mark.parametrize(
    ("dev_table", "expected_table"),
    [
        (
            '[dependency-groups]\ndev = [\n    # runner\n    "pytest>=8.0,<10,!=9.3",'
            '  # keep cap\n    "pytest-cov>=7.1.0",\n]\n',
            '[dependency-groups]\ndev = [\n    # runner\n    "pytest>=9.2.0,<10,!=9.3",'
            '  # keep cap\n    "pytest-cov>=7.1.0",\n]\n',
        ),
        (
            '[dependency-groups]\ndev = ["pytest", "pytest-cov>=7.1.0"]\n',
            '[dependency-groups]\ndev = ["pytest>=9.2.0", "pytest-cov>=7.1.0"]\n',
        ),
        (
            "[dependency-groups]\ndev = [\"pytest[testing]>=9.3 ; python_version >= '3.13'\", "
            '"pytest>8 ; python_version < \'3.13\'", "pytest-cov>=7.1.0"]\n',
            "[dependency-groups]\ndev = [\"pytest[testing]>=9.3 ; python_version >= '3.13'\", "
            '"pytest>=9.2.0 ; python_version < \'3.13\'", "pytest-cov>=7.1.0"]\n',
        ),
        (
            '[project.optional-dependencies]\ndev = ["pytest>=8.0", "pytest-cov>=7.1"]\n',
            '[project.optional-dependencies]\ndev = ["pytest>=9.2.0", "pytest-cov>=7.1"]\n',
        ),
    ],
    ids=["keeps-cap-and-exclusion", "no-floor", "second-marker-below", "legacy-table"],
)
def test_add_dependencies_raises_a_dev_floor_in_place(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dev_table: str,
    expected_table: str,
) -> None:
    """Only the lower bound changes; caps, exclusions, markers, extras and comments stay."""
    (tmp_path / "pyproject.toml").write_text(
        _DEMO_PROJECT + dev_table, encoding="utf-8"
    )
    buf = _capture_console(monkeypatch)
    run = MagicMock()
    monkeypatch.setattr("bblocks.projects.installer.subprocess.run", run)

    ok = _add_dependencies(Project(tmp_path), _PYTEST_DEPS, dev=True)

    assert ok is True
    assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8") == (
        _DEMO_PROJECT + expected_table
    )
    assert [call.args[0] for call in run.call_args_list] == [["uv", "lock"]]
    assert "Raised pytest" in buf.getvalue()


@pytest.mark.parametrize(
    "dev_table",
    [
        '[dependency-groups]\ndev = ["pytest>=9.3", "pytest-cov>=7.1.0"]\n',
        '[dependency-groups]\ndev = ["pytest==9.2.0", "pytest-cov>=7.1.0"]\n',
    ],
    ids=["floor-above", "pinned-at"],
)
def test_add_dependencies_leaves_a_satisfied_dev_floor_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dev_table: str
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        _DEMO_PROJECT + dev_table, encoding="utf-8"
    )
    _capture_console(monkeypatch)
    run = MagicMock()
    monkeypatch.setattr("bblocks.projects.installer.subprocess.run", run)

    assert _add_dependencies(Project(tmp_path), _PYTEST_DEPS, dev=True) is True
    run.assert_not_called()
    assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8") == (
        _DEMO_PROJECT + dev_table
    )


def test_add_dependencies_adds_a_missing_dev_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        _DEMO_PROJECT + '[dependency-groups]\ndev = ["pytest-cov>=7.1.0"]\n',
        encoding="utf-8",
    )
    _capture_console(monkeypatch)
    run = MagicMock()
    monkeypatch.setattr("bblocks.projects.installer.subprocess.run", run)

    assert _add_dependencies(Project(tmp_path), _PYTEST_DEPS, dev=True) is True
    assert [call.args[0] for call in run.call_args_list] == [
        ["uv", "add", "--dev", "pytest>=9.2.0"]
    ]


_CONFLICTS = [
    '[dependency-groups]\ndev = ["pytest==8.3", "pytest-cov>=7.1.0"]\n',
    '[dependency-groups]\ndev = ["pytest~=8.0", "pytest-cov>=7.1.0"]\n',
    '[dependency-groups]\ndev = ["pytest>=8,<9.2.0", "pytest-cov>=7.1.0"]\n',
    '[dependency-groups]\ndev = ["pytest @ https://example.com/pytest-8.3-py3-none-any.whl",'
    ' "pytest-cov>=7.1.0"]\n',
    '[dependency-groups]\ndev = ["pytest>=8", "pytest-cov>=7.1.0"]\n'
    '[tool.uv.sources]\npytest = { git = "https://github.com/pytest-dev/pytest" }\n',
    # One satisfied entry does not excuse a pinned one under another marker.
    "[dependency-groups]\ndev = [\"pytest>=9.3 ; python_version >= '3.13'\", "
    '"pytest==8.3 ; python_version < \'3.13\'", "pytest-cov>=7.1.0"]\n',
]
_CONFLICT_IDS = [
    "pin",
    "compatible-release",
    "cap",
    "url",
    "uv-source",
    "second-marker-pin",
]


@pytest.mark.parametrize("dev_table", _CONFLICTS, ids=_CONFLICT_IDS)
def test_add_dependencies_refuses_a_floor_it_cannot_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dev_table: str
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        _DEMO_PROJECT + dev_table, encoding="utf-8"
    )
    buf = _capture_console(monkeypatch)
    run = MagicMock()
    monkeypatch.setattr("bblocks.projects.installer.subprocess.run", run)

    assert _add_dependencies(Project(tmp_path), _PYTEST_DEPS, dev=True) is False
    run.assert_not_called()
    assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8") == (
        _DEMO_PROJECT + dev_table
    )
    assert "cannot raise it to pytest>=9.2.0" in buf.getvalue()


@pytest.mark.parametrize("dev_table", _CONFLICTS[:2], ids=_CONFLICT_IDS[:2])
def test_install_component_writes_nothing_on_a_dev_floor_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patch_rendered: PatchRendered,
    dev_table: str,
) -> None:
    """The conflict check runs before any component file or config is written."""
    (tmp_path / "pyproject.toml").write_text(
        _DEMO_PROJECT + dev_table, encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    patch_rendered(
        {
            "tests/conftest.py": "",
            "pyproject.toml": "[tool.pytest]\naddopts = ['-q']\n",
        }
    )
    _capture_console(monkeypatch)
    run = MagicMock()
    monkeypatch.setattr("bblocks.projects.installer.subprocess.run", run)
    before = _snapshot(tmp_path)

    installed = install_component(
        COMPONENTS_REGISTRY["pytest"], Project(tmp_path), interactive=False
    )

    assert installed is False
    assert _snapshot(tmp_path) == before
    run.assert_not_called()


def test_add_dependencies_restores_pyproject_when_uv_lock_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = (
        _DEMO_PROJECT + '[dependency-groups]\ndev = ["pytest>=8", "pytest-cov>=7.1"]\n'
    )
    (tmp_path / "pyproject.toml").write_text(original, encoding="utf-8")
    _capture_console(monkeypatch)
    run = MagicMock(
        side_effect=subprocess.CalledProcessError(
            1, ["uv", "lock"], stderr="no solution"
        )
    )
    monkeypatch.setattr("bblocks.projects.installer.subprocess.run", run)

    assert _add_dependencies(Project(tmp_path), _PYTEST_DEPS, dev=True) is False
    assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8") == original
