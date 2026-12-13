"""EV-05 exact-draft CI observation; only the network read is simulated."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from scripts.evolution_pr_handoff import Candidate, FileChange, Review, candidate_sha256, prepare_handoff
from scripts.independent_review_gate import ReviewGateError


BASE, HEAD, MERGE = "a" * 40, "b" * 40, "c" * 40
REPO = "acme/example"
ROOT = "https://api.github.com/repos/acme/example"
JOBS = ("test-and-build", "PR head ancestry", "Frontend tests and builds", "browser-qualification",
        "coworker", "PostgreSQL 18 staging compatibility")


def handoff():
    changes = (FileChange("services/coworker/example.py", "d" * 64, "e" * 64),)
    candidate = Candidate("owner", "project", "experiment", "candidate", 123, "main", BASE, HEAD,
                          "1" * 64, "2" * 64, "generator", changes)
    now = datetime(2026, 12, 12, tzinfo=timezone.utc)
    return prepare_handoff(candidate, Review("reviewer", candidate_sha256(candidate), "approve",
                                            now + timedelta(minutes=1)),
                           permitted_paths=(changes[0].path,), observed_changes=changes,
                           observed_parent_sha=BASE, now=now)


def fixture(h):
    repo = {"id": 123, "full_name": REPO}
    pr = {"number": 42, "state": "open", "draft": True, "merged": False,
          "merge_commit_sha": MERGE, "mergeable": True,
          "base": {"repo": repo.copy(), "ref": "main", "sha": BASE},
          "head": {"repo": repo.copy(), "ref": h.branch, "sha": HEAD}}
    run = {"id": 20, "run_attempt": 2, "path": ".github/workflows/ci.yml", "event": "pull_request",
           "display_title": f"PR #42 CI at {MERGE}", "head_sha": HEAD, "head_branch": h.branch,
           "head_repository": repo.copy(), "repository": repo.copy(),
           "status": "completed", "conclusion": "success"}
    jobs = [{"id": index, "run_id": 20, "run_attempt": 2, "head_sha": HEAD, "name": name,
             "status": "completed", "conclusion": "success", "steps": []}
            for index, name in enumerate(JOBS, 1)]
    jobs[0]["steps"] = [{"name": "PR CI scope (full)", "conclusion": "success"}]
    jobs.append({**jobs[-1], "id": 7, "name": "governance-audit", "conclusion": "skipped"})
    return pr, run, jobs


def observe(monkeypatch, h, pr, runs, jobs, *, final_pr=None, final_runs=None, enabled=True, **kwargs):
    from scripts import evolution_ci_feedback as feedback

    prs = iter([pr, pr if final_pr is None else final_pr])
    snapshots = iter([runs, runs if final_runs is None else final_runs])
    def read(url, token):
        assert token == "fixture-read-token"
        if url == ROOT + "/pulls/42":
            return deepcopy(next(prs))
        if url.startswith(ROOT + "/actions/workflows/ci.yml/runs?"):
            assert f"head_sha={HEAD}" in url and "event=pull_request" in url
            result = next(snapshots)
            return {"total_count": len(result), "workflow_runs": deepcopy(result)}
        if url == ROOT + "/actions/runs/20/attempts/2/jobs?per_page=100":
            return {"total_count": len(jobs), "jobs": deepcopy(jobs)}
        pytest.fail("Unexpected read: " + url)
    monkeypatch.setattr(feedback, "_get_json", read)
    return feedback.observe_draft_ci(h, repository=REPO, number=42, token="fixture-read-token",
                                     enabled=enabled, **kwargs)


def test_exact_draft_attempt_reports_technical_evidence_not_release_authority(monkeypatch):
    h = handoff()
    pr, run, jobs = fixture(h)
    result = observe(monkeypatch, h, pr, [run], jobs)
    assert result.status == "technical_passed"
    assert (result.run_id, result.run_attempt, result.merge_sha) == (20, 2, MERGE)
    assert result.candidate_sha256 == h.candidate_sha256
    assert result.failed_jobs == ()
    assert result.workflow_conclusion == "success"
    assert not result.correction_authorized and not result.release_authorized


def test_default_off_and_forged_digest_never_read_github(monkeypatch):
    from scripts import evolution_ci_feedback as feedback
    monkeypatch.setattr(feedback, "_get_json", lambda *_: pytest.fail("unexpected read"))
    with pytest.raises(ReviewGateError):
        feedback.observe_draft_ci(handoff(), repository=REPO, number=42, token="fixture-read-token")
    with pytest.raises(ReviewGateError):
        feedback.observe_draft_ci(replace(handoff(), candidate_sha256="0" * 64), repository=REPO,
                                  number=42, token="fixture-read-token", enabled=True)


@pytest.mark.parametrize("field,value", [("draft", False), ("state", "closed"), ("merged", True), ("number", True)])
def test_finalized_or_wrong_pr_refused(monkeypatch, field, value):
    h = handoff()
    pr, run, jobs = fixture(h)
    with pytest.raises(ReviewGateError):
        observe(monkeypatch, h, {**pr, field: value}, [run], jobs)


@pytest.mark.parametrize("side,field,value", [("base", "sha", "9" * 40), ("head", "sha", "9" * 40),
    ("head", "ref", "other"), ("head", "repo", {"id": 456, "full_name": REPO}),
    ("base", "repo", {"id": 123, "full_name": "different/repo"})])
def test_repository_or_revision_drift_refused(monkeypatch, side, field, value):
    h = handoff()
    pr, run, jobs = fixture(h)
    pr[side][field] = value
    with pytest.raises(ReviewGateError):
        observe(monkeypatch, h, pr, [run], jobs)


def test_pr_merge_identity_drift_during_read_refused(monkeypatch):
    h = handoff()
    pr, run, jobs = fixture(h)
    with pytest.raises(ReviewGateError):
        observe(monkeypatch, h, pr, [run], jobs, final_pr={**pr, "merge_commit_sha": "9" * 40})


def test_new_rerun_prevents_reusing_older_green_attempt(monkeypatch):
    h = handoff()
    pr, run, jobs = fixture(h)
    newer = {**run, "run_attempt": 3, "status": "in_progress", "conclusion": None}
    with pytest.raises(ReviewGateError):
        observe(monkeypatch, h, pr, [run], jobs, final_runs=[newer])
    assert observe(monkeypatch, h, pr, [newer], jobs).status == "pending"


@pytest.mark.parametrize("field,value", [("run_id", 21), ("run_attempt", 1), ("head_sha", "9" * 40),
                                            ("id", True), ("id", 2)])
def test_foreign_duplicate_or_stale_job_identity_refused(monkeypatch, field, value):
    h = handoff()
    pr, run, jobs = fixture(h)
    jobs[0][field] = value
    with pytest.raises(ReviewGateError):
        observe(monkeypatch, h, pr, [run], jobs)


def test_ci_scope_cannot_be_narrowed_for_backend_candidate(monkeypatch):
    h = handoff()
    pr, run, jobs = fixture(h)
    jobs[0]["steps"][0]["name"] = "PR CI scope (docs)"
    with pytest.raises(ReviewGateError):
        observe(monkeypatch, h, pr, [run], jobs)


def test_actual_technical_failure_separate_from_governance_failure(monkeypatch):
    h = handoff()
    pr, run, jobs = fixture(h)
    run["conclusion"] = "failure"
    jobs[-1]["conclusion"] = "failure"
    result = observe(monkeypatch, h, pr, [run], jobs)
    assert result.status == "technical_passed" and result.workflow_conclusion == "failure"
    assert result.failed_jobs == ()
    jobs[0]["conclusion"] = "failure"
    result = observe(monkeypatch, h, pr, [run], jobs)
    assert result.status == "technical_failed" and result.failed_jobs == ("test-and-build",)
    assert not result.correction_authorized


def test_unknown_cancelled_or_missing_evidence_is_not_green(monkeypatch):
    h = handoff()
    pr, run, jobs = fixture(h)
    assert observe(monkeypatch, h, pr, [], jobs).status == "pending"
    assert observe(monkeypatch, h, pr, [{**run, "conclusion": "cancelled"}], jobs).status == "inconclusive"
    with pytest.raises(ReviewGateError):
        observe(monkeypatch, h, pr, [run], jobs[1:])
    jobs[0]["conclusion"] = "skipped"
    with pytest.raises(ReviewGateError):
        observe(monkeypatch, h, pr, [run], jobs)


def test_other_workflow_is_not_exact_ci_and_duplicate_runs_are_invalid(monkeypatch):
    h = handoff()
    pr, run, jobs = fixture(h)
    assert observe(monkeypatch, h, pr, [{**run, "display_title": "other PR"}], jobs).status == "pending"
    with pytest.raises(ReviewGateError):
        observe(monkeypatch, h, pr, [run, run], jobs)
