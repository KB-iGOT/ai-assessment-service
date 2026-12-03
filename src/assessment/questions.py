"""
Question-level model helpers for the editable assessment.

The LLM returns questions grouped into type buckets:

    assessment_data = {
        "blueprint": {...},
        "questions": {
            "Multiple Choice Question": [...],
            "FTB Question": [...],
            ...
        }
    }

That shape has no notion of a single authoritative question sequence, which
reordering, persisting order, and ordered downloads all need. Rather than
break every existing consumer by flattening the buckets, we keep them and
add a top-level ordering array:

    assessment_data["question_order"] = ["q_abc123", "q_def456", ...]

`question_order` is the authoritative sequence. The buckets remain the
authoritative store of question content.

Every question also carries:
  * `question_id`   — unique within the assessment
  * `provenance`    — ai_generated | ai_assisted | human_authored

`normalize_assessment()` is idempotent and backfills both on legacy rows that
predate these fields, so no database migration of `assessment_data` is needed.
"""

from __future__ import annotations

import copy
import random
import re
import uuid
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from .config import NORMALIZE_OPTION_INDEX_BASE

# --------------------------------------------------------------------------
# Buckets
# --------------------------------------------------------------------------

BUCKET_MCQ = "Multiple Choice Question"
BUCKET_FTB = "FTB Question"
BUCKET_MTF = "MTF Question"
BUCKET_MULTICHOICE = "Multi-Choice Question"
BUCKET_TRUEFALSE = "True/False Question"

# Scenario assessment buckets. A scenario assessment holds these six and none
# of the five above; every other assessment type holds the five and none of
# these. See `bucket_layout`.
BUCKET_SCENARIO_MCQ = "Scenario MCQ Question"
BUCKET_SCENARIO_MULTISELECT = "Scenario Multi-Select Question"
BUCKET_OPEN_TEXT = "Open Text Question"
BUCKET_RANKING = "Ranking Question"
BUCKET_ACTION_PLANNING = "Action Planning Question"
BUCKET_SHORT_ANSWER = "Short Answer Question"

# Same order as `questions.required` in resources/schemas.json. Used to lay out
# the bucket dict and as a last-resort ordering; it is deliberately NOT the
# fallback used to backfill `question_order` on legacy rows — see pass 2 of
# `normalize_assessment` for why that follows the stored payload's own order.
CANONICAL_BUCKETS: List[str] = [
    BUCKET_MCQ,
    BUCKET_FTB,
    BUCKET_MTF,
    BUCKET_MULTICHOICE,
    BUCKET_TRUEFALSE,
]

# Same order as `scenario_schema.properties.questions.required` in
# resources/schemas.json — the order the framework document lists the types in.
SCENARIO_BUCKETS: List[str] = [
    BUCKET_SCENARIO_MCQ,
    BUCKET_SCENARIO_MULTISELECT,
    BUCKET_OPEN_TEXT,
    BUCKET_RANKING,
    BUCKET_ACTION_PLANNING,
    BUCKET_SHORT_ANSWER,
]

ALL_BUCKETS: List[str] = CANONICAL_BUCKETS + SCENARIO_BUCKETS

# The written-answer scenario types. Each carries a criterion rubric.
RUBRIC_BUCKETS = (BUCKET_OPEN_TEXT, BUCKET_ACTION_PLANNING, BUCKET_SHORT_ANSWER)

# Short type key (the `question_type_counts` / API vocabulary) -> bucket.
BUCKET_BY_TYPE_KEY: Dict[str, str] = {
    "mcq": BUCKET_MCQ,
    "ftb": BUCKET_FTB,
    "mtf": BUCKET_MTF,
    "multichoice": BUCKET_MULTICHOICE,
    "truefalse": BUCKET_TRUEFALSE,
    "scenario_mcq": BUCKET_SCENARIO_MCQ,
    "scenario_multiselect": BUCKET_SCENARIO_MULTISELECT,
    "open_text": BUCKET_OPEN_TEXT,
    "sjt_ranking": BUCKET_RANKING,
    "action_planning": BUCKET_ACTION_PLANNING,
    "short_answer": BUCKET_SHORT_ANSWER,
}
TYPE_KEY_BY_BUCKET: Dict[str, str] = {v: k for k, v in BUCKET_BY_TYPE_KEY.items()}

SCENARIO_TYPE_KEYS: List[str] = [TYPE_KEY_BY_BUCKET[b] for b in SCENARIO_BUCKETS]
STANDARD_TYPE_KEYS: List[str] = [TYPE_KEY_BY_BUCKET[b] for b in CANONICAL_BUCKETS]

# The `question_type` const each bucket carries inside the question object
# (see resources/schemas.json).
QUESTION_TYPE_CONST_BY_BUCKET: Dict[str, str] = {
    BUCKET_MCQ: "MCQ",
    BUCKET_FTB: "FTB",
    BUCKET_MTF: "MTF",
    BUCKET_MULTICHOICE: "MULTICHOICE",
    BUCKET_TRUEFALSE: "TRUEFALSE",
    BUCKET_SCENARIO_MCQ: "SCENARIO_MCQ",
    BUCKET_SCENARIO_MULTISELECT: "SCENARIO_MULTISELECT",
    BUCKET_OPEN_TEXT: "OPEN_TEXT",
    BUCKET_RANKING: "SJT_RANKING",
    BUCKET_ACTION_PLANNING: "ACTION_PLANNING",
    BUCKET_SHORT_ANSWER: "SHORT_ANSWER",
}


def bucket_layout(names: Iterable[str]) -> List[str]:
    """
    The bucket set an assessment uses, decided by the bucket names (or type
    keys) it already holds: the scenario buckets if any name is one of them,
    otherwise the standard five.

    Read from the payload rather than from the request's assessment type,
    because the editing and export paths only ever see the stored payload.
    """
    for name in names or []:
        if resolve_bucket(str(name)) in SCENARIO_BUCKETS:
            return SCENARIO_BUCKETS
    return CANONICAL_BUCKETS


def is_scenario_assessment(assessment_data: Optional[Dict[str, Any]]) -> bool:
    questions = (assessment_data or {}).get("questions")
    return isinstance(questions, dict) and bucket_layout(questions) is SCENARIO_BUCKETS

# --------------------------------------------------------------------------
# Provenance
# --------------------------------------------------------------------------

PROV_AI_GENERATED = "ai_generated"
PROV_AI_ASSISTED = "ai_assisted"
PROV_HUMAN_AUTHORED = "human_authored"

VALID_PROVENANCE = {PROV_AI_GENERATED, PROV_AI_ASSISTED, PROV_HUMAN_AUTHORED}

BLOOMS_LEVELS = ["Remember", "Understand", "Apply", "Analyze", "Evaluate", "Create"]

# Answer-option counts. A question with fewer than two options is not
# answerable, so the floor is rejected wherever it came from. This is looser
# than the generation prompt (resources/prompts.yaml), which asks for "4
# options" on an MCQ and "4 or more" on a MULTICHOICE and is left untouched —
# the prompt is a generation target, not a save-time rule, and enforcing its
# count made a legitimate 2- or 3-option question impossible to save.
MIN_OPTION_COUNT = 2

# The ceiling applies to every save of a question — both adding and editing.
# Per bucket; None means no ceiling. Note the MULTICHOICE prompt sets no upper
# bound, so a generated question carrying more options than this must have
# options removed before any edit to it can be saved.
MAX_OPTION_COUNT: Dict[str, Optional[int]] = {
    BUCKET_MCQ: 5,
    BUCKET_MULTICHOICE: 5,
    BUCKET_FTB: 5,
    BUCKET_SCENARIO_MCQ: 5,
    BUCKET_SCENARIO_MULTISELECT: 5,
    BUCKET_RANKING: 6,
}

# Every rubric criterion is scored on the same four-level scale (framework
# document, section 9).
RUBRIC_ANCHOR_LEVELS = ("0", "1", "2", "3")


# --------------------------------------------------------------------------
# FTB formats
# --------------------------------------------------------------------------
# An FTB comes in one of two shapes, told apart per question:
#   * option FTB — `options` + `correct_option_index`, answered like a
#     single-answer MCQ. Every FTB generated or added from prompt version 6
#     onward has this shape.
#   * legacy FTB — `question_text` + a free-text `correct_answer`, no
#     `options`. Only FTBs stored before version 6 have it. They stay in this
#     shape for good: they remain editable as before, but can neither gain
#     options nor be created anew.

# A blank in an FTB `question_text` — two or more underscores.
FTB_BLANK_PATTERN = re.compile(r"_{2,}")


def is_legacy_ftb(bucket: str, question: Dict[str, Any]) -> bool:
    """
    True for an FTB in the pre-version-6 free-text shape. A null or empty
    `options` counts as absent, so a client echoing a legacy FTB back with
    `options: null` does not change its shape.
    """
    return bucket == BUCKET_FTB and not question.get("options")


def answers_by_single_option(bucket: str, question: Dict[str, Any]) -> bool:
    """
    True for a question answered by one `correct_option_index`: every MCQ
    (standard or scenario), and every option FTB.
    """
    return bucket in (BUCKET_MCQ, BUCKET_SCENARIO_MCQ) or (
        bucket == BUCKET_FTB and not is_legacy_ftb(bucket, question)
    )

def resolve_bucket(name: str) -> Optional[str]:
    """Accept a bucket name, a short type key, or a question_type const."""
    if not name:
        return None
    if name in ALL_BUCKETS:
        return name
    key = name.strip().lower()
    if key in BUCKET_BY_TYPE_KEY:
        return BUCKET_BY_TYPE_KEY[key]
    for bucket, const in QUESTION_TYPE_CONST_BY_BUCKET.items():
        if const.lower() == key:
            return bucket
    return None


def new_question_id() -> str:
    """
    Identifier for a question: `q_` followed by a full random UUID (v4).

    Used for every question the service creates — generated or manually added —
    so ids never depend on position or on what the LLM chose to return.
    """
    return f"q_{uuid.uuid4()}"


# --------------------------------------------------------------------------
# Normalization
# --------------------------------------------------------------------------

# The one convention for MCQ / Multi-Choice / option-FTB indexes: the first option is
# `index` 0. Stated to the model in resources/prompts.yaml (OPTION INDEXING) and
# in the `description` of both fields in resources/schemas.json, assumed by the
# editing UI, and enforced on fresh LLM output by `_rebase_option_indexes`.
OPTION_INDEX_BASE = 0


def _fill_missing_option_indexes(
    options: List[Any], missing: List[int], known: set,
) -> None:
    """
    Give every option that arrived without a usable `index` one that does not
    collide with its siblings.

    The historical fill was the option's array position. That is right for a
    zero-based question and wrong for a one-based one — position 1 of options
    numbered 1..n is already taken, and the duplicate makes the whole question
    unsaveable through the validation gate.

    So: try the positional fill first and keep it whenever it is collision-free,
    which is every case the old fill already handled. Only when it collides is
    the run one-based, and the fill shifts up by one to match. The result is
    identical to the old behaviour wherever the old behaviour produced a valid
    question, so no assessment that could be edited before can fail to be now.
    """
    for offset in (0, 1):
        proposed = {i: i + offset for i in missing}
        values = set(proposed.values())
        if len(values) == len(missing) and not (values & known):
            break
    else:
        # Neither scale resolves it — an option list too damaged for any fill to
        # rescue. Keep the historical answer and let validation report it.
        proposed = {i: i for i in missing}

    for position, index in proposed.items():
        options[position]["index"] = index


def _rebase_option_indexes(question: Dict[str, Any]) -> None:
    """
    Bring a one-based question onto the zero-based convention (`OPTION_INDEX_BASE`).

    Applied to fresh LLM output only, at the single ingest point in
    worker_service.py — never to an assessment already in the database. See
    `normalize_assessment`'s `rebase_option_indexes` argument for why.

    Identity-preserving by construction: the option indexes and the answer key
    shift together, so the same option stays correct. Applied only when the
    question is provably one-based — a clean 1..n run whose whole answer key
    falls inside it. Anything ambiguous (a gap, a stray index, an answer key
    already out of range) is left untouched rather than guessed at.

    Idempotent: a rebased question is 0..n-1 and no longer matches.
    """
    if not NORMALIZE_OPTION_INDEX_BASE:
        return
    options = question.get("options")
    if not isinstance(options, list) or not options:
        return
    if not all(isinstance(o, dict) and type(o.get("index")) is int for o in options):
        return

    indexes = sorted(o["index"] for o in options)
    if indexes != list(range(1, len(options) + 1)):
        return

    # A ranking question's answer key is `correct_ranking`, an ordered list of
    # option indexes; every other option question's is `correct_option_index`.
    key_field = "correct_ranking" if "correct_ranking" in question else "correct_option_index"
    correct = question.get(key_field)
    raw = correct if isinstance(correct, list) else ([] if correct is None else [correct])
    try:
        keys = [int(v) for v in raw]
    except (TypeError, ValueError):
        return
    # An answer key that already points at no option is broken; shifting it would
    # only move it to a different wrong place.
    if any(k not in indexes for k in keys):
        return

    for option in options:
        option["index"] -= 1
    if isinstance(correct, list):
        question[key_field] = [k - 1 for k in keys]
    elif keys:
        question[key_field] = keys[0] - 1


def _normalize_option_indexes(question: Dict[str, Any], *, rebase: bool = False) -> None:
    """
    Guarantee every option carries an integer `index` (required by
    resources/schemas.json).

    `correct_option_index` is matched against these values by every exporter.
    When `index` was missing the exporters disagreed on the fallback — PDF and
    DOCX assumed zero-based, CSV assumed one-based — which could mark different
    options correct in different download formats for the same question.
    Filling the field in here removes the fallback path entirely, so all
    formats reflect the same final state.

    `rebase` additionally puts a one-based question on the zero-based
    convention. Off everywhere except the ingest point — see
    `normalize_assessment`.
    """
    options = question.get("options")
    if not isinstance(options, list):
        return

    missing: List[int] = []
    known: set = set()
    for i, option in enumerate(options):
        if not isinstance(option, dict):
            continue
        try:
            option["index"] = int(option["index"])
        except (KeyError, TypeError, ValueError):
            missing.append(i)
        else:
            known.add(option["index"])
    if missing:
        _fill_missing_option_indexes(options, missing, known)

    if rebase:
        _rebase_option_indexes(question)


_ANSWER_POSITION_RNG = random.SystemRandom()


def _balanceable_option_count(question: Dict[str, Any]) -> int:
    """
    Option count of an MCQ that can be safely reordered, else 0.

    Only a clean question qualifies: options indexed exactly 0..n-1 and a single
    integer answer key naming one of them. Anything damaged is left as generated
    so validation reports it, rather than being renumbered into a different but
    still-wrong state.
    """
    options = question.get("options")
    if not isinstance(options, list) or len(options) < MIN_OPTION_COUNT:
        return 0
    if not all(isinstance(o, dict) and type(o.get("index")) is int for o in options):
        return 0
    if sorted(o["index"] for o in options) != list(range(len(options))):
        return 0
    correct = question.get("correct_option_index")
    if type(correct) is not int or not 0 <= correct < len(options):
        return 0
    return len(options)


def _move_correct_option(question: Dict[str, Any], target: int, rng: random.Random) -> None:
    options = question["options"]
    correct = next(o for o in options if o["index"] == question["correct_option_index"])
    reordered = [o for o in options if o is not correct]
    rng.shuffle(reordered)
    reordered.insert(target, correct)
    for position, option in enumerate(reordered):
        option["index"] = position
    question["options"] = reordered
    question["correct_option_index"] = target


def balance_mcq_answer_positions(
    assessment_data: Dict[str, Any], rng: Optional[random.Random] = None,
) -> None:
    """
    Reorder MCQ and option-FTB options in place so the correct answer's position
    is spread evenly across the assessment: within each type and option count,
    every position is correct either floor(N/n) or ceil(N/n) times. Which
    question gets which position, and the order of the distractors, is random.

    Fresh LLM output only — called once by worker_service.py before the first
    save. Never apply to a stored assessment: reordering options under a client
    that already holds the question would change which option its answer key
    selects. Multi-Choice and the other types are untouched, except ranking
    questions — see `_shuffle_ranking_options`.
    """
    rng = rng or _ANSWER_POSITION_RNG
    buckets = assessment_data.get("questions") or {}
    for question in buckets.get(BUCKET_RANKING) or []:
        if isinstance(question, dict):
            _shuffle_ranking_options(question, rng)

    for bucket in (BUCKET_MCQ, BUCKET_FTB, BUCKET_SCENARIO_MCQ):
        questions = buckets.get(bucket)
        if not isinstance(questions, list):
            continue

        by_option_count: Dict[int, List[Dict[str, Any]]] = {}
        for question in questions:
            if isinstance(question, dict) and answers_by_single_option(bucket, question):
                count = _balanceable_option_count(question)
                if count:
                    by_option_count.setdefault(count, []).append(question)

        for count, group in by_option_count.items():
            full_cycles, remainder = divmod(len(group), count)
            targets = list(range(count)) * full_cycles + rng.sample(range(count), remainder)
            rng.shuffle(targets)
            for question, target in zip(group, targets):
                _move_correct_option(question, target, rng)


def _shuffle_ranking_options(question: Dict[str, Any], rng: random.Random) -> None:
    """
    Present a ranking question's actions in an order that is not its answer.

    A model writing a ranking question tends to list the actions best-first, so
    the displayed order would give the answer away. The options are shuffled and
    renumbered 0..n-1, and `correct_ranking` is remapped so it still names the
    same actions in the same order.

    Only a clean question is touched — options indexed exactly 0..n-1 and a
    `correct_ranking` that is a permutation of them. Anything else is left as
    generated so validation reports it.
    """
    options = question.get("options")
    ranking = question.get("correct_ranking")
    if not isinstance(options, list) or len(options) < 2 or not isinstance(ranking, list):
        return
    if not all(isinstance(o, dict) and type(o.get("index")) is int for o in options):
        return
    if sorted(o["index"] for o in options) != list(range(len(options))):
        return
    if sorted(r for r in ranking if type(r) is int) != list(range(len(options))) \
            or len(ranking) != len(options):
        return

    by_index = {o["index"]: o for o in options}
    best_first = [by_index[i] for i in ranking]
    shuffled = list(options)
    # A handful of attempts is plenty to avoid landing on the best-first order.
    for _ in range(10):
        rng.shuffle(shuffled)
        if shuffled != best_first:
            break

    new_index = {id(o): position for position, o in enumerate(shuffled)}
    question["correct_ranking"] = [new_index[id(o)] for o in best_first]
    for position, option in enumerate(shuffled):
        option["index"] = position
    question["options"] = shuffled


# Spellings accepted for a True/False answer, mapped to the canonical form.
_TRUE_FALSE_CANON = {
    "true": "True", "t": "True", "yes": "True", "y": "True",
    "false": "False", "f": "False", "no": "False", "n": "False",
}


def _normalize_true_false(question: Dict[str, Any]) -> None:
    """
    Canonicalize a True/False `correct_answer` to the "True"/"False" spelling
    that resources/schemas.json's enum and validation.py both require.

    The generation prompt states no convention for this field, and the enum is
    only enforced by the model's structured output — so a stored answer may be a
    JSON boolean or a lower-cased string. Repairing it here rather than relaxing
    the validation rule keeps one spelling in the exports and in the answer key,
    and the repair persists on the first save like every other normalization.
    """
    value = question.get("correct_answer")
    if isinstance(value, bool):
        question["correct_answer"] = "True" if value else "False"
    elif isinstance(value, str):
        canonical = _TRUE_FALSE_CANON.get(value.strip().lower())
        if canonical:
            question["correct_answer"] = canonical


def normalize_assessment(
    assessment_data: Optional[Dict[str, Any]],
    *,
    default_provenance: str = PROV_AI_GENERATED,
    in_place: bool = False,
    rebase_option_indexes: bool = False,
    mint_question_ids: bool = False,
) -> Dict[str, Any]:
    """
    Bring an assessment payload up to the editable model.

    Idempotent. Guarantees, on return:
      * `questions` holds every bucket of the assessment's layout, in canonical
        key order — the five standard buckets, or for a scenario assessment the
        six scenario buckets (see `bucket_layout`)
      * every question has a unique non-empty `question_id`
      * every question has a valid `provenance`
      * every question has the `question_type` const for its bucket
      * every True/False `correct_answer` is spelled "True" or "False"
      * no option FTB carries a `correct_answer` (legacy FTBs are untouched)
      * `question_order` lists exactly the ids present, with no duplicates

    Legacy rows (no `question_id`, no `question_order`) are backfilled following
    the order the stored payload presents its buckets in — the same order the
    exporters used previously — so existing downloads keep the numbering
    they have always had.

    `rebase_option_indexes` additionally moves a one-based MCQ / Multi-Choice /
    option-FTB question onto the zero-based convention. It defaults to **off** and is passed
    only by worker_service.py, on fresh LLM output before the first store.

    It is deliberately not applied to stored assessments. The rebase itself is
    identity-preserving, but a client that read a question before the rebase and
    writes it back after would be sending indexes on the other scale: the edit
    path diffs the incoming payload against the stored question, so a stale
    one-based `correct_option_index` would land on a different option. Confining
    the rebase to ingest means an assessment's indexes never change base after it
    is created, so no client can ever hold a snapshot on the wrong scale.
    Assessments generated before prompt version 4.3 therefore keep whatever base
    they were generated on — which is harmless, because every reader matches
    `correct_option_index` against each option's own `index` value.

    `mint_question_ids` replaces every question's id with a fresh
    `new_question_id()` and drops any `question_order` that referred to the old
    ones. Like the rebase it defaults to **off** and is passed only by
    worker_service.py on fresh LLM output: applied to a stored assessment it
    would change ids on every read, and every edit, audit row and client that
    holds an id would stop matching.
    """
    data = assessment_data if in_place else copy.deepcopy(assessment_data or {})
    if not isinstance(data, dict):
        return {"blueprint": {}, "questions": {b: [] for b in CANONICAL_BUCKETS}, "question_order": []}

    raw_questions = data.get("questions")
    if not isinstance(raw_questions, dict):
        raw_questions = {}

    # Rebuild the bucket dict in canonical order, preserving any unexpected
    # extra buckets at the end rather than dropping data on the floor.
    questions: Dict[str, List[Dict[str, Any]]] = {}
    for bucket in bucket_layout(raw_questions):
        value = raw_questions.get(bucket)
        questions[bucket] = [q for q in value if isinstance(q, dict)] if isinstance(value, list) else []
    for bucket, value in raw_questions.items():
        if bucket not in questions:
            questions[bucket] = [q for q in value if isinstance(q, dict)] if isinstance(value, list) else []

    if default_provenance not in VALID_PROVENANCE:
        default_provenance = PROV_AI_GENERATED

    if mint_question_ids:
        # Fresh LLM output: any recorded order names ids about to be replaced,
        # so it is rebuilt below from the payload's own bucket order.
        data.pop("question_order", None)
        for bucket_questions in questions.values():
            for question in bucket_questions:
                question["question_id"] = new_question_id()

    # Pass 1 — assign ids. Keep whatever the LLM produced when it is usable and
    # unique; otherwise mint a positional id, de-duplicating against ids already
    # taken so a legacy `q_001` from the LLM cannot collide with a backfilled one.
    seen_ids: set[str] = set()
    for bucket in questions:
        for position, question in enumerate(questions[bucket], start=1):
            existing = question.get("question_id")
            candidate = str(existing).strip() if existing not in (None, "") else ""
            if not candidate or candidate in seen_ids:
                base = candidate or f"{TYPE_KEY_BY_BUCKET.get(bucket, 'q')}_{position:03d}"
                candidate = base
                suffix = 2
                while candidate in seen_ids:
                    candidate = f"{base}_{suffix}"
                    suffix += 1
            seen_ids.add(candidate)
            question["question_id"] = candidate

            if question.get("provenance") not in VALID_PROVENANCE:
                question["provenance"] = default_provenance

            const = QUESTION_TYPE_CONST_BY_BUCKET.get(bucket)
            if const and question.get("question_type") != const:
                question["question_type"] = const

            _normalize_option_indexes(question, rebase=rebase_option_indexes)

            if bucket == BUCKET_TRUEFALSE:
                _normalize_true_false(question)

            # An option FTB is answered by `correct_option_index` alone; a
            # `correct_answer` beside it would be a second, unenforced answer key.
            if bucket == BUCKET_FTB and not is_legacy_ftb(bucket, question):
                question.pop("correct_answer", None)

    # Pass 2 — repair `question_order`: keep the recorded sequence for ids that
    # still exist, drop stale ids, append anything new.
    #
    # Anything not already in the recorded order is appended following the order
    # the payload itself presents its buckets in — deliberately NOT
    # `CANONICAL_BUCKETS`. For a legacy row that has no `question_order`, the
    # payload's own order is exactly what the exporters iterated before this
    # field existed, so backfilling from it leaves existing PDF/DOCX/CSV
    # downloads numbered as they have always been.
    #
    # This distinction matters because `assessment_data` is a jsonb column, and
    # jsonb does not preserve insertion order — Postgres returns object keys
    # sorted by length then bytewise. So a stored assessment always comes back
    # as FTB, MTF, True/False, Multi-Choice, Multiple Choice, which is not the
    # canonical order. Backfilling canonically would renumber every question in
    # every download of every assessment saved before `question_order` existed.
    #
    # Freshly generated assessments are unaffected: the worker normalizes the
    # LLM response directly, while it is still an insertion-ordered Python dict
    # following the schema's bucket order, and persists `question_order` at that
    # point — so they keep the canonical sequence and never reach this fallback
    # again.
    recorded = data.get("question_order")
    order: List[str] = []
    if isinstance(recorded, list):
        for qid in recorded:
            qid = str(qid)
            if qid in seen_ids and qid not in order:
                order.append(qid)
    backfill_buckets = list(raw_questions) or CANONICAL_BUCKETS
    for bucket in backfill_buckets + [b for b in questions if b not in backfill_buckets]:
        for question in questions.get(bucket, []):
            qid = question["question_id"]
            if qid not in order:
                order.append(qid)

    data["questions"] = questions
    data["question_order"] = order
    if "blueprint" not in data or not isinstance(data.get("blueprint"), dict):
        data["blueprint"] = data.get("blueprint") if isinstance(data.get("blueprint"), dict) else {}
    return data


# --------------------------------------------------------------------------
# Lookup / iteration
# --------------------------------------------------------------------------

def index_questions(assessment_data: Dict[str, Any]) -> Dict[str, Tuple[str, int, Dict[str, Any]]]:
    """question_id -> (bucket, index within bucket, question object)."""
    index: Dict[str, Tuple[str, int, Dict[str, Any]]] = {}
    for bucket, q_list in (assessment_data.get("questions") or {}).items():
        if not isinstance(q_list, list):
            continue
        for i, question in enumerate(q_list):
            if isinstance(question, dict) and question.get("question_id"):
                index[str(question["question_id"])] = (bucket, i, question)
    return index


def find_question(
    assessment_data: Dict[str, Any], question_id: str
) -> Optional[Tuple[str, int, Dict[str, Any]]]:
    return index_questions(assessment_data).get(str(question_id))


def iter_questions_in_order(
    assessment_data: Dict[str, Any],
) -> Iterator[Tuple[str, Dict[str, Any]]]:
    """
    Yield `(bucket, question)` following `question_order` — the authoritative
    sequence. Any question missing from the order array is yielded last so
    nothing is ever silently dropped from an export.
    """
    index = index_questions(assessment_data)
    emitted: set[str] = set()
    for qid in assessment_data.get("question_order") or []:
        entry = index.get(str(qid))
        if entry and str(qid) not in emitted:
            emitted.add(str(qid))
            yield entry[0], entry[2]
    for bucket in CANONICAL_BUCKETS + [
        b for b in (assessment_data.get("questions") or {}) if b not in CANONICAL_BUCKETS
    ]:
        for question in (assessment_data.get("questions") or {}).get(bucket) or []:
            qid = str(question.get("question_id"))
            if qid not in emitted:
                emitted.add(qid)
                yield bucket, question


def question_count(assessment_data: Dict[str, Any]) -> int:
    return sum(
        len(q_list)
        for q_list in (assessment_data.get("questions") or {}).values()
        if isinstance(q_list, list)
    )


def position_of(assessment_data: Dict[str, Any], question_id: str) -> Optional[int]:
    """1-based position in the authoritative sequence, or None if absent."""
    order = assessment_data.get("question_order") or []
    try:
        return list(map(str, order)).index(str(question_id)) + 1
    except ValueError:
        return None


def question_type_key_of(assessment_data: Dict[str, Any], question_id: str) -> Optional[str]:
    entry = find_question(assessment_data, question_id)
    if not entry:
        return None
    return TYPE_KEY_BY_BUCKET.get(entry[0], entry[0])
