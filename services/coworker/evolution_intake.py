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
from .evolution_schema import EvolutionExperiment
from .models import Account, utcnow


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


def _failure(code, message, status=409):
    return CoworkerError(code, message, status)


def classify_failure(code):
    """Classify only independently established failure codes, never model guesses."""
    categories = {
        "extra_forbidden": "orchestration_defect",
        "provider_unavailable": "provider_failure",
        "invalid_fixture": "evaluation_defect",
        "authorization_missing": "security_or_permission_rejection",
    }
    if type(code) is not str or code not in categories:
        raise _failure("evolution_evidence_invalid", "Unsupported failure code.", 422)
    return categories[code]


def _validate(value):
    # This first slice accepts exactly the reviewed public CI event. Extend the
    # registry through review, never by forwarding arbitrary logs or free text.
    if (type(value) is not dict or value.keys() != HISTORICAL_LANGUAGE_FAILURE.keys()
            or any(type(value[k]) is not type(v) or value[k] != v
                   for k, v in HISTORICAL_LANGUAGE_FAILURE.items())):
        raise _failure("evolution_evidence_invalid", "Evidence is not an approved development case.", 422)
    return dict(HISTORICAL_LANGUAGE_FAILURE)


def approval_digest(owner, value):
    return _digest({"schema_version": 1, "owner": owner, "evidence": _validate(value)})


def _contract(value):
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
        if (row.event_digest != approval_digest(owner, row.contract["evidence"])
                or row.contract != _contract(row.contract["evidence"])):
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
            if db.get(Account, owner) is None:
                raise _failure("not_found", "Development owner not found.", 404)
            dialect = db.get_bind().dialect.name
            if dialect not in {"sqlite", "postgresql"}:
                raise _failure("evolution_database_unsupported", "Unsupported experiment database.")
            insert = pg_insert if dialect == "postgresql" else sqlite_insert
            db.execute(insert(EvolutionExperiment).values(
                id=str(uuid4()), owner_id=owner, event_digest=digest, contract=_contract(evidence),
                candidates=[], state="baseline_captured", created_at=utcnow(),
            ).on_conflict_do_nothing(index_elements=["owner_id", "event_digest"]))
            row = db.scalar(select(EvolutionExperiment).where(
                EvolutionExperiment.owner_id == owner, EvolutionExperiment.event_digest == digest))
            return self._snapshot(self._row(db, owner, row.id))

    def get(self, owner, experiment_id):
        self._enabled()
        with self.sessions() as db:
            return self._snapshot(self._row(db, owner, experiment_id))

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
            if baseline != row.contract["baseline"]:
                raise _failure("evolution_stale_baseline", "Candidate baseline does not match the approved snapshot.")
            for item in row.candidates:
                if item["id"] == candidate_id:
                    if item["patch_sha256"] != patch_sha256:
                        raise _failure("evolution_candidate_conflict", "Candidate identity is already bound.")
                    return self._snapshot(row)
                if item["patch_sha256"] == patch_sha256:
                    raise _failure("evolution_candidate_duplicate", "Candidate patch is already registered.")
            if len(row.candidates) >= row.contract["candidate_limit"]:
                raise _failure("evolution_candidate_limit", "Candidate limit reached.")
            row.candidates = [*row.candidates, {"id": candidate_id, "patch_sha256": patch_sha256,
                                                "state": "generated"}]
            row.state = "candidate_generated"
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
                    if item["evaluation_sha256"] != evaluation_sha256:
                        raise _failure("evolution_evaluation_conflict", "Evaluation reference is immutable.")
                    return self._snapshot(row)
                row.candidates = [({**other, "state": "rejected", "evaluation_sha256": evaluation_sha256}
                                   if other["id"] == candidate_id else other) for other in row.candidates]
                return self._snapshot(row)
            raise _failure("not_found", "Candidate not found.", 404)

    def cancel(self, owner, experiment_id):
        with self._write() as db:
            row = self._row(db, owner, experiment_id, lock=True)
            row.state = "cancelled"
            return self._snapshot(row)
