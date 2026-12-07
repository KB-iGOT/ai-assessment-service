import random

import pytest

from assessment.option_references import OPTION_REFERENCE, replace_option_references
from assessment.questions import (
    BUCKET_FTB,
    BUCKET_MCQ,
    BUCKET_MULTICHOICE,
    BUCKET_RANKING,
    BUCKET_SCENARIO_MCQ,
    BUCKET_SCENARIO_MULTISELECT,
    BUCKET_TRUEFALSE,
    balance_mcq_answer_positions,
)

OPTIONS = [
    "Initiate eviction proceedings immediately",
    "Conduct a surprise inspection of the quarter",
    "Suspend the employee pending inquiry",
    "Issue a written warning",
]


def _question(explanation, *, start=0, correct=1, **rationale):
    return {
        "question_id": "q1",
        "question_text": "What should be done first?",
        "options": [{"index": start + i, "text": t} for i, t in enumerate(OPTIONS)],
        "correct_option_index": start + correct,
        "answer_rationale": {"correct_answer_explanation": explanation, **rationale},
    }


def _rewrite(explanation, **kwargs):
    question = _question(explanation, **kwargs)
    count = replace_option_references({"questions": {BUCKET_MCQ: [question]}})
    return question["answer_rationale"]["correct_answer_explanation"], count


# --- detection ------------------------------------------------------------

@pytest.mark.parametrize("text, label", [
    ("Option B is correct", "B"),
    ("option B is correct", "B"),
    ("Option 2 is correct", "2"),
    ("option 0 ignores the deadline", "0"),
    ("eviction (Option 0) is too drastic", "0"),
    ("Option 2's approach", "2"),
])
def test_detects_option_label(text, label):
    assert [m.group("label") for m in OPTION_REFERENCE.finditer(text)] == [label]


@pytest.mark.parametrize("text", [
    "This is the best option because it follows due process.",
    "the option that respects the budget",
    "the option a manager would choose",
    "option b is correct",
    "options A and C",
    "the second option",
    "OPTION B",
    "Option 12b",
    "Optional B",
])
def test_ignores_non_references(text):
    assert not OPTION_REFERENCE.search(text)


# --- replacement ----------------------------------------------------------

def test_number_is_the_zero_based_index():
    text, count = _rewrite("Option 2 is correct because it follows the rules.")
    assert text == f"“{OPTIONS[2]}” is correct because it follows the rules."
    assert count == 1


def test_number_matches_index_as_written_when_one_based():
    text, _ = _rewrite("Option 2 is correct.", start=1)
    assert text == f"“{OPTIONS[1]}” is correct."


def test_letter_is_the_position():
    text, _ = _rewrite("Option B is correct.")
    assert text == f"“{OPTIONS[1]}” is correct."


def test_lowercase_letter_is_left_as_written():
    text, count = _rewrite("Pick the option a manager would choose.")
    assert text == "Pick the option a manager would choose."
    assert count == 0


def test_multiple_references_in_parentheses():
    text, count = _rewrite(
        "Taking drastic actions like eviction (Option 0) or suspension (Option 2) "
        "without verifying the facts violates due process.")
    assert text == (
        f"Taking drastic actions like eviction (“{OPTIONS[0]}”) or suspension "
        f"(“{OPTIONS[2]}”) without verifying the facts violates due process.")
    assert count == 2


def test_repeated_option_text_is_kept():
    text, _ = _rewrite(f"Option 1 ({OPTIONS[1]}) is correct.")
    assert text == f"“{OPTIONS[1]}” ({OPTIONS[1]}) is correct."


@pytest.mark.parametrize("bucket", [BUCKET_MCQ, BUCKET_SCENARIO_MCQ, BUCKET_FTB])
def test_every_single_select_type_is_rewritten(bucket):
    question = _question("Option 2 is correct.")
    assert replace_option_references({"questions": {bucket: [question]}}) == 1
    assert question["answer_rationale"]["correct_answer_explanation"] \
        == f"“{OPTIONS[2]}” is correct."


@pytest.mark.parametrize("bucket, key", [
    (BUCKET_MULTICHOICE, "correct_option_index"),
    (BUCKET_SCENARIO_MULTISELECT, "correct_option_index"),
    (BUCKET_RANKING, "correct_ranking"),
])
def test_other_option_types_are_untouched(bucket, key):
    question = _question("Option 2 is correct.")
    question.pop("correct_option_index")
    question[key] = [0, 1, 2, 3] if bucket == BUCKET_RANKING else [0, 2]
    assert replace_option_references({"questions": {bucket: [question]}}) == 0
    assert question["answer_rationale"]["correct_answer_explanation"] == "Option 2 is correct."


def test_unknown_label_is_left_and_logged(caplog):
    text, count = _rewrite("Option 9 and option F are wrong.")
    assert text == "Option 9 and option F are wrong."
    assert count == 0
    assert "Unresolved option reference" in caplog.text


def test_every_rationale_field_is_rewritten():
    question = _question("Option 1 is correct.",
                         why_factor="Option 0 skips verification.",
                         logic_justification="Option 3 is too lenient.")
    replace_option_references({"questions": {BUCKET_MCQ: [question]}})
    rationale = question["answer_rationale"]
    assert rationale["correct_answer_explanation"] == f"“{OPTIONS[1]}” is correct."
    assert rationale["why_factor"] == f"“{OPTIONS[0]}” skips verification."
    assert rationale["logic_justification"] == f"“{OPTIONS[3]}” is too lenient."


def test_questions_without_options_are_untouched():
    question = {"question_id": "q1", "correct_answer": "True",
                "answer_rationale": {"correct_answer_explanation": "Option 1 is correct."}}
    assert replace_option_references({"questions": {BUCKET_TRUEFALSE: [question]}}) == 0
    assert question["answer_rationale"]["correct_answer_explanation"] == "Option 1 is correct."


@pytest.mark.parametrize("payload", [None, {}, {"questions": None}, {"questions": {"x": None}}])
def test_malformed_payload_is_ignored(payload):
    assert replace_option_references(payload) == 0


def test_text_still_names_the_right_option_after_shuffle():
    question = _question("Option 2 is correct.", correct=2)
    data = {"questions": {BUCKET_MCQ: [question]}}
    replace_option_references(data)
    for seed in range(10):
        balance_mcq_answer_positions(data, rng=random.Random(seed))
        correct = next(o for o in question["options"]
                       if o["index"] == question["correct_option_index"])
        assert question["answer_rationale"]["correct_answer_explanation"] \
            == f"“{correct['text']}” is correct."
