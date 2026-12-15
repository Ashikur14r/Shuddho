"""Deliver one reviewed draft through a separately authorized, draft-only host.

The host owns credentials and all-state pagination. A read must return the full
diff of the named review branch and every PR for it, or signal incomplete data.
This boundary cannot push a branch, merge, deploy, or request more permissions.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Callable
from uuid import uuid4

from scripts.evolution_ci_feedback import CIObservation
from scripts.evolution_pr_handoff import (
    FileChange, Handoff, PullRequest, _digest, _require, _sha, candidate_sha256, prepare_handoff, reconcile_draft,
)
from scripts.evolution_publication import EvolutionPublication, PublicationBinding, PublicationClaim
from scripts.pr_ci_scope import TEST_JOBS
from services.coworker.evolution_intake import EvolutionIntake
from services.coworker.models import utcnow


@dataclass(frozen=True)
class Snapshot:
    repository: str
    repository_id: int
    base_sha: str
    branch_sha: str
    parent_sha: str | None
    changes: tuple[FileChange, ...]
    pull_requests: tuple[PullRequest, ...] | None


def _review_digest(h: Handoff) -> str:
    return _digest([h.candidate_sha256, h.review.reviewer_id, h.review.decision, h.review.expires_at.isoformat()])


def _binding(h: Handoff, repository: str, paths: tuple[str, ...]) -> PublicationBinding:
    c = h.candidate
    review = _review_digest(h)
    return PublicationBinding(c.repository_id, repository, c.base_ref, c.base_sha, h.branch, c.head_sha,
                              c.patch_sha256, c.evaluation_sha256, review, _digest(sorted(paths)))


def deliver(*, publication: EvolutionPublication, handoff: Handoff, repository: str,
            permitted_paths: tuple[str, ...], read: Callable[[], Snapshot],
            create_draft: Callable[[Handoff], None], authorized: Callable[[Handoff], bool],
            clock: Callable[[], datetime] = utcnow) -> PublicationClaim:
    """Use trusted snapshots, never a POST reply, to confirm the exact draft."""
    publication._enabled()
    c = handoff.candidate
    ids = c.owner_id, c.experiment_id, c.candidate_id
    intake = publication.intake

    def observe():
        _require(authorized(handoff) is True, "Publication requires current host authorization.")
        snapshot = read()
        _require(type(snapshot) is Snapshot and snapshot.repository == repository
                 and type(snapshot.repository_id) is int and snapshot.repository_id == c.repository_id,
                 "Repository identity changed.")
        rebuilt = prepare_handoff(c, handoff.review, permitted_paths=permitted_paths,
                                  observed_changes=snapshot.changes, observed_parent_sha=snapshot.parent_sha,
                                  now=clock())
        _require(rebuilt == handoff, "Handoff identity changed.")
        result = reconcile_draft(handoff, base_sha=snapshot.base_sha, branch_sha=snapshot.branch_sha,
                                 pull_requests=snapshot.pull_requests, uncertain_submission=False)
        _require(result.status in {"existing_draft", "draft_absent"}, "Incomplete or conflicting PR inventory.")
        return result.pull_request_number

    exp = intake.get(*ids[:2])
    item = next((i for i in exp["candidates"] if i["id"] == c.candidate_id), None)
    _require(item is not None and item["state"] == exp["state"]
             and item["state"] in {"review_pending", "pr_ready", "pr_opened"}
             and exp["baseline"]["source_revision"] == c.base_sha
             and item["patch_sha256"] == c.patch_sha256
             and any(e["state"] == "evaluation_passed" and e["evidence_sha256"] == c.evaluation_sha256
                     for e in item["history"]), "Missing matching experiment and evaluation.")
    initial = observe()
    binding = _binding(handoff, repository, permitted_paths)
    digest = binding.digest()
    ready = next(i for i, e in enumerate(item["history"]) if e["state"] == "review_pending") + 1
    intake.checkpoint(*ids, ready, "pr_ready", digest)
    claim = publication.claim(*ids, binding, claim_id=uuid4().hex, now=clock())
    if claim.status in {"busy", "conflict"}:
        return claim
    number = observe()
    _require(initial is None or number == initial, "Previously observed draft changed.")
    if claim.status == "published":
        _require(number == claim.pull_request_number, "Previously confirmed draft changed.")
    else:
        if claim.status == "claimed" and number is None:
            _require(initial is None, "A previously observed draft disappeared.")
            _require(authorized(handoff) is True and clock() < handoff.review.expires_at,
                     "Publication authorization expired.")
            publication.reserve_submission(*ids, claim.claim_id, binding, now=clock())
            _require(authorized(handoff) is True and clock() < min(handoff.review.expires_at, claim.lease_until),
                     "The publication lease or authorization expired.")
            _require(intake.get(*ids[:2])["state"] == "pr_ready", "Publication is no longer active.")
            try:
                create_draft(handoff)
            except Exception:
                # A request may have been accepted. The durable state already
                # requires reconciliation. Do not persist provider exception text.
                pass
            number = observe()
        prs = () if number is None else ({"number": number, "state": "open", "draft": True,
                                         "merged": False, "binding_sha256": digest},)
        claim = publication.reconcile(*ids, claim.claim_id, observed_binding_sha256=digest,
                                      pull_requests=prs, uncertain_submission=True)
    if claim.status == "published":
        intake.checkpoint(*ids, ready + 1, "pr_opened", _digest([digest, claim.pull_request_number]))
    return claim


@dataclass(frozen=True)
class ReviewFinding:
    repository_id: int
    number: int
    comment_id: int
    head_sha: str
    reviewer: str
    path: str
    decision: str
    comment_sha256: str


def _positive(value: object) -> bool:
    return type(value) is int and value > 0


def record_feedback(*, intake: EvolutionIntake, handoff: Handoff,
                       read_current: Callable[[], CIObservation | ReviewFinding],
                       trusted_reviewers: tuple[str, ...]) -> str:
    """Checkpoint one fresh observation. Never approve an edit or a new publication.

    The trusted host supplies an authenticated current-head review observation
    or calls observe_draft_ci, which verifies the latest attempt and test merge.
    No raw review comment or provider output goes into the experiment.
    """
    c = handoff.candidate
    ids = c.owner_id, c.experiment_id, c.candidate_id
    exp = intake.get(*ids[:2])
    item = next((i for i in exp["candidates"] if i["id"] == c.candidate_id), None)
    _require(item is not None and item["state"] == exp["state"]
             and exp["state"] in {"pr_opened", "ci_failed", "correction_pending", "awaiting_human_approval",
                                  "rejected"},
             "An active draft or an exact rejection replay is required.")
    publication = item.get("publication", {})
    binding = publication.get("binding", {})
    _require(publication.get("status") == "published" and binding.get("repository_id") == c.repository_id
             and binding.get("head_sha") == c.head_sha and binding.get("head_ref") == handoff.branch
             and binding.get("base_sha") == c.base_sha and binding.get("patch_sha256") == c.patch_sha256
             and binding.get("evaluation_sha256") == c.evaluation_sha256
             and candidate_sha256(c) == handoff.candidate_sha256
             and binding.get("review_sha256") == _review_digest(handoff),
             "Feedback does not belong to this published candidate.")
    number = publication["pull_request_number"]
    observation = read_current()
    if type(observation) is CIObservation:
        _require(exp["state"] != "rejected", "A rejected draft cannot accept CI feedback.")
        _require(observation.candidate_sha256 == handoff.candidate_sha256
                 and _positive(observation.pull_request_number) and observation.pull_request_number == number
                 and _positive(observation.run_id) and _positive(observation.run_attempt)
                 and _sha(observation.merge_sha, 40) and observation.correction_authorized is False
                 and observation.release_authorized is False and type(observation.failed_jobs) is tuple,
                 "An exact current CI observation is required.")
        if observation.status == "technical_passed":
            _require(observation.workflow_conclusion == "success" and not observation.failed_jobs,
                     "Technical success alone does not establish workflow success.")
            states = ("awaiting_human_approval",)
        else:
            _require(observation.status == "technical_failed" and observation.workflow_conclusion == "failure"
                     and 0 < len(observation.failed_jobs) <= len(TEST_JOBS)
                     and all(name in TEST_JOBS for name in observation.failed_jobs)
                     and len(set(observation.failed_jobs)) == len(observation.failed_jobs),
                     "An exact current technical failure is required.")
            states = ("ci_failed", "correction_pending")
    else:
        _require(type(observation) is ReviewFinding and _positive(observation.repository_id)
                 and observation.repository_id == c.repository_id and _positive(observation.number)
                 and observation.number == number and _positive(observation.comment_id)
                 and observation.head_sha == c.head_sha and observation.decision == "changes_requested"
                 and type(trusted_reviewers) is tuple and type(observation.reviewer) is str
                 and bool(observation.reviewer) and observation.reviewer in trusted_reviewers
                 and observation.reviewer.casefold() != c.proposer_id.casefold()
                 and observation.path in {change.path for change in c.changes}
                 and _sha(observation.comment_sha256), "Expected a trusted current in-scope review.")
        states = ("correction_pending",)
    digest = _digest([publication["binding_sha256"], asdict(observation)])
    start = next(i for i, e in enumerate(item["history"]) if e["state"] == "pr_opened") + 1
    # Preserve an earlier green observation; current negative feedback is appended.
    if (states[-1] == "correction_pending" and len(item["history"]) > start
            and item["history"][start]["state"] == "awaiting_human_approval"):
        start += 1
    for index, state in enumerate(states, start):
        exp = intake.checkpoint(*ids, index, state, digest,
                                reject_exhausted_review=type(observation) is ReviewFinding)
    return exp["state"]


def completed_lesson(intake: EvolutionIntake, owner: str, experiment_id: str, candidate_id: str) -> dict:
    """Project a completed, owner-bound outcome for a future development cycle.

    Evidence references remain in the existing experiment. This grants no
    authority to repeat the edit, invoke a workflow or promote the candidate.
    """
    exp = intake.get(owner, experiment_id)
    item = next((i for i in exp["candidates"] if i["id"] == candidate_id), None)
    _require(exp["state"] == "completed" and item is not None and item["state"] == "completed",
             "A completed experiment and candidate are required.")
    publication = item.get("publication", {})
    history = {entry["state"]: entry["evidence_sha256"] for entry in item["history"]}
    _require(publication.get("status") == "published" and "approved" in history
             and history["pr_ready"] == publication["binding_sha256"]
             and history["pr_opened"] == _digest([publication["binding_sha256"], publication["pull_request_number"]]),
             "Missing confirmed draft or human approval evidence.")
    return {"case_id": exp["evidence"]["case_id"], "category": exp["diagnosis"]["category"],
            "source_revision": exp["baseline"]["source_revision"], "hypothesis": exp["hypothesis"],
            "patch_sha256": item["patch_sha256"], "evaluation_sha256": history["evaluation_passed"],
            "pull_request_number": publication["pull_request_number"], "outcome_sha256": history["completed"]}
