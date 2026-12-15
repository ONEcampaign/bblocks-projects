"""Set up a newly generated project: git repo, environment, first commit, hook.

Copier runs this as the template's task on `copy`, which includes
`copier recopy`. A destination inside a git work tree that already has a
commit is an existing project, so the script changes nothing there: its
owner reviews the rewritten files and runs `uv sync` themselves, as after
`update`.

Run by Copier's own Python with the destination as the working directory.
"""

import subprocess
import sys

STEPS = (
    ("git", "init"),
    ("uv", "venv"),
    ("uv", "sync"),
    ("git", "add", "."),
    ("git", "commit", "-m", "Initial commit from copier template"),
    ("uv", "run", "pre-commit", "install"),
)


def has_git_history() -> bool:
    """Whether the working directory sits in a git work tree with a commit."""
    probe = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "HEAD"],
        capture_output=True,
        check=False,
    )
    return probe.returncode == 0


def run_step(step: tuple[str, ...]) -> int:
    print(f"> {' '.join(step)}", file=sys.stderr, flush=True)
    return subprocess.run(step, check=False).returncode


def main() -> int:
    if has_git_history():
        print(
            "Existing git history: skipped git init, uv venv, uv sync, the first "
            "commit and the pre-commit hook. Review the changes with `git diff` "
            "and run `uv sync`.",
            file=sys.stderr,
        )
        return 0
    for step in STEPS:
        if code := run_step(step):
            return code
    return 0


if __name__ == "__main__":
    sys.exit(main())
