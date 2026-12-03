"""
db.py job persistence: the SQL behind UUID job ids and signature caching.

No Postgres here — a fake pool records each statement and its arguments, so
these tests pin what is sent: lookups match the `signature` column exactly
(no `LIKE` prefix on the id), the own-job lookup takes the most recent row, the
template lookup only offers COMPLETED rows, and the schema allows a user
several jobs per signature (each force=true request adds one).
"""

import re

import pytest

from assessment import db


def squash(sql):
    return re.sub(r"\s+", " ", sql).strip()


class FakeConn:
    def __init__(self, fetchrow_result=None, fetchval_result=None):
        self.calls = []
        self.fetchrow_result = fetchrow_result
        self.fetchval_result = fetchval_result

    def transaction(self):
        return _Ctx(None)

    async def fetchrow(self, sql, *args):
        self.calls.append(("fetchrow", squash(sql), args))
        return self.fetchrow_result

    async def fetchval(self, sql, *args):
        self.calls.append(("fetchval", squash(sql), args))
        return self.fetchval_result

    async def execute(self, sql, *args):
        self.calls.append(("execute", squash(sql), args))
        return "INSERT 0 1"


class _Ctx:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *exc):
        return False


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Ctx(self.conn)


@pytest.fixture
def conn(monkeypatch):
    c = FakeConn()
    monkeypatch.setattr(db, "_pool", FakePool(c))
    return c


# --------------------------------------------------------------------------
# Lookups
# --------------------------------------------------------------------------

async def test_find_own_job_matches_signature_and_user_most_recent_first(conn):
    conn.fetchrow_result = {"course_id": "abc", "status": "COMPLETED"}

    row = await db.find_own_job("do_1_hash", "user-1")

    assert row == {"course_id": "abc", "status": "COMPLETED"}
    (kind, sql, args), = conn.calls
    assert kind == "fetchrow"
    assert "WHERE signature = $1 AND user_id = $2" in sql
    assert "ORDER BY updated_at DESC LIMIT 1" in sql
    assert "LIKE" not in sql
    assert args == ("do_1_hash", "user-1")


async def test_find_own_job_returns_none_when_nothing_matches(conn):
    assert await db.find_own_job("do_1_hash", "user-1") is None


async def test_find_template_matches_completed_rows_by_exact_signature(conn):
    conn.fetchrow_result = {"course_id": "abc"}

    assert await db.find_template_by_signature("do_1_hash") == {"course_id": "abc"}

    (_, sql, args), = conn.calls
    assert "WHERE signature = $1" in sql
    assert "status = 'COMPLETED'" in sql
    assert "ORDER BY updated_at DESC LIMIT 1" in sql
    # Not a prefix match on the job id any more: `do_1_hash` must not match a
    # longer signature such as `do_1_hash2`.
    assert "LIKE" not in sql and "course_id" not in sql.split("WHERE", 1)[1]
    assert args == ("do_1_hash",)


async def test_old_prefix_lookup_is_gone():
    assert not hasattr(db, "find_job_by_prefix")


# --------------------------------------------------------------------------
# Writes
# --------------------------------------------------------------------------

async def test_create_job_stores_the_signature_and_returns_the_id(conn):
    conn.fetchval_result = "job-uuid"

    job_id = await db.create_job("job-uuid", user_id="user-1",
                                 metadata={"config": {}}, signature="do_1_hash")

    assert job_id == "job-uuid"
    (kind, sql, args), = conn.calls
    assert kind == "fetchval"
    assert "(course_id, user_id, signature, status, metadata, updated_at)" in sql
    assert "ON CONFLICT (course_id) DO UPDATE" in sql
    # A row regenerated without a signature keeps the one it has.
    assert "signature = COALESCE(EXCLUDED.signature, interactive_assessments.signature)" in sql
    assert "RETURNING course_id" in sql
    assert args == ("job-uuid", "user-1", {"config": {}}, "do_1_hash")


async def test_create_completed_job_stores_the_signature_and_returns_the_id(conn):
    job_id = await db.create_completed_job("job-uuid", "user-2", {"m": 1}, {"q": 1}, {"t": 1},
                                           signature="do_1_hash")

    assert job_id == "job-uuid"
    (kind, sql, args), = conn.calls
    assert kind == "execute"
    assert "signature" in sql
    assert "ON CONFLICT (course_id) DO NOTHING" in sql
    assert args == ("job-uuid", "user-2", {"m": 1}, {"q": 1}, {"t": 1}, "do_1_hash")


# --------------------------------------------------------------------------
# Schema migrations
# --------------------------------------------------------------------------

MIGRATIONS = [squash(s) for s in db.MIGRATIONS_SQL]


def test_signature_column_is_added():
    assert ("ALTER TABLE interactive_assessments ADD COLUMN IF NOT EXISTS signature TEXT;"
            in MIGRATIONS)


def test_several_jobs_per_user_and_signature_are_allowed():
    # Each force=true request adds a job with the same signature, so there must
    # be no unique constraint on (signature, user_id) — and the one an earlier
    # build created is dropped.
    assert "DROP INDEX IF EXISTS uq_assessments_signature_user;" in MIGRATIONS
    assert not any("UNIQUE" in m and "signature" in m for m in MIGRATIONS)
    assert any(m.startswith("CREATE INDEX IF NOT EXISTS idx_assessments_signature_user")
               and "(signature, user_id)" in m for m in MIGRATIONS)


def test_unique_index_is_dropped_before_anything_relies_on_duplicates():
    drop = MIGRATIONS.index("DROP INDEX IF EXISTS uq_assessments_signature_user;")
    add_column = MIGRATIONS.index(
        "ALTER TABLE interactive_assessments ADD COLUMN IF NOT EXISTS signature TEXT;")
    assert add_column < drop


def test_no_forced_column_is_added():
    assert not any("forced" in m for m in MIGRATIONS)


# --------------------------------------------------------------------------
# Legacy signature backfill
# --------------------------------------------------------------------------

BACKFILL = next(m for m in MIGRATIONS if m.startswith("UPDATE interactive_assessments SET signature"))


def backfill(course_id, user_id, signature=None):
    """Python mirror of the backfill UPDATE, to check its edge cases."""
    if signature is not None or not user_id:
        return signature
    suffix = "_" + user_id
    if len(course_id) > len(user_id) + 1 and course_id[-len(suffix):] == suffix:
        return course_id[: len(course_id) - len(user_id) - 1]
    return None


def test_backfill_sql_has_the_expected_guards():
    assert "WHERE signature IS NULL" in BACKFILL
    assert "user_id IS NOT NULL AND user_id <> ''" in BACKFILL
    assert "right(course_id, length(user_id) + 1) = '_' || user_id" in BACKFILL
    assert "SET signature = left(course_id, length(course_id) - length(user_id) - 1)" in BACKFILL
    assert "LIKE" not in BACKFILL  # `_` is a LIKE wildcard


@pytest.mark.parametrize("course_id, user_id, expected", [
    ("do_1_abcd1234_user-1", "user-1", "do_1_abcd1234"),
    # User ids may contain underscores; the suffix is matched exactly.
    ("do_1_abcd1234_ab_cd", "ab_cd", "do_1_abcd1234"),
    ("comprehensive_do_a_do_b_abcd1234_u", "u", "comprehensive_do_a_do_b_abcd1234"),
    # A UUID job id does not end in its owner's id: left alone.
    ("550e8400-e29b-41d4-a716-446655440000", "user-1", None),
    # Ends with the user id but not after an underscore.
    ("do_1_abcd1234xuser-1", "user-1", None),
    # Nothing left once the suffix is removed.
    ("_user-1", "user-1", None),
    # No recorded owner: cannot know where the signature ends.
    ("do_1_abcd1234_user-1", None, None),
    ("do_1_abcd1234_user-1", "", None),
])
def test_backfill_edge_cases(course_id, user_id, expected):
    assert backfill(course_id, user_id) == expected


def test_backfill_never_overwrites_an_existing_signature():
    assert backfill("do_1_abcd1234_user-1", "user-1", signature="kept") == "kept"
