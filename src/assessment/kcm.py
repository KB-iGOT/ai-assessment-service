"""
KCM (Karmayogi Competency Model) reference data, shared by the API and the
generators.

The API uses it to check a scenario request's competency inputs against the
dataset; `generator.py` and `scenario.py` use it to put the matching
descriptions and behavioural indicators into their prompts. It lives
on its own because `api.py` must never import `generator.py` (see
architecture.md).

Field mapping in `kcm_descriptions.json`, as the API names things:
  * competency area      -> `Type`  (e.g. "Behavioural", "Functional")
  * competency theme     -> `Area`  (e.g. "Decision Making")
  * competency sub-theme -> `Label` (e.g. "Logical Reasoning")
"""

import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

_DESCRIPTIONS_PATH = Path(__file__).parent / "resources" / "kcm_descriptions.json"


def _load_descriptions() -> List[Dict[str, Any]]:
    if not _DESCRIPTIONS_PATH.exists():
        return []
    with open(_DESCRIPTIONS_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, list) else []


KCM_DESCRIPTIONS: List[Dict[str, Any]] = _load_descriptions()


def split_names(value: Any) -> List[str]:
    """A list as given (stripped, blanks dropped), or a comma-separated string split."""
    if not value:
        return []
    items = value if isinstance(value, list) else str(value).split(",")
    return [str(item).strip() for item in items if str(item).strip()]


def normalise_name(value: Any) -> str:
    """
    A competency name reduced for matching. The dataset spells the same name
    several ways ("Self Awareness" / "Self-Awareness", "Establishment & HR" /
    "Establishment and HR", "Citizen Centricity" / "Citizen centricity"), so
    case, `&` and punctuation are ignored.
    """
    text = str(value or "").casefold().replace("&", " and ")
    text = re.sub(r"[^\w]+", " ", text)
    return " ".join(text.split())


def match_entries(
    themes: Any,
    sub_themes: Any,
    entries: Optional[Iterable[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """
    The KCM entries whose theme (`Area`) is one of `themes` or whose sub-theme
    (`Label`) is one of `sub_themes`, in dataset order.
    """
    wanted_themes = {normalise_name(t) for t in split_names(themes)}
    wanted_subs = {normalise_name(s) for s in split_names(sub_themes)}
    return [
        entry for entry in (KCM_DESCRIPTIONS if entries is None else entries)
        if normalise_name(entry.get("Area")) in wanted_themes
        or normalise_name(entry.get("Label")) in wanted_subs
    ]


def _level_indicators(entry: Dict[str, Any], levels: Optional[Iterable[str]]) -> List[str]:
    wanted = {str(level).casefold() for level in levels} if levels else None
    lines = []
    for level in entry.get("Levels") or []:
        name = str(level.get("Level") or "").strip()
        indicators = " ".join(str(level.get("Behavioral_Indicators") or "").split())
        if not name or not indicators or (wanted and name.casefold() not in wanted):
            continue
        lines.append(f"     - {name}: {indicators}")
    return lines


def format_competency_focus(
    competency_area: Optional[str],
    themes: Any,
    sub_themes: Any,
    matched: List[Dict[str, Any]],
    levels: Optional[Iterable[str]] = None,
) -> str:
    """
    The competency inputs and their KCM reference as one prompt section.

    `levels` limits the behavioural indicators to those difficulty levels (KCM
    levels are named like the scenario levels: Beginner, Intermediate,
    Advanced); None includes every level.
    """
    lines = [
        f"Competency Area: {competency_area or 'Not specified'}",
        f"Competency Themes: {', '.join(split_names(themes)) or 'Not specified'}",
        f"Competency Sub-Themes: {', '.join(split_names(sub_themes)) or 'Not specified'}",
    ]
    if matched:
        lines += ["", "KCM reference for these competencies:"]
    for entry in matched:
        lines.append(
            f"   * Sub-theme: {entry.get('Label')} | Theme: {entry.get('Area')} | "
            f"Type: {entry.get('Type') or 'Not specified'}"
        )
        description = " ".join(str(entry.get("Description") or "").split())
        if description:
            lines.append(f"     Description: {description}")
        indicators = _level_indicators(entry, levels)
        if indicators:
            lines.append("     Behavioural indicators by level:")
            lines.extend(indicators)
    return "\n".join(lines)
