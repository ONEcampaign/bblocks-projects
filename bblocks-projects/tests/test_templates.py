"""Characterization tests for the copier template."""

import importlib.util
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from types import ModuleType

import copier
import mdformat
import pytest
import yaml
from copier.errors import TaskError

from bblocks.projects import installer
from bblocks.projects.project import Project

REPO_ROOT = Path(__file__).resolve().parents[2]
assert (REPO_ROOT / "copier.yml").exists(), (
    f"REPO_ROOT={REPO_ROOT} is not the bblocks-projects template root; "
    "test fixture must point at the directory containing copier.yml"
)

_BASE_DATA = {
    "project_name": "Test Project",
    "project_slug": "test_project",
    "project_description": "x",
    "author_name": "T",
    "author_email": "t@example.com",
    "python_version": "3.12",
    "license": "mit",
    "github_username": "testuser",
}


_GITHUB_EXPRESSION = re.compile(r"\$\{\{.*?\}\}")


@pytest.fixture(scope="session")
def template_src(tmp_path_factory: pytest.TempPathFactory) -> Path:
    # Copy without .git so copier reads working-tree files, not last git commit.
    src = tmp_path_factory.mktemp("template_src")
    shutil.copytree(
        REPO_ROOT,
        src,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(
            ".git", "__pycache__", "*.pyc", ".venv", ".pytest_cache", ".ruff_cache"
        ),
    )
    return src


def _render(
    template_src: Path, dst: Path, project_type: str, **overrides: object
) -> Path:
    copier.run_copy(
        src_path=str(template_src),
        dst_path=str(dst),
        data={**_BASE_DATA, "project_type": project_type, **overrides},
        defaults=True,
        skip_tasks=True,
        unsafe=True,
        quiet=True,
    )
    return dst


def _workflow(rendered: Path, name: str) -> dict:
    return yaml.safe_load((rendered / ".github" / "workflows" / name).read_text())


def _setup_uv_inputs(job: dict) -> dict:
    (step,) = [s for s in job["steps"] if "astral-sh/setup-uv@" in s.get("uses", "")]
    return step["with"]


def test_project_has_lint_only_ci_no_release(
    template_src: Path, tmp_path: Path
) -> None:
    rendered = _render(template_src, tmp_path / "rendered", "project")
    ci = (rendered / ".github" / "workflows" / "ci.yml").read_text()
    assert "lint:" in ci
    assert "test:" not in ci
    assert not (rendered / ".github" / "workflows" / "release.yml").exists()
    assert (rendered / ".github" / "dependabot.yml").exists()


def test_legacy_research_value_still_renders_project_layout(
    template_src: Path, tmp_path: Path
) -> None:
    """`project_type: research` (legacy) renders the same non-package layout.

    Old projects re-rendered via `copier update` still have `research` in
    their answers file; the template's `!= 'package'` conditionals must
    keep treating that as the project layout.
    """
    rendered = _render(template_src, tmp_path / "rendered", "research")
    assert (rendered / "src" / "test_project").is_dir()
    assert (rendered / "data" / "raw" / ".gitkeep").exists()
    assert (rendered / "data" / "processed" / ".gitkeep").exists()
    assert not (rendered / "tests").exists()
    assert not (rendered / ".github" / "workflows" / "release.yml").exists()


def test_package_has_full_ci_and_release(template_src: Path, tmp_path: Path) -> None:
    rendered = _render(template_src, tmp_path / "rendered", "package")
    ci_path = rendered / ".github" / "workflows" / "ci.yml"
    release_path = rendered / ".github" / "workflows" / "release.yml"
    ci = ci_path.read_text()
    assert "lint:" in ci
    assert "test:" in ci
    assert release_path.exists()
    assert (rendered / ".github" / "dependabot.yml").exists()


def test_release_attests_and_publishes_in_the_only_job_with_id_token(
    template_src: Path, tmp_path: Path
) -> None:
    """PEP 740 attestations must sit in `dist/` beside the files `uv publish` uploads."""
    rendered = _render(template_src, tmp_path / "rendered", "package")
    release = _workflow(rendered, "release.yml")
    assert release["permissions"] == {"contents": "read"}
    assert "permissions" not in release["jobs"]["build"]
    publish = release["jobs"]["publish"]
    assert publish["permissions"] == {"id-token": "write"}
    steps = [step.get("uses", step.get("run", "")) for step in publish["steps"]]
    attest = next(i for i, s in enumerate(steps) if "astral-sh/attest-action@" in s)
    assert steps[attest + 1 :] == ["uv publish"]


@pytest.mark.parametrize(
    ("overrides", "module"),
    [({}, "test_project"), ({"module_name": "dfo"}, "dfo")],
)
def test_ci_ty_and_coverage_name_the_module_path(
    template_src: Path, tmp_path: Path, overrides: dict[str, str], module: str
) -> None:
    """`add ci` lands in projects without `[tool.ty.src]` or coverage config.

    So the workflow names the module path itself, and pyproject repeats it
    for local runs.
    """
    rendered = _render(template_src, tmp_path / "rendered", "package", **overrides)
    jobs = _workflow(rendered, "ci.yml")["jobs"]
    runs = [step.get("run") for job in jobs.values() for step in job["steps"]]
    assert f"uv run ty check 'src/{module}'" in runs
    assert f"uv run pytest --cov='src/{module}' --cov-report=term" in runs
    pyproject = (rendered / "pyproject.toml").read_text()
    tool = tomllib.loads(pyproject)["tool"]
    assert tool["ty"]["src"]["include"] == [f"src/{module}"]
    assert tool["coverage"]["run"]["source"] == [f"src/{module}"]
    assert f"src/{module}" in (rendered / "README.md").read_text()
    if module != "test_project":
        assert "src/test_project" not in pyproject


def test_package_coverage_settings_live_in_pyproject(
    template_src: Path, tmp_path: Path
) -> None:
    """coverage.py reads `.coveragerc` before pyproject, so one would shadow it."""
    rendered = _render(template_src, tmp_path / "rendered", "package")
    assert not (rendered / ".coveragerc").exists()
    pyproject = tomllib.loads((rendered / "pyproject.toml").read_text())
    assert pyproject["tool"]["coverage"]["run"]["branch"] is True
    assert "ini_options" not in pyproject["tool"]["pytest"]
    assert "--cov" in pyproject["tool"]["pytest"]["addopts"]


def test_workflows_pass_python_version_as_a_string(
    template_src: Path, tmp_path: Path
) -> None:
    """Unquoted, YAML reads 3.12 as a float, and 3.20 would become 3.2."""
    rendered = _render(template_src, tmp_path / "rendered", "package")
    lint = _workflow(rendered, "ci.yml")["jobs"]["lint"]
    build = _workflow(rendered, "release.yml")["jobs"]["build"]
    assert _setup_uv_inputs(lint)["python-version"] == "3.12"
    assert _setup_uv_inputs(build)["python-version"] == "3.12"


def test_every_setup_uv_step_installs_a_checksummed_uv(
    template_src: Path, tmp_path: Path
) -> None:
    """setup-uv installs the newest uv it holds a checksum for, and fails without one."""
    rendered = _render(template_src, tmp_path / "rendered", "package")
    workflow_files = [
        *(rendered / ".github" / "workflows").glob("*.yml"),
        *(REPO_ROOT / ".github" / "workflows").glob("*.yml"),
    ]
    steps = [
        step
        for path in workflow_files
        for job in yaml.safe_load(path.read_text())["jobs"].values()
        for step in job["steps"]
        if "astral-sh/setup-uv@" in step.get("uses", "")
    ]
    assert len(steps) >= 6
    assert all(step["with"]["version"] == "latest-known" for step in steps)
    assert all(step["with"]["require-checksums"] is True for step in steps)


def test_project_default_omits_pytest_artifacts(
    template_src: Path, tmp_path: Path
) -> None:
    """`project` type without `include_pytest` ships no pytest config, deps, tests/, or test job."""
    rendered = _render(template_src, tmp_path / "no_pytest", "project")
    pyproject = (rendered / "pyproject.toml").read_text()
    ci = (rendered / ".github" / "workflows" / "ci.yml").read_text()
    assert "[tool.pytest" not in pyproject
    assert "[tool.coverage.run]" not in pyproject
    assert "pytest>=" not in pyproject
    assert not (rendered / "tests").exists()
    assert "test:" not in ci


def test_project_with_include_pytest_scaffolds_full_testing(
    template_src: Path, tmp_path: Path
) -> None:
    """`project` + `include_pytest=true` scaffolds the same pytest surface as a package."""
    rendered = _render(
        template_src, tmp_path / "with_pytest", "project", include_pytest="true"
    )
    pyproject = (rendered / "pyproject.toml").read_text()
    ci = (rendered / ".github" / "workflows" / "ci.yml").read_text()
    assert "[tool.pytest]" in pyproject
    assert "[tool.coverage.run]" in pyproject
    assert "pytest>=9.2.0" in pyproject
    assert (rendered / "tests" / "__init__.py").exists()
    assert "test:" in ci


def test_ruff_and_ty_read_the_python_target_from_requires_python(
    template_src: Path, tmp_path: Path
) -> None:
    rendered = _render(
        template_src, tmp_path / "py314", "package", python_version="3.14"
    )
    pyproject = (rendered / "pyproject.toml").read_text()
    assert 'requires-python = ">=3.14"' in pyproject
    assert "target-version" not in pyproject
    assert "[tool.ty.environment]" not in pyproject


@pytest.mark.parametrize(
    ("python_version", "expected"),
    [
        ("3.12", ["3.12", "3.13", "3.14", "3.15"]),
        ("3.13", ["3.13", "3.14", "3.15"]),
        ("3.15", ["3.15"]),
    ],
)
def test_classifiers_and_ci_matrix_list_every_supported_version_from_the_floor(
    template_src: Path, tmp_path: Path, python_version: str, expected: list[str]
) -> None:
    rendered = _render(
        template_src, tmp_path / "rendered", "package", python_version=python_version
    )
    pyproject = tomllib.loads((rendered / "pyproject.toml").read_text())
    prefix = "Programming Language :: Python :: "
    classifiers = [
        c.removeprefix(prefix)
        for c in pyproject["project"]["classifiers"]
        if c.startswith(prefix)
    ]
    assert classifiers == expected
    assert pyproject["project"]["requires-python"] == f">={python_version}"
    matrix = _workflow(rendered, "ci.yml")["jobs"]["test"]["strategy"]["matrix"]
    assert matrix["python-version"] == expected


@pytest.mark.parametrize("source", ["upstream", "fork"])
@pytest.mark.parametrize(
    ("requires_python", "expected"),
    [
        (">=3.12,<3.15", ["3.12", "3.13", "3.14"]),
        (">=3.12.4,!=3.13.*", ["3.12", "3.14", "3.15"]),
        ("==3.12.*", ["3.12"]),
    ],
)
def test_add_ci_matrix_follows_requires_python(
    template_src: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    source: str,
    requires_python: str,
    expected: list[str],
) -> None:
    """`add` renders a matrix requires-python allows, from upstream or a fork."""
    if source == "upstream":
        monkeypatch.setattr(installer, "TEMPLATE_URL", str(template_src))
    monkeypatch.setattr(installer, "resolve_template_url", lambda: str(template_src))
    project_dir = tmp_path / "adopted"
    project_dir.mkdir()
    (project_dir / "pyproject.toml").write_text(
        f'[project]\nname = "adopted"\nrequires-python = "{requires_python}"\n'
    )

    with installer.rendered_template_for(Project(project_dir)) as rendered:
        matrix = _workflow(rendered, "ci.yml")["jobs"]["test"]["strategy"]["matrix"]

    assert matrix["python-version"] == expected


def test_validator_rejects_bad_project_slug(template_src: Path, tmp_path: Path) -> None:
    """Copier validator must reject non-identifier slugs to prevent shell injection."""
    with pytest.raises(ValueError, match="valid Python identifier"):
        _render(
            template_src,
            tmp_path / "bad",
            "package",
            project_slug="bad-slug; rm -rf /",
        )


def test_family_preset_renders_and_records_answer(
    template_src: Path, tmp_path: Path
) -> None:
    """`preset=family` with a compliant Python version renders and is recorded."""
    rendered = _render(
        template_src,
        tmp_path / "family",
        "package",
        preset="family",
        python_version="3.12",
    )
    answers = (rendered / ".copier-answers.yml").read_text()
    assert "preset: family" in answers


@pytest.mark.parametrize("preset", ["standalone", "family"])
def test_python_below_the_lowest_choice_fails_validation(
    template_src: Path, tmp_path: Path, preset: str
) -> None:
    """`python_version=3.11` is below the lowest choice, for either preset.

    An update that passes `--data python_version=3.11` stops on this error.
    """
    with pytest.raises(ValueError, match="Invalid choice for 'python_version'"):
        _render(
            template_src,
            tmp_path / "too_old",
            "package",
            preset=preset,
            python_version="3.11",
        )


def test_no_task_runs_on_update(template_src: Path) -> None:
    """No `_tasks` entry may run on `copier update` — every one must be
    guarded to the initial `copy`, with none left as a bare (unconditional)
    string.

    `copier update` runs `_tasks` against the real subproject *before* it
    replays the diff that restores local edits (see `_apply_update()` in
    copier's `_main.py`). A task that fails on a second run — `uv venv`
    errors outright when `.venv` already exists, `git commit` fails when a
    pre-commit hook reformats a file mid-commit, `uv sync` can fail on a
    network hiccup or a resolution conflict — aborts the update mid-flight,
    after the working tree has been overwritten with fresh scaffold but
    before local edits are restored, silently destroying real source and
    tests.

    `_copier_operation` is also "update" inside the throwaway "old"/"new"
    template renders `copier update` diffs internally, and those only
    become git repos *after* `_tasks` runs — so a task like
    `uv run pre-commit install` must be guarded too, or it fails there once
    `git init` is skipped ("are you in a Git repository directory?"), even
    though it looks idempotent in isolation.

    The upshot: rather than judging each task's own idempotence, no task
    runs on update at all. See CHANGELOG [1.1.1] and
    docs/updating-projects.md.
    """
    config = yaml.safe_load((template_src / "copier.yml").read_text())
    tasks = config["_tasks"]
    assert tasks, "expected _tasks to be non-empty"

    # A task reverted to a bare string loses its guard and runs
    # unconditionally, including on update.
    assert all(isinstance(task, dict) for task in tasks), (
        "every _tasks entry must use the dict form with a copy-only `when:` "
        "guard; a bare string always runs, including on `copier update`"
    )
    assert all(
        task.get("when") == "{{ _copier_operation == 'copy' }}" for task in tasks
    ), "every _tasks entry must be guarded to `_copier_operation == 'copy'`"


def _setup_script() -> ModuleType:
    path = REPO_ROOT / "tasks" / "setup_new_project.py"
    spec = importlib.util.spec_from_file_location("setup_new_project", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("layout", "runs_setup"),
    [
        ("empty", True),
        ("git-init-without-commit", True),
        ("repo-with-commit", False),
        ("subdir-of-repo-with-commit", False),
    ],
)
def test_setup_task_runs_only_without_git_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, layout: str, runs_setup: bool
) -> None:
    """`copier recopy` is a `copy` over an existing project, which keeps its
    repo, environment and history: the setup steps must not touch it."""
    root = tmp_path / "root"
    root.mkdir()
    if layout != "empty":
        _git(root, "init", "-q")
    if layout.endswith("repo-with-commit"):
        (root / "README.md").write_text("x\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", "init")
    destination = root / "pkg" if layout.startswith("subdir") else root
    destination.mkdir(exist_ok=True)
    monkeypatch.chdir(destination)
    setup = _setup_script()
    ran: list[tuple[str, ...]] = []
    monkeypatch.setattr(setup, "run_step", lambda step: ran.append(step) or 0)

    assert setup.main() == 0
    assert ran == (list(setup.STEPS) if runs_setup else [])


def test_default_preset_is_standalone(template_src: Path, tmp_path: Path) -> None:
    """No `preset` answer defaults to `standalone`."""
    rendered = _render(template_src, tmp_path / "standalone", "package")
    answers = (rendered / ".copier-answers.yml").read_text()
    assert "preset: standalone" in answers


@pytest.mark.parametrize(
    ("project_type", "overrides"),
    [
        ("package", {"preset": "family", "python_version": "3.12"}),
        ("project", {"include_pytest": "true", "include_notebooks": "true"}),
    ],
)
def test_no_rendered_file_keeps_template_syntax(
    template_src: Path,
    tmp_path: Path,
    project_type: str,
    overrides: dict[str, str],
) -> None:
    """No generated file holds `{{` or `{%`.

    A template file without the `.jinja` suffix is copied verbatim, so its
    variables reach the generated project as literal text. GitHub Actions
    `${{ ... }}` expressions in workflows are legitimate output and are skipped.
    """
    rendered = _render(template_src, tmp_path / "rendered", project_type, **overrides)
    files = [p for p in rendered.rglob("*") if p.is_file() and ".git" not in p.parts]
    assert files
    unrendered = [
        str(path.relative_to(rendered))
        for path in files
        if any(
            marker in _GITHUB_EXPRESSION.sub("", path.read_text())
            for marker in ("{{", "{%")
        )
    ]
    assert unrendered == []


_RENDER_MATRIX = [
    pytest.param("package", {"python_version": "3.13"}, id="package-standalone"),
    pytest.param(
        "package",
        {"preset": "family", "python_version": "3.12", "license": "bsd3"},
        id="package-family",
    ),
    pytest.param("project", {"license": "none"}, id="project-default"),
    pytest.param(
        "project",
        {
            "include_pytest": "true",
            "include_notebooks": "true",
            "python_version": "3.15",
            "license": "apache",
        },
        id="project-pytest-notebooks",
    ),
]


def _rendered_text_files(rendered: Path) -> dict[str, str]:
    return {
        path.relative_to(rendered).as_posix(): path.read_text()
        for path in sorted(rendered.rglob("*"))
        if path.is_file() and ".git" not in path.parts
    }


@pytest.mark.parametrize(("project_type", "overrides"), _RENDER_MATRIX)
def test_rendered_files_pass_the_whitespace_hooks(
    template_src: Path,
    tmp_path: Path,
    project_type: str,
    overrides: dict[str, str],
) -> None:
    """A fresh render passes end-of-file-fixer and trailing-whitespace untouched."""
    rendered = _render(template_src, tmp_path / "rendered", project_type, **overrides)
    files = _rendered_text_files(rendered)
    assert files
    bad_endings = [
        name
        for name, text in files.items()
        if text and (not text.endswith("\n") or text.endswith("\n\n"))
    ]
    trailing_whitespace = [
        name
        for name, text in files.items()
        if any(line != line.rstrip() for line in text.splitlines())
    ]
    assert bad_endings == []
    assert trailing_whitespace == []


@pytest.mark.parametrize(("project_type", "overrides"), _RENDER_MATRIX)
def test_rendered_markdown_is_already_mdformatted(
    template_src: Path,
    tmp_path: Path,
    project_type: str,
    overrides: dict[str, str],
) -> None:
    """mdformat, with the template hook's plugins, leaves every Markdown file as is."""
    rendered = _render(template_src, tmp_path / "rendered", project_type, **overrides)
    markdown = {
        name: text
        for name, text in _rendered_text_files(rendered).items()
        if name.endswith(".md")
    }
    assert "README.md" in markdown
    reformatted = [
        name
        for name, text in markdown.items()
        if mdformat.text(text, extensions={"gfm", "frontmatter"}) != text
    ]
    assert reformatted == []


@pytest.mark.parametrize("relpath", [".github/dependabot.yml", "CHANGELOG.md"])
def test_copy_keeps_a_file_the_project_owns(
    template_src: Path, tmp_path: Path, relpath: str
) -> None:
    """copier copy never overwrites a repo's own Dependabot config or a
    package's CHANGELOG."""
    dst = tmp_path / "rendered"
    dependabot = dst / relpath
    dependabot.parent.mkdir(parents=True, exist_ok=True)
    dependabot.write_text("custom\n")

    copier.run_copy(
        src_path=str(template_src),
        dst_path=str(dst),
        data={**_BASE_DATA, "project_type": "package"},
        defaults=True,
        overwrite=True,
        skip_tasks=True,
        unsafe=True,
        quiet=True,
    )

    assert dependabot.read_text() == "custom\n"
    assert (dst / ".github" / "workflows" / "ci.yml").exists()


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture(scope="module")
def released_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A git template whose tag `v1.1.1` still offers 3.11 and whose `main` is this tree.

    The tagged commit stands in for the last release that accepted 3.11: this
    template with "3.11" added to the choices and no `_migrations`. The tip is
    untagged, as `main` is between releases.
    """
    repo = tmp_path_factory.mktemp("released_template")
    shutil.copytree(
        REPO_ROOT / "template",
        repo / "template",
        ignore=shutil.ignore_patterns(".*_cache"),
    )
    config = yaml.safe_load((REPO_ROOT / "copier.yml").read_text())
    config["python_version"]["choices"].insert(0, "3.11")
    del config["_migrations"]
    (repo / "copier.yml").write_text(yaml.safe_dump(config, sort_keys=False))
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "release")
    _git(repo, "tag", "v1.1.1")

    shutil.copy(REPO_ROOT / "copier.yml", repo / "copier.yml")
    shutil.copytree(REPO_ROOT / "migrations", repo / "migrations")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "tip")
    return repo


def _project_at_release(template: Path, dst: Path, python_version: str) -> Path:
    copier.run_copy(
        src_path=str(template),
        dst_path=str(dst),
        vcs_ref="v1.1.1",
        data={
            **_BASE_DATA,
            "project_type": "package",
            "python_version": python_version,
        },
        defaults=True,
        skip_tasks=True,
        unsafe=True,
        quiet=True,
    )
    _git(dst, "init", "-q")
    _git(dst, "add", "-A")
    _git(dst, "commit", "-qm", "init")
    return dst


def _update_from_main(project: Path, *, skip_answered: bool, **data: str) -> None:
    """The `run_update` call bblocks-projects 1.1.1 makes, which follows `main`."""
    copier.run_update(
        dst_path=str(project),
        vcs_ref="main",
        data=data or None,
        defaults=True,
        overwrite=True,
        unsafe=True,
        skip_answered=skip_answered,
        quiet=True,
    )


# skip_answered=False is the `copier update --defaults` default.
@pytest.mark.parametrize("skip_answered", [True, False])
def test_update_stops_a_project_below_the_python_floor_before_writing(
    released_template: Path,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    skip_answered: bool,
) -> None:
    """Copier would drop the stored 3.11 and take the default floor; the
    `before` migration stops the update first and names the fix."""
    project = _project_at_release(released_template, tmp_path / "p", "3.11")
    pyproject = (project / "pyproject.toml").read_text()

    with pytest.raises(TaskError):
        _update_from_main(project, skip_answered=skip_answered)

    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=project,
        capture_output=True,
        text=True,
        check=True,
    )
    assert status.stdout == ""
    assert (project / "pyproject.toml").read_text() == pyproject
    assert "--data python_version=3.12" in capfd.readouterr().err


def test_update_leaves_files_the_project_owns(
    released_template: Path, tmp_path: Path
) -> None:
    """Update never recreates a deleted CHANGELOG.md, never edits a kept one,
    and adds no `dependabot.yml` beside a `.github/dependabot.yaml`."""
    project = _project_at_release(released_template, tmp_path / "p", "3.12")
    _git(project, "rm", "-q", "CHANGELOG.md")
    (project / ".github" / "dependabot.yml").rename(
        project / ".github" / "dependabot.yaml"
    )
    _git(project, "add", "-A")
    _git(project, "commit", "-qm", "own files")

    _update_from_main(project, skip_answered=True)

    assert not (project / "CHANGELOG.md").exists()
    assert sorted(p.name for p in (project / ".github").glob("dependabot.*")) == [
        "dependabot.yaml"
    ]


@pytest.mark.parametrize(
    ("stored", "data"),
    [("3.11", {"python_version": "3.12"}), ("3.12", {})],
    ids=["raised-with-data", "supported-floor"],
)
def test_update_applies_once_the_floor_is_supported(
    released_template: Path, tmp_path: Path, stored: str, data: dict[str, str]
) -> None:
    project = _project_at_release(released_template, tmp_path / "p", stored)

    _update_from_main(project, skip_answered=True, **data)

    pyproject = tomllib.loads((project / "pyproject.toml").read_text())
    assert pyproject["project"]["requires-python"] == ">=3.12"
    answers = yaml.safe_load((project / ".copier-answers.yml").read_text())
    assert answers["python_version"] == "3.12"
    assert answers["_commit"] != "v1.1.1"
