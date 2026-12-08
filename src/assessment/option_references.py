"""
Rewrite option references in generated rationales.

A model sometimes names an option by its label ("Option B is correct",
"option 2 ignores the deadline"). The rationale must not do that, and on fresh
output the label is also about to go wrong: balance_mcq_answer_positions
reorders the options of every single-select question before the first save.

`replace_option_references` runs on fresh LLM output before the rebase and the
shuffle, and replaces each "option <label>" with the text of the option it
named, which stays correct whatever order the options end up in.

  * a number is the option's `index` value as the model wrote it (zero-based):
    "Option 2" is the option with index 2, the third option
  * an upper-case letter is the option's position: A is the first option

Only single-select questions are rewritten — MCQ, scenario MCQ and option FTB
(see `answers_by_single_option`). A label that names no option is logged and
left as generated.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional, Tuple

from .questions import answers_by_single_option

logger = logging.getLogger(__name__)

RATIONALE_FIELDS = ("correct_answer_explanation", "why_factor", "logic_justification")

# "option x" / "Option x", x a single upper-case letter or a number standing
# as its own word — so "the best option because" is not a reference, and
# neither is "the option a manager would choose".
OPTION_REFERENCE = re.compile(r"\b[Oo]ption\s+(?P<label>[A-Z]|\d+)\b")


def replace_option_references(assessment_data: Dict[str, Any]) -> int:
    """Rewrite every option reference in place. Returns how many were replaced."""
    if not isinstance(assessment_data, dict):
        return 0
    questions_by_bucket = assessment_data.get("questions")
    if not isinstance(questions_by_bucket, dict):
        return 0
    replaced = 0
    for bucket, questions in questions_by_bucket.items():
        if not isinstance(questions, list):
            continue
        for question in questions:
            if isinstance(question, dict) and answers_by_single_option(bucket, question):
                replaced += _rewrite_question(question)
    return replaced


def _option_texts(question: Dict[str, Any]) -> Optional[Dict[int, str]]:
    """{index value: option text}, keyed by the index the model wrote."""
    options = question.get("options")
    if not isinstance(options, list) or len(options) < 2:
        return None
    texts: Dict[int, str] = {}
    for option in options:
        try:
            texts[int(option["index"])] = str(option.get("text") or "").strip()
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
    return texts if len(texts) == len(options) else None


def _resolve(label: str, options: Dict[int, str]) -> Optional[int]:
    """The index value a label names, or None if it names no option."""
    if label.isdigit():
        key = int(label)
        return key if key in options else None
    position = ord(label) - ord("A")
    order = sorted(options)
    return order[position] if position < len(order) else None


def _rewrite_question(question: Dict[str, Any]) -> int:
    options = _option_texts(question)
    rationale = question.get("answer_rationale")
    if options is None or not isinstance(rationale, dict):
        return 0
    replaced = 0
    for field in RATIONALE_FIELDS:
        if isinstance(rationale.get(field), str):
            rationale[field], n = _rewrite_text(
                rationale[field], options, question.get("question_id"), field)
            replaced += n
    return replaced


def _rewrite_text(text: str, options: Dict[int, str],
                  qid: Any, field: str) -> Tuple[str, int]:
    replaced = 0

    def substitute(m: re.Match) -> str:
        nonlocal replaced
        key = _resolve(m.group("label"), options)
        if key is None or not options[key]:
            logger.warning("Unresolved option reference %r in %s of question %s",
                           m.group(0), field, qid)
            return m.group(0)
        replaced += 1
        return f"“{options[key]}”"

    return OPTION_REFERENCE.sub(substitute, text), replaced
