"""Readable layout for Environment Canada text bulletins.

They arrive in capitals, hard wrapped, with rule lines and section markers.
"""

from __future__ import annotations

import re

_PROPER = (
    "Monday Tuesday Wednesday Thursday Friday Saturday Sunday January February March April June "
    "July August September October November December Christmas Eve Day Year Canada Environment "
    "Quebec Ontario Alberta Manitoba Saskatchewan Yukon Nunavut Atlantic Pacific Hudson Bay "
    "Lake River North South Shore"
).split()
_LABEL = re.compile(r"^([A-Z][A-Z ]{2,30}):\s*(.*)$", re.DOTALL)
_BOILERPLATE = re.compile(
    r"PLEASE CONTINUE TO MONITOR|TO REPORT SEVERE WEATHER|^HTTPS?://|^END/", re.IGNORECASE
)
_LIMIT = 3200


def is_environment_canada(office: str, text: str) -> bool:
    return office.upper().startswith(("CW", "CY")) and bool(text)


def _sentence_case(text: str, names: list[str]) -> str:
    if text != text.upper():
        return text  # already mixed case
    lowered = text.lower()
    lowered = re.sub(r"(^|[.!?]\s+|\(\s*)([a-z])", lambda m: m[1] + m[2].upper(), lowered)
    for name in [*_PROPER, *names]:
        lowered = re.sub(rf"\b{re.escape(name.lower())}\b", name, lowered)
    # "North"/"South" and friends are only names inside a place, not as directions.
    lowered = re.sub(r"\b(North|South) (?!Shore)", lambda m: m[1].lower() + " ", lowered)
    lowered = re.sub(r"(?<!North )(?<!South )\bShore\b", "shore", lowered)
    # "Chaleur Bay": the word before a water body is part of its name.
    lowered = re.sub(
        r"\b(?!the\b|a\b|over\b|of\b)([a-z]{3,}) (Bay|River|Lake)\b",
        lambda m: f"{m[1].capitalize()} {m[2]}",
        lowered,
    )
    return lowered[:1].upper() + lowered[1:]


def format_bulletin(text: str) -> tuple[str, str]:
    """Return (region, body) for a bulletin; either may be empty."""
    region_match = re.search(r"(?m)^FOR (.+?)\s*$", text)
    region = region_match[1].title() if region_match else ""

    # Everything before the first rule line is the transmission header.
    parts = re.split(r"(?m)^\s*-{5,}\s*$", text)
    body = "\n\n".join(parts[1:]) if len(parts) > 1 else text

    areas = [
        a.strip(" .").title()
        for a in re.findall(r"(?m)^\s*=(?:NEW|UPDATED|CONTINUED)=\s*(.+?)\s*$", body)
    ]
    body = re.sub(r"(?m)^\s*=(?:NEW|UPDATED|CONTINUED|ENDED)=.*$", "", body)
    body = re.sub(r"(?m)^\s*==.*==\s*$", "", body)
    body = re.sub(r"(?mi)^.*(?:STATEMENT|WARNING|WATCH|ADVISORY)[^\n]* FOR:\s*$", "", body)
    # A label starts its own paragraph even without a blank line above it.
    body = re.sub(r"(?m)^([A-Z][A-Z ]{2,30}:)", r"\n\1", body)

    names = [word for area in areas for word in re.findall(r"[A-Za-z]{4,}", area)]
    sections = [f"**Areas:** {' · '.join(areas)}"] if areas else []
    for block in re.split(r"\n\s*\n", body):
        paragraph = " ".join(block.split())
        # Drop the sign-off and reporting address sentences, keep the rest.
        if not paragraph or _BOILERPLATE.search(paragraph):
            continue
        label = _LABEL.match(paragraph)
        if label:
            title = label[1].strip().capitalize()
            rest = _sentence_case(label[2].strip(), names)
            sections.append(f"**{title}:** {rest}".rstrip())
        else:
            sections.append(_sentence_case(paragraph, names))

    result = "\n\n".join(sections)
    # A label with its text in the next paragraph reads better joined.
    result = re.sub(r"(\*\*[^*\n]+:\*\*)\n\n(?!\*\*)", r"\1 ", result)
    if len(result) > _LIMIT:
        result = result[:_LIMIT].rsplit(" ", 1)[0] + " …"
    return region, result
