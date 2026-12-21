"""EV-05 durable, default-off draft publication claims.

This module is a trusted-host boundary. It never receives or stores GitHub
credentials and it does not execute code in Fly. The caller injects a narrowly
scoped draft-only writer and must independently verify the complete repository
snapshot immediately before every write.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import json
import re
from typing import Callable

from services.coworker.evolution_intake import (
    EvolutionIntake, _seal, _failure, _sha, EvolutionExperiment,
)
from services.coworker.models import utcnow


@dataclass(frozen=True)
class PublicationBinding:
    repository_id: int
    repository: str
    base_ref: str
    base_sha: str
    head_ref: str
    head_sha: str
    patch_sha256: str
    evaluation_sha256: str
    review_sha256: str
    scope_sha256: str

    def validate(self) -> None:
        if (type(self.repository_id) is not int or self.repository_id <= 0
                or type(self.repository) is not str
                or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repository)
                or any(part in {".", ".."} for part in self.repository.split("/"))
                or self.base_ref != "main"
                or not all(type(x) is str and re.fullmatch(r"[0-9a-f]{40}", x) for x in
                           (self.base_sha, self.head_sha))
                or self.base_sha == self.head_sha
                or not all(_sha(x) for x in
                           (self.patch_sha256, self.evaluation_sha256,
                            self.review_sha256, self.scope_sha256))
                or type(self.head_ref) is not str
                or not re.fullmatch(r"evolution/review-[0-9a-f]{64}", self.head_ref)):
            raise _failure("evolution_publication_binding_invalid",
                           "Exact repository, scope, review and commit identities are required.", 422)

    def digest(self) -> str:
        self.validate()
        return hashlib.sha256(json.dumps(self.__dict__, sort_keys=True,
            separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class PublicationClaim:
    status: str
    claim_id: str | None = None
    lease_until: datetime | None = None
    pull_request_number: int | None = None


def _now(value: datetime | None) -> datetime:
    result = utcnow() if value is None else value
    if not isinstance(result, datetime) or result.tzinfo is None or result.utcoffset() is None:
        raise _failure("evolution_publication_time_invalid", "Timezone-aware time is required.", 422)
    return result


class EvolutionPublication:
    """Durable claims stored in the existing integrity-sealed experiment row."""

    def __init__(self, sessions, *, enabled: bool = False, lease_seconds: int = 90):
        self.intake = EvolutionIntake(sessions, enabled=enabled)
        self.sessions = sessions
        self.enabled = enabled is True
        if type(lease_seconds) is not int or not 15 <= lease_seconds <= 300:
            raise ValueError("Publication lease must be between 15 and 300 seconds.")
        self.lease_seconds = lease_seconds

    def _enabled(self):
        if not self.enabled:
            raise _failure("evolution_publisher_disabled", "Draft publication is disabled.", 503)

    @staticmethod
    def _require_single_draft(row: EvolutionExperiment, candidate_id: str) -> None:
        # A CI/review correction may use the remaining evaluation budget, but
        # changing candidate identity must not mint a second publication. The
        # existing provider lookup is branch-scoped and cannot see an earlier
        # candidate's draft. Keep it as review-only until a separately approved
        # host can reconcile the existing PR; do not silently grant push rights.
        for candidate in row.candidates:
            if candidate["id"] == candidate_id:
                continue
            prior = candidate.get("publication")
            if ((prior and prior.get("status") != "draft_absent")
                    or any(entry["state"] == "pr_opened" for entry in candidate.get("history", []))):
                raise _failure("evolution_publication_conflict",
                               "Experiment already has a draft publication or unresolved claim.")

    def _mutate(self, owner: str, experiment_id: str, candidate_id: str,
                operation: Callable[[EvolutionExperiment, dict], PublicationClaim]) -> PublicationClaim:
        self._enabled()
        with self.intake._write() as db:
            row = self.intake._row(db, owner, experiment_id, lock=True)
            self.intake._active(row)
            candidate = next((item for item in row.candidates if item["id"] == candidate_id), None)
            if candidate is None:
                raise _failure("not_found", "Candidate not found.", 404)
            if (row.selected_id != candidate_id or candidate["state"] != row.state
                    or candidate["state"] not in {"pr_ready", "pr_opened"}):
                raise _failure("evolution_publication_state", "Only an independently reviewed candidate may be published.")
            publication = dict(candidate.get("publication") or {})
            result = operation(row, publication)
            updated = {**candidate, "publication": publication}
            row.candidates = [updated if item["id"] == candidate_id else item for item in row.candidates]
            _seal(row)
            return result

    def claim(self, owner: str, experiment_id: str, candidate_id: str,
              binding: PublicationBinding, *, claim_id: str, now: datetime | None = None) -> PublicationClaim:
        binding_hash = binding.digest()
        if type(claim_id) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", claim_id):
            raise _failure("evolution_publication_claim_invalid", "Invalid claim identity.", 422)
        moment = _now(now)

        def operation(row, state):
            self._require_single_draft(row, candidate_id)
            candidate = next(item for item in row.candidates if item["id"] == candidate_id)
            references = {entry["state"]: entry["evidence_sha256"] for entry in candidate["history"]}
            if (candidate["patch_sha256"] != binding.patch_sha256
                    or row.contract["baseline"]["source_revision"] != binding.base_sha
                    or references.get("evaluation_passed") != binding.evaluation_sha256
                    or references.get("pr_ready") != binding_hash):
                raise _failure("evolution_publication_binding_invalid",
                               "Baseline, patch, evaluation or review differs from the registered candidate.")
            prior = state.get("binding_sha256")
            if prior is not None and prior != binding_hash:
                raise _failure("evolution_publication_conflict", "Candidate is already bound to different publication terms.")
            status = state.get("status")
            if status in {"published", "reconcile_required", "conflict"}:
                return PublicationClaim(status, state.get("claim_id"), pull_request_number=state.get("pull_request_number"))
            lease_until = state.get("lease_until")
            if status == "claimed" and lease_until:
                expiry = datetime.fromisoformat(lease_until)
                if expiry.tzinfo is None or expiry > moment:
                    return PublicationClaim("busy", state.get("claim_id"), expiry)
                # An expired publisher may have submitted successfully. Never reclaim
                # without all-state provider reconciliation.
                state["status"] = "reconcile_required"
                return PublicationClaim("reconcile_required", state.get("claim_id"))
            if status == "uncertain":
                state["status"] = "reconcile_required"
                return PublicationClaim("reconcile_required", state.get("claim_id"))
            if (row.state != "pr_ready" or status not in {None, "draft_absent"}
                    or state.get("claim_id") == claim_id or state.get("attempts", 0) >= 2):
                raise _failure("evolution_publication_conflict", "Publication state cannot be claimed.")
            state.update({"status": "claimed", "claim_id": claim_id,
                          "binding_sha256": binding_hash,
                          "binding": binding.__dict__,
                          "lease_until": (moment + timedelta(seconds=self.lease_seconds)).isoformat(),
                          "attempts": int(state.get("attempts", 0)) + 1})
            return PublicationClaim("claimed", claim_id, moment + timedelta(seconds=self.lease_seconds))
        return self._mutate(owner, experiment_id, candidate_id, operation)

    def reserve_submission(self, owner: str, experiment_id: str, candidate_id: str,
                           claim_id: str, binding: PublicationBinding, *, now: datetime) -> None:
        """Make a lost acknowledgement durable before the single remote request."""

        def operation(row, state):
            self._require_single_draft(row, candidate_id)
            if (row.state != "pr_ready" or state.get("status") != "claimed"
                    or state.get("claim_id") != claim_id or state.get("binding_sha256") != binding.digest()
                    or datetime.fromisoformat(state["lease_until"]) <= _now(now)):
                raise _failure("evolution_publication_claim_conflict", "The draft claim is no longer current.")
            state["submission_deadline"] = state["lease_until"]
            state.update(status="reconcile_required", lease_until=None, submitted_at=now.isoformat())
            return PublicationClaim("reconcile_required", claim_id)

        self._mutate(owner, experiment_id, candidate_id, operation)

    def record_uncertain(self, owner: str, experiment_id: str, candidate_id: str,
                         claim_id: str, *, now: datetime | None = None) -> PublicationClaim:
        moment = _now(now)

        def operation(row, state):
            if state.get("status") != "claimed" or state.get("claim_id") != claim_id:
                raise _failure("evolution_publication_claim_conflict", "Publisher lease is no longer current.")
            state.update({"status": "reconcile_required", "uncertain_at": moment.isoformat(),
                          "lease_until": None})
            return PublicationClaim("reconcile_required", claim_id)
        return self._mutate(owner, experiment_id, candidate_id, operation)

    def reconcile(self, owner: str, experiment_id: str, candidate_id: str,
                  claim_id: str, *, observed_binding_sha256: str | None,
                  pull_requests: tuple[dict, ...] | None,
                  uncertain_submission: bool) -> PublicationClaim:

        def operation(row, state):
            if type(uncertain_submission) is not bool:
                raise _failure("evolution_publication_readback_invalid", "Explicit submission state required.", 422)
            if (state.get("status") == "published" and state.get("claim_id") == claim_id
                    and state.get("binding_sha256") == observed_binding_sha256):
                return PublicationClaim("published", claim_id, pull_request_number=state["pull_request_number"])
            if state.get("claim_id") != claim_id or state.get("status") not in {"claimed", "reconcile_required"}:
                raise _failure("evolution_publication_claim_conflict", "No matching publication claim exists.")
            if observed_binding_sha256 is None or pull_requests is None:
                state["status"] = "reconcile_required"
                return PublicationClaim("reconcile_required", claim_id)
            if observed_binding_sha256 != state.get("binding_sha256"):
                state["status"] = "conflict"
                return PublicationClaim("conflict", claim_id)
            if type(pull_requests) is not tuple:
                raise _failure("evolution_publication_readback_invalid", "Complete typed PR observations are required.", 422)
            if len(pull_requests) > 1:
                state["status"] = "conflict"
                return PublicationClaim("conflict", claim_id)
            if pull_requests:
                pr = pull_requests[0]
                if (type(pr) is not dict or type(pr.get("number")) is not int
                        or pr["number"] <= 0 or pr.get("state") != "open" or pr.get("draft") is not True
                        or pr.get("merged") is not False
                        or pr.get("binding_sha256") != state.get("binding_sha256")):
                    state["status"] = "conflict"
                    return PublicationClaim("conflict", claim_id)
                state.update({"status": "published", "pull_request_number": pr["number"],
                              "lease_until": None})
                return PublicationClaim("published", claim_id, pull_request_number=pr["number"])
            if uncertain_submission:
                state["status"] = "reconcile_required"
                return PublicationClaim("reconcile_required", claim_id)
            if state.get("status") == "claimed":
                state["status"] = "draft_absent"
                state["lease_until"] = None
                return PublicationClaim("draft_absent", claim_id)
            # A lost/uncertain POST cannot be retried just because a first read
            # saw no PR. Only a matching draft can resolve this automatically.
            state["status"] = "reconcile_required"
            return PublicationClaim("reconcile_required", claim_id)
        return self._mutate(owner, experiment_id, candidate_id, operation)
