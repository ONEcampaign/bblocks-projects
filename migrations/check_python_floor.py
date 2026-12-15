"""Stop `copier update` when the project's Python floor left the template.

Copier runs this as a `before` migration (see `_migrations` in copier.yml)
after it renders the old template into a temporary directory and before it
writes anything to the project. Copier drops a stored answer that the new
template's choices reject and takes the default without a word, so a project
answered `python_version: 3.11` would get its requires-python raised by
`copier update --defaults` or by any bblocks-projects CLI that passes
`defaults=True`. A non-zero exit here aborts the update with the project
untouched.

Usage: python check_python_floor.py <copier.yml> <answers file>

Copier's own interpreter runs this (`_copier_python`), so PyYAML is
available and no shell is involved.
"""

import sys
from pathlib import Path

import yaml


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def main(copier_yml: Path, answers_file: Path) -> int:
    config = yaml.safe_load(copier_yml.read_text(encoding="utf-8"))
    supported = [str(choice) for choice in config["python_version"]["choices"]]
    floor = min(supported, key=_version_key)

    answers = {}
    if answers_file.is_file():
        answers = yaml.safe_load(answers_file.read_text(encoding="utf-8")) or {}
    stored = answers.get("python_version")
    if stored is None:
        return 0
    stored = str(stored)
    try:
        if _version_key(stored) >= _version_key(floor):
            return 0
    except ValueError:
        return 0  # Copier's own validation reports a malformed answer.

    print(
        f"This project's python_version is {stored} and the template now "
        f"supports {floor} and later.\n"
        "The update stopped before changing any file.\n"
        f"Run the same update command again with --data python_version={floor} "
        f'appended. That sets requires-python to ">={floor}".',
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2])))
