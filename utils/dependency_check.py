"""Finds installed packages that no longer satisfy requirements.txt.

A deploy that pulls code without reinstalling leaves old libraries behind,
and the bot only finds out when a call fails.
"""

from importlib import metadata
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement

REQUIREMENTS = Path(__file__).resolve().parent.parent / "requirements.txt"


def outdated_requirements(path: Path = REQUIREMENTS) -> list[str]:
    """One line per installed package outside its required range. Packages
    that are not installed are skipped: some are optional on some hosts."""
    problems: list[str] = []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return problems
    for line in lines:
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        try:
            requirement = Requirement(line)
            if requirement.marker and not requirement.marker.evaluate():
                continue
            installed = metadata.version(requirement.name)
        except (InvalidRequirement, metadata.PackageNotFoundError):
            continue
        if not requirement.specifier.contains(installed, prereleases=True):
            problems.append(f"{requirement.name} {installed} (needs {requirement.specifier})")
    return problems
