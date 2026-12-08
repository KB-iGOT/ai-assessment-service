"""kcm.py: KCM lookups shared by the API (validation) and the generators (prompts)."""

import pytest

from assessment import kcm

ENTRIES = [
    {"Type": "Behavioural", "Area": "Decision Making", "Label": "Logical Reasoning",
     "Description": "Analyse information logically.",
     "Levels": [
         {"Level": "Beginner", "Behavioral_Indicators": "Identifies relevant facts."},
         {"Level": "Intermediate", "Behavioral_Indicators": "Weighs options."},
         {"Level": "Advanced", "Behavioral_Indicators": "Resolves conflicting evidence."},
     ]},
    {"Type": "Behavioural", "Area": "Decision Making", "Label": "Sound Judgment",
     "Description": "Makes timely, balanced calls.", "Levels": []},
    {"Type": "Behavioural", "Area": "Self-Awareness", "Label": "Self-Analysis",
     "Description": "Reflects on own behaviour.", "Levels": []},
    {"Type": "Functional", "Area": "Establishment & HR", "Label": "Handling Matters of Reservation",
     "Description": "Applies reservation rules.", "Levels": []},
]


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------

def test_a_theme_matches_every_sub_theme_under_it():
    matched = kcm.match_entries(["Decision Making"], [], ENTRIES)
    assert [e["Label"] for e in matched] == ["Logical Reasoning", "Sound Judgment"]


def test_a_sub_theme_matches_on_its_own():
    matched = kcm.match_entries([], ["Self-Analysis"], ENTRIES)
    assert [e["Label"] for e in matched] == ["Self-Analysis"]


@pytest.mark.parametrize("themes, sub_themes", [
    ("self awareness", ""),                  # hyphen vs space, case
    ("Establishment and HR", ""),            # "&" vs "and"
    ("", "logical   reasoning"),             # case, spacing
    ("", "Handling matters of reservation"),
])
def test_matching_ignores_case_punctuation_and_ampersands(themes, sub_themes):
    assert kcm.match_entries(themes, sub_themes, ENTRIES)


def test_nothing_matches_unknown_names():
    assert kcm.match_entries("Astrology", "Palmistry", ENTRIES) == []


def test_the_real_dataset_loads():
    assert kcm.KCM_DESCRIPTIONS
    assert kcm.match_entries("Decision Making", "")


# --------------------------------------------------------------------------
# Prompt section
# --------------------------------------------------------------------------

def test_focus_lists_the_inputs_and_each_matched_entry():
    matched = kcm.match_entries("Decision Making", "", ENTRIES)
    text = kcm.format_competency_focus("Behavioural", ["Decision Making"], [], matched)
    assert "Competency Area: Behavioural" in text
    assert "Competency Themes: Decision Making" in text
    assert "Competency Sub-Themes: Not specified" in text
    assert "Sub-theme: Logical Reasoning | Theme: Decision Making | Type: Behavioural" in text
    assert "Sub-theme: Sound Judgment" in text
    assert "Description: Analyse information logically." in text
    assert "- Beginner: Identifies relevant facts." in text
    assert "- Advanced: Resolves conflicting evidence." in text


def test_focus_keeps_only_the_requested_levels():
    matched = kcm.match_entries("", "Logical Reasoning", ENTRIES)
    text = kcm.format_competency_focus("Behavioural", [], ["Logical Reasoning"], matched,
                                       levels=["intermediate"])
    assert "- Intermediate: Weighs options." in text
    assert "Beginner" not in text and "Advanced" not in text
