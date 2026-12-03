"""download_assessment_v1: format validation, access checks and each export format.

The handler is called directly with a stubbed `get_assessment_status`, so no
server, database or token is needed.
"""

import csv

import pytest
from fastapi import BackgroundTasks, HTTPException

import assessment.api as api

JOB = "job1"
OWNER = "user-1"

ASSESSMENT = {
    "question_order": ["tf1", "mcq1", "mtf1"],
    "questions": {
        "Multiple Choice Question": [
            {"question_id": "mcq1", "question_text": "Capital of India?",
             "options": [{"index": 0, "text": "Mumbai"}, {"index": 1, "text": "Delhi"}],
             "correct_option_index": 1},
        ],
        "True/False Question": [
            {"question_id": "tf1", "question_text": "Sky is blue", "correct_answer": "True"},
        ],
        "MTF Question": [
            {"question_id": "mtf1", "matching_context": "Match capitals",
             "pairs": [{"left": "India", "right": "Delhi"}]},
        ],
    },
}


@pytest.fixture
def stored(monkeypatch):
    """Stub the DB lookup; returns the dict the handler will see so a test can edit it."""
    row = {"status": "COMPLETED", "user_id": OWNER, "version": 1, "assessment_data": ASSESSMENT}

    async def fake_status(job_id):
        return row if job_id == JOB else None

    monkeypatch.setattr(api, "get_assessment_status", fake_status)
    return row


async def download(fmt, user_id=OWNER, job_id=JOB):
    return await api.download_assessment_v1(job_id, fmt, BackgroundTasks(), user_id=user_id)


def read_rows(response):
    with open(response.path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


# --------------------------------------------------------------------------
# CSV formats
# --------------------------------------------------------------------------

@pytest.mark.parametrize("fmt,filename", [
    ("csv", f"{JOB}_assessment.csv"),
    ("csv_basic", f"{JOB}_assessment_basic.csv"),
    ("csv_basic_new", f"{JOB}_assessment_basic_new.csv"),
])
async def test_csv_formats_return_a_csv_file(stored, fmt, filename):
    response = await download(fmt)
    assert response.media_type == "text/csv"
    assert response.filename == filename


async def test_csv_has_question_tagging_and_all_types(stored):
    rows = read_rows(await download("csv"))
    assert [r["QuestionType"] for r in rows] == ["T/F", "MCQ-SCA", "MTF"]
    assert "QuestionTagging" in rows[0]


async def test_csv_basic_has_only_mcqs(stored):
    rows = read_rows(await download("csv_basic"))
    assert [r["Question"] for r in rows] == ["Capital of India?"]
    assert (rows[0]["IsOption1Correct"], rows[0]["IsOption2Correct"]) == ("FALSE", "TRUE")


async def test_csv_basic_new_has_all_types_without_tagging(stored):
    rows = read_rows(await download("csv_basic_new"))
    assert [r["QuestionType"] for r in rows] == ["T/F", "MCQ-SCA", "MTF"]
    assert "QuestionTagging" not in rows[0]
    assert (rows[1]["isOption1Correct"], rows[1]["isOption2Correct"]) == ("No", "Yes")
    assert (rows[2]["Option1"], rows[2]["isOption1Correct"]) == ("India", "Delhi")


# --------------------------------------------------------------------------
# Other formats
# --------------------------------------------------------------------------

async def test_json_is_the_normalised_assessment(stored):
    response = await download("json")
    assert response.media_type == "application/json"
    assert response.filename == f"{JOB}_assessment.json"


@pytest.mark.parametrize("fmt,exporter,media", [
    ("pdf", "generate_pdf", "application/pdf"),
    ("docx", "generate_docx",
     "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
])
async def test_pdf_and_docx_use_their_exporter(stored, monkeypatch, fmt, exporter, media):
    seen = []

    def fake_export(data, path):
        seen.append(data)
        path.write_bytes(b"x")

    monkeypatch.setattr(api, exporter, fake_export)
    response = await download(fmt)
    assert response.media_type == media
    assert response.filename == f"{JOB}_assessment.{fmt}"
    assert len(seen) == 1


# --------------------------------------------------------------------------
# Rejections
# --------------------------------------------------------------------------

async def test_unsupported_format_is_400(stored):
    with pytest.raises(HTTPException) as exc:
        await download("xml")
    assert exc.value.status_code == 400
    assert "csv_basic_new" in exc.value.detail


async def test_unknown_job_is_404(stored):
    with pytest.raises(HTTPException) as exc:
        await download("csv", job_id="missing")
    assert exc.value.status_code == 404


async def test_unfinished_job_is_404(stored):
    stored["status"] = "PENDING"
    with pytest.raises(HTTPException) as exc:
        await download("csv")
    assert exc.value.status_code == 404


async def test_another_users_job_is_403(stored):
    with pytest.raises(HTTPException) as exc:
        await download("csv", user_id="someone-else")
    assert exc.value.status_code == 403
