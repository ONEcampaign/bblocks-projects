"""Tests for the doctor check engine."""

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
import tomlkit

from bblocks.projects.components import COMPONENTS_REGISTRY
from bblocks.projects.doctor import Finding, _component_installed, run_checks
from bblocks.projects.project import Project
from tests._helpers import make_bblocks_project as _make_bblocks_project


def test_finding_dataclass_is_frozen() -> None:
    f = Finding("test.code", "finding", "msg")
    with pytest.raises((AttributeError, TypeError)):
        f.code = "other"  # type: ignore[misc]


def test_run_checks_returns_empty_for_healthy_project(tmp_path: Path) -> None:
    p = _make_bblocks_project(tmp_path)
    project = Project(p)
    findings = run_checks(project, check_updates=False)
    assert findings == []


def test_run_checks_short_circuits_on_catastrophic_pyproject(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("not valid toml [[[", encoding="utf-8")
    (tmp_path / ".copier-answers.yml").write_text(
        "project_type: package\n", encoding="utf-8"
    )
    project = Project(tmp_path)
    findings = run_checks(project, check_updates=False)
    assert len(findings) >= 1
    assert all(f.severity == "catastrophic" for f in findings)
    codes = [f.code for f in findings]
    assert "scaffolding.pyproject_unparseable" in codes


def test_run_checks_degrades_on_unreadable_pyproject(tmp_path: Path) -> None:
    """A pyproject.toml that exists but can't be opened as a file must
    degrade to a catastrophic Finding like the malformed-TOML case, not
    crash run_checks with an unhandled OSError — the sibling check for
    .copier-answers.yml already gets this right.

    A directory named pyproject.toml is the portable way to force that:
    Project.pyproject_path.exists() is True for a directory (so this isn't
    accidentally exercising the missing-file path), and opening it raises
    an OSError subclass on every platform — IsADirectoryError on POSIX,
    PermissionError on Windows — unlike chmod(0o000), which Windows
    doesn't honor at all.
    """
    pyproject = tmp_path / "pyproject.toml"
    pyproject.mkdir()
    (tmp_path / ".copier-answers.yml").write_text(
        "project_type: package\n", encoding="utf-8"
    )
    project = Project(tmp_path)
    assert project.has_pyproject()  # exists() is True for a directory too
    findings = run_checks(project, check_updates=False)
    matching = [f for f in findings if f.code == "scaffolding.pyproject_unreadable"]
    assert len(matching) == 1
    assert matching[0].severity == "catastrophic"


def test_run_checks_short_circuits_on_catastrophic_answers(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n', encoding="utf-8"
    )
    (tmp_path / ".copier-answers.yml").write_text("{ bad yaml", encoding="utf-8")
    project = Project(tmp_path)
    findings = run_checks(project, check_updates=False)
    assert len(findings) >= 1
    assert all(f.severity == "catastrophic" for f in findings)
    codes = [f.code for f in findings]
    assert "scaffolding.answers_unparseable" in codes


def test_check_drift_project_type_project_missing_data(tmp_path: Path) -> None:
    p = _make_bblocks_project(tmp_path, project_type="project")
    shutil.rmtree(p / "data")
    project = Project(p)
    findings = run_checks(project, check_updates=False)
    drift_findings = [f for f in findings if f.code == "drift.project_type_mismatch"]
    assert len(drift_findings) == 1
    assert "data" in drift_findings[0].message


def test_check_drift_project_type_legacy_research_missing_data(tmp_path: Path) -> None:
    """Legacy `research` answer is still recognized (BC) and expects the same dirs."""
    p = _make_bblocks_project(tmp_path, project_type="research")
    shutil.rmtree(p / "data")
    project = Project(p)
    findings = run_checks(project, check_updates=False)
    drift_findings = [f for f in findings if f.code == "drift.project_type_mismatch"]
    assert len(drift_findings) == 1
    assert "data" in drift_findings[0].message


def test_check_drift_project_type_package_missing_src(tmp_path: Path) -> None:
    p = _make_bblocks_project(tmp_path)
    shutil.rmtree(p / "src" / "demo")
    project = Project(p)
    findings = run_checks(project, check_updates=False)
    drift_findings = [f for f in findings if f.code == "drift.project_type_mismatch"]
    assert len(drift_findings) == 1
    assert "demo" in drift_findings[0].message


def test_check_drift_project_slug_mismatch(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "bar-baz"\nrequires-python = ">=3.11"\n', encoding="utf-8"
    )
    (tmp_path / ".copier-answers.yml").write_text(
        "project_type: package\nproject_slug: foo\npython_version: '3.11'\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "foo").mkdir(parents=True)
    project = Project(tmp_path)
    findings = run_checks(project, check_updates=False)
    slug_findings = [f for f in findings if f.code == "drift.project_slug_mismatch"]
    assert len(slug_findings) == 1
    assert "foo" in slug_findings[0].message
    assert "bar_baz" in slug_findings[0].message


@pytest.mark.parametrize(
    ("answer_slug", "expected"),
    [("dfo", []), ("development_finance", ["drift.project_slug_mismatch"])],
)
def test_check_drift_project_slug_honours_module_name(
    tmp_path: Path, answer_slug: str, expected: list[str]
) -> None:
    """`project_slug` names the import package, which uv_build's
    `module-name` sets apart from the distribution name."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "development-finance"\nrequires-python = ">=3.12"\n\n'
        '[tool.uv.build-backend]\nmodule-name = "dfo"\n',
        encoding="utf-8",
    )
    (tmp_path / ".copier-answers.yml").write_text(
        f"project_type: package\nproject_slug: {answer_slug}\n", encoding="utf-8"
    )
    (tmp_path / "src" / answer_slug).mkdir(parents=True)
    findings = run_checks(Project(tmp_path), check_updates=False)
    assert [f.code for f in findings if f.code.startswith("drift.")] == expected


def test_check_drift_python_version_mismatch(tmp_path: Path) -> None:
    p = _make_bblocks_project(tmp_path, python_version="3.11")
    answers = (p / ".copier-answers.yml").read_text()
    answers = answers.replace("python_version: '3.11'", "python_version: '3.12'")
    (p / ".copier-answers.yml").write_text(answers, encoding="utf-8")
    project = Project(p)
    findings = run_checks(project, check_updates=False)
    version_findings = [
        f for f in findings if f.code == "drift.python_version_mismatch"
    ]
    assert len(version_findings) == 1
    assert "3.12" in version_findings[0].message
    assert "3.11" in version_findings[0].message


def test_component_installed_requires_all_categories(tmp_path: Path) -> None:
    # pre-commit has template_files + dev_deps; both must be present
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n', encoding="utf-8"
    )
    (tmp_path / ".pre-commit-config.yaml").touch()
    project = Project(tmp_path)
    comp = COMPONENTS_REGISTRY["pre-commit"]
    # template file present but dev-dep absent → False (ALL-of)
    assert _component_installed(comp, project) is False


def test_component_installed_detects_pyproject_section_only_is_insufficient(
    tmp_path: Path,
) -> None:
    # ruff has pyproject_sections + dev_deps; section present but dep absent → False
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n[tool.ruff]\n', encoding="utf-8"
    )
    project = Project(tmp_path)
    comp = COMPONENTS_REGISTRY["ruff"]
    assert _component_installed(comp, project) is False


@pytest.mark.parametrize(
    "pytest_table",
    [
        pytest.param('[tool.pytest]\ntestpaths = ["tests"]\n', id="native"),
        pytest.param(
            '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', id="ini_options"
        ),
    ],
)
def test_component_installed_counts_either_pytest_table(
    tmp_path: Path, pytest_table: str
) -> None:
    # New renders carry [tool.pytest]; projects rendered before pytest 9 keep
    # [tool.pytest.ini_options]. Both count as pytest installed.
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n[dependency-groups]\n'
        'dev = ["pytest>=9.2.0", "pytest-cov>=7.1.0"]\n' + pytest_table,
        encoding="utf-8",
    )
    project = Project(tmp_path)
    assert _component_installed(COMPONENTS_REGISTRY["pytest"], project) is True


def test_component_installed_dev_dep_only_is_insufficient(tmp_path: Path) -> None:
    # pre-commit has template_files + dev_deps; dep present but template file absent → False
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n[dependency-groups]\ndev = ["pre-commit>=3.0.0"]\n',
        encoding="utf-8",
    )
    project = Project(tmp_path)
    comp = COMPONENTS_REGISTRY["pre-commit"]
    assert _component_installed(comp, project) is False


def test_check_components_skips_wrong_project_type(tmp_path: Path) -> None:
    p = _make_bblocks_project(
        tmp_path,
        project_type="project",
        with_components=("pre-commit", "ruff", "ci", "pytest"),
    )
    project = Project(p)
    findings = run_checks(project, check_updates=False)
    missing_names = [f.message for f in findings if f.code == "components.missing"]
    assert not any("pypi-publish" in msg for msg in missing_names)


def test_check_components_skips_pytest_for_project_when_opted_out(
    tmp_path: Path,
) -> None:
    """Project-type repo without include_pytest must not flag pytest as missing."""
    p = _make_bblocks_project(
        tmp_path,
        project_type="project",
        with_components=("pre-commit", "ruff", "ci"),
    )
    project = Project(p)
    findings = run_checks(project, check_updates=False)
    pytest_findings = [
        f for f in findings if f.code == "components.missing" and "pytest" in f.message
    ]
    assert pytest_findings == []


def test_check_components_reports_pytest_for_project_when_opted_in(
    tmp_path: Path,
) -> None:
    """Project-type repo with include_pytest:true and missing pytest deps must flag it."""
    p = _make_bblocks_project(
        tmp_path,
        project_type="project",
        with_components=("pre-commit", "ruff", "ci"),
    )
    answers_path = p / ".copier-answers.yml"
    answers_path.write_text(
        answers_path.read_text() + "include_pytest: true\n", encoding="utf-8"
    )
    project = Project(p)
    findings = run_checks(project, check_updates=False)
    pytest_findings = [
        f for f in findings if f.code == "components.missing" and "pytest" in f.message
    ]
    assert len(pytest_findings) == 1


def test_check_components_reports_missing_with_remediation(tmp_path: Path) -> None:
    p = _make_bblocks_project(
        tmp_path,
        project_type="package",
        with_components=("pre-commit", "ci", "pytest", "pypi-publish"),
    )
    project = Project(p)
    findings = run_checks(project, check_updates=False)
    ruff_findings = [
        f for f in findings if f.code == "components.missing" and "ruff" in f.message
    ]
    assert len(ruff_findings) == 1
    assert ruff_findings[0].remediation == "bblocks-projects add ruff"


def _pre_commit_below_git_root(
    tmp_path: Path, *, package_part: bool, root_file: bool
) -> Project:
    """A package in `python/` whose pre-commit parts are each present or missing."""
    (tmp_path / ".git").mkdir()
    package = tmp_path / "python"
    package.mkdir()
    p = _make_bblocks_project(
        package, with_components=("pre-commit", "ruff", "ci", "pytest", "pypi-publish")
    )
    (package / ".pre-commit-config.yaml").unlink()
    (tmp_path / ".github").mkdir()
    (package / ".github" / "workflows").rename(tmp_path / ".github" / "workflows")
    (package / ".github").rmdir()
    if root_file:
        (tmp_path / ".pre-commit-config.yaml").write_text("repos: []\n")
    if not package_part:
        pyproject = p / "pyproject.toml"
        [dep] = COMPONENTS_REGISTRY["pre-commit"].dev_deps
        pyproject.write_text(pyproject.read_text().replace(f'"{dep}", ', ""))
    return Project(p)


PRE_COMMIT_ADVICE_CASES = [
    pytest.param(
        False,
        True,
        lambda r: r == "bblocks-projects add pre-commit",
        id="package-part-missing",
    ),
    pytest.param(
        True,
        False,
        lambda r: (
            ".pre-commit-config.yaml" in r
            and "by hand" in r
            and "bblocks-projects add" not in r
        ),
        id="root-file-missing",
    ),
    pytest.param(
        False,
        False,
        lambda r: (
            "bblocks-projects add pre-commit" in r
            and ".pre-commit-config.yaml" in r
            and "by hand" in r
        ),
        id="both-missing",
    ),
]


@pytest.mark.parametrize(
    ("package_part", "root_file", "advice_ok"), PRE_COMMIT_ADVICE_CASES
)
def test_check_components_advises_the_missing_part_below_the_git_root(
    tmp_path: Path,
    package_part: bool,
    root_file: bool,
    advice_ok: Callable[[str], bool],
) -> None:
    project = _pre_commit_below_git_root(
        tmp_path, package_part=package_part, root_file=root_file
    )
    findings = [
        f
        for f in run_checks(project, check_updates=False)
        if f.code == "components.missing"
    ]
    [finding] = findings
    assert "pre-commit" in finding.message
    assert advice_ok(finding.remediation)


def test_check_components_advises_the_add_command_for_a_root_file_at_the_git_root(
    tmp_path: Path,
) -> None:
    """At the git root `add` writes the file too, so the command covers every part."""
    (tmp_path / ".git").mkdir()
    p = _make_bblocks_project(tmp_path, with_components=("ruff", "pytest"))
    remediation = {
        f.message.split()[3]: f.remediation
        for f in run_checks(Project(p), check_updates=False)
        if f.code == "components.missing"
    }
    assert set(remediation) == {"pre-commit", "ci", "pypi-publish"}
    assert all(r == f"bblocks-projects add {c}" for c, r in remediation.items())


def test_check_template_version_skips_when_commit_absent(tmp_path: Path) -> None:
    p = _make_bblocks_project(tmp_path, commit=None)
    project = Project(p)
    findings = run_checks(project, check_updates=True)
    template_findings = [f for f in findings if f.code == "template.skipped"]
    assert len(template_findings) == 1
    assert template_findings[0].severity == "advisory"


def test_check_template_version_skips_on_subprocess_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("git not found")

    monkeypatch.setattr("bblocks.projects.doctor.subprocess.run", fake_run)

    p = _make_bblocks_project(tmp_path)
    project = Project(p)
    findings = run_checks(project, check_updates=True)
    template_findings = [f for f in findings if f.code == "template.skipped"]
    assert len(template_findings) == 1
    assert template_findings[0].severity == "advisory"
    assert "FileNotFoundError" in template_findings[0].message


def test_check_template_version_skips_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="git", timeout=5)

    monkeypatch.setattr("bblocks.projects.doctor.subprocess.run", fake_run)

    p = _make_bblocks_project(tmp_path)
    project = Project(p)
    findings = run_checks(project, check_updates=True)
    template_findings = [f for f in findings if f.code == "template.skipped"]
    assert len(template_findings) == 1
    assert template_findings[0].severity == "advisory"
    assert "TimeoutExpired" in template_findings[0].message


def test_check_template_version_reports_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_sha = "0123456789abcdef0123456789abcdef01234567"
    remote_sha = "fedcba9876543210fedcba9876543210fedcba98"

    fake_result = subprocess.CompletedProcess(
        args=["git", "ls-remote"],
        returncode=0,
        stdout=f"{remote_sha}\tHEAD\n",
        stderr="",
    )
    monkeypatch.setattr(
        "bblocks.projects.doctor.subprocess.run", lambda *a, **kw: fake_result
    )

    p = _make_bblocks_project(tmp_path, commit=local_sha)
    project = Project(p)
    findings = run_checks(project, check_updates=True)
    stale_findings = [f for f in findings if f.code == "template.stale"]
    assert len(stale_findings) == 1
    assert stale_findings[0].severity == "finding"
    assert stale_findings[0].remediation == "bblocks-projects update"


def test_check_template_version_healthy_when_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = "0123456789abcdef0123456789abcdef01234567"

    fake_result = subprocess.CompletedProcess(
        args=["git", "ls-remote"],
        returncode=0,
        stdout=f"{sha}\tHEAD\n",
        stderr="",
    )
    monkeypatch.setattr(
        "bblocks.projects.doctor.subprocess.run", lambda *a, **kw: fake_result
    )

    p = _make_bblocks_project(tmp_path, commit=sha)
    project = Project(p)
    findings = run_checks(project, check_updates=True)
    template_findings = [f for f in findings if f.code.startswith("template.")]
    assert template_findings == []


def test_check_template_version_handles_describe_style_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_describe = "v0.2.2-3-gabcdef0"
    remote_sha = "abcdef0123456789abcdef0123456789abcdef01"

    fake_result = subprocess.CompletedProcess(
        args=["git", "ls-remote"],
        returncode=0,
        stdout=f"{remote_sha}\tHEAD\n",
        stderr="",
    )
    monkeypatch.setattr(
        "bblocks.projects.doctor.subprocess.run", lambda *a, **kw: fake_result
    )

    p = _make_bblocks_project(tmp_path, commit=local_describe)
    project = Project(p)
    findings = run_checks(project, check_updates=True)
    # remote_sha.startswith("abcdef0") → True → no finding
    template_findings = [f for f in findings if f.code.startswith("template.")]
    assert template_findings == []


def test_check_template_version_handles_short_remote_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_sha = "0123456789abcdef0123456789abcdef01234567"
    short_remote = "01234567"

    fake_result = subprocess.CompletedProcess(
        args=["git", "ls-remote"],
        returncode=0,
        stdout=f"{short_remote}\tHEAD\n",
        stderr="",
    )
    monkeypatch.setattr(
        "bblocks.projects.doctor.subprocess.run", lambda *a, **kw: fake_result
    )

    p = _make_bblocks_project(tmp_path, commit=local_sha)
    project = Project(p)
    findings = run_checks(project, check_updates=True)
    # local_sha.startswith(short_remote) → True → no finding
    template_findings = [f for f in findings if f.code.startswith("template.")]
    assert template_findings == []


def test_component_installed_false_when_template_file_deleted(tmp_path: Path) -> None:
    p = _make_bblocks_project(tmp_path, with_components=("pre-commit",))
    (p / ".pre-commit-config.yaml").unlink()
    project = Project(p)
    comp = COMPONENTS_REGISTRY["pre-commit"]
    assert _component_installed(comp, project) is False


def test_component_installed_false_when_dev_dep_removed(tmp_path: Path) -> None:
    p = _make_bblocks_project(tmp_path, with_components=("pre-commit",))
    pyproject_path = p / "pyproject.toml"
    doc = tomlkit.loads(pyproject_path.read_text(encoding="utf-8"))
    dev = doc["dependency-groups"]["dev"]  # type: ignore[index]
    doc["dependency-groups"]["dev"] = [  # type: ignore[index]
        d for d in dev if "pre-commit" not in str(d)
    ]
    pyproject_path.write_text(tomlkit.dumps(doc), encoding="utf-8")
    project = Project(p)
    comp = COMPONENTS_REGISTRY["pre-commit"]
    assert _component_installed(comp, project) is False


def test_component_installed_true_when_all_artifacts_present(tmp_path: Path) -> None:
    p = _make_bblocks_project(tmp_path, with_components=("pre-commit",))
    project = Project(p)
    comp = COMPONENTS_REGISTRY["pre-commit"]
    assert _component_installed(comp, project) is True
