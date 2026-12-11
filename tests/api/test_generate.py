"""POST /ai-assessments/v1/generate — validation, cache/clone, queueing and job ids."""

import json
import uuid

import pytest

from factories import USER_ID, make_assessment

URL = "/ai-assessments/v1/generate"


def is_uuid(value):
    try:
        return str(uuid.UUID(value)) == value
    except (TypeError, ValueError):
        return False


def form(**overrides):
    data = {
        "assessment_type": "final",
        "difficulty": "intermediate",
        "course_ids": "do_1",
        "question_type_counts": json.dumps({"mcq": 3}),
        "blooms_config": json.dumps({"remember": 50, "apply": 50}),
        # Sent explicitly: from FastAPI 0.13x an omitted bool Form field reads
        # as False regardless of its declared default.
        "enable_blooms": "true",
    }
    data.update(overrides)
    return {k: v for k, v in data.items() if v is not None}


def competency_form(**overrides):
    base = dict(assessment_type="competency", course_ids=None,
                competency_area="Behavioural", competency_themes="Integrity,Empathy",
                competency_sub_themes="Honesty")
    base.update(overrides)
    return form(**base)


def queue(client, fake_db, data=None, files=None):
    """POST a new request; return (job_id, signature) of the job it created."""
    job_id = client.post(URL, data=form() if data is None else data, files=files).json()["job_id"]
    return job_id, fake_db.created_jobs[-1]["signature"]


# --------------------------------------------------------------------------
# Input validation
# --------------------------------------------------------------------------

def test_requires_courses_or_files(client):
    response = client.post(URL, data=form(course_ids=None))
    assert response.status_code == 400
    assert "Course ID" in response.json()["detail"]


@pytest.mark.parametrize("missing", ["competency_area", "competency_themes", "competency_sub_themes"])
def test_competency_requires_area_themes_and_sub_themes(client, missing):
    response = client.post(URL, data=competency_form(**{missing: None}))
    assert response.status_code == 400


def test_competency_works_without_courses_or_files(client, fake_db, sent_events):
    response = client.post(URL, data=competency_form())
    assert response.status_code == 200
    assert response.json()["status"] == "PENDING"
    assert is_uuid(response.json()["job_id"])
    assert fake_db.created_jobs[0]["signature"].startswith("custom_upload_")
    assert sent_events[0]["competency_themes"] == ["Integrity", "Empathy"]


def test_competency_accepts_json_array_themes_and_sub_themes(client, sent_events):
    response = client.post(URL, data=competency_form(
        competency_themes='["Office Management", "Public Procurement (GFR)"]',
        competency_sub_themes='["E-Office", "xyz"]',
    ))
    assert response.status_code == 200
    assert sent_events[0]["competency_themes"] == ["Office Management", "Public Procurement (GFR)"]
    assert sent_events[0]["competency_sub_themes"] == ["E-Office", "xyz"]


def test_unknown_question_type_is_rejected(client):
    response = client.post(URL, data=form(question_type_counts=json.dumps({"essay": 2})))
    assert response.status_code == 400
    assert "essay" in response.json()["detail"]


def test_invalid_blooms_json_is_rejected(client):
    response = client.post(URL, data=form(blooms_config="{not json"))
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid JSON for blooms_config"


def test_invalid_enum_value_is_422(client):
    assert client.post(URL, data=form(difficulty="impossible")).status_code == 422


# --------------------------------------------------------------------------
# New job
# --------------------------------------------------------------------------

def test_new_job_is_created_and_queued(client, fake_db, sent_events):
    response = client.post(URL, data=form(course_names="Course One",
                                          topic_names="t1, t2", time_limit="30"))
    body = response.json()
    assert response.status_code == 200
    assert body["status"] == "PENDING"
    # The job id is an opaque UUID; the cache key lives in `signature`.
    assert is_uuid(body["job_id"])
    signature = fake_db.created_jobs[0]["signature"]
    assert signature.startswith("do_1_") and USER_ID not in signature

    assert fake_db.created_jobs[0]["job_id"] == body["job_id"]
    payload = sent_events[0]
    assert payload["job_id"] == body["job_id"]
    assert payload["user_id"] == USER_ID
    assert payload["course_ids"] == ["do_1"]
    assert payload["course_names"] == ["Course One"]
    assert payload["question_type_counts"] == {"mcq": 3}
    assert payload["topic_names"] == ["t1", "t2"]
    # Bloom's keys are title-cased for internal use.
    assert payload["blooms_distribution"] == {"Remember": 50, "Apply": 50}
    assert payload["assessment_type"] == "final" and payload["difficulty"] == "intermediate"
    assert payload["config"] == fake_db.created_jobs[0]["metadata"]["config"]


def test_comma_separated_courses_are_split_sorted_and_prefixed(client, fake_db, sent_events):
    job_id, signature = queue(client, fake_db, form(course_ids="do_b, do_a"))
    assert is_uuid(job_id)
    assert signature.startswith("comprehensive_do_a_do_b_")
    assert sent_events[0]["course_ids"] == ["do_b", "do_a"]


def test_swagger_placeholder_strings_are_treated_as_empty(client, sent_events):
    client.post(URL, data=form(topic_names="string", additional_instructions="string",
                               blooms_config="string"))
    payload = sent_events[0]
    assert payload["topic_names"] is None
    assert payload["additional_instructions"] is None
    assert payload["blooms_distribution"] is None


# --------------------------------------------------------------------------
# Cache and clone
# --------------------------------------------------------------------------

def test_own_completed_job_is_returned_from_cache(client, fake_db, sent_events):
    job_id, signature = queue(client, fake_db)
    sent_events.clear()
    fake_db.add_row(job_id, status="COMPLETED", signature=signature)

    response = client.post(URL, data=form())
    assert response.json()["message"] == "Assessment retrieved from cache"
    assert response.json()["job_id"] == job_id
    assert response.json()["result"]["question_order"] == make_assessment()["question_order"]
    assert sent_events == []


def test_own_in_progress_job_is_not_requeued(client, fake_db, sent_events):
    job_id, signature = queue(client, fake_db)
    sent_events.clear()
    fake_db.add_row(job_id, status="IN_PROGRESS", signature=signature)
    assert client.post(URL, data=form()).json() == {
        "message": "Assessment generation in progress", "status": "IN_PROGRESS", "job_id": job_id,
    }
    assert sent_events == []


def test_failed_own_job_is_regenerated_under_the_same_id(client, fake_db, sent_events):
    job_id, signature = queue(client, fake_db)
    sent_events.clear()
    fake_db.add_row(job_id, status="FAILED", signature=signature)
    body = client.post(URL, data=form()).json()
    assert body["status"] == "PENDING" and body["job_id"] == job_id
    assert fake_db.created_jobs[-1]["job_id"] == job_id
    assert len(sent_events) == 1 and sent_events[0]["job_id"] == job_id


def test_legacy_signature_keyed_row_is_still_found(client, fake_db, sent_events):
    # Rows created before UUID job ids were keyed f"{signature}_{user_id}" and
    # may have no `signature` recorded.
    _, signature = queue(client, fake_db)
    sent_events.clear()
    legacy_id = f"{signature}_{USER_ID}"
    fake_db.add_row(legacy_id, status="COMPLETED", signature=None)

    body = client.post(URL, data=form()).json()
    assert body["message"] == "Assessment retrieved from cache"
    assert body["job_id"] == legacy_id
    assert sent_events == []


def test_legacy_row_owned_by_someone_else_is_not_used(client, fake_db, sent_events):
    _, signature = queue(client, fake_db)
    sent_events.clear()
    fake_db.add_row(f"{signature}_{USER_ID}", user_id="someone-else", status="COMPLETED")

    body = client.post(URL, data=form()).json()
    assert body["status"] == "PENDING" and is_uuid(body["job_id"])
    assert len(sent_events) == 1


def test_another_users_template_is_cloned_from_the_ai_original(client, fake_db, sent_events):
    _, signature = queue(client, fake_db)
    sent_events.clear()

    edited = make_assessment()
    edited["questions"]["Multiple Choice Question"][0]["question_text"] = "Owner's edit"
    original = make_assessment()
    fake_db.templates[signature] = {
        "course_id": "someone-elses-job", "metadata": {"m": 1},
        "assessment_data": edited, "ai_original_data": original, "token_usage": {"t": 1},
    }

    body = client.post(URL, data=form()).json()
    assert body["message"] == "Assessment cloned from cache"
    assert body["result"] == original
    clone = fake_db.completed_jobs[0]
    assert is_uuid(body["job_id"]) and clone["job_id"] == body["job_id"]
    assert clone["user_id"] == USER_ID and clone["signature"] == signature
    assert clone["data"] == original
    assert sent_events == []


def test_clone_falls_back_to_assessment_data_for_rows_without_ai_original(client, fake_db):
    _, signature = queue(client, fake_db)
    data = make_assessment()
    fake_db.templates[signature] = {
        "course_id": "x", "metadata": {}, "assessment_data": data,
        "ai_original_data": None, "token_usage": {},
    }
    assert client.post(URL, data=form()).json()["result"] == data


def test_force_skips_cache_and_clone_and_creates_a_new_job(client, fake_db, sent_events):
    job_id, signature = queue(client, fake_db)
    sent_events.clear()
    fake_db.add_row(job_id, status="COMPLETED", signature=signature)
    fake_db.templates[signature] = {"course_id": "x"}

    body = client.post(URL, data=form(force="true")).json()
    assert body["status"] == "PENDING"
    # A forced request never overwrites the earlier job: it gets its own UUID.
    assert is_uuid(body["job_id"]) and body["job_id"] != job_id
    assert fake_db.created_jobs[-1]["job_id"] == body["job_id"]
    # It still records the signature, so later non-forced requests match it.
    assert fake_db.created_jobs[-1]["signature"] == signature
    assert len(sent_events) == 1 and sent_events[0]["job_id"] == body["job_id"]
    assert fake_db.completed_jobs == []


def test_force_does_not_look_up_existing_jobs(client, fake_db, monkeypatch):
    import assessment.api as api

    async def fail(*_args, **_kwargs):
        raise AssertionError("force=true must not consult the cache")

    monkeypatch.setattr(api, "find_own_job", fail)
    monkeypatch.setattr(api, "get_assessment_status", fail)
    monkeypatch.setattr(api, "find_template_by_signature", fail)

    body = client.post(URL, data=form(force="true")).json()
    assert body["status"] == "PENDING" and is_uuid(body["job_id"])


def test_identical_forced_requests_each_get_their_own_job(client, fake_db, sent_events):
    a = client.post(URL, data=form(force="true")).json()["job_id"]
    b = client.post(URL, data=form(force="true")).json()["job_id"]
    assert is_uuid(a) and is_uuid(b) and a != b
    assert [j["job_id"] for j in fake_db.created_jobs] == [a, b]
    assert fake_db.created_jobs[0]["signature"] == fake_db.created_jobs[1]["signature"]
    assert [e["job_id"] for e in sent_events] == [a, b]


def test_non_forced_request_after_force_returns_the_most_recent_job(client, fake_db, sent_events):
    old_id, signature = queue(client, fake_db)
    fake_db.add_row(old_id, status="COMPLETED", signature=signature)
    forced_id = client.post(URL, data=form(force="true")).json()["job_id"]
    fake_db.add_row(forced_id, status="COMPLETED", signature=signature)
    sent_events.clear()

    body = client.post(URL, data=form()).json()
    assert body["message"] == "Assessment retrieved from cache"
    assert body["job_id"] == forced_id
    assert sent_events == []


# --------------------------------------------------------------------------
# Job id / cache key (signature)
# --------------------------------------------------------------------------

def signature_for(client, fake_db, data, files=None):
    return queue(client, fake_db, data, files)[1]


def test_every_new_job_gets_its_own_uuid(client, fake_db):
    a, _ = queue(client, fake_db, form())
    b, _ = queue(client, fake_db, form(difficulty="advanced"))
    assert is_uuid(a) and is_uuid(b) and a != b


def test_same_request_gives_same_signature(client, fake_db):
    assert signature_for(client, fake_db, form()) == signature_for(client, fake_db, form())


@pytest.mark.parametrize("change", [
    {"difficulty": "advanced"},
    {"question_type_counts": json.dumps({"mcq": 4})},
    {"language": "hindi"},
    {"enable_blooms": "false"},
    {"additional_instructions": "focus on X"},
])
def test_any_parameter_change_gives_a_new_signature(client, fake_db, change):
    assert signature_for(client, fake_db, form()) != signature_for(client, fake_db, form(**change))


@pytest.mark.parametrize("change", [
    {"competency_area": "Functional"},
    {"competency_themes": "Integrity"},
    {"competency_sub_themes": "Courage"},
])
def test_competency_area_themes_and_sub_themes_are_part_of_the_cache_key(client, fake_db, change):
    # a057f1c: two different competency requests must not share a cache entry.
    assert (signature_for(client, fake_db, competency_form())
            != signature_for(client, fake_db, competency_form(**change)))


def test_competency_theme_order_does_not_change_the_cache_key(client, fake_db):
    a = signature_for(client, fake_db, competency_form(competency_themes="Integrity,Empathy",
                                                       competency_sub_themes="Honesty,Courage"))
    b = signature_for(client, fake_db, competency_form(competency_themes="Empathy, Integrity",
                                                       competency_sub_themes="Courage,Honesty"))
    assert a == b


# --------------------------------------------------------------------------
# Uploads (a4f5a7a)
# --------------------------------------------------------------------------

def test_transcript_only_upload_is_accepted_and_routed(client, fake_db, sent_events, fake_storage):
    files = [("transcript_files", ("talk.vtt", b"WEBVTT\n\nhello", "text/vtt"))]
    response = client.post(URL, data=form(course_ids=None), files=files)
    assert response.status_code == 200
    assert is_uuid(response.json()["job_id"])
    assert fake_db.created_jobs[0]["signature"].startswith("custom_upload_")
    payload = sent_events[0]
    assert payload["transcript_files"] == [f"uploads/{payload['job_id']}/talk.vtt"]
    assert payload["extra_files"] == []
    assert fake_storage.saved[0]["content"] == b"WEBVTT\n\nhello"


def test_documents_and_transcripts_are_stored_separately(client, sent_events):
    files = [
        ("files", ("guide.pdf", b"%PDF-1.4", "application/pdf")),
        ("files", ("notes.docx", b"PK", "application/octet-stream")),
        ("transcript_files", ("talk.txt", b"hi", "text/plain")),
    ]
    client.post(URL, data=form(), files=files)
    payload = sent_events[0]
    assert [p.rsplit("/", 1)[-1] for p in payload["extra_files"]] == ["guide.pdf", "notes.docx"]
    assert [p.rsplit("/", 1)[-1] for p in payload["transcript_files"]] == ["talk.txt"]


def test_same_file_as_transcript_or_document_gives_different_signatures(client, fake_db):
    as_doc = signature_for(client, fake_db, form(course_ids=None),
                           [("files", ("a.txt", b"x", "text/plain"))])
    as_transcript = signature_for(client, fake_db, form(course_ids=None),
                                  [("transcript_files", ("a.txt", b"x", "text/plain"))])
    assert as_doc != as_transcript
