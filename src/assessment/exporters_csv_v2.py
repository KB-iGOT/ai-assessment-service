
import csv
import re
from typing import Dict, List, Any
from pathlib import Path

from .questions import iter_questions_in_order

# Internal bucket name -> the type code used in the iGot import schema.
CSV_TYPE_BY_BUCKET = {
    "Multiple Choice Question": "MCQ-SCA",
    "Multi-Choice Question": "MCQ-MCA",
    "True/False Question": "T/F",
    "MTF Question": "MTF",
    "FTB Question": "FTB",
}

# Every CSV row has at least this many Option / isOptionCorrect pairs.
MIN_OPTION_SLOTS = 7

DEFAULT_MTF_CONTEXT = "Match the following items appropriately:"

DIFFICULTY_TAGS = {
    "easy": "Easy",
    "medium": "Medium", "intermediate": "Medium",
    "hard": "Difficult", "difficult": "Difficult", "advanced": "Difficult",
}


# --------------------------------------------------------------------------
# Per-type cell values, shared by generate_csv_v2 and generate_csv_basic_new
# --------------------------------------------------------------------------

def _correct_indexes(correct_idx: Any) -> set:
    """`correct_option_index` — one int (SCA) or a list (MCA) — as a set."""
    if isinstance(correct_idx, list):
        return {int(x) for x in correct_idx}
    if correct_idx is not None:
        return {int(correct_idx)}
    return set()


def _option_index(option: Dict[str, Any], position: int) -> int:
    """
    The option's own `index`. `normalize_assessment` guarantees it is present;
    the fallback is zero-based to match the documented convention and the
    PDF/DOCX exporters — it used to be one-based here, which could mark a
    different option correct in CSV than in the other formats.
    """
    return int(option["index"]) if option.get("index") is not None else position


def _option_slots(q: Dict[str, Any], q_type: str) -> List[tuple]:
    """
    The (Option, isOptionCorrect) pair for each slot this question fills:
      * MCQ-SCA / MCQ-MCA — option text, `Yes` / `No`
      * T/F — fixed `TRUE` / `FALSE` options, `Yes` / `No`
      * MTF — left item, right item
      * FTB — each answer, `Blank1`, `Blank2`, …
    """
    if q_type in ("MCQ-SCA", "MCQ-MCA"):
        correct = _correct_indexes(q.get("correct_option_index"))
        return [
            (opt.get("text", ""), "Yes" if _option_index(opt, i) in correct else "No")
            for i, opt in enumerate(q.get("options") or [])
        ]
    if q_type == "T/F":
        answer = str(q.get("correct_answer", "")).lower()
        return [
            ("TRUE", "Yes" if answer == "true" else "No"),
            ("FALSE", "Yes" if answer == "false" else "No"),
        ]
    if q_type == "MTF":
        return [(pair.get("left", ""), pair.get("right", "")) for pair in q.get("pairs") or []]
    if q_type == "FTB":
        # `correct_answer` is one string, a list, or {"blank1": ..., "blank2": ...}.
        answer = q.get("correct_answer")
        if isinstance(answer, dict):
            answer = list(answer.values())
        if not isinstance(answer, list):
            return [(str(answer), "Blank1")]
        return [(value, f"Blank{n}") for n, value in enumerate(answer, start=1)]
    return []


def _question_cell(q: Dict[str, Any], q_type: str) -> Any:
    """
    The Question cell. An MTF has no question text of its own, so it carries
    the matching context; an FTB's blanks are written `<blank>`.
    """
    if q_type == "MTF":
        return q.get("matching_context", DEFAULT_MTF_CONTEXT)
    text = q.get("question_text", "")
    if q_type == "FTB":
        text = re.sub(r'_{2,}', '<blank>', text)
    return text


def _ordered_questions(assessment_data: Dict[str, Any]) -> List[tuple]:
    """(question, csv type, option slots) for every question, in the
    assessment's authoritative sequence so row order matches the PDF, DOCX
    and JSON exports."""
    rows = []
    for bucket, q in iter_questions_in_order(assessment_data):
        q_type = CSV_TYPE_BY_BUCKET.get(bucket, bucket)
        rows.append((q, q_type, _option_slots(q, q_type)))
    return rows


def _write_csv(output_path: Path, headers: List[str], rows: List[Dict[str, Any]]) -> None:
    with open(output_path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        writer.writeheader()
        writer.writerows(rows)


# --------------------------------------------------------------------------
# Exports
# --------------------------------------------------------------------------

def _write_typed_csv(
    assessment_data: Dict[str, Any],
    output_path: Path,
    with_tagging: bool,
) -> None:
    """
    QuestionNo, QuestionType, Question, [QuestionTagging], Option1, isOption1Correct, ...
    N is at least 7, widened to fit whichever question in this assessment carries
    the most options/pairs/blanks, so no question is ever truncated.
    """
    questions = _ordered_questions(assessment_data)
    max_slots = max([MIN_OPTION_SLOTS] + [len(slots) for *_, slots in questions])

    headers = ["QuestionNo", "QuestionType", "Question"]
    if with_tagging:
        headers.append("QuestionTagging")
    for i in range(1, max_slots + 1):
        headers.extend([f"Option{i}", f"isOption{i}Correct"])

    rows = []
    for number, (q, q_type, slots) in enumerate(questions, start=1):
        row = {
            "QuestionNo": number,
            "QuestionType": q_type,
            "Question": _question_cell(q, q_type),
        }
        if with_tagging:
            row["QuestionTagging"] = DIFFICULTY_TAGS.get(
                str(q.get("difficulty_level", "")).lower(), "Medium"
            )
        padded = slots + [("", "")] * (max_slots - len(slots))
        for i, (option, correct) in enumerate(padded, start=1):
            row[f"Option{i}"] = option
            row[f"isOption{i}Correct"] = correct
        rows.append(row)

    _write_csv(output_path, headers, rows)


def generate_csv_v2(assessment_data: Dict[str, Any], output_path: Path):
    """
    Generates a CSV export with the specific V2 schema required by the user.
    Schema:
    QuestionNo, QuestionType, Question, QuestionTagging, Option1, isOption1Correct, ... OptionN, isOptionNCorrect
    N is at least 7, widened to fit whichever question in this assessment carries
    the most options/pairs/blanks, so a question exceeding the old fixed 7 never
    gets truncated.
    """
    _write_typed_csv(assessment_data, output_path, with_tagging=True)


def generate_csv_basic(assessment_data: Dict[str, Any], output_path: Path):
    """
    Basic CSV export — MCQ only (SCA + MCA), no QuestionType/QuestionTagging columns.
    Columns: SR, Question, Option1..OptionN, IsOption1Correct..IsOptionNCorrect
    N is at least 7, widened to fit whichever question in this assessment carries
    the most options, so a question exceeding the floor never gets truncated.
    IsOptionNCorrect values: TRUE / FALSE
    """
    # Ordered by the assessment's authoritative sequence, filtered to the MCQ
    # types this schema supports.
    all_questions = [
        {"raw": q, "type": CSV_TYPE_BY_BUCKET[bucket]}
        for bucket, q in iter_questions_in_order(assessment_data)
        if bucket in ("Multiple Choice Question", "Multi-Choice Question")
    ]

    max_options = max([7] + [len(item["raw"].get("options", []) or []) for item in all_questions])

    headers = ["SR", "Question"]
    for i in range(1, max_options + 1):
        headers.extend([f"Option{i}", f"IsOption{i}Correct"])

    rows = []
    q_counter = 1

    for item in all_questions:
        q = item["raw"]
        q_type = item["type"]

        q_text = q.get("question_text", "")

        row = {"SR": q_counter, "Question": q_text}

        for i in range(1, max_options + 1):
            row[f"Option{i}"] = ""
            row[f"IsOption{i}Correct"] = ""

        options = q.get("options", [])
        correct_idx = q.get("correct_option_index")
        correct_set = set()
        if isinstance(correct_idx, list):
            correct_set = {int(x) for x in correct_idx}
        elif correct_idx is not None:
            correct_set = {int(correct_idx)}

        for i, opt in enumerate(options[:max_options]):
            col_idx = i + 1
            row[f"Option{col_idx}"] = opt.get("text", "")
            opt_index = int(opt["index"]) if opt.get("index") is not None else i
            row[f"IsOption{col_idx}Correct"] = "TRUE" if opt_index in correct_set else "FALSE"

        rows.append(row)
        q_counter += 1

    with open(output_path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        writer.writeheader()
        writer.writerows(rows)


def generate_csv_basic_new(assessment_data: Dict[str, Any], output_path: Path):
    """
    CSV export with every question type and no QuestionTagging column.

    Columns:
    QuestionNo, QuestionType, Question, Option1, isOption1Correct, ... OptionN, isOptionNCorrect
    (N at least 7, widened to fit the largest question).

    Cells are filled exactly as in generate_csv_v2:
      * MCQ-SCA / MCQ-MCA — option text, Yes / No
      * T/F — options TRUE and FALSE, Yes / No
      * MTF — left item, right item (Question = the matching context)
      * FTB — each answer, Blank1, Blank2, … (blanks written `<blank>`)
    """
    _write_typed_csv(assessment_data, output_path, with_tagging=False)
