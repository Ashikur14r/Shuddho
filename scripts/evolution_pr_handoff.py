"""EV-05 read-only handoff from an exact reviewed candidate to a draft PR.

Inputs MUST come from a separately authorized host: complete Git tree diffs,
independent review records and complete all-state PR readbacks. This module
checks consistency, not authenticity. It never accesses credentials, writes a
branch, creates a PR, or authorizes publication. Missing readback is not absence.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from hashlib import sha256
import json
import re


@dataclass(frozen=True)
class FileChange:
    path: str
    before_sha256: str | None
    after_sha256: str
    before_mode: str | None = "100644"
    after_mode: str = "100644"


@dataclass(frozen=True)
class Candidate:
    owner_id: str
    project_id: str
    experiment_id: str
    candidate_id: str
    repository_id: int
    base_ref: str
    base_sha: str
    head_sha: str
    patch_sha256: str
    evaluation_sha256: str
    proposer_id: str
    changes: tuple[FileChange, ...]


@dataclass(frozen=True)
class Review:
    reviewer_id: str
    candidate_sha256: str
    decision: str
    expires_at: datetime


@dataclass(frozen=True)
class Handoff:
    candidate: Candidate
    candidate_sha256: str
    branch: str
    review: Review


@dataclass(frozen=True)
class PullRequest:
    number: int
    base_repository_id: int
    head_repository_id: int
    base_ref: str
    head_ref: str
    head_sha: str
    state: str
    draft: bool
    merged: bool


@dataclass(frozen=True)
class Reconciliation:
    status: str
    pull_request_number: int | None = None


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()


def _sha(value: object, length: int = 64) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{%d}" % length, value) is not None


def _identifier(value: object) -> bool:
    return type(value) is str and re.fullmatch(r"[A-Za-z0-9_.:@-]{1,128}", value) is not None


def _path(value: object) -> bool:
    return (type(value) is str and 0 < len(value) <= 512 and value.isprintable()
            and "\\" not in value and ":" not in value
            and all(part.casefold() not in {"", ".", "..", ".git"} for part in value.split("/")))


def _changes(changes: tuple[FileChange, ...]) -> tuple[FileChange, ...]:
    _require(type(changes) is tuple and 1 <= len(changes) <= 12, "A bounded file inventory is required.")
    for change in changes:
        _require(type(change) is FileChange and _path(change.path) and _sha(change.after_sha256)
                 and (change.before_sha256 is None or _sha(change.before_sha256))
                 and change.before_sha256 != change.after_sha256
                 and change.before_mode == (None if change.before_sha256 is None else "100644")
                 and change.after_mode == "100644", "Only changed regular text-file entries are supported.")
    _require(len({change.path for change in changes}) == len(changes), "Duplicate changed paths.")
    return tuple(sorted(changes, key=lambda change: change.path))


def candidate_sha256(candidate: Candidate) -> str:
    _require(type(candidate) is Candidate, "A trusted candidate record is required.")
    _require(all(_identifier(value) for value in (candidate.owner_id, candidate.project_id,
                 candidate.experiment_id, candidate.candidate_id, candidate.proposer_id))
             and type(candidate.repository_id) is int and candidate.repository_id > 0,
             "Invalid candidate identity.")
    # The first slice targets the repository's explicitly reviewed main base.
    _require(candidate.base_ref == "main" and _sha(candidate.base_sha, 40)
             and _sha(candidate.head_sha, 40) and candidate.base_sha != candidate.head_sha
             and _sha(candidate.patch_sha256) and _sha(candidate.evaluation_sha256),
             "Exact base, head, patch and evaluation identities are required.")
    identity = asdict(candidate)
    identity["changes"] = [asdict(change) for change in _changes(candidate.changes)]
    return _digest({"version": 1, "candidate": identity})


def _aware(value: object) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def prepare_handoff(candidate: Candidate, review: Review, *, permitted_paths: tuple[str, ...],
                    observed_changes: tuple[FileChange, ...], observed_parent_sha: str | None,
                    now: datetime) -> Handoff:
    """Bind a reviewed single-parent commit to complete trusted Git observations.

    The host supplies actual before/after content digests and modes for every
    changed path, and the sole parent (None for a merge or unknown ancestry).
    It also supplies the separately curated path allowlist, excluding evaluator,
    approval, authorization and release-control files. This is not a write grant.
    """
    digest = candidate_sha256(candidate)
    _require(type(review) is Review and _identifier(review.reviewer_id)
             and review.reviewer_id.casefold() != candidate.proposer_id.casefold() and review.decision == "approve"
             and review.candidate_sha256 == digest and _aware(now) and _aware(review.expires_at)
             and review.expires_at > now, "Current independent exact-candidate review is required.")
    _require(type(permitted_paths) is tuple and 1 <= len(permitted_paths) <= 12
             and all(_path(path) for path in permitted_paths)
             and len(set(permitted_paths)) == len(permitted_paths), "Invalid reviewed path scope.")
    changes = _changes(candidate.changes)
    _require(observed_parent_sha == candidate.base_sha and _changes(observed_changes) == changes
             and all(change.path in permitted_paths for change in changes),
             "Observed commit differs from the reviewed base, patch or path scope.")
    # Stable logical candidate identity, deliberately independent of mutable head.
    # A re-evaluated changed head must reconcile the existing branch, never mint
    # another branch to bypass a previous uncertain submission.
    branch_key = _digest({"version": 1, "repository_id": candidate.repository_id,
                          "owner_id": candidate.owner_id, "project_id": candidate.project_id,
                          "experiment_id": candidate.experiment_id, "candidate_id": candidate.candidate_id})
    return Handoff(candidate, digest, "evolution/review-" + branch_key, review)


def reconcile_draft(handoff: Handoff, *, base_sha: str | None, branch_sha: str | None,
                    pull_requests: tuple[PullRequest, ...] | None,
                    uncertain_submission: bool) -> Reconciliation:
    """Classify provider observations without performing or authorizing writes.

    The host must read the exact repository/base/head branch and ALL PR states,
    following pagination; None means incomplete or unavailable observations.
    A missing PR after uncertain submission is NOT permission to retry creation.
    The host remains responsible for a durable claim and fresh authorization.
    """
    _require(type(handoff) is Handoff and type(uncertain_submission) is bool,
             "A reviewed handoff and explicit submission state are required.")
    c = handoff.candidate
    if base_sha is None or pull_requests is None:
        return Reconciliation("reconcile_required")
    if base_sha != c.base_sha:
        return Reconciliation("base_drift")
    if branch_sha is None:
        return Reconciliation("branch_missing")
    if branch_sha != c.head_sha:
        return Reconciliation("head_drift")
    _require(type(pull_requests) is tuple, "Complete typed PR observations are required.")
    if not pull_requests:
        return Reconciliation("reconcile_required" if uncertain_submission else "draft_absent")
    if len(pull_requests) != 1:
        return Reconciliation("pr_conflict")
    pr = pull_requests[0]
    if (type(pr) is PullRequest and type(pr.number) is int and pr.number > 0
            and type(pr.base_repository_id) is int and type(pr.head_repository_id) is int
            and pr.base_repository_id == pr.head_repository_id == c.repository_id
            and pr.base_ref == c.base_ref and pr.head_ref == handoff.branch and pr.head_sha == c.head_sha
            and pr.state == "open" and pr.draft is True and pr.merged is False):
        return Reconciliation("existing_draft", pr.number)
    return Reconciliation("pr_conflict")
