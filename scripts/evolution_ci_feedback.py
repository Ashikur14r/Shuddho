"""Read-only, one-shot CI observation for an already published Evolution draft.

Only an authorized trusted host may call this with a stored Handoff and a
separate read credential. This is not an authorization, evaluation or release
interface. Never expose the credential or register this as a candidate tool.
A later correction requires fresh independent evaluation and authorization.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import urlencode

from scripts.evolution_pr_handoff import Handoff, candidate_sha256
from scripts.independent_review_gate import ReviewGateError, _get_json
from scripts.pr_ci_reuse import SHA, response_items, select_ci_run, tested_jobs
from scripts.pr_ci_scope import JOBS_BY_SCOPE, TEST_JOBS, classify_paths, required_test_jobs


@dataclass(frozen=True)
class CIObservation:
    status: str
    candidate_sha256: str
    pull_request_number: int
    merge_sha: str | None
    run_id: int | None = None
    run_attempt: int | None = None
    workflow_conclusion: str | None = None
    failed_jobs: tuple[str, ...] = ()
    correction_authorized: bool = False
    release_authorized: bool = False


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ReviewGateError(message)


def _repo(value, repository, repository_id):
    return (type(value) is dict and type(value.get("id")) is int
            and value["id"] == repository_id and type(value.get("full_name")) is str
            and value["full_name"].casefold() == repository.casefold())


def _pr_merge(value, handoff, repository, number):
    c = handoff.candidate
    _require(type(value) is dict and type(value.get("number")) is int and value["number"] == number
             and value.get("state") == "open" and value.get("draft") is True
             and value.get("merged") is False, "Expected the original open draft PR.")
    for key, ref, sha in (("base", c.base_ref, c.base_sha), ("head", handoff.branch, c.head_sha)):
        side = value.get(key)
        _require(type(side) is dict and _repo(side.get("repo"), repository, c.repository_id)
                 and side.get("ref") == ref and side.get("sha") == sha,
                 "Draft repository, branch or reviewed revision changed.")
    merge = value.get("merge_commit_sha")
    _require(merge is None or (type(merge) is str and SHA.fullmatch(merge)), "Invalid test merge SHA.")
    mergeable = value.get("mergeable")
    _require(mergeable is None or mergeable is True, "Draft merge identity is unavailable or conflicted.")
    return merge if mergeable is True else None


def _run(value, handoff, repository, number, merge):
    items = response_items(value, "workflow_runs")
    ids = [item.get("id") for item in items]
    _require(len(ids) <= 100 and all(type(i) is int and i > 0 for i in ids)
             and len(set(ids)) == len(ids), "Invalid or duplicate CI run identity.")
    c = handoff.candidate
    run = select_ci_run(value, number, c.head_sha, merge)
    if run is not None:
        _require(_repo(run.get("repository"), repository, c.repository_id)
                 and _repo(run.get("head_repository"), repository, c.repository_id)
                 and run.get("head_branch") == handoff.branch, "CI run repository or branch changed.")
        _require(run.get("status") in {"queued", "in_progress", "requested", "waiting", "pending", "completed"},
                 "Unknown CI run state.")
    return run


def _technical_result(payload, handoff, run):
    jobs = response_items(payload, "jobs")
    seen = set()
    technical = {}
    for job in jobs:
        job_id = job.get("id")
        _require(type(job_id) is int and job_id > 0 and job_id not in seen
                 and type(job.get("run_id")) is int and job["run_id"] == run["id"]
                 and type(job.get("run_attempt")) is int and job["run_attempt"] == run["run_attempt"]
                 and job.get("head_sha") == handoff.candidate.head_sha
                 and job.get("status") == "completed" and type(job.get("name")) is str,
                 "CI job is incomplete, duplicated or belongs to another attempt.")
        seen.add(job_id)
        name = job["name"]
        if name in TEST_JOBS:
            _require(name not in technical, "Duplicate technical CI job.")
            technical[name] = job.get("conclusion")
    _require(len(jobs) <= 100, "CI job results exceed bounded read limit.")
    try:
        required = required_test_jobs(jobs)
    except ValueError as exc:
        raise ReviewGateError(str(exc)) from exc
    expected = JOBS_BY_SCOPE[classify_paths([change.path for change in handoff.candidate.changes])]
    _require(set(expected) <= set(required) <= technical.keys(), "Missing or narrowed technical CI scope.")
    failed = tuple(name for name in TEST_JOBS if technical.get(name) == "failure")
    if run["conclusion"] == "success":
        _require(tested_jobs(payload, complete=True), "Incomplete technical CI evidence.")
        return "technical_passed", ()
    if failed:
        return "technical_failed", failed
    # A failed workflow can still have passing technical jobs (e.g. review or
    # governance). Never turn those failures into a product correction signal.
    try:
        passed = tested_jobs(payload, complete=True)
    except ReviewGateError:
        return "inconclusive", ()
    return ("technical_passed" if passed else "inconclusive"), ()


def observe_draft_ci(handoff: Handoff, *, repository: str, number: int, token: str,
                     enabled: bool = False) -> CIObservation:
    """Observe once, including rereads; never poll indefinitely or mutate GitHub.

    The caller must supply an authorized stored handoff, not model input. The
    review may have expired since publication; this is observation only. A
    bounded GET failure or stale snapshot fails closed and can be read again.
    """
    _require(enabled is True and type(handoff) is Handoff and type(number) is int and number > 0
             and type(repository) is str and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
             and all(part not in {".", ".."} for part in repository.split("/"))
             and type(token) is str and bool(token), "CI observation is disabled or its inputs are invalid.")
    try:
        digest = candidate_sha256(handoff.candidate)
    except ValueError as exc:
        raise ReviewGateError("Invalid stored candidate.") from exc
    _require(digest == handoff.candidate_sha256 and type(handoff.branch) is str
             and re.fullmatch(r"evolution/review-[0-9a-f]{64}", handoff.branch), "Invalid stored handoff.")
    root = f"https://api.github.com/repos/{repository}"
    pr_url = f"{root}/pulls/{number}"
    merge = _pr_merge(_get_json(pr_url, token), handoff, repository, number)
    status, failed, run = "pending", (), None
    if merge is not None:
        query = urlencode({"event": "pull_request", "head_sha": handoff.candidate.head_sha, "per_page": 100})
        run_url = f"{root}/actions/workflows/ci.yml/runs?{query}"
        run = _run(_get_json(run_url, token), handoff, repository, number, merge)
        if run is not None and run["status"] == "completed":
            if run.get("conclusion") in {"success", "failure"}:
                jobs_url = f"{root}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100"
                status, failed = _technical_result(_get_json(jobs_url, token), handoff, run)
            else:
                status = "inconclusive"
        _require(_run(_get_json(run_url, token), handoff, repository, number, merge) == run,
                 "CI evidence changed during observation.")
    _require(_pr_merge(_get_json(pr_url, token), handoff, repository, number) == merge,
             "Draft test merge changed during observation.")
    return CIObservation(status, digest, number, merge, run["id"] if run else None,
                         run["run_attempt"] if run else None, run.get("conclusion") if run else None, failed)
