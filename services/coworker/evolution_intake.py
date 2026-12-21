"""EV-01/02: trusted development-only intake and durable experiment handoff.

Only an authorized internal operator may supply owner and approval digest.
The digest binds an approval to exact evidence; it is not an authentication
credential. No customer route, autonomous publisher or evaluator is registered.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from contextlib import contextmanager
from types import MappingProxyType
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .errors import CoworkerError
from .evolution_diagnosis import diagnose
from .evolution_schema import EvolutionExperiment
from .models import Account, utcnow


# Closed evidence schema. No user text, commands, paths or diagnostic logs are admitted.
_CASES = MappingProxyType({
    "normalized_span": ("writing", "services/normalizer/shuddho_normalizer/normalizer.py",
                        "A collapsed or expanded separator has inconsistent source endpoints.",
                        "Preserve empty insertion spans and include the complete CRLF pair.",
                        "tests/test_evolution_normalized_span.py"),
    "failure_unclassified": ("evolution", "services/coworker/evolution_diagnosis.py",
                             "Known worker errors have no diagnostic category.",
                             "Map confirmed worker failures without guessing on unknown codes.",
                             "tests/test_evolution_failure_unclassified.py"),
    "worker_integrity_unclassified": ("evolution", "services/coworker/evolution_diagnosis.py",
                                     "Two worker integrity failures lack diagnostic labels.",
                                     "Classify only the verified source and repository result errors.",
                                     "tests/test_evolution_worker_integrity.py"),
    "worker_limits_unclassified": ("evolution", "services/coworker/evolution_diagnosis.py",
                                   "The classifier misses Fly output and artifact size limits.",
                                   "Recognize both exact codes while keeping unknown observations unclassified.",
                                   "tests/test_evolution_worker_output_limits.py"),
    "duplicate_occurrence": ("proactive", "services/coworker/automation_repository.py",
                             "A weekly occurrence produced multiple runs.",
                             "Recheck the existing occurrence identity on replay.",
                             "tests/test_automations.py::test_occurrence_dedupes_to_one_bounded_run_and_one_notification"),
    "sandbox_runner_unavailable": ("fly", "services/coworker/fly_repository_tests.py",
                                   "The runner could not start, so no product failure is established.",
                                   "Require runner availability before comparing results.",
                                   "tests/test_fly_stdio_repository.py"),
    "wrong_tool": ("coworker", "services/coworker/agent_router.py",
                   "The chosen tool differs from the reviewed route.",
                   "Inspect routing against the approved tool set.",
                   "tests/test_core_agent_eval_suite.py"),
})

# These are evidence checkpoints for trusted host observations, never action grants.
_NEXT = {
    "generated": {"coding"},
    "coding": {"testing"},
    "testing": {"repairing", "evaluation_pending"},
    "repairing": {"testing"},
    "evaluation_pending": {"evaluation_passed", "evaluation_rejected"},
    "evaluation_passed": {"review_pending"},
    "review_pending": {"review_rejected", "pr_ready"},
    "pr_ready": {"pr_opened"},
    "pr_opened": {"ci_failed", "correction_pending", "awaiting_human_approval"},
    "ci_failed": {"correction_pending"},
    "awaiting_human_approval": {"approved", "ci_failed", "correction_pending"},
    "approved": {"completed"},
}
_REPLACEABLE = {"repairing", "evaluation_rejected", "review_rejected", "correction_pending"}
_FINAL = {"failed", "rejected", "completed", "cancelled"}



# A reviewed, public CI failure, not raw conversation or private model data.
# The CI job is pinned to the corrected fixture's historical revision.
HISTORICAL_LANGUAGE_FAILURE = MappingProxyType({
    "case_id": "reviewed_brief_language_fields_rejected",
    "source_revision": "e3bf551c69035b86b311dfce5d848f00b702654a",
    "source_blob_sha": "c164d7301da74be3ce583483973de5e7a8315b18",
    "job_id": 150007284356,
    "run_id": 48791984112,
    "failure_code": "extra_forbidden",
    "agent": "coworker",
    "capability": "reviewed_multilingual_handoff",
    "interaction_language": "bn",
    "source_languages": "bn,en",
    "output_languages": "bn,en",
})
_ACCEPTANCE = ("tests/test_coworker_multilingual_deliverables.py::"
               "test_reviewed_brief_binds_each_deliverable_language_without_collapsing_context")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _integrity(identity, event, contract, state, selected, candidates):
    # Accidental drift detection only. Storage and callers remain trusted.
    return _digest([identity, event, contract, state, selected, candidates])


def _seal(row):
    row.integrity = _integrity(row.id, row.event_digest, row.contract, row.state, row.selected_id, row.candidates)


def _exhausted(row):
    return len(row.candidates) >= row.contract["candidate_limit"] and not any(
        candidate["state"] == "generated" for candidate in row.candidates)


def _failure(code, message, status=409):
    return CoworkerError(code, message, status)


def classify_failure(code):
    """Classify only independently established failure codes, never model guesses."""
    category = diagnose(code)
    if category is None:
        raise _failure("evolution_evidence_invalid", "Unsupported failure code.", 422)
    return category


def _validate(value):
    if (type(value) is dict and set(value) == {"case_id", "source_revision", "source_blob_sha",
                                               "source", "observation_sha256"}
            and all(type(v) is str for v in value.values())
            and value["case_id"] in _CASES and value["source"] == "development_test"
            and all(re.fullmatch("[0-9a-f]{40}", value[k]) for k in ("source_revision", "source_blob_sha"))
            and _sha(value["observation_sha256"])):
        return dict(value)
    # Preserve the original reviewed historical event without accepting arbitrary logs.
    if (type(value) is not dict or value.keys() != HISTORICAL_LANGUAGE_FAILURE.keys()
            or any(type(value[k]) is not type(v) or value[k] != v
                   for k, v in HISTORICAL_LANGUAGE_FAILURE.items())):
        raise _failure("evolution_evidence_invalid", "Evidence is not an approved development case.", 422)
    return dict(HISTORICAL_LANGUAGE_FAILURE)


def approval_digest(owner, value):
    return _digest({"schema_version": 1, "owner": owner, "evidence": _validate(value)})


def _contract(value):
    if value["case_id"] in _CASES:
        case = value["case_id"]
        target, path, cause, hypothesis, test = _CASES[case]
        # The defect is a missed classification, not the worker failure itself.
        failure = "failure_unclassified" if case in {"worker_limits_unclassified", "worker_integrity_unclassified"} else case
        return {
            "schema_version": 2, "target": target, "source_path": path,
            "evidence": value, "evidence_sha256": _digest(value),
            "diagnosis": {"category": classify_failure(failure), "root_cause": cause},
            "baseline": {k: value[k] for k in ("source_revision", "source_blob_sha")},
            "hypothesis": hypothesis, "acceptance_test": test, "acceptance_expected_exit_code": 0,
            "candidate_limit": 2,
        }
    return {
        "schema_version": 1,
        "evidence": value,
        "evidence_sha256": _digest(value),
        "diagnosis": {
            "category": classify_failure(value["failure_code"]),
            "failed_assertion": "TaskBrief.model_validate accepts reviewed multilingual context",
            "actual": "Four extra_forbidden errors: interaction_language, source_languages, timezone, deliverable_languages",
            "root_cause": "The strict TaskBrief schema omitted the four reviewed language/context fields.",
            "historical_replay": True,
        },
        "baseline": {key: value[key] for key in ("source_revision", "source_blob_sha")},
        "hypothesis": "Add validated optional language fields to the reviewed brief without changing historical digests.",
        "acceptance_test": _ACCEPTANCE,
        "acceptance_expected_exit_code": 0,
        "candidate_limit": 2,
    }


def _sha(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


class EvolutionIntake:
    def __init__(self, sessions, *, enabled=False):
        self.sessions, self.enabled = sessions, enabled is True

    def _enabled(self):
        if not self.enabled:
            raise _failure("evolution_disabled", "Development intake is disabled.")

    @contextmanager
    def _write(self):
        self._enabled()
        with self.sessions.begin() as db:
            # SQLite has no row-level FOR UPDATE. Serialize local write trials;
            # PostgreSQL uses the unique constraint and row-level locks below.
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            yield db

    def _row(self, db, owner, experiment_id, *, lock=False):
        query = select(EvolutionExperiment).where(
            EvolutionExperiment.owner_id == owner, EvolutionExperiment.id == experiment_id)
        row = db.scalar(query.with_for_update() if lock else query)
        if row is None:
            raise _failure("not_found", "Experiment not found.", 404)
        if (type(row.contract) is not dict or "evidence" not in row.contract
                or row.event_digest != _digest({"schema_version": 1, "owner": owner, "evidence": row.contract["evidence"]})
                or row.integrity != _integrity(row.id, row.event_digest, row.contract, row.state, row.selected_id, row.candidates)):
            raise _failure("evolution_binding_invalid", "Stored experiment binding is invalid.")
        return row

    @staticmethod
    def _snapshot(row):
        return {"id": row.id, "state": row.state, "approval_digest": row.event_digest,
                **row.contract, "candidates": row.candidates}

    def intake(self, owner, value, *, approved_digest):
        self._enabled()
        evidence = _validate(value)
        digest = approval_digest(owner, evidence)
        if not _sha(approved_digest) or not hmac.compare_digest(digest, approved_digest):
            raise _failure("evolution_approval_required", "Exact development evidence approval is required.", 403)
        with self._write() as db:
            dialect = db.get_bind().dialect.name
            if dialect not in {"sqlite", "postgresql"}:
                raise _failure("evolution_database_unsupported", "Unsupported experiment database.")
            # Serialize admissions for one owner, including distinct observation
            # receipts for the same pinned failure. SQLite's BEGIN IMMEDIATE
            # above provides the equivalent write boundary.
            if db.scalar(select(Account.id).where(Account.id == owner).with_for_update()) is None:
                raise _failure("not_found", "Development owner not found.", 404)
            exact = db.scalar(select(EvolutionExperiment.id).where(
                EvolutionExperiment.owner_id == owner, EvolutionExperiment.event_digest == digest))
            if exact is not None:
                return self._snapshot(self._row(db, owner, exact))
            # The receipt proves the observation, not a fresh candidate budget.
            # Keep the first immutable approval and baseline; a later receipt
            # for the same case and source cannot create a second experiment.
            stored_evidence = EvolutionExperiment.contract["evidence"]
            if db.scalar(select(EvolutionExperiment.id).where(
                EvolutionExperiment.owner_id == owner,
                *(stored_evidence[key].as_string() == evidence[key]
                  for key in ("case_id", "source_revision", "source_blob_sha")),
            ).limit(1)) is not None:
                raise _failure("evolution_failure_already_admitted",
                               "This pinned development failure already has an experiment.")
            insert = pg_insert if dialect == "postgresql" else sqlite_insert
            identity = str(uuid4())
            contract = _contract(evidence)
            db.execute(insert(EvolutionExperiment).values(
                integrity=_integrity(identity, digest, contract, "baseline_captured", None, []),
                id=identity, owner_id=owner, event_digest=digest, contract=contract,
                candidates=[], state="baseline_captured", created_at=utcnow(),
            ).on_conflict_do_nothing(index_elements=["owner_id", "event_digest"]))
            row = db.scalar(select(EvolutionExperiment).where(
                EvolutionExperiment.owner_id == owner, EvolutionExperiment.event_digest == digest))
            return self._snapshot(self._row(db, owner, row.id))

    def get(self, owner, experiment_id):
        self._enabled()
        with self.sessions() as db:
            return self._snapshot(self._row(db, owner, experiment_id))

    def resume_snapshot(self, owner, experiment_id):
        """Read the selected candidate and remaining alternatives in one verified snapshot."""
        self._enabled()
        with self.sessions() as db:
            row = self._row(db, owner, experiment_id)
            return self._snapshot(row), row.selected_id, _exhausted(row)

    @staticmethod
    def _active(row):
        if row.state == "cancelled":
            raise _failure("evolution_cancelled", "Experiment was cancelled.")

    def register_candidate(self, owner, experiment_id, candidate_id, patch_sha256, baseline):
        try:
            if str(UUID(candidate_id)) != candidate_id:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise _failure("evolution_candidate_invalid", "Invalid candidate identity.", 422) from None
        if not _sha(patch_sha256):
            raise _failure("evolution_candidate_invalid", "Invalid patch digest.", 422)
        with self._write() as db:
            row = self._row(db, owner, experiment_id, lock=True)
            self._active(row)
            if type(baseline) is not dict or baseline != row.contract["baseline"]:
                raise _failure("evolution_stale_baseline", "Candidate baseline does not match the approved snapshot.")
            for item in row.candidates:
                if item["id"] == candidate_id:
                    if item["patch_sha256"] != patch_sha256:
                        raise _failure("evolution_candidate_conflict", "Candidate identity is already bound.")
                    return self._snapshot(row)
                if item["patch_sha256"] == patch_sha256:
                    raise _failure("evolution_candidate_duplicate", "Candidate patch is already registered.")
            if row.state not in {"baseline_captured", "candidate_generated"} | _REPLACEABLE:
                raise _failure("evolution_busy", "An experiment step is already in progress.")
            if len(row.candidates) >= row.contract["candidate_limit"]:
                raise _failure("evolution_candidate_limit", "Candidate limit reached.")
            row.candidates = [*row.candidates, {"id": candidate_id, "patch_sha256": patch_sha256,
                                                "state": "generated"}]
            row.state = "candidate_generated"
            row.selected_id = None
            _seal(row)
            return self._snapshot(row)

    def reject_candidate(self, owner, experiment_id, candidate_id, evaluation_sha256):
        # This method is for the trusted evaluator boundary only; it cannot
        # promote a candidate, publish, or grant execution authority.
        if not _sha(evaluation_sha256):
            raise _failure("evolution_evaluation_invalid", "Invalid evaluation digest.", 422)
        with self._write() as db:
            row = self._row(db, owner, experiment_id, lock=True)
            self._active(row)
            for item in row.candidates:
                if item["id"] != candidate_id:
                    continue
                if item["state"] == "rejected":
                    if item.get("evaluation_sha256") != evaluation_sha256:
                        raise _failure("evolution_evaluation_conflict", "Evaluation reference is immutable.")
                    return self._snapshot(row)
                if item["state"] != "generated" or row.state != "candidate_generated":
                    raise _failure("evolution_busy", "Evaluation already in progress.")
                row.candidates = [({**other, "state": "rejected", "evaluation_sha256": evaluation_sha256}
                                   if other["id"] == candidate_id else other) for other in row.candidates]
                if _exhausted(row):
                    row.state = "rejected"
                _seal(row)
                return self._snapshot(row)
            raise _failure("not_found", "Candidate not found.", 404)

    def checkpoint(self, owner: str, experiment_id: str, candidate_id: str, sequence: int,
                   state: str, evidence_sha256: str, *, reject_exhausted_review: bool = False,
                   expected_candidates: tuple[str, ...] | None = None) -> dict:
        """Append a trusted observation once. Changed evidence or a stale writer conflicts.

        One retest of unchanged bytes is allowed after a repair checkpoint.
        Repair and CI correction require another distinct registered patch, sharing
        the same two-candidate budget. "rejected" closes the entire experiment.
        For an authenticated review finding, exhausted correction is a terminal
        rejection rather than leaving an invalid draft eligible for approval.
        No endpoint, publisher or approval is exposed.
        """
        if (type(sequence) is not int or sequence < 0 or type(state) is not str
                or not _sha(evidence_sha256) or type(reject_exhausted_review) is not bool
                or (reject_exhausted_review and state != "correction_pending")):
            raise _failure("evolution_checkpoint_invalid", "Invalid checkpoint.", 422)
        with self._write() as db:
            row = self._row(db, owner, experiment_id, lock=True)
            self._active(row)
            if expected_candidates is not None and expected_candidates != tuple(c["id"] for c in row.candidates):
                raise _failure("evolution_candidates_changed", "Candidate registration changed during observation.")
            item = next((c for c in row.candidates if c["id"] == candidate_id), None)
            if item is None:
                raise _failure("not_found", "Candidate not found.", 404)
            history = item.get("history", [])
            entry = {"state": state, "evidence_sha256": evidence_sha256}
            if sequence < len(history) and history[sequence] == entry:
                return self._snapshot(row)
            previous = item["state"]
            if (reject_exhausted_review and previous in {"pr_opened", "awaiting_human_approval", "rejected"}
                    and _exhausted(row)):
                state = "rejected"
                entry = {"state": state, "evidence_sha256": evidence_sha256}
                if sequence < len(history) and history[sequence] == entry:
                    return self._snapshot(row)
            allowed = _NEXT.get(previous, set()) | {"failed", "rejected"}
            selected = (previous == "generated" and row.state in {"candidate_generated"} | _REPLACEABLE
                        or row.selected_id == candidate_id and previous in _NEXT and previous == row.state
                        or row.selected_id == candidate_id and previous in _REPLACEABLE
                        and previous == row.state and state in {"failed", "rejected"})
            if not selected or sequence != len(history) or state not in allowed:
                raise _failure("evolution_transition_conflict", "Stale or invalid experiment transition.")
            # An unchanged candidate may retest once. Count persisted history
            # under the row lock so a restart cannot renew the repair allowance.
            if state == "repairing" and any(step["state"] == "repairing" for step in history):
                raise _failure("evolution_candidate_limit", "The candidate already used its repair attempt.")
            if state in {"repairing", "correction_pending"} and _exhausted(row):
                raise _failure("evolution_candidate_limit", "No remaining candidate budget.")
            updated = {**item, "state": state, "history": [*history, entry]}
            row.candidates = [updated if c["id"] == candidate_id else c for c in row.candidates]
            row.selected_id = candidate_id
            row.state = "rejected" if state in {"evaluation_rejected", "review_rejected"} and _exhausted(row) else state
            _seal(row)
            return self._snapshot(row)

    def cancel(self, owner, experiment_id):
        with self._write() as db:
            row = self._row(db, owner, experiment_id, lock=True)
            if row.state in _FINAL - {"cancelled"}:
                raise _failure("evolution_final", "A final observation cannot be cancelled.")
            row.state = "cancelled"
            _seal(row)
            return self._snapshot(row)
