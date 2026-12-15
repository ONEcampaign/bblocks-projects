"""Command-line interface for bblocks-projects."""

import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from copier import run_copy, run_update
from copier.errors import CopierError
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel

if TYPE_CHECKING:
    from bblocks.projects.doctor import Finding
    from bblocks.projects.project import Project

from bblocks.projects import __version__
from bblocks.projects.config import (
    DEFAULT_REF,
    MIN_PYTHON_VERSION,
    TEMPLATE_DESCRIPTION,
    TEMPLATE_ENV_VAR,
    TEMPLATE_URL,
    resolve_template_url,
)

app = typer.Typer(
    name="bblocks-projects",
    help="Python project utilities from templates",
    add_completion=False,
)
console = Console()


def version_callback(value: bool) -> None:
    """Print version and exit."""
    if value:
        console.print(f"bblocks-projects version {__version__}")
        raise typer.Exit()


def _preflight_required_tools(command: str) -> None:
    """Verify git and uv are on PATH; exit 1 with a helpful message otherwise."""
    missing: list[str] = []
    for tool in ("git", "uv"):
        try:
            result = subprocess.run(
                [tool, "--version"],
                capture_output=True,
                check=False,
                timeout=5,
            )
            if result.returncode != 0:
                missing.append(tool)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            missing.append(tool)
    if missing:
        console.print(
            f"[bold red]Error:[/bold red] Required tool(s) not found on PATH: "
            f"{', '.join(missing)}"
        )
        console.print(
            f"Install the missing tool(s) and re-run "
            f"[bold]bblocks-projects {command}[/bold]."
        )
        raise typer.Exit(code=1)


def _announce_template_source(cli_template: str | None, resolved_url: str) -> None:
    """Print the source of a non-default template URL when not set via CLI."""
    if cli_template is not None or resolved_url == TEMPLATE_URL:
        return
    source = (
        TEMPLATE_ENV_VAR
        if os.environ.get(TEMPLATE_ENV_VAR) == resolved_url
        else "config file"
    )
    console.print(f"[dim]Using template from {source}: {escape(resolved_url)}[/dim]")


def get_github_user_info() -> dict[str, str]:
    """Get user info from GitHub CLI if available and authenticated.

    Returns:
        Dictionary with author_name, author_email, and github_username if available.
    """
    info: dict[str, str] = {}

    try:
        # Check if gh is installed and user is authenticated
        result = subprocess.run(
            ["gh", "auth", "status"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if result.returncode != 0:
            return info

        # Get user info from GitHub API
        result = subprocess.run(
            ["gh", "api", "user"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            return info

        user_data = json.loads(result.stdout)

        # Extract relevant fields
        if user_data.get("name"):
            info["author_name"] = user_data["name"]
        if user_data.get("email"):
            info["author_email"] = user_data["email"]
        if user_data.get("login"):
            info["github_username"] = user_data["login"]

    except (subprocess.TimeoutExpired, FileNotFoundError, json.JSONDecodeError):
        # gh not installed, timed out, or returned invalid JSON
        pass

    return info


@app.command()
def create(
    destination: Annotated[
        Path | None,
        typer.Argument(
            help="Directory for the project (use '.' or --here for current dir)",
        ),
    ] = None,
    *,
    here: Annotated[
        bool,
        typer.Option(
            "--here",
            "-H",
            help="Create project in current directory instead of a subdirectory",
        ),
    ] = False,
    template_ref: Annotated[
        str | None,
        typer.Option(
            "--ref",
            "-r",
            help="Template version (branch, tag, or commit). Defaults to 'main'",
        ),
    ] = None,
    project_type: Annotated[
        str | None,
        typer.Option(
            "--type",
            "-t",
            help="Project type: 'package' or 'project'",
        ),
    ] = None,
    data: Annotated[
        list[str] | None,
        typer.Option(
            "--data",
            "-d",
            help="Override template variables in KEY=VALUE format",
        ),
    ] = None,
    defaults: Annotated[
        bool,
        typer.Option(
            "--defaults",
            help="Use default answers for all questions",
        ),
    ] = False,
    no_github: Annotated[
        bool,
        typer.Option(
            "--no-github",
            help="Don't prefill author info from GitHub CLI",
        ),
    ] = False,
    template: Annotated[
        str | None,
        typer.Option(
            "--template",
            "-T",
            help=f"Template URL (default: {TEMPLATE_URL}). --ref still applies.",
        ),
    ] = None,
) -> None:
    """Create a new Python project from a template.

    If you're logged into GitHub CLI (gh), author info will be prefilled.

    Examples:

        # Interactive mode (asks where to create)
        bblocks-projects create

        # Create in a new subdirectory
        bblocks-projects create my-awesome-project

        # Create in current directory
        bblocks-projects create --here
        bblocks-projects create .

        # Create a package project with defaults
        bblocks-projects create my-package --type package --defaults

        # Create using a specific template version
        bblocks-projects create my-project --ref main

        # Override template variables
        bblocks-projects create my-project --data author_name="Jane Doe"

        # Skip GitHub detection
        bblocks-projects create my-project --no-github
    """
    # Handle --here flag or '.' as destination
    if here:
        destination = Path.cwd()
    elif destination is None:
        # Ask user interactively
        console.print("\n[bold]Where would you like to create the project?[/bold]\n")
        console.print(
            f"  [cyan]1.[/cyan] Current directory ({escape(Path.cwd().name)}/)"
        )
        console.print("  [cyan]2.[/cyan] New subdirectory")
        choice = typer.prompt("\nChoice", default="1")

        if choice == "1":
            destination = Path.cwd()
        else:
            dir_name = typer.prompt("Directory name")
            destination = Path.cwd() / dir_name
    elif str(destination) == ".":
        destination = Path.cwd()
    assert destination is not None  # narrowed by branches above

    if destination.exists() and destination.is_file():
        console.print(
            f"[bold red]Error:[/bold red] '{escape(str(destination))}' is a file, "
            "not a directory."
        )
        raise typer.Exit(code=1)

    # Check if destination exists and has files
    if destination.exists() and destination.is_dir() and any(destination.iterdir()):
        # Check for non-hidden files (allow .git, etc.)
        non_hidden = [f for f in destination.iterdir() if not f.name.startswith(".")]
        if non_hidden:
            console.print(
                f"[bold yellow]Warning:[/bold yellow] Directory "
                f"'{escape(str(destination))}' is not empty."
            )
            if not typer.confirm("Continue anyway? Files may be overwritten."):
                raise typer.Exit(code=0)

    resolved_url = resolve_template_url(cli_override=template)
    _announce_template_source(template, resolved_url)

    console.print(TEMPLATE_DESCRIPTION)
    console.print(
        f"\n[bold green]Creating project at:[/bold green] {escape(str(destination))}"
    )

    # Try to get defaults from GitHub CLI
    github_info: dict[str, str] = {}
    if not no_github:
        github_info = get_github_user_info()
        if github_info:
            gh_user = github_info.get("github_username", "unknown")
            console.print(f"\n[dim]Detected GitHub user: {escape(gh_user)}[/dim]")

    # Prepare data overrides (GitHub info as base, then explicit overrides)
    data_dict: dict[str, str] = {}

    # Start with GitHub-detected values as defaults
    data_dict.update(github_info)

    # Add project_type if specified
    if project_type:
        data_dict["project_type"] = project_type

    # Explicit --data overrides take precedence
    if data:
        for item in data:
            if "=" not in item:
                console.print(
                    f"[bold red]Error:[/bold red] Invalid data format: "
                    f"{escape(item)}. Use KEY=VALUE format."
                )
                raise typer.Exit(code=1)
            key, value = item.split("=", 1)
            data_dict[key] = value

    _preflight_required_tools("create")
    try:
        run_copy(
            src_path=resolved_url,
            dst_path=destination,
            vcs_ref=template_ref or DEFAULT_REF,
            data=data_dict if data_dict else None,
            defaults=defaults,
            cleanup_on_error=False,
            unsafe=True,  # Allow template tasks like git init
        )
        console.print(
            f"\n[bold green]✓[/bold green] Project created successfully at "
            f"{escape(str(destination))}"
        )
        console.print("\n[bold]Next steps:[/bold]")
        console.print(f"  cd {escape(str(destination))}")
        console.print("  # Review and edit README.md")
        console.print("  # Start coding!")
    except CopierError as e:
        console.print(f"[bold red]Error creating project:[/bold red] {escape(str(e))}")
        raise typer.Exit(code=1) from e
    except Exception as e:
        console.print(f"[bold red]Unexpected error:[/bold red] {escape(str(e))}")
        raise typer.Exit(code=1) from e


def _is_unsupported_stored_floor(
    error: str, *, stored_version: str | None, data_overrides: dict[str, str]
) -> bool:
    """Whether Copier rejected the stored python_version for being below the floor.

    Only that case gets the floor remediation. A value the user passed with
    `--data`, or a stored value above the floor or malformed, keeps Copier's
    own error.
    """
    from bblocks.projects.installer import _version_key  # noqa: PLC0415

    if not error.startswith("Invalid choice for 'python_version'"):
        return False
    if stored_version is None or "python_version" in data_overrides:
        return False
    try:
        return _version_key(stored_version) < _version_key(MIN_PYTHON_VERSION)
    except ValueError:
        return False


def _shell_join(command: list[str]) -> str:
    """Quote `command` for the user's shell: POSIX quoting, or Windows rules on Windows."""
    return subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)


def _print_python_floor_remediation(
    error: str,
    *,
    destination: Path | None,
    template: str | None,
    template_ref: str | None,
) -> None:
    """Print the one command that moves a project off a dropped Python floor."""
    command = ["bblocks-projects", "update"]
    if destination is not None:
        command += ["--path", str(destination)]
    if template is not None:
        command += ["--template", template]
    if template_ref is not None:
        command += ["--ref", template_ref]
    command += ["--data", f"python_version={MIN_PYTHON_VERSION}"]
    console.print(f"[bold red]Error updating project:[/bold red] {escape(error)}")
    console.print(
        "\nThe template no longer supports this project's Python floor. "
        f"To update, raise it to {MIN_PYTHON_VERSION}:\n"
    )
    # soft_wrap keeps the command on one line so it can be copied as is.
    console.print(f"  {escape(_shell_join(command))}\n", soft_wrap=True)
    console.print(f'This sets requires-python to ">={MIN_PYTHON_VERSION}".')


@app.command()
def update(
    destination: Annotated[
        Path | None,
        typer.Option(
            "--path",
            "-p",
            help="Path to the project to update (defaults to current directory)",
            show_default=False,
        ),
    ] = None,
    template_ref: Annotated[
        str | None,
        typer.Option(
            "--ref",
            "-r",
            help="Update to specific template version (branch, tag, or commit)",
        ),
    ] = None,
    data: Annotated[
        list[str] | None,
        typer.Option(
            "--data",
            "-d",
            help="Override template variables in KEY=VALUE format",
        ),
    ] = None,
    skip_answered: Annotated[
        bool,
        typer.Option(
            "--skip-answered/--no-skip-answered",
            help="Skip questions that were already answered",
        ),
    ] = True,
    template: Annotated[
        str | None,
        typer.Option(
            "--template",
            "-T",
            help=f"Template URL (default: {TEMPLATE_URL}). --ref still applies.",
        ),
    ] = None,
) -> None:
    """Update an existing project to the latest template version.

    Existing answers are silently re-used by default; pass --no-skip-answered
    to re-prompt for any of them.

    This command should be run from within the project directory or use --path.

    Examples:

        # Update current project to latest template
        bblocks-projects update

        # Update to specific template version
        bblocks-projects update --ref main

        # Update a specific project
        bblocks-projects update --path /path/to/my-project

        # Re-answer all questions
        bblocks-projects update --no-skip-answered
    """
    path_option = destination
    destination = destination or Path.cwd()
    console.print(
        f"[bold cyan]Updating project at:[/bold cyan] "
        f"{escape(str(destination.absolute()))}"
    )

    _preflight_required_tools("update")
    resolved_url = resolve_template_url(cli_override=template)
    _announce_template_source(template, resolved_url)

    # Check if .copier-answers.yml exists
    copier_answers = destination / ".copier-answers.yml"
    if not copier_answers.exists():
        console.print(
            "[bold red]Error:[/bold red] No .copier-answers.yml found. "
            "This doesn't appear to be a project created with bblocks-projects."
        )
        if resolved_url == TEMPLATE_URL:
            console.print(
                "\nIf this is an existing project, see the adoption guide:\n"
                "https://github.com/ONEcampaign/bblocks-projects/blob/main/docs/adopting-an-existing-project.md"
            )
        raise typer.Exit(code=1)

    from bblocks.projects.project import Project  # noqa: PLC0415

    data_overrides: dict[str, str] = {}
    for item in data or []:
        if "=" not in item:
            console.print(
                f"[bold red]Error:[/bold red] Invalid data format: "
                f"{escape(item)}. Use KEY=VALUE format."
            )
            raise typer.Exit(code=1)
        key, value = item.split("=", 1)
        data_overrides[key] = value

    # Copier drops a stored answer that the target template's choices reject
    # and silently takes the default, which would move requires-python. Passing
    # the stored python_version as data makes Copier validate it strictly, so
    # an unsupported floor stops the update. --no-skip-answered re-asks it.
    pinned_python_version: str | None = None
    stored_answer = Project(destination).copier_answers.get("python_version")
    if skip_answered and stored_answer is not None:
        pinned_python_version = str(stored_answer)
    data_dict: dict[str, str] = {}
    if pinned_python_version is not None:
        data_dict["python_version"] = pinned_python_version
    data_dict |= data_overrides

    try:
        run_update(
            dst_path=destination,
            vcs_ref=template_ref or DEFAULT_REF,
            data=data_dict or None,
            skip_answered=skip_answered,
            overwrite=True,
            # With --no-skip-answered, prompt for every question.
            defaults=skip_answered,
            unsafe=True,  # Allow template tasks
        )
        console.print("\n[bold green]✓[/bold green] Project updated successfully!")
        console.print("\n[bold]Next steps:[/bold]")
        console.print("  git diff  # Review changes")
        console.print("  uv sync   # Update dependencies if needed")
        console.print("  uv run pytest  # Run tests")
        console.print("  git commit -m 'Update from template'")
    except CopierError as e:
        console.print(f"[bold red]Error updating project:[/bold red] {escape(str(e))}")
        raise typer.Exit(code=1) from e
    except ValueError as e:
        if not _is_unsupported_stored_floor(
            str(e),
            stored_version=pinned_python_version,
            data_overrides=data_overrides,
        ):
            console.print(
                f"[bold red]Error updating project:[/bold red] {escape(str(e))}"
            )
            raise typer.Exit(code=1) from e
        _print_python_floor_remediation(
            str(e),
            destination=path_option,
            template=template,
            template_ref=template_ref,
        )
        raise typer.Exit(code=1) from e
    except Exception as e:
        console.print(f"[bold red]Unexpected error:[/bold red] {escape(str(e))}")
        raise typer.Exit(code=1) from e


@app.command()
def add(
    components: Annotated[
        list[str] | None,
        typer.Argument(
            help="Component(s) to add: pre-commit, ruff, ci, pytest, pypi-publish",
        ),
    ] = None,
    path: Annotated[
        Path | None,
        typer.Option(
            "--path",
            "-p",
            help="Path to the project (defaults to current directory)",
            show_default=False,
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            "-f",
            help="Force overwrite existing files",
        ),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            help="Skip confirmation prompts",
        ),
    ] = False,
    list_available: Annotated[
        bool,
        typer.Option(
            "--list",
            "-l",
            help="List available components and exit",
        ),
    ] = False,
) -> None:
    """Add template components to an existing project.

    Add specific template features (pre-commit hooks, CI workflows, etc.) to your
    existing Python project without adopting the full template.

    Examples:

        # Add pre-commit hooks
        bblocks-projects add pre-commit

        # Add multiple components
        bblocks-projects add ruff ci pytest

        # Add to a specific project
        bblocks-projects add pre-commit --path /path/to/project

        # Skip confirmations
        bblocks-projects add ruff --yes

        # List available components
        bblocks-projects add --list
    """
    path = path or Path.cwd()
    # Deferred imports keep --help and --version fast; the heavy component
    # machinery only loads when `add` is actually invoked.
    from bblocks.projects.components import (  # noqa: PLC0415
        get_component,
        list_components,
    )
    from bblocks.projects.installer import (  # noqa: PLC0415
        install_component,
        rendered_template_for,
    )
    from bblocks.projects.project import Project  # noqa: PLC0415

    # List components if requested
    if list_available:
        console.print("\n[bold]Available components:[/bold]\n")
        for comp in list_components():
            badge = (
                f" [dim]({escape(comp.requires_project_type)} only)[/dim]"
                if comp.requires_project_type
                else ""
            )
            console.print(
                f"  • [cyan]{escape(comp.name)}[/cyan] - "
                f"{escape(comp.description)}{badge}"
            )
        console.print()
        return

    # Check components were provided
    if not components:
        console.print("[bold red]Error:[/bold red] No components specified")
        console.print("\nUse --list to see available components")
        raise typer.Exit(code=1)

    _preflight_required_tools("add")

    # Validate project
    project = Project(path)
    is_valid, errors = project.validate_for_component()

    if not is_valid:
        console.print("[bold red]Project validation failed:[/bold red]")
        for error in errors:
            console.print(f"  • {error}")
        raise typer.Exit(code=1)

    # Show project info
    console.print("\n[bold]Project Analysis:[/bold]")
    console.print(f"  Path: {escape(str(project.path))}")
    console.print(f"  Name: {escape(project.get_project_name() or 'Unknown')}")
    console.print(f"  Type: {project.detect_type()}")
    console.print("  Uses uv: Yes")

    # Install each component. Render the template once and share it across
    # all installs in this invocation.
    success_count = 0
    with rendered_template_for(project) as rendered_dir:
        for component_name in components:
            component = get_component(component_name)

            if component is None:
                console.print(
                    f"\n[bold red]Unknown component:[/bold red] "
                    f"{escape(component_name)}"
                )
                console.print(
                    "\nAvailable components: pre-commit, ruff, ci, pytest, pypi-publish"
                )
                console.print("Use --list to see descriptions")
                continue

            try:
                if install_component(
                    component,
                    project,
                    force=force,
                    interactive=not yes,
                    rendered_template_dir=rendered_dir,
                ):
                    success_count += 1
            except Exception as e:
                console.print(
                    f"\n[bold red]Error installing {escape(component_name)}:"
                    f"[/bold red] {escape(str(e))}"
                )
                continue

    # Summary
    console.print(
        f"\n[bold]Summary:[/bold] Installed {success_count}/{len(components)} "
        "components"
    )
    if success_count < len(components):
        raise typer.Exit(code=1)


def _render_contract_panel(
    findings: "list[Finding]",
    *,
    na_keys: frozenset[str],
    title: str,
    checked: bool = True,
) -> None:
    """Render the family-contract section.

    Unlike the generic per-section loop, this enumerates all twelve
    `FAMILY_CONTRACT` items explicitly rather than deriving structure from
    `findings` alone — two things can't be derived from an empty list of
    findings for an item: whether it passed, or whether it doesn't apply
    (`na_keys`, item 6/7/`requires_project_type` mismatches — see
    `contract.na_item_keys`). Findings whose code belongs to no
    `ContractItem` (`contract.not_adopted`, and any future code someone
    forgets to register) print in a trailing bucket instead of vanishing.

    `checked=False` is a third case neither `na_keys` nor an empty finding
    list can express: a catastrophic finding (unparseable/unreadable
    pyproject.toml) stopped `run_checks` before the contract checks — and
    before `contract.na_item_keys` — ever ran, so every item is genuinely
    unknown rather than passing or n/a. Reusing the n/a glyph for that
    would silently reintroduce the exact pass/n-a conflation this function
    exists to avoid, so it gets its own glyph and a reason line, echoing the
    "not checked: <reason>" phrasing `_render_doctor_report` already uses
    for the no-`.copier-answers.yml` adoption gap.
    """
    from bblocks.projects.contract import FAMILY_CONTRACT  # noqa: PLC0415

    if not checked:
        reason = next(
            (f.message for f in findings if f.severity == "catastrophic"),
            "project could not be read",
        )
        lines = [
            f"[dim]?[/dim] {item.number:>2}. {item.title}" for item in FAMILY_CONTRACT
        ]
        lines.append("")
        lines.append(f"[dim]not checked: {escape(reason)}[/dim]")
        console.print(
            Panel("\n".join(lines), title=f"[bold]{title}[/bold]", expand=False)
        )
        return

    claimed_codes = {code for item in FAMILY_CONTRACT for code in item.codes}
    lines: list[str] = []
    for item in FAMILY_CONTRACT:
        if item.key in na_keys:
            lines.append(f"[dim]–[/dim] {item.number:>2}. {item.title}")  # noqa: RUF001
            continue
        item_findings = [f for f in findings if f.code in item.codes]
        if not item_findings:
            lines.append(f"[green]✓[/green] {item.number:>2}. {item.title}")
            continue
        glyph = (
            "[red]✗[/red]"
            if any(f.severity == "finding" for f in item_findings)
            else "[yellow]![/yellow]"
        )
        lines.append(f"{glyph} {item.number:>2}. {item.title}")
        for finding in item_findings:
            sub_glyph = (
                "[red]✗[/red]"
                if finding.severity == "finding"
                else "[yellow]![/yellow]"
            )
            lines.append(f"   {sub_glyph} {escape(finding.message)}")
            if finding.remediation:
                lines.append(f"[dim]     → {escape(finding.remediation)}[/dim]")

    unclaimed = [
        f
        for f in findings
        if f.code.startswith("contract.") and f.code not in claimed_codes
    ]
    if unclaimed:
        lines.append("")
        for finding in unclaimed:
            glyph = (
                "[red]✗[/red]"
                if finding.severity == "finding"
                else "[yellow]![/yellow]"
            )
            lines.append(f"{glyph} {escape(finding.message)}")
            if finding.remediation:
                lines.append(f"[dim]   → {escape(finding.remediation)}[/dim]")

    console.print(Panel("\n".join(lines), title=f"[bold]{title}[/bold]", expand=False))


# Section prefixes whose checks compare against .copier-answers.yml and are
# skipped outright when it's absent (doctor.run_checks, the `elif family:`
# arm) — see `_ADOPTION_GAP_SECTIONS` note in `_render_doctor_report`.
_ADOPTION_GAP_SECTIONS = frozenset({"scaffolding", "drift", "components"})


def _render_doctor_report(
    project: "Project",
    findings: "list[Finding]",
    *,
    family: bool = False,
    na_keys: frozenset[str] = frozenset(),
    answers_present: bool = True,
) -> None:
    from bblocks.projects.doctor import SECTIONS  # noqa: PLC0415

    # Same pass-versus-not-applicable conflation `_render_contract_panel`
    # exists to fix, one level up: when .copier-answers.yml is absent,
    # `run_checks` never runs the drift/component checks (or the
    # answers-comparing half of scaffolding) at all, so these sections'
    # empty finding lists mean "didn't run", not "passed". The only other
    # signal is `contract.not_adopted`, an advisory buried in the contract
    # panel further down — not something a reader scanning three green
    # ticks at the top of the report will see.
    adoption_gap = family and not answers_present
    # A catastrophic finding (unparseable/unreadable pyproject.toml) stops
    # `run_checks` before the contract checks run at all, so the caller
    # never computed `na_keys` either — see `_render_contract_panel`'s
    # `checked` param.
    has_catastrophic = any(f.severity == "catastrophic" for f in findings)

    console.print(
        f"\n[bold cyan]Doctor report for[/bold cyan] {escape(str(project.path))}\n"
    )
    for code_prefix, section_name in SECTIONS:
        if code_prefix == "contract":
            # Not a generic loop: needs the na/pass distinction and the
            # unclaimed-codes bucket. Printed only under --family; standalone
            # projects never see it.
            if family:
                _render_contract_panel(
                    findings,
                    na_keys=na_keys,
                    title=section_name,
                    checked=not has_catastrophic,
                )
            continue
        section_findings = [f for f in findings if f.code.startswith(f"{code_prefix}.")]
        if (
            not section_findings
            and adoption_gap
            and code_prefix in _ADOPTION_GAP_SECTIONS
        ):
            body = "[dim]–  not checked: no .copier-answers.yml[/dim]"  # noqa: RUF001
        elif not section_findings:
            body = f"[green]✓[/green] {section_name} healthy"
        else:
            lines = []
            for finding in section_findings:
                if finding.severity == "advisory":
                    line = f"[yellow]![/yellow] {escape(finding.message)}"
                else:
                    line = f"[red]✗[/red] {escape(finding.message)}"
                lines.append(line)
                if finding.remediation:
                    lines.append(f"[dim]   → {escape(finding.remediation)}[/dim]")
            body = "\n".join(lines)
        console.print(Panel(body, title=f"[bold]{section_name}[/bold]", expand=False))

    num_findings = sum(1 for f in findings if f.severity == "finding")
    num_advisories = sum(1 for f in findings if f.severity == "advisory")

    if has_catastrophic:
        console.print("[bold red]Catastrophic: cannot continue[/bold red]")
    elif not findings:
        console.print("[bold green]Healthy[/bold green]")
    elif not num_findings:
        noun = "advisory" if num_advisories == 1 else "advisories"
        console.print(f"[yellow]{num_advisories} {noun}[/yellow] (informational)")
    else:
        finding_noun = "finding" if num_findings == 1 else "findings"
        summary = f"{num_findings} {finding_noun}"
        if num_advisories:
            advisory_noun = "advisory" if num_advisories == 1 else "advisories"
            summary += f", {num_advisories} {advisory_noun}"
        console.print(f"[yellow]{summary}[/yellow] (use --strict to fail)")


@app.command()
def doctor(
    path: Annotated[
        Path | None,
        typer.Option(
            "--path",
            "-p",
            help="Path to the project to diagnose (defaults to current directory)",
            show_default=False,
        ),
    ] = None,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict",
            help="Exit non-zero on any finding (default: only on catastrophic)",
        ),
    ] = False,
    check_updates: Annotated[
        bool,
        typer.Option(
            "--check-updates",
            help="Compare local _commit against template HEAD (network)",
        ),
    ] = False,
    family: Annotated[
        bool,
        typer.Option(
            "--family",
            help=(
                "Run the bblocks family contract checks, even without a "
                "preset: family answer (also implied by preset: family)"
            ),
        ),
    ] = False,
    check_remote: Annotated[
        bool,
        typer.Option(
            "--check-remote",
            help=(
                "Also run the two family-contract checks that hit the network "
                "(branch protection, conda-forge feedstock). No effect without "
                "--family or preset: family"
            ),
        ),
    ] = False,
) -> None:
    """Run health checks on a bblocks-managed project.

    Examples:

        # Diagnose current directory
        bblocks-projects doctor

        # Diagnose a specific project
        bblocks-projects doctor --path /path/to/my-project

        # Strict mode (exit non-zero on any finding)
        bblocks-projects doctor --strict

        # Include template freshness check (requires network)
        bblocks-projects doctor --check-updates

        # Run the family contract checks (also runs automatically when
        # .copier-answers.yml records preset: family)
        bblocks-projects doctor --family

        # Also check branch protection and the conda-forge feedstock
        bblocks-projects doctor --family --check-remote

    Exit codes: 0 healthy (or non-strict findings/advisories), 1 a --strict
    finding, 2 catastrophic (e.g. pyproject.toml doesn't parse) — the project
    couldn't be checked at all, as distinct from checked-and-non-compliant.
    """
    from bblocks.projects.contract import na_item_keys  # noqa: PLC0415
    from bblocks.projects.doctor import is_family_project, run_checks  # noqa: PLC0415
    from bblocks.projects.project import Project  # noqa: PLC0415

    path = path or Path.cwd()
    abs_path = path.absolute()
    if not (abs_path / "pyproject.toml").exists():
        console.print(
            "[bold red]Error:[/bold red] No pyproject.toml found. "
            "This doesn't appear to be a Python project."
        )
        raise typer.Exit(code=1)
    answers_present = (abs_path / ".copier-answers.yml").exists()
    # Missing .copier-answers.yml is only fatal without --family: --family is
    # the escape hatch for family repos that predate the preset question and
    # so were never generated from the template at all.
    if not answers_present and not family:
        console.print(
            "[bold red]Error:[/bold red] This project doesn't appear to be "
            "bblocks-managed (no .copier-answers.yml)."
        )
        raise typer.Exit(code=1)
    project = Project(abs_path)
    is_family = is_family_project(project, force=family)
    findings = run_checks(
        project,
        check_updates=check_updates,
        family=is_family,
        check_remote=check_remote,
    )
    has_catastrophic = any(f.severity == "catastrophic" for f in findings)
    # na_item_keys reaches project.detect_type()/get_project_name(), which
    # re-read pyproject_data themselves — Project doesn't cache a parse
    # failure, so calling this after run_checks already reported one
    # catastrophic re-raises the very error run_checks degraded gracefully
    # from. Skip it; _render_doctor_report renders every contract item as
    # not-checked instead of n/a when there's nothing to compute na_keys from.
    na_keys = (
        na_item_keys(project) if is_family and not has_catastrophic else frozenset()
    )
    _render_doctor_report(
        project,
        findings,
        family=is_family,
        na_keys=na_keys,
        answers_present=answers_present,
    )
    if has_catastrophic:
        # A distinct code from the --strict exit below: a reader of the exit
        # code alone shouldn't confuse "couldn't even check" with "checked,
        # and it doesn't comply".
        raise typer.Exit(code=2)
    # --strict flips on severity "finding" only; "advisory" never affects exit code.
    if strict and any(f.severity == "finding" for f in findings):
        raise typer.Exit(code=1)


@app.callback()
def main(
    _version: Annotated[
        bool | None,
        typer.Option(
            "--version",
            "-v",
            callback=version_callback,
            is_eager=True,
            help="Show version and exit",
        ),
    ] = None,
) -> None:
    """Create and update Python projects from templates."""
    pass


if __name__ == "__main__":
    app()
