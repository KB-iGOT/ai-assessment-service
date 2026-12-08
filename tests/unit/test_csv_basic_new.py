"""generate_csv_basic_new: QuestionNo/QuestionType/Question + options, every question type."""

import csv

from assessment.exporters_csv_v2 import generate_csv_basic_new, generate_csv_v2


def make_assessment():
    return {
        "question_order": ["tf1", "mcq1", "ftb1", "mtf1", "mc1", "ftb2", "ftb3"],
        "questions": {
            "Multiple Choice Question": [
                {"question_id": "mcq1", "question_text": "Capital of India?",
                 "options": [{"index": 0, "text": "Mumbai"}, {"index": 1, "text": "Delhi"}],
                 "correct_option_index": 1},
            ],
            "Multi-Choice Question": [
                {"question_id": "mc1", "question_text": "Primes?",
                 "options": [{"index": i, "text": str(i)} for i in range(4)],
                 "correct_option_index": [2, 3]},
            ],
            "True/False Question": [
                {"question_id": "tf1", "question_text": "Sky is blue", "correct_answer": "True"},
            ],
            "MTF Question": [
                {"question_id": "mtf1", "matching_context": "Match capitals",
                 "pairs": [{"left": "India", "right": "Delhi"},
                           {"left": "France", "right": "Yes"}]},
            ],
            "FTB Question": [
                {"question_id": "ftb1", "question_text": "The ___ is hot", "correct_answer": "sun"},
                {"question_id": "ftb2", "question_text": "___ and ___", "correct_answer": ["a", "b"]},
                {"question_id": "ftb3", "question_text": "__ x __",
                 "correct_answer": {"blank1": "p", "blank2": "q"}},
            ],
        },
    }


def read_csv(generator, data, tmp_path):
    path = tmp_path / "out.csv"
    generator(data, path)
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        return reader.fieldnames, list(reader)


def options(row, n):
    return [(row[f"Option{i}"], row[f"isOption{i}Correct"]) for i in range(1, n + 1)]


def test_columns(tmp_path):
    headers, _ = read_csv(generate_csv_basic_new, make_assessment(), tmp_path)
    expected = ["QuestionNo", "QuestionType", "Question"]
    for i in range(1, 8):
        expected += [f"Option{i}", f"isOption{i}Correct"]
    assert headers == expected


def test_includes_every_question_in_order(tmp_path):
    _, rows = read_csv(generate_csv_basic_new, make_assessment(), tmp_path)
    assert [r["QuestionNo"] for r in rows] == ["1", "2", "3", "4", "5", "6", "7"]
    assert [r["QuestionType"] for r in rows] == [
        "T/F", "MCQ-SCA", "FTB", "MTF", "MCQ-MCA", "FTB", "FTB",
    ]
    assert [r["Question"] for r in rows] == [
        "Sky is blue", "Capital of India?", "The <blank> is hot", "Match capitals",
        "Primes?", "<blank> and <blank>", "<blank> x <blank>",
    ]


def test_choice_types_use_yes_no(tmp_path):
    _, rows = read_csv(generate_csv_basic_new, make_assessment(), tmp_path)
    tf, mcq, mc = rows[0], rows[1], rows[4]
    assert options(tf, 2) == [("TRUE", "Yes"), ("FALSE", "No")]
    assert options(mcq, 2) == [("Mumbai", "No"), ("Delhi", "Yes")]
    assert [c for _, c in options(mc, 4)] == ["No", "No", "Yes", "Yes"]


def test_mtf_puts_the_right_item_in_the_correct_column(tmp_path):
    _, rows = read_csv(generate_csv_basic_new, make_assessment(), tmp_path)
    assert options(rows[3], 3) == [("India", "Delhi"), ("France", "Yes"), ("", "")]


def test_ftb_answers_are_tagged_by_blank(tmp_path):
    _, rows = read_csv(generate_csv_basic_new, make_assessment(), tmp_path)
    assert options(rows[2], 2) == [("sun", "Blank1"), ("", "")]
    assert options(rows[5], 2) == [("a", "Blank1"), ("b", "Blank2")]
    assert options(rows[6], 2) == [("p", "Blank1"), ("q", "Blank2")]


def test_is_csv_v2_without_question_tagging(tmp_path):
    _, new_rows = read_csv(generate_csv_basic_new, make_assessment(), tmp_path)
    _, v2_rows = read_csv(generate_csv_v2, make_assessment(), tmp_path)
    for row in v2_rows:
        del row["QuestionTagging"]
    assert new_rows == v2_rows


def test_widens_past_seven_options(tmp_path):
    data = {"question_order": ["m"], "questions": {"Multiple Choice Question": [
        {"question_id": "m", "question_text": "q",
         "options": [{"index": i, "text": f"o{i}"} for i in range(9)],
         "correct_option_index": 8},
    ]}}
    headers, rows = read_csv(generate_csv_basic_new, data, tmp_path)
    assert headers[-2:] == ["Option9", "isOption9Correct"]
    assert rows[0]["isOption9Correct"] == "Yes"


def test_mcq_without_a_correct_answer_marks_every_option_no(tmp_path):
    data = {"questions": {"Multiple Choice Question": [
        {"question_id": "m", "question_text": "q",
         "options": [{"index": 0, "text": "a"}, {"index": 1, "text": "b"}]},
    ]}}
    _, rows = read_csv(generate_csv_basic_new, data, tmp_path)
    assert options(rows[0], 2) == [("a", "No"), ("b", "No")]


def test_unknown_question_type_keeps_its_name_and_has_no_options(tmp_path):
    data = {"questions": {"Essay Question": [
        {"question_id": "e", "question_text": "Discuss."},
    ]}}
    _, rows = read_csv(generate_csv_basic_new, data, tmp_path)
    assert rows[0]["QuestionType"] == "Essay Question"
    assert rows[0]["Question"] == "Discuss."
    assert options(rows[0], 1) == [("", "")]


def test_empty_assessment_writes_header_only(tmp_path):
    headers, rows = read_csv(generate_csv_basic_new, {"questions": {}}, tmp_path)
    assert len(headers) == 3 + 2 * 7
    assert rows == []


def test_scenario_assessment_is_csv_v2_without_tagging_or_rubric(tmp_path):
    from factories import make_scenario_assessment

    _, new_rows = read_csv(generate_csv_basic_new, make_scenario_assessment(), tmp_path)
    v2_headers, v2_rows = read_csv(generate_csv_v2, make_scenario_assessment(), tmp_path)
    assert "Rubric" in v2_headers
    for row in v2_rows:
        del row["QuestionTagging"]
        del row["Rubric"]
    assert new_rows == v2_rows
    assert {r["QuestionType"] for r in new_rows} >= {"RANK", "OPEN", "SA", "PLAN"}


def test_file_has_no_bom_so_the_first_header_is_exact(tmp_path):
    path = tmp_path / "out.csv"
    generate_csv_basic_new(make_assessment(), path)
    assert path.read_bytes().startswith(b"QuestionNo,QuestionType,Question,Option1,")
