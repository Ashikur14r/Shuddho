"""Trusted-host integration, including a lost reply after a draft was accepted."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest

pytest.importorskip("sqlalchemy")
from scripts.evolution_pr_handoff import Candidate, FileChange, PullRequest, Review, candidate_sha256, prepare_handoff
from services.coworker.evolution_intake import EvolutionIntake
from services.coworker.errors import CoworkerError
from tests.test_evolution_intake import sessions, admit, signal
from tests.test_evolution_publication import NOW, publisher


class Host:
    def __init__(self, sessions, *, exhausted=False):
        from scripts.evolution_draft_delivery import Snapshot
        self.sessions = sessions
        self.intake = EvolutionIntake(sessions, enabled=True)
        exp = admit(self.intake, value=signal())
        if exhausted:
            old_id = str(uuid4())
            self.intake.register_candidate("alice", exp["id"], old_id, "9" * 64, exp["baseline"])
            self.intake.reject_candidate("alice", exp["id"], old_id, "8" * 64)
        self.eid, self.cid = exp["id"], str(uuid4())
        self.intake.register_candidate("alice", self.eid, self.cid, "1" * 64, exp["baseline"])
        for i, state in enumerate(("coding", "testing", "evaluation_pending", "evaluation_passed", "review_pending")):
            self.intake.checkpoint("alice", self.eid, self.cid, i, state, str(i + 1) * 64)
        self.path = exp["source_path"]
        c = Candidate("alice", "project", self.eid, self.cid, 123, "main", "a" * 40, "b" * 40,
                      "1" * 64, "4" * 64, "generator", (FileChange(self.path, "2" * 64, "3" * 64),))
        self.review = Review("independent", candidate_sha256(c), "approve", NOW + timedelta(minutes=10))
        self.handoff = prepare_handoff(c, self.review, permitted_paths=(self.path,), observed_changes=c.changes,
                                       observed_parent_sha=c.base_sha, now=NOW)
        self.repo = "rumman52/Shuddho"
        self.snapshot = Snapshot(self.repo, 123, c.base_sha, c.head_sha, c.base_sha, c.changes, ())
        self.draft = PullRequest(87, 123, 123, "main", self.handoff.branch, c.head_sha, "open", True, False)
        self.writes = []
        self.reads = 0

    def read(self):
        self.reads += 1
        return self.snapshot

    def create(self, request):
        assert request == self.handoff
        self.writes.append(request)
        self.snapshot = replace(self.snapshot, pull_requests=(self.draft,))

    def run(self, **changes):
        from scripts.evolution_draft_delivery import deliver
        args = dict(publication=publisher(self.sessions), handoff=self.handoff, repository=self.repo,
                    permitted_paths=(self.path,), read=self.read, create_draft=self.create,
                    authorized=lambda h: h == self.handoff, clock=lambda: NOW)
        args.update(changes)
        return deliver(**args)


def test_confirmed_draft_is_idempotent_after_lost_reply_and_restart(sessions):
    host = Host(sessions)
    def lost(h):
        host.create(h)
        raise TimeoutError
    assert host.run(create_draft=lost).pull_request_number == 87
    assert host.run().status == "published"
    assert len(host.writes) == 1
    assert host.intake.get("alice", host.eid)["state"] == "pr_opened"


def test_ambiguous_absence_stays_uncertain_until_matching_readback(sessions):
    host = Host(sessions)
    def lost(h):
        host.writes.append(h)
        raise TimeoutError
    assert host.run(create_draft=lost).status == "reconcile_required"
    assert host.run().status == "reconcile_required"
    host.snapshot = replace(host.snapshot, pull_requests=(host.draft,))
    assert host.run().status == "published"
    assert len(host.writes) == 1


@pytest.mark.parametrize("fault", ["head", "base", "parent", "repository", "inventory", "unknown", "closed", "extra"])
def test_changed_second_read_or_incomplete_inventory_stops_before_write(sessions, fault):
    host = Host(sessions)
    def drift():
        current = host.read()
        if host.reads == 1:
            return current
        return replace(current, **{
            "head": {"branch_sha": "d" * 40}, "base": {"base_sha": "e" * 40},
            "parent": {"parent_sha": None}, "repository": {"repository_id": 124},
            "inventory": {"changes": ()}, "unknown": {"pull_requests": None},
            "closed": {"pull_requests": (replace(host.draft, state="closed"),)},
            "extra": {"pull_requests": (host.draft, host.draft)},
        }[fault])
    with pytest.raises((CoworkerError, ValueError)):
        host.run(read=drift)
    assert not host.writes


def test_default_off_revocation_expiry_and_cancellation_prevent_submission(sessions):
    from scripts.evolution_publication import EvolutionPublication
    host = Host(sessions)
    with pytest.raises(CoworkerError):
        host.run(publication=EvolutionPublication(sessions))
    assert host.reads == 0
    with pytest.raises(ValueError):
        host.run(authorized=lambda h: False)
    with pytest.raises(ValueError):
        host.run(clock=lambda: host.review.expires_at)
    def cancel():
        snapshot = host.read()
        host.intake.cancel("alice", host.eid)
        return snapshot
    with pytest.raises(CoworkerError):
        host.run(read=cancel)
    assert not host.writes


def test_simultaneous_delivery_never_creates_two_drafts(sessions):
    host = Host(sessions)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: host.run(), range(4)))
    assert len(host.writes) == 1
    assert any(result.status == "published" for result in results)


def test_preexisting_draft_is_adopted_without_create(sessions):
    host = Host(sessions)
    host.snapshot = replace(host.snapshot, pull_requests=(host.draft,))
    assert host.run().pull_request_number == 87
    assert host.writes == []


@pytest.mark.parametrize("field", ["base_sha", "evaluation_sha256", "patch_sha256"])
def test_valid_review_for_unrelated_experiment_cannot_publish(sessions, field):
    host = Host(sessions)
    c = replace(host.handoff.candidate, **{field: "6" * (40 if field == "base_sha" else 64)})
    r = replace(host.review, candidate_sha256=candidate_sha256(c))
    host.handoff = prepare_handoff(c, r, permitted_paths=(host.path,), observed_changes=c.changes,
                                   observed_parent_sha=c.base_sha, now=NOW)
    host.snapshot = replace(host.snapshot, base_sha=c.base_sha, parent_sha=c.base_sha)
    with pytest.raises((CoworkerError, ValueError)):
        host.run()
    assert not host.writes


def ci_failure(host, **changes):
    from scripts.evolution_ci_feedback import CIObservation
    return replace(CIObservation("technical_failed", host.handoff.candidate_sha256, 87, "d" * 40,
                                 401, 2, "failure", ("coworker",)), **changes)


def feedback(host, item):
    from scripts.evolution_draft_delivery import record_feedback
    return record_feedback(intake=host.intake, handoff=host.handoff, read_current=lambda: item,
                              trusted_reviewers=("maintainer",))


def test_verified_ci_failure_requests_one_correction_and_no_automatic_edit(sessions):
    host = Host(sessions)
    host.run()
    item = ci_failure(host)
    assert feedback(host, item) == feedback(host, item) == "correction_pending"
    exp = host.intake.get("alice", host.eid)
    assert [e["state"] for e in exp["candidates"][0]["history"]][-2:] == ["ci_failed", "correction_pending"]
    assert len(exp["candidates"]) == len(host.writes) == 1
    with pytest.raises(CoworkerError):
        feedback(host, replace(item, run_attempt=3))


def test_reviewed_correction_cannot_create_a_second_draft_for_the_same_repair(sessions):
    host = Host(sessions)
    assert host.run().pull_request_number == 87
    assert feedback(host, ci_failure(host)) == "correction_pending"
    exp = host.intake.get("alice", host.eid)
    correction = str(uuid4())
    host.intake.register_candidate("alice", host.eid, correction, "9" * 64, exp["baseline"])
    for i, state in enumerate(("coding", "testing", "evaluation_pending", "evaluation_passed", "review_pending")):
        host.intake.checkpoint("alice", host.eid, correction, i, state, str(i + 1) * 64)
    c = replace(host.handoff.candidate, candidate_id=correction, patch_sha256="9" * 64, head_sha="c" * 40,
                changes=(FileChange(host.path, "2" * 64, "5" * 64),))
    review = replace(host.review, candidate_sha256=candidate_sha256(c))
    host.handoff = prepare_handoff(c, review, permitted_paths=(host.path,), observed_changes=c.changes,
                                   observed_parent_sha=c.base_sha, now=NOW)
    # All-state PR inventory is scoped to the *new* branch: the earlier draft
    # still exists, but it is absent from this valid readback.
    host.snapshot = replace(host.snapshot, branch_sha=c.head_sha, changes=c.changes, pull_requests=())
    host.draft = replace(host.draft, number=88, head_ref=host.handoff.branch, head_sha=c.head_sha)
    with pytest.raises(CoworkerError, match="Experiment already has a draft publication"):
        host.run()
    exp = host.intake.get("alice", host.eid)
    assert len(host.writes) == 1
    assert exp["candidates"][0]["publication"]["pull_request_number"] == 87
    assert "publication" not in exp["candidates"][1]


@pytest.mark.parametrize("change", [
    {"failed_jobs": ("governance-audit",)}, {"failed_jobs": ()}, {"run_attempt": True},
    {"pull_request_number": 88}, {"candidate_sha256": "9" * 64}, {"workflow_conclusion": "success"},
    {"status": "inconclusive"}, {"merge_sha": None}, {"status": "pending"}, {"release_authorized": True},
])
def test_governance_or_unverified_outcome_cannot_start_a_repair(sessions, change):
    host = Host(sessions)
    host.run()
    with pytest.raises(ValueError):
        feedback(host, ci_failure(host, **change))
    assert host.intake.get("alice", host.eid)["state"] == "pr_opened"


def test_review_is_current_trusted_scoped_and_stored_by_digest_only(sessions):
    from scripts.evolution_draft_delivery import ReviewFinding
    host = Host(sessions)
    host.run()
    item = ReviewFinding(123, 87, 42, host.handoff.candidate.head_sha, "maintainer", host.path,
                         "changes_requested", "f" * 64)
    for change in (dict(repository_id=789), dict(number=12), dict(reviewer="generator"),
                   dict(reviewer="unknown"), dict(path="other.py"), dict(head_sha="f" * 40),
                   dict(decision="approved"), dict(comment_sha256="untrusted comment")):
        with pytest.raises(ValueError):
            feedback(host, replace(item, **change))
    assert feedback(host, item) == feedback(host, item) == "correction_pending"
    history = host.intake.get("alice", host.eid)["candidates"][0]["history"]
    assert "maintainer" not in str(history)
    assert "f" * 64 not in str(history)


def test_changed_authorization_after_read_cannot_send(sessions):
    host = Host(sessions)
    with pytest.raises(ValueError):
        host.run(authorized=lambda h: host.reads < 2)
    assert not host.writes


def test_post_failure_readback_outage_is_recoverable_without_another_send(sessions):
    host = Host(sessions)
    def read():
        if host.reads == 2:
            raise TimeoutError
        return host.read()
    with pytest.raises(TimeoutError):
        host.run(read=read)
    assert host.run().status == "published"
    assert len(host.writes) == 1


def test_passing_ci_stops_at_human_review_and_only_completed_work_becomes_a_lesson(sessions):
    host = Host(sessions)
    host.run()
    passed = ci_failure(host, status="technical_passed", failed_jobs=(), workflow_conclusion="success")
    with pytest.raises(ValueError):
        feedback(host, replace(passed, workflow_conclusion="failure"))
    assert feedback(host, passed) == feedback(host, passed) == "awaiting_human_approval"
    from scripts.evolution_draft_delivery import completed_lesson
    ids = "alice", host.eid, host.cid
    with pytest.raises(ValueError):
        completed_lesson(host.intake, *ids)
    host.intake.checkpoint(*ids, 8, "approved", "8" * 64)
    with pytest.raises(ValueError):
        completed_lesson(host.intake, *ids)
    host.intake.checkpoint(*ids, 9, "completed", "9" * 64)
    lesson = completed_lesson(EvolutionIntake(sessions, enabled=True), *ids)
    assert lesson["case_id"] == "normalized_span"
    assert lesson["patch_sha256"] == "1" * 64 and lesson["evaluation_sha256"] == "4" * 64
    assert lesson["outcome_sha256"] == "9" * 64 and lesson["pull_request_number"] == 87
    assert "publication" not in lesson and "owner" not in lesson
    with pytest.raises(CoworkerError):
        completed_lesson(host.intake, "bob", host.eid, host.cid)


def test_exact_feedback_after_green_ci_returns_to_bounded_correction(sessions):
    host = Host(sessions)
    host.run()
    passed = ci_failure(host, status="technical_passed", failed_jobs=(), workflow_conclusion="success")
    assert feedback(host, passed) == "awaiting_human_approval"
    from scripts.evolution_draft_delivery import ReviewFinding
    finding = ReviewFinding(123, 87, 42, host.handoff.candidate.head_sha, "maintainer", host.path,
                            "changes_requested", "e" * 64)
    assert feedback(host, finding) == feedback(host, finding) == "correction_pending"
    with pytest.raises(CoworkerError):
        feedback(host, replace(finding, comment_id=43))


def test_preexisting_draft_cannot_change_number_between_reads(sessions):
    host = Host(sessions)
    drafts = iter((host.draft, replace(host.draft, number=88)))

    def read():
        return replace(host.snapshot, pull_requests=(next(drafts),))

    with pytest.raises(ValueError, match="Previously observed draft changed"):
        host.run(read=read)
    assert not host.writes
    assert host.intake.get("alice", host.eid)["state"] == "pr_ready"


def test_current_ci_failure_after_green_preserves_evidence_and_replays(sessions):
    host = Host(sessions)
    host.run()
    passed = ci_failure(host, status="technical_passed", failed_jobs=(), workflow_conclusion="success")
    assert feedback(host, passed) == "awaiting_human_approval"
    before = host.intake.get("alice", host.eid)["candidates"][-1]["history"]
    failed = ci_failure(host, run_attempt=3)
    with pytest.raises(ValueError):
        feedback(host, replace(failed, failed_jobs=("governance-audit",)))
    assert host.intake.get("alice", host.eid)["candidates"][-1]["history"] == before
    assert feedback(host, failed) == feedback(host, failed) == "correction_pending"
    history = host.intake.get("alice", host.eid)["candidates"][-1]["history"]
    assert history[:len(before)] == before
    assert [e["state"] for e in history[-3:]] == ["awaiting_human_approval", "ci_failed", "correction_pending"]
    with pytest.raises(CoworkerError):
        feedback(host, replace(failed, run_attempt=4))
    assert host.intake.get("alice", host.eid)["candidates"][-1]["history"] == history
    assert len(host.writes) == 1


def test_current_ci_failure_after_green_with_exhausted_budget_blocks_approval(sessions):
    host = Host(sessions, exhausted=True)
    host.run()
    passed = ci_failure(host, status="technical_passed", failed_jobs=(), workflow_conclusion="success")
    assert feedback(host, passed) == "awaiting_human_approval"
    before = host.intake.get("alice", host.eid)["candidates"][-1]["history"]
    failed = ci_failure(host, run_attempt=3)
    for _ in range(2):
        with pytest.raises(CoworkerError, match="No remaining candidate budget") as error:
            feedback(host, failed)
        assert error.value.code == "evolution_candidate_limit"
        exp = host.intake.get("alice", host.eid)
        history = exp["candidates"][-1]["history"]
        assert exp["state"] == "ci_failed"
        assert history[:-1] == before
        assert history[-1]["state"] == "ci_failed"
    with pytest.raises(CoworkerError) as error:
        host.intake.checkpoint("alice", host.eid, host.cid, len(history), "approved", "a" * 64)
    assert error.value.code == "evolution_transition_conflict"
    assert host.intake.get("alice", host.eid)["candidates"][-1]["history"] == history
    assert len(host.writes) == 1


@pytest.mark.parametrize("green", [False, True])
def test_exhausted_review_feedback_records_rejection_and_blocks_approval(sessions, green):
    from scripts.evolution_draft_delivery import ReviewFinding

    host = Host(sessions, exhausted=True)
    host.run()
    passed = ci_failure(host, status="technical_passed", failed_jobs=(), workflow_conclusion="success")
    if green:
        assert feedback(host, passed) == "awaiting_human_approval"
    before = host.intake.get("alice", host.eid)
    finding = ReviewFinding(123, 87, 42, host.handoff.candidate.head_sha, "maintainer", host.path,
                            "changes_requested", "e" * 64)
    with pytest.raises(ValueError):
        feedback(host, replace(finding, reviewer="unknown"))
    assert host.intake.get("alice", host.eid) == before
    assert feedback(host, finding) == "rejected"
    rejected = host.intake.get("alice", host.eid)
    history = rejected["candidates"][-1]["history"]
    assert rejected["state"] == rejected["candidates"][-1]["state"] == "rejected"
    assert history[:-1] == before["candidates"][-1]["history"]
    assert history[-1]["state"] == "rejected"
    assert feedback(host, finding) == "rejected"
    with pytest.raises(CoworkerError):
        feedback(host, replace(finding, comment_id=43))
    with pytest.raises(ValueError):
        feedback(host, passed)
    with pytest.raises(CoworkerError) as error:
        host.intake.checkpoint("alice", host.eid, host.cid, len(history), "approved", "a" * 64)
    assert error.value.code == "evolution_transition_conflict"
    assert host.intake.get("alice", host.eid) == rejected
    assert len(rejected["candidates"]) == 2 and len(host.writes) == 1
