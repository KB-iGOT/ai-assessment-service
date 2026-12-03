"""
POST /ai-assessments/v1/generate — UUID job ids, signature-based caching, force.

Job ids are opaque UUIDs; the request's cache key (`{base_id}_{param_hash}`)
lives in the `signature` column.

- force=false: the user's own job for the signature is reused (cache hit,
  in-progress, or regenerated in place); otherwise another user's COMPLETED
  job is cloned into a new UUID; otherwise a new UUID job is queued.
- force=true: no lookups at all — every request is a brand-new job with its
  own UUID, even for identical inputs, and never touches an earlier job.

The database is replaced by an in-memory fake that reproduces the semantics of
the SQL in db.py (exact signature match, most recent first, COMPLETED-only
templates, ON CONFLICT behaviour), so the endpoint is exercised end to end
without Postgres or Kafka.
"""

import copy
import itertools
import uuid

import pytest
from fastapi.testclient import TestClient

import assessment.api as api
from assessment.auth import get_current_user

URL = "/ai-assessments/v1/generate"
USER_1 = "user-1"
USER_2 = "user-2"


def is_uuid(value):
    try:
        return str(uuid.UUID(value)) == value
    except (TypeError, ValueError, AttributeError):
        return False


def form(**overrides):
    data = {
        "assessment_type": "final",
        "difficulty": "beginner",
        "course_ids": "do_1",
        "total_questions": "5",
    }
    data.update(overrides)
    return {k: v for k, v in data.items() if v is not None}


ASSESSMENT = {"questions": {"Multiple Choice Question": [{"question_text": "Q?"}]}}


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------

class FakeDB:
    """In-memory `interactive_assessments` with the semantics of db.py's SQL."""

    def __init__(self):
        self.rows = {}
        self._clock = itertools.count(1)

    def add_row(self, course_id, *, user_id=USER_1, signature=None, status="COMPLETED",
                data=None, ai_original=None):
        self.rows[course_id] = {
            "course_id": course_id,
            "user_id": user_id,
            "signature": signature,
            "status": status,
            "metadata": {"config": {}},
            "assessment_data": copy.deepcopy(data),
            "ai_original_data": copy.deepcopy(ai_original),
            "token_usage": {},
            "updated_at": next(self._clock),
        }
        return self.rows[course_id]

    async def get_assessment_status(self, course_id):
        row = self.rows.get(course_id)
        return copy.deepcopy(row) if row else None

    async def find_own_job(self, signature, user_id):
        # WHERE signature = $1 AND user_id = $2 ORDER BY updated_at DESC LIMIT 1
        matches = [r for r in self.rows.values()
                   if r["signature"] == signature and r["user_id"] == user_id]
        return copy.deepcopy(max(matches, key=lambda r: r["updated_at"])) if matches else None

    async def find_template_by_signature(self, signature):
        # WHERE signature = $1 AND status = 'COMPLETED' ORDER BY updated_at DESC LIMIT 1
        matches = [r for r in self.rows.values()
                   if r["signature"] == signature and r["status"] == "COMPLETED"]
        return copy.deepcopy(max(matches, key=lambda r: r["updated_at"])) if matches else None

    async def create_job(self, course_id, user_id=None, metadata=None, signature=None):
        # INSERT ... ON CONFLICT (course_id) DO UPDATE SET status='PENDING', ...
        # (assessment_data is deliberately NOT cleared, as in the real SQL)
        row = self.rows.get(course_id)
        if row is None:
            row = self.add_row(course_id, user_id=user_id, signature=signature, status="PENDING")
        else:
            row.update(status="PENDING", user_id=user_id,
                       signature=signature if signature is not None else row["signature"],
                       updated_at=next(self._clock))
        row["metadata"] = metadata
        return course_id

    async def create_completed_job(self, course_id, user_id, metadata, assessment, usage,
                                   signature=None):
        # INSERT ... ON CONFLICT (course_id) DO NOTHING
        if course_id not in self.rows:
            row = self.add_row(course_id, user_id=user_id, signature=signature,
                               status="COMPLETED", data=assessment, ai_original=assessment)
            row["metadata"] = metadata
        return course_id

    def jobs_for(self, user_id):
        return [r for r in self.rows.values() if r["user_id"] == user_id]


@pytest.fixture
def db(monkeypatch):
    fake = FakeDB()
    for name in ("get_assessment_status", "find_own_job", "find_template_by_signature",
                 "create_job", "create_completed_job"):
        monkeypatch.setattr(api, name, getattr(fake, name))
    return fake


@pytest.fixture
def events(monkeypatch):
    sent = []

    async def _send(payload):
        sent.append(payload)

    monkeypatch.setattr(api, "send_request_event", _send)
    return sent


@pytest.fixture
def user():
    """Mutable holder so a test can switch the authenticated user."""
    return {"id": USER_1}


@pytest.fixture
def client(db, events, user):
    # No `with` block: the lifespan (DB pool, Kafka, scheduler) never runs.
    api.app.dependency_overrides[get_current_user] = lambda: user["id"]
    try:
        yield TestClient(api.app)
    finally:
        api.app.dependency_overrides.clear()


def generate(client, user, user_id=USER_1, **overrides):
    user["id"] = user_id
    response = client.post(URL, data=form(**overrides))
    assert response.status_code == 200, response.text
    return response.json()


def signature_of(db, job_id):
    return db.rows[job_id]["signature"]


# --------------------------------------------------------------------------
# Job ids and signatures
# --------------------------------------------------------------------------

def test_new_job_gets_a_bare_uuid_and_records_its_signature(client, db, events, user):
    body = generate(client, user)

    assert body["status"] == "PENDING"
    assert is_uuid(body["job_id"])  # no prefix, no suffix
    row = db.rows[body["job_id"]]
    assert row["status"] == "PENDING" and row["user_id"] == USER_1
    assert row["signature"].startswith("do_1_")
    assert USER_1 not in row["signature"]
    assert row["assessment_data"] is None
    assert [e["job_id"] for e in events] == [body["job_id"]]


def test_same_inputs_give_the_same_signature_for_every_user(client, db, user):
    a = generate(client, user, USER_1, force="true")["job_id"]
    b = generate(client, user, USER_2, force="true")["job_id"]
    assert signature_of(db, a) == signature_of(db, b)


@pytest.mark.parametrize("change", [
    {"difficulty": "advanced"},
    {"total_questions": "10"},
    {"course_ids": "do_2"},
    {"language": "hindi"},
    {"additional_instructions": "focus on X"},
])
def test_different_inputs_give_a_different_signature(client, db, user, change):
    a = generate(client, user, force="true")["job_id"]
    b = generate(client, user, force="true", **change)["job_id"]
    assert signature_of(db, a) != signature_of(db, b)


# --------------------------------------------------------------------------
# force=false — caching as before
# --------------------------------------------------------------------------

def test_own_completed_job_is_returned_from_cache(client, db, events, user):
    job_id = generate(client, user)["job_id"]
    db.rows[job_id].update(status="COMPLETED", assessment_data=ASSESSMENT)
    events.clear()

    body = generate(client, user)
    assert body["message"] == "Assessment retrieved from cache"
    assert body["job_id"] == job_id and body["result"] == ASSESSMENT
    assert events == []
    assert len(db.jobs_for(USER_1)) == 1


def test_own_in_progress_job_is_not_requeued(client, db, events, user):
    job_id = generate(client, user)["job_id"]
    db.rows[job_id]["status"] = "IN_PROGRESS"
    events.clear()

    assert generate(client, user) == {
        "message": "Assessment generation in progress", "status": "IN_PROGRESS", "job_id": job_id,
    }
    assert events == []


def test_own_failed_job_is_regenerated_under_the_same_id(client, db, events, user):
    job_id = generate(client, user)["job_id"]
    db.rows[job_id]["status"] = "FAILED"
    events.clear()

    body = generate(client, user)
    assert body["status"] == "PENDING" and body["job_id"] == job_id
    assert db.rows[job_id]["status"] == "PENDING"
    assert [e["job_id"] for e in events] == [job_id]
    assert len(db.jobs_for(USER_1)) == 1


def test_another_users_completed_job_is_cloned_into_a_new_uuid(client, db, events, user):
    original_id = generate(client, user, USER_1)["job_id"]
    edited = {"questions": {"Multiple Choice Question": [{"question_text": "edited"}]}}
    db.rows[original_id].update(status="COMPLETED", assessment_data=edited,
                                ai_original_data=ASSESSMENT)
    events.clear()

    body = generate(client, user, USER_2)
    assert body["message"] == "Assessment cloned from cache"
    clone_id = body["job_id"]
    assert is_uuid(clone_id) and clone_id != original_id
    # The pristine AI copy is cloned, never the owner's edits.
    assert body["result"] == ASSESSMENT
    clone = db.rows[clone_id]
    assert clone["user_id"] == USER_2 and clone["status"] == "COMPLETED"
    assert clone["signature"] == signature_of(db, original_id)
    assert events == []
    # The original is untouched.
    assert db.rows[original_id]["assessment_data"] == edited


def test_another_users_unfinished_job_is_not_cloned(client, db, events, user):
    # Both users ask before either finishes: no caching — separate jobs.
    a = generate(client, user, USER_1)["job_id"]
    b = generate(client, user, USER_2)["job_id"]
    assert is_uuid(a) and is_uuid(b) and a != b
    assert db.rows[a]["status"] == db.rows[b]["status"] == "PENDING"
    assert db.rows[b]["assessment_data"] is None
    assert [e["job_id"] for e in events] == [a, b]


def test_another_users_failed_job_is_not_cloned(client, db, events, user):
    a = generate(client, user, USER_1)["job_id"]
    db.rows[a]["status"] = "FAILED"
    body = generate(client, user, USER_2)
    assert body["status"] == "PENDING" and body["job_id"] != a


def test_most_recent_own_job_wins_when_there_are_several(client, db, events, user):
    first = generate(client, user, force="true")["job_id"]
    second = generate(client, user, force="true")["job_id"]
    db.rows[first].update(status="COMPLETED", assessment_data={"which": "first"})
    db.rows[second].update(status="COMPLETED", assessment_data={"which": "second"})
    db.rows[second]["updated_at"] = 10_000  # most recently updated
    events.clear()

    body = generate(client, user)
    assert body["job_id"] == second and body["result"] == {"which": "second"}
    assert events == []


def test_a_completed_forced_job_is_a_cache_hit_for_a_later_normal_request(client, db, events, user):
    forced = generate(client, user, force="true")["job_id"]
    db.rows[forced].update(status="COMPLETED", assessment_data=ASSESSMENT)
    events.clear()

    body = generate(client, user)
    assert body["message"] == "Assessment retrieved from cache" and body["job_id"] == forced
    assert events == []


# --------------------------------------------------------------------------
# force=false — rows created before UUID job ids
# --------------------------------------------------------------------------

def test_legacy_row_keyed_by_signature_and_user_is_still_found(client, db, events, user):
    signature = signature_of(db, generate(client, user, USER_2, force="true")["job_id"])
    legacy_id = f"{signature}_{USER_1}"
    db.add_row(legacy_id, user_id=USER_1, signature=None, data=ASSESSMENT)
    events.clear()

    body = generate(client, user, USER_1)
    assert body["message"] == "Assessment retrieved from cache"
    assert body["job_id"] == legacy_id
    assert events == []


def test_legacy_row_with_no_owner_is_claimed_by_its_id_suffix(client, db, events, user):
    signature = signature_of(db, generate(client, user, USER_2, force="true")["job_id"])
    legacy_id = f"{signature}_{USER_1}"
    db.add_row(legacy_id, user_id=None, signature=None, data=ASSESSMENT)
    events.clear()

    assert generate(client, user, USER_1)["job_id"] == legacy_id


def test_legacy_row_owned_by_someone_else_is_not_used(client, db, events, user):
    signature = signature_of(db, generate(client, user, USER_2, force="true")["job_id"])
    db.add_row(f"{signature}_{USER_1}", user_id="someone-else", signature=None, data=ASSESSMENT)
    events.clear()

    body = generate(client, user, USER_1)
    assert body["status"] == "PENDING" and is_uuid(body["job_id"])
    assert len(events) == 1


def test_regenerating_a_failed_legacy_row_records_its_signature(client, db, events, user):
    signature = signature_of(db, generate(client, user, USER_2, force="true")["job_id"])
    legacy_id = f"{signature}_{USER_1}"
    db.add_row(legacy_id, user_id=USER_1, signature=None, status="FAILED")

    body = generate(client, user, USER_1)
    assert body["job_id"] == legacy_id
    assert db.rows[legacy_id]["signature"] == signature


# --------------------------------------------------------------------------
# force=true — every request is a new, independent job
# --------------------------------------------------------------------------

def test_force_gives_a_new_uuid_on_every_request_from_the_same_user(client, db, events, user):
    ids = [generate(client, user, force="true")["job_id"] for _ in range(3)]
    assert all(is_uuid(i) for i in ids)
    assert len(set(ids)) == 3
    assert len(db.jobs_for(USER_1)) == 3
    assert [e["job_id"] for e in events] == ids
    # Same inputs, so the same signature on every row.
    assert len({signature_of(db, i) for i in ids}) == 1


def test_force_gives_different_users_different_job_ids(client, db, events, user):
    a = generate(client, user, USER_1, force="true")["job_id"]
    b = generate(client, user, USER_2, force="true")["job_id"]
    assert is_uuid(a) and is_uuid(b) and a != b
    assert db.rows[a]["user_id"] == USER_1 and db.rows[b]["user_id"] == USER_2


def test_force_never_touches_the_users_existing_completed_job(client, db, events, user):
    old = generate(client, user)["job_id"]
    db.rows[old].update(status="COMPLETED", assessment_data=ASSESSMENT)
    before = copy.deepcopy(db.rows[old])
    events.clear()

    body = generate(client, user, force="true")
    assert body["status"] == "PENDING" and body["job_id"] != old
    assert db.rows[old] == before  # not reset, not overwritten
    assert [e["job_id"] for e in events] == [body["job_id"]]


@pytest.mark.parametrize("status", ["PENDING", "IN_PROGRESS", "FAILED"])
def test_force_never_reuses_an_existing_job_whatever_its_status(client, db, events, user, status):
    old = generate(client, user)["job_id"]
    db.rows[old]["status"] = status
    body = generate(client, user, force="true")
    assert body["job_id"] != old and db.rows[old]["status"] == status


def test_force_skips_cloning_another_users_completed_job(client, db, events, user):
    other = generate(client, user, USER_2)["job_id"]
    db.rows[other].update(status="COMPLETED", assessment_data=ASSESSMENT,
                          ai_original_data=ASSESSMENT)
    events.clear()

    body = generate(client, user, USER_1, force="true")
    assert body["status"] == "PENDING" and body["job_id"] != other
    assert db.rows[body["job_id"]]["status"] == "PENDING"
    assert len(events) == 1


def test_forced_job_never_starts_with_existing_assessment_data(client, db, events, user):
    # Before UUIDs, force reset the user's row to PENDING while keeping its old
    # assessment_data, which the worker then marked IN_PROGRESS. A forced job
    # is now always a fresh row with no data.
    old = generate(client, user)["job_id"]
    db.rows[old].update(status="COMPLETED", assessment_data=ASSESSMENT)

    forced = generate(client, user, force="true")["job_id"]
    assert db.rows[forced]["assessment_data"] is None
    assert db.rows[forced]["ai_original_data"] is None


def test_force_does_not_look_anything_up(client, db, events, user, monkeypatch):
    async def boom(*args, **kwargs):
        raise AssertionError("force=true must not consult the cache")

    for name in ("find_own_job", "find_template_by_signature", "get_assessment_status"):
        monkeypatch.setattr(api, name, boom)

    assert is_uuid(generate(client, user, force="true")["job_id"])
