"""Component installation logic."""

import re
import subprocess
import tempfile
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import copier
import tomlkit
import yaml
from packaging.requirements import Requirement
from packaging.specifiers import InvalidSpecifier, Specifier, SpecifierSet
from packaging.version import Version
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Confirm
from rich.syntax import Syntax

from bblocks.projects.components import ComponentDef
from bblocks.projects.config import (
    DEFAULT_REF,
    MIN_PYTHON_VERSION,
    TEMPLATE_URL,
    resolve_template_url,
)
from bblocks.projects.project import DevRequirement, DevTable, Project, is_repo_level

console = Console()

# PEP-440 specifiers (`==`, `!=`, `<=`, `>=`, `<`, `>`, `~=`, `===`),
# extras (`[extra]`), markers (`;`), or whitespace all delimit the package name.
_DEP_NAME_DELIM_RE = re.compile(r"[\[<>=!~ ;]")


_MULTI_LANGUAGE_DOCS = (
    "https://github.com/ONEcampaign/bblocks-projects/blob/main/docs/"
    "the-family-contract.md#a-package-in-a-multi-language-repo"
)


class ConfigMergeError(ValueError):
    """Raised when merge_config_sections encounters a type mismatch at a leaf key."""


def _parse_dep_name(spec: str) -> str:
    """Extract the bare package name from a PEP 508 dep spec.

    Handles `pkg`, `pkg>=1`, `pkg==1.0`, `pkg~=1.0`, `pkg<2`, `pkg!=1.5`,
    `pkg[extra]`, `pkg[extra]>=1`, and `pkg ; python_version>='3.10'`.
    """
    return _DEP_NAME_DELIM_RE.split(spec.strip(), maxsplit=1)[0]


_FLOOR_OPERATORS = frozenset({">=", ">", "==", "~=", "==="})


def _floor(spec: str) -> Version | None:
    """The lowest version `spec` allows, or None when it sets no lower bound."""
    floors = [
        Version(clause.version)
        for clause in Requirement(spec).specifier
        if clause.operator in _FLOOR_OPERATORS and "*" not in clause.version
    ]
    return max(floors, default=None)


def _below_floor(existing: str, required: str) -> bool:
    """Whether `existing` allows versions below the floor `required` sets."""
    required_floor = _floor(required)
    if required_floor is None:
        return False
    existing_floor = _floor(existing)
    return existing_floor is None or existing_floor < required_floor


_TABLE_NAMES: dict[DevTable, str] = {
    "group": "[dependency-groups].dev",
    "optional": "[project.optional-dependencies].dev",
}

# The name, extras, and version clauses of a requirement without a marker.
_REQUIREMENT_HEAD_RE = re.compile(
    r"(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*(?P<extras>\[[^\]]*\])?\s*(?P<clauses>.*)"
)


class _FloorConflictError(ValueError):
    """Raised when a requirement's lower bound cannot be raised in place."""


def _raise_floor(spec: str, floor: Version) -> str:
    """Rewrite `spec` so its lower bound is `>=floor`, keeping everything else.

    Caps, exclusions, extras, and the environment marker stay as written. The
    new bound takes the place of the first `>=` or `>` clause; other lower
    bounds go, since `spec` allows versions below `floor` and so every one of
    them sits below it.

    Raises:
        _FloorConflictError: When raising the bound would change what `spec`
            means: a direct URL, a pin (`==`, `===`), a compatible-release
            bound (`~=`), or a cap that excludes `floor` and everything above.
    """
    requirement = Requirement(spec)
    if requirement.url:
        raise _FloorConflictError("is a direct URL requirement")
    for clause in requirement.specifier:
        if clause.operator in {"==", "==="}:
            raise _FloorConflictError("is pinned")
        if clause.operator == "~=":
            raise _FloorConflictError("uses a compatible-release bound (~=)")
        cap = Version(clause.version) if clause.operator in {"<", "<="} else None
        if cap is not None and (
            cap < floor or (cap == floor and clause.operator == "<")
        ):
            raise _FloorConflictError(f"caps the version at {clause}")

    head, semicolon, marker = spec.partition(";")
    match = _REQUIREMENT_HEAD_RE.fullmatch(head.strip())
    if match is None:  # Requirement() parsed it, so this is a regex gap.
        raise _FloorConflictError("cannot be rewritten in place")
    clauses = [c.strip() for c in match["clauses"].strip("() ").split(",") if c.strip()]
    lower = f">={floor}"
    rewritten: list[str] = []
    for clause in clauses:
        if Specifier(clause).operator not in {">=", ">"}:
            rewritten.append(clause)
        elif lower not in rewritten:
            rewritten.append(lower)
    if lower not in rewritten:
        rewritten.insert(0, lower)
    new_spec = f"{match['name']}{match['extras'] or ''}{','.join(rewritten)}"
    if semicolon:
        new_spec += f"{head[len(head.rstrip()) :]};{marker}"
    return new_spec


@dataclass
class DevDependencyPlan:
    """What adding a component's dev dependencies does to pyproject.toml.

    Attributes:
        add: Specs no dev table names yet, for `uv add --dev`.
        raises: Existing requirements below the component's floor, each with
            the spec that replaces it.
        present: Specs whose every existing requirement already meets the floor.
        conflicts: One message per requirement that cannot be raised in place.
    """

    add: list[str] = field(default_factory=list)
    raises: list[tuple[DevRequirement, str]] = field(default_factory=list)
    present: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)


def plan_dev_dependencies(
    project: Project, dependencies: list[str]
) -> DevDependencyPlan:
    """Decide how each of `dependencies` reaches the project's dev tables.

    Every same-name requirement in `dependency-groups.dev` and
    `project.optional-dependencies.dev` is checked. One that allows versions
    below the component's floor gets its lower bound raised; one that cannot
    be raised in place (see `_raise_floor`), or a package that
    `[tool.uv.sources]` resolves, is a conflict. Reads pyproject.toml only.
    """
    plan = DevDependencyPlan()
    for dep in dependencies:
        name = _parse_dep_name(dep)
        found = project.dev_dependency_specs(name)
        if not found:
            plan.add.append(dep)
            continue
        floor = _floor(dep)
        below = [] if floor is None else [r for r in found if _below_floor(r.spec, dep)]
        if floor is None or not below:
            plan.present.append(dep)
            continue
        if project.has_uv_source(name):
            plan.conflicts.append(
                f"{name} comes from [tool.uv.sources], so `add` cannot raise it "
                f"to {dep}"
            )
            continue
        for requirement in below:
            try:
                plan.raises.append((requirement, _raise_floor(requirement.spec, floor)))
            except _FloorConflictError as e:
                plan.conflicts.append(
                    f"{requirement.spec} in {_TABLE_NAMES[requirement.table]} {e}, "
                    f"so `add` cannot raise it to {dep}"
                )
    return plan


def _report_dev_conflicts(component_name: str, conflicts: list[str]) -> None:
    console.print(
        f"\n[bold red]✗ {component_name} not installed:[/bold red] "
        "a dev dependency needs a version its existing constraint rules out."
    )
    for conflict in conflicts:
        console.print(f"  • {escape(conflict)}")
    console.print("Edit the constraint by hand, then rerun. Nothing was written.")


def _apply_floor_raises(
    project: Project, raises: list[tuple[DevRequirement, str]]
) -> bool:
    """Write the raised requirements into pyproject.toml, then refresh uv.lock.

    Restores the original pyproject.toml when `uv lock` fails.
    """
    original = project.pyproject_path.read_text(encoding="utf-8")
    document: Any = tomlkit.parse(original)
    for requirement, new_spec in raises:
        if requirement.table == "group":
            table = document["dependency-groups"]["dev"]
        else:
            table = document["project"]["optional-dependencies"]["dev"]
        table[requirement.index] = new_spec
    project.pyproject_path.write_text(tomlkit.dumps(document), encoding="utf-8")
    project.reload_pyproject()

    try:
        subprocess.run(
            ["uv", "lock"],
            cwd=project.path,
            check=True,
            capture_output=True,
            text=True,
        )
    except (subprocess.CalledProcessError, OSError) as e:
        project.pyproject_path.write_text(original, encoding="utf-8")
        project.reload_pyproject()
        console.print(
            f"[red]✗[/red] `uv lock` failed after raising dev floors: {escape(str(e))}"
        )
        if isinstance(e, subprocess.CalledProcessError) and e.stderr:
            console.print(escape(e.stderr.strip()))
        console.print("Restored pyproject.toml.")
        return False

    for requirement, new_spec in raises:
        console.print(
            f"[green]✓[/green] Raised {escape(requirement.spec)} to "
            f"{escape(new_spec)}, the version the component's config is written for"
        )
    return True


def merge_config_sections(
    existing: dict[str, Any], updates: dict[str, Any], path: str = ""
) -> dict[str, Any]:
    """Recursively merge config updates into existing config.

    Args:
        existing: Existing configuration dictionary
        updates: Updates to merge in
        path: Current path (for nested dicts, used in display)

    Returns:
        Merged configuration dictionary
    """
    result = existing.copy()

    for key, value in updates.items():
        current_path = f"{path}.{key}" if path else key

        if key in result:
            # Key exists - need to merge
            if isinstance(value, dict) and isinstance(result[key], dict):
                # Both are dicts - recurse
                result[key] = merge_config_sections(result[key], value, current_path)
            elif isinstance(value, list) and isinstance(result[key], list):
                # Both are lists - append unique items
                for item in value:
                    if item not in result[key]:
                        result[key].append(item)
            elif isinstance(result[key], type(value)) or isinstance(
                value, type(result[key])
            ):
                # Same logical type (handles tomlkit.String/Integer/etc.
                # vs native str/int — both are subclass-related). Component wins.
                result[key] = value
            else:
                raise ConfigMergeError(
                    f"Type mismatch at {current_path}: existing is "
                    f"{type(result[key]).__name__}, component requires "
                    f"{type(value).__name__}"
                )
        else:
            # New key - add it
            result[key] = value

    return result


def show_config_diff(
    component_name: str, existing: dict[str, Any], updates: dict[str, Any]
) -> None:
    """Show what config changes will be made.

    Args:
        component_name: Name of the component
        existing: Existing config
        updates: Proposed updates
    """
    console.print(
        f"\n[bold cyan]{component_name}[/bold cyan] will add/modify these "
        "config sections:"
    )

    for section, content in updates.items():
        if section in existing:
            console.print(
                f"\n[yellow]Will merge into existing:[/yellow] "
                f"\\[tool.{escape(section)}]"
            )
        else:
            console.print(
                f"\n[green]Will add new section:[/green] \\[tool.{escape(section)}]"
            )

        # Show the content
        toml_str = tomlkit.dumps({section: content})
        syntax = Syntax(toml_str, "toml", theme="monokai", line_numbers=False)
        console.print(Panel(syntax, border_style="dim"))


def _template_paths(comp: ComponentDef) -> list[str]:
    """List the paths `comp` writes, relative to the package or the git root."""
    return [relpath.removesuffix(".jinja") for relpath in comp.template_files]


def _skip_if_exists_paths(comp: ComponentDef) -> list[str]:
    return [relpath.removesuffix(".jinja") for relpath in comp.skip_if_exists_files]


def repo_level_files(comp: ComponentDef) -> list[str]:
    """List the files of `comp` that git tooling reads from the git root."""
    paths = _template_paths(comp) + _skip_if_exists_paths(comp)
    return [relpath for relpath in paths if is_repo_level(relpath)]


def _in_package(paths: list[str], project: Project) -> list[str]:
    """Drop the repo-level paths when the package sits below its git root.

    A package below its git root shares the repo-level files with every
    language in the repo, so `add` leaves them out. At the git root or
    outside git, every file of the component lands in the package.
    """
    if not project.below_repo_root:
        return paths
    return [relpath for relpath in paths if not is_repo_level(relpath)]


def package_files(comp: ComponentDef, project: Project) -> list[str]:
    """List the files `add` writes into the package directory for `comp`."""
    return _in_package(_template_paths(comp), project)


_YAML_SUFFIXES = (".yml", ".yaml")


def _existing_spelling(path: Path) -> Path | None:
    """Return `path` if it exists, else its other-extension YAML twin if that exists.

    Tools such as Dependabot accept either extension, so a config kept as
    `dependabot.yaml` counts as present for `dependabot.yml`.
    """
    candidates = [path]
    if path.suffix in _YAML_SUFFIXES:
        candidates += [path.with_suffix(s) for s in _YAML_SUFFIXES if s != path.suffix]
    return next((c for c in candidates if c.exists()), None)


def skip_if_exists_package_files(comp: ComponentDef, project: Project) -> list[str]:
    """List the files `add` writes into the package only when they are absent."""
    return _in_package(_skip_if_exists_paths(comp), project)


def root_file_advice(files: list[str], project: Project) -> str:
    """Tell the user to add shared root `files` by hand, with the docs section."""
    return (
        f"Add {', '.join(files)} at the git root ({project.repo_root}) by hand. "
        'See "A package in a multi-language repo": '
        f"{_MULTI_LANGUAGE_DOCS}"
    )


def python_versions_allowed(project: Project) -> list[str] | None:
    """The `3.N` versions requires-python allows, or None when it is unset or invalid.

    A minor version counts when requires-python admits any of its patch
    releases, so `>=3.12.4` keeps 3.12 and `<3.15` drops 3.15. The template's
    CI matrix keeps only its own entries that appear in this list.
    """
    requires = project.get_requires_python()
    if requires is None:
        return None
    try:
        allowed = SpecifierSet(requires)
    except InvalidSpecifier:
        console.print(
            f"[yellow]Warning:[/yellow] requires-python {escape(repr(requires))} "
            "is not a valid version specifier; the CI matrix starts at the "
            "project's floor."
        )
        return None
    # No CPython minor release has reached 100 patch releases.
    return [
        f"3.{minor}"
        for minor in range(100)
        if any(allowed.contains(f"3.{minor}.{patch}") for patch in range(100))
    ]


def _ci_matrix_is_empty(rendered_dir: Path) -> bool:
    """Whether a job in the rendered CI workflow has an empty `python-version` matrix.

    The template drops the matrix entries requires-python excludes, so an
    empty matrix means the project installs on none of the versions it tests.
    """
    workflow = rendered_dir / ".github" / "workflows" / "ci.yml"
    if not workflow.exists():
        return False
    document = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    jobs = document.get("jobs") if isinstance(document, dict) else None
    if not isinstance(jobs, dict):
        return False
    for job in jobs.values():
        strategy = job.get("strategy") if isinstance(job, dict) else None
        matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
        if isinstance(matrix, dict) and matrix.get("python-version", True) in (
            None,
            [],
        ):
            return True
    return False


def can_install_component(comp: ComponentDef, project: Project) -> tuple[bool, str]:
    """Check if a component can be installed into a project.

    Args:
        comp: Component definition
        project: Target project

    Returns:
        Tuple of (can_install, reason)
    """
    requires = comp.requires_project_type
    if requires is not None and project.detect_type() != requires:
        return False, f"{comp.name} component is only for {requires} projects"
    return True, ""


def get_conflicts(comp: ComponentDef, project: Project) -> list[str]:
    """Get list of conflicting files/configs for a component.

    Args:
        comp: Component definition
        project: Target project

    Returns:
        List of conflict descriptions
    """
    conflicts = [
        f"File exists: {relpath}"
        for relpath in package_files(comp, project)
        if (project.path / relpath).exists()
    ]
    conflicts.extend(
        f"Config section exists: {section}"
        for section in comp.pyproject_sections
        if project.has_config_section(section) and section != "build-system"
    )
    return conflicts


def _copier_run_copy(**kwargs: Any) -> None:
    """Indirection over copier.run_copy so tests can stub without hitting the network."""
    copier.run_copy(**kwargs)


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _is_upstream_template(template_url: str) -> bool:
    """Whether `template_url` is this CLI's own template, whose copier.yml it mirrors."""
    return template_url == TEMPLATE_URL


def _supported_python_version(version: str) -> str:
    """Raise a Python floor below the template's lowest choice to that choice.

    Copier rejects a `python_version` outside copier.yml's choices, so an older
    project still renders, and the files `add` writes start at
    `MIN_PYTHON_VERSION`.
    """
    if _version_key(version) >= _version_key(MIN_PYTHON_VERSION):
        return version
    console.print(
        f"[yellow]Warning:[/yellow] requires-python allows Python {version}, "
        f"below the template's lowest supported version. Rendering for "
        f"{MIN_PYTHON_VERSION}, so the CI matrix `add` writes starts at "
        f"{MIN_PYTHON_VERSION}."
    )
    return MIN_PYTHON_VERSION


def _render_template_to_tempdir(
    project: Project, tempdir: Path, *, template_url: str
) -> None:
    """Render the template into the caller-provided tempdir.

    Every template gets `python_versions_allowed`, from which the upstream CI
    matrix keeps the versions requires-python allows. `MIN_PYTHON_VERSION`
    mirrors the upstream copier.yml, so only the upstream template gets the
    clamped floor; a custom template gets the project's own.
    """
    project_type = project.detect_type()
    if project_type == "unknown":
        project_type = "package"  # copier.yml only accepts package|project
    data: dict[str, Any] = {
        "project_name": project.get_project_name() or "project",
        "project_slug": project.get_project_slug(),
        "module_name": project.get_module_name() or project.get_project_slug(),
        "project_description": "",
        "project_type": project_type,
        "include_notebooks": False,
        "python_version": project.get_python_version(),
        "author_name": "",
        "author_email": "",
        "license": "mit",
        "github_username": "",
        "python_versions_allowed": python_versions_allowed(project),
    }
    if _is_upstream_template(template_url):
        data["python_version"] = _supported_python_version(data["python_version"])
    _copier_run_copy(
        src_path=template_url,
        dst_path=str(tempdir),
        vcs_ref=DEFAULT_REF,
        data=data,
        defaults=True,
        quiet=True,
        skip_tasks=True,
        unsafe=False,
        overwrite=False,
    )


def _extract_pyproject_sections(
    rendered_pyproject: Path, section_paths: list[str]
) -> dict[str, Any]:
    """Read a rendered pyproject.toml and return the named sections as a single merged nested dict.

    Returns a nested dict (e.g. {"tool": {"ruff": {...}}, "build-system": {...}}).
    Sections absent from the rendered file are silently skipped.
    """
    paths_by_depth = sorted(section_paths, key=lambda p: p.count("."))

    with open(rendered_pyproject, encoding="utf-8") as f:
        data: Any = tomlkit.load(f)

    result: dict[str, Any] = {}
    for path in paths_by_depth:
        parts = path.split(".")
        source = data
        try:
            for part in parts:
                source = source[part]
        except (KeyError, TypeError):
            continue

        target = result
        for part in parts[:-1]:
            if part not in target:
                target[part] = {}
            target = target[part]
        last = parts[-1]
        if last not in target:
            # shallower path may have already populated this; preserve it
            target[last] = source.unwrap() if hasattr(source, "unwrap") else source

    return result


def _render_post_install_steps(
    component: ComponentDef, project: Project, steps: list[str]
) -> list[str]:
    """Substitute project-derived placeholders into post-install step strings."""
    if component.name != "pypi-publish":
        return steps
    username = project.get_github_username() or "<YOUR-GITHUB-USERNAME>"
    return [step.replace("{github_username}", username) for step in steps]


@contextmanager
def rendered_template_for(project: Project) -> Generator[Path]:
    """Render the template for `project` into a tempdir and yield the path.

    Hoist this once around a batch of `install_component` calls so the template
    is rendered a single time per `add` invocation rather than once per component.
    """
    with tempfile.TemporaryDirectory(prefix="bblocks-add-") as tempdir_str:
        tempdir = Path(tempdir_str)
        _render_template_to_tempdir(
            project, tempdir, template_url=resolve_template_url()
        )
        yield tempdir


def install_component(
    component: ComponentDef,
    project: Project,
    *,
    force: bool = False,
    interactive: bool = True,
    rendered_template_dir: Path | None = None,
) -> bool:
    """Install a component into a project.

    Args:
        component: Component to install
        project: Target project
        force: Force overwrite existing files
        interactive: Ask for confirmation before changes
        rendered_template_dir: Pre-rendered template tempdir from
            `rendered_template_for(project)`. When None, the template is
            rendered for this single call.

    Returns:
        True if installation succeeded
    """
    console.print(f"\n[bold]Installing component:[/bold] {component.name}")
    console.print(f"[dim]{component.description}[/dim]\n")

    # Check if can install
    can_install, reason = can_install_component(component, project)
    if not can_install:
        console.print(f"[bold red]Cannot install:[/bold red] {reason}")
        return False

    with ExitStack() as stack:
        tempdir = rendered_template_dir or stack.enter_context(
            rendered_template_for(project)
        )
        if component.name == "ci" and _ci_matrix_is_empty(tempdir):
            console.print(
                f"[bold red]Cannot install:[/bold red] requires-python "
                f"{escape(repr(project.get_requires_python()))} allows none of "
                "the Python versions the template's CI tests"
            )
            return False

        # Check conflicts
        conflicts = get_conflicts(component, project)
        if conflicts and not force:
            console.print("[yellow]Conflicts detected:[/yellow]")
            for conflict in conflicts:
                console.print(f"  • {conflict}")

            if interactive:
                prompt = "\nContinue anyway? (will merge configs, skip existing files)"
                if not Confirm.ask(prompt):
                    console.print("[yellow]Installation cancelled[/yellow]")
                    return False
            else:
                console.print(
                    "[yellow]Use --force to overwrite existing files[/yellow]"
                )
                return False

        return _install_from_rendered(
            component, project, tempdir, force=force, interactive=interactive
        )


def _report_skipped_root_files(component: ComponentDef, project: Project) -> None:
    """Name each repo-level file `add` leaves alone, and say whether it exists."""
    for relpath in repo_level_files(component):
        root_path = project.tooling_path(relpath)
        if root_path.exists():
            console.print(
                f"[yellow]Skipped {relpath}:[/yellow] shared at the git root, "
                f"where it exists ({escape(str(root_path))})"
            )
        else:
            console.print(
                f"[yellow]Skipped {relpath}:[/yellow] shared at the git root, "
                f"where it is missing. {escape(root_file_advice([relpath], project))}"
            )


def _install_from_rendered(
    component: ComponentDef,
    project: Project,
    tempdir: Path,
    *,
    force: bool,
    interactive: bool,
) -> bool:
    dev_plan = plan_dev_dependencies(project, component.dev_deps)
    if dev_plan.conflicts:
        _report_dev_conflicts(component.name, dev_plan.conflicts)
        return False

    config_updates: dict[str, Any] = {}
    if component.pyproject_sections:
        rendered_pyproject = tempdir / "pyproject.toml"
        if rendered_pyproject.exists():
            config_updates = _extract_pyproject_sections(
                rendered_pyproject, component.pyproject_sections
            )
        else:
            console.print(
                "[yellow]Warning: rendered pyproject.toml not found — "
                "skipping config injection[/yellow]"
            )

    # pytest refuses a file holding both [tool.pytest] and
    # [tool.pytest.ini_options], so a project on the older table keeps it.
    rendered_tool = config_updates.get("tool", {})
    if "pytest" in rendered_tool and project.has_config_section(
        "tool.pytest.ini_options"
    ):
        del rendered_tool["pytest"]
        if not rendered_tool:
            del config_updates["tool"]
        console.print(
            r"[yellow]Keeping the existing \[tool.pytest.ini_options] table; "
            r"pytest cannot read it beside \[tool.pytest].[/yellow]"
        )

    if config_updates:
        existing_tool = project.pyproject_data.get("tool", {})
        if "tool" in config_updates:
            show_config_diff(component.name, existing_tool, config_updates["tool"])
        if "build-system" in config_updates:
            console.print(
                f"[bold cyan]{component.name}[/bold cyan] will inject a "
                r"\[build-system] section into pyproject.toml"
            )

        if interactive and not Confirm.ask("\nApply these config changes?"):
            console.print("[yellow]Installation cancelled[/yellow]")
            return False

    if project.below_repo_root:
        _report_skipped_root_files(component, project)

    written: list[str] = []
    for dest_relpath in package_files(component, project):
        src_path = tempdir / dest_relpath
        dest_path = project.path / dest_relpath

        if not src_path.exists():
            console.print(
                f"[yellow]Warning: rendered file not found in template:[/yellow] "
                f"{dest_relpath}"
            )
            continue

        if dest_path.exists() and not force:
            console.print(f"[yellow]Skipping existing file:[/yellow] {dest_relpath}")
            continue

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_text(src_path.read_text(encoding="utf-8"), encoding="utf-8")
        console.print(f"[green]✓[/green] Created: {dest_relpath}")
        written.append(f"Created: {dest_relpath}")

    for dest_relpath in skip_if_exists_package_files(component, project):
        src_path = tempdir / dest_relpath
        dest_path = project.path / dest_relpath
        existing = _existing_spelling(dest_path)
        if existing is not None:
            console.print(
                f"[yellow]Keeping existing file:[/yellow] "
                f"{existing.relative_to(project.path).as_posix()} "
                "[dim](never overwritten)[/dim]"
            )
            continue
        if not src_path.exists():
            console.print(
                f"[yellow]Warning: rendered file not found in template:[/yellow] "
                f"{dest_relpath}"
            )
            continue
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_text(src_path.read_text(encoding="utf-8"), encoding="utf-8")
        console.print(f"[green]✓[/green] Created: {dest_relpath}")
        written.append(f"Created: {dest_relpath}")

    if config_updates:
        with open(project.pyproject_path, encoding="utf-8") as f:
            pyproject_data: Any = tomlkit.load(f)

        for top_key, top_value in config_updates.items():
            if top_key == "build-system" and project.has_config_section("build-system"):
                continue
            if top_key in pyproject_data and isinstance(top_value, dict):
                pyproject_data[top_key] = merge_config_sections(
                    pyproject_data[top_key], top_value
                )
            else:
                pyproject_data[top_key] = top_value

        with open(project.pyproject_path, "w", encoding="utf-8") as f:
            tomlkit.dump(pyproject_data, f)
        console.print("[green]✓[/green] Updated: pyproject.toml")
        written.append("Updated: pyproject.toml")

        project.reload_pyproject()

    dev_deps = component.dev_deps
    if dev_deps:
        console.print("\n[bold]Dev dependencies to add:[/bold]")
        for dep in dev_plan.add:
            console.print(f"  • {escape(dep)}")
        for requirement, new_spec in dev_plan.raises:
            console.print(
                f"  • {escape(new_spec)} [dim](raises {escape(requirement.spec)})[/dim]"
            )
        for dep in dev_plan.present:
            console.print(f"  • {escape(dep)} [dim](already present)[/dim]")

        if interactive and not Confirm.ask("\nAdd these dependencies now?"):
            console.print(
                "[yellow]Skipped dependency installation. Add manually with:[/yellow]"
            )
            console.print(f"  uv add --dev {' '.join(dev_deps)}")
        elif not _add_dependencies(project, dev_deps, dev=True):
            console.print(
                f"\n[bold red]✗ {component.name} not installed:[/bold red] "
                "uv could not add the dev dependencies."
            )
            if written:
                console.print("Left in place, not rolled back:")
                for item in written:
                    console.print(f"  • {item}")
            return False

    steps = component.post_install_steps
    installed_in_package = (
        package_files(component, project)
        or skip_if_exists_package_files(component, project)
        or component.pyproject_sections
        or component.dev_deps
    )
    if steps and not installed_in_package:
        console.print(
            f"\n[yellow]{component.name} has nothing to install in the "
            "package.[/yellow]"
        )
    elif steps:
        console.print("\n[bold green]✓ Component installed successfully![/bold green]")
        console.print("\n[bold]Next steps:[/bold]")
        rendered_steps = _render_post_install_steps(component, project, steps)
        for i, step in enumerate(rendered_steps, 1):
            console.print(f"  {i}. {step}")

    return True


def _add_dependencies(
    project: Project, dependencies: list[str], dev: bool = False
) -> bool:
    """Add dependencies to project using uv.

    With `dev`, an existing dev requirement below a spec's floor has its lower
    bound raised in place (see `plan_dev_dependencies`) and uv.lock is
    refreshed; a requirement that cannot be raised stops everything before
    pyproject.toml is touched. Stops at the first uv failure and prints its
    stderr.

    Args:
        project: Target project
        dependencies: List of package specs
        dev: Whether these are dev dependencies

    Returns:
        True when every dependency is present afterwards
    """
    if dev:
        plan = plan_dev_dependencies(project, dependencies)
        if plan.conflicts:
            for conflict in plan.conflicts:
                console.print(f"[red]✗[/red] {escape(conflict)}")
            return False
        if plan.raises and not _apply_floor_raises(project, plan.raises):
            return False
        to_add = plan.add
    else:
        to_add = [
            d for d in dependencies if not project.has_dependency(_parse_dep_name(d))
        ]

    for dep in to_add:
        cmd = ["uv", "add", "--dev", dep] if dev else ["uv", "add", dep]
        try:
            subprocess.run(
                cmd,
                cwd=project.path,
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as e:
            console.print(f"[red]✗[/red] Failed to add {dep}: {escape(str(e))}")
            if e.stderr:
                console.print(escape(e.stderr.strip()))
            return False
        except OSError as e:
            console.print(f"[red]✗[/red] Failed to add {dep}: {escape(str(e))}")
            return False
        console.print(f"[green]✓[/green] Added: {escape(dep)}")
    return True
