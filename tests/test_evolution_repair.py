"""The proposer emits inert source. Only the isolated Fly lane executes proposals."""
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from scripts import evolution_repair as repair

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def trial_source(monkeypatch):
    """Keep unit coverage after the real product modules advance past a reviewed pin.

    Only the test process can select these inert snippets. The qualification lane
    continues to check actual source bytes against the original hard pins.
    """
    snippets = {
        "normalized_span": (b"def span(start, end, mapped_start, mapped_end):\n"
                            b"    if end <= 0:\n        return mapped_start, mapped_start\n"
                            b"    else:\n        return mapped_start, mapped_end\n"),
        "failure_unclassified": (b'CATEGORIES = {\n'
                                 b'    "sandbox_runner_unavailable": "sandbox_or_worker_failure",\n}\n'),
    }

    snippets["worker_limits_unclassified"] = snippets["failure_unclassified"]
    snippets["worker_integrity_unclassified"] = snippets["failure_unclassified"]

    def source(case):
        target = repair.TARGETS[case]
        data = (ROOT / target.path).read_bytes()
        if sha256(data).hexdigest() == target.sha256:
            return data
        with pytest.raises(ValueError):
            repair.propose(case, data, target.first, previous=None)
        sample = snippets[case]
        monkeypatch.setattr(repair, "TARGETS", {
            **repair.TARGETS, case: replace(target, sha256=sha256(sample).hexdigest())})
        return sample

    return source


@pytest.mark.parametrize("case", ["normalized_span", "failure_unclassified", "worker_limits_unclassified", "worker_integrity_unclassified"])
def test_source_exact_separate_tests_and_bounded_repair(case, trial_source):
    content = trial_source(case)
    contract = repair.TARGETS[case]
    with pytest.raises(ValueError):
        repair.propose(case, content + b" ", contract.first, previous=None)
    with pytest.raises(ValueError):
        repair.propose(case, content, (), previous=None)
    one = repair.propose(case, content, contract.first, previous=None)
    assert one.source != content and one.test and one.patch
    assert one.patch.count(b"diff --git ") == 2
    assert contract.path.encode() in one.patch and contract.test_path.encode() in one.patch
    two = repair.propose(case, content, contract.remaining, previous=one)
    assert one.test == two.test and one.source != two.source
    assert two.attempt == 2 and two.patch_sha256 == sha256(two.patch).hexdigest()
    with pytest.raises(ValueError):
        repair.propose(case, content, contract.remaining, previous=two)
    with pytest.raises(ValueError):
        repair.propose(case, content, ("unknown",), previous=one)


def test_no_arbitrary_source_targets():
    for case in ("../scripts/evolution_fly_eval.py", "budget", "sandbox", "release"):
        with pytest.raises(ValueError):
            repair.propose(case, b"x", ("failure",), previous=None)


@pytest.mark.parametrize("case", ["normalized_span", "failure_unclassified", "worker_limits_unclassified", "worker_integrity_unclassified"])
def test_isolated_case_plan_and_cancellation(case):
    from scripts import evolution_fly_trial as trial
    from scripts.fly_stdio_profile import parse_stdio_plan, canonical_bytes, PROFILE
    target = repair.TARGETS[case]
    data = (ROOT / target.path).read_bytes()
    spec = trial.SUITES[case]
    plan = parse_stdio_plan(canonical_bytes({"version": 1, "profile": PROFILE,
        "cases": spec.cases, "entrypoint": "main.py"}), ["main.py", "fly-tests.json", target.path],
        "fly-tests.json", cpu_seconds=5)
    assert set(target.first) < {row["id"] for row in plan["cases"]}
    assert "expected_stdout" not in spec.driver
    with pytest.raises(InterruptedError):
        trial.run_trial(case, data, lambda *args: pytest.fail("Cancelled"), active=lambda: False)


def test_worker_error_does_not_trigger_a_repair_or_pass(trial_source):
    from scripts import evolution_fly_trial as trial
    source = trial_source("normalized_span")
    calls = []

    def unavailable(*args, **kwargs):
        calls.append(args[0])
        raise RuntimeError("worker unavailable")

    with pytest.raises(RuntimeError, match="worker unavailable"):
        trial.run_trial("normalized_span", source, unavailable, active=lambda: True)
    assert len(calls) == 1


def test_unchanged_or_forged_reports_are_not_promotable():
    from scripts import evolution_fly_trial as trial
    source = (ROOT / repair.TARGETS["normalized_span"].path).read_bytes()
    for report in ({"outcome": "already_passing"}, {"outcome": "functional_improvement", "attempts": []}):
        with pytest.raises(ValueError):
            trial.verified_proposal("normalized_span", source, report)


def test_drift_does_not_execute_or_select_an_unapproved_blob():
    from scripts import evolution_fly_trial as trial
    result = trial.run_trial("normalized_span", b"changed", lambda *a, **kw: pytest.fail("executed"),
                             active=lambda: True)
    assert result["outcome"] == "source_drift" and result["publication_authorized"] is False
    with pytest.raises(ValueError):
        trial.verified_proposal("normalized_span", b"changed", result)


def _synthetic_runner(name, driver, cases, *, extra_files):
    # Controlled validator unit tests only. No claim of process isolation.
    from scripts import evolution_fly_trial as trial
    from scripts import fly_stdio_profile as stdio
    case, step = name.split("-")
    target = repair.TARGETS[case]
    failed = {"base": target.first, "1": target.remaining, "2": ()}[step]
    plan, files, snapshot = trial._plan(trial.SUITES[case], extra_files["target.py"])
    rows = []
    for item in cases:
        ok = item["id"] not in failed
        body = item["expected_stdout"].encode() if ok else b"wrong"
        rows.append({"id": item["id"], "passed": ok, "exit_code": 0, "elapsed_ms": 1,
                     "stdout_sha256": sha256(body).hexdigest(), "stdout_bytes": len(body),
                     "stderr_sha256": sha256(b"").hexdigest(), "stderr_bytes": 0})
    receipt = {"version": 2, "profile": stdio.PROFILE, "tests_run": 5, "declared_cases": 5,
               "attempt": 1, "cases": rows, "errors": 0, "skipped": 0, "failures": len(failed),
               "outcome": "failed" if failed else "passed", "snapshot_sha256": snapshot,
               **{key: plan[key] for key in ("case_manifest_path", "case_manifest_sha256", "plan_sha256", "entrypoint")}}
    return {"execution_id": name, "cleanup": "verified", "attempt": 1,
            "snapshot": {"sha256": snapshot, "files": files},
            "completion": {"executor_contract": stdio.EXECUTOR_CONTRACT, "repository_test": receipt,
                           "exit_code": int(bool(failed)), "elapsed_ms": 6, "sandbox_destroyed": True,
                           "network_isolated": True, "filesystem_isolated": True, "environment_sanitized": True}}


@pytest.mark.parametrize("case", ["normalized_span", "failure_unclassified", "worker_limits_unclassified", "worker_integrity_unclassified"])
def test_review_recomputes_receipts_and_rejects_tampering(case, trial_source):
    from copy import deepcopy
    from scripts import evolution_fly_trial as trial
    data = trial_source(case)
    target = repair.TARGETS[case]
    report = trial.run_trial(case, data, _synthetic_runner, active=lambda: True)
    assert trial.verified_proposal(case, data, report).attempt == 2
    for field, value in (("scope", "production"), ("publication_authorized", True)):
        with pytest.raises(ValueError):
            trial.verified_proposal(case, data, {**report, field: value})
    for field, value in (("patch_sha256", "a" * 64), ("isolation", {}), ("snapshot_sha256", "b" * 64)):
        changed = deepcopy(report)
        changed["attempts"][0][field] = value
        with pytest.raises(ValueError):
            trial.verified_proposal(case, data, changed)


@pytest.mark.parametrize("case", ["normalized_span", "worker_limits_unclassified", "worker_integrity_unclassified"])
def test_review_branch_is_exact_resumable_and_owner_scoped(tmp_path, trial_source, case):
    import subprocess
    pytest.importorskip("sqlalchemy")
    from scripts import evolution_fly_trial as trial
    from scripts import evolution_review as review
    from services.coworker.database import session_factory
    from services.coworker.models import Account
    from services.coworker.evolution_intake import EvolutionExperiment, EvolutionIntake, approval_digest
    from services.coworker.errors import CoworkerError

    data = trial_source(case)
    target = repair.TARGETS[case]
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo).decode().strip()

    git("init", "-q")
    (repo / target.path).parent.mkdir(parents=True)
    (repo / target.path).write_bytes(data)
    git("add", target.path)
    git("-c", "user.email=dev@example.invalid", "-c", "user.name=Test", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    sessions = session_factory(f"sqlite:///{tmp_path / 'experiment.db'}")
    Account.__table__.create(sessions.kw["bind"])
    EvolutionExperiment.__table__.create(sessions.kw["bind"])
    with sessions.begin() as db:
        db.add(Account(id="alice", issuer="test", subject="alice"))
    intake = EvolutionIntake(sessions, enabled=True)
    report = trial.run_trial(case, data, _synthetic_runner, active=lambda: True)
    signal = review.observation(repo, base, report)
    args = dict(repository=repo, revision=base, owner="alice", intake=intake, report=report,
                approved_digest=approval_digest("alice", signal))
    with pytest.raises(CoworkerError):
        review.prepare(**{**args, "owner": "bob"})
    with pytest.raises(ValueError):
        review.prepare(**{**args, "revision": "main"})
    with pytest.raises(ValueError):
        review.prepare(**{**args, "report": {**report, "scope": "production"}})
    with pytest.raises(InterruptedError):
        review.prepare(**args, active=lambda: False)
    from copy import deepcopy
    mutable = deepcopy(report)
    checks = 0

    def active():
        nonlocal checks
        checks += 1
        if checks == 2:
            mutable["attempts"][0]["patch_sha256"] = "c" * 64
        return True

    result = review.prepare(**{**args, "report": mutable}, active=active)
    assert result == review.prepare(**args)
    assert result["state"] == "review_pending"
    assert git("rev-parse", "HEAD") == base and git("status", "--porcelain") == ""
    assert git("rev-parse", result["branch"] + "^") == base
    assert set(git("diff", "--name-only", base, result["head_sha"]).splitlines()) == {target.path, target.test_path}
    assert len(git("worktree", "list").splitlines()) == 1
    experiment = intake.get("alice", result["experiment_id"])
    assert [c["state"] for c in experiment["candidates"]] == ["repairing", "review_pending"]
    other = git("-c", "user.email=other@example.invalid", "-c", "user.name=Other", "commit-tree",
                git("rev-parse", result["head_sha"] + "^{tree}"), "-p", base, "-m", "unreviewed")
    git("update-ref", "refs/heads/" + result["branch"], other)
    with pytest.raises(ValueError):
        review.prepare(**args)
    git("update-ref", "-d", "refs/heads/" + result["branch"])
    assert review.prepare(**args) == result
    git("update-ref", "refs/heads/" + result["branch"], base)
    with pytest.raises(ValueError):
        review.prepare(**args)
    # A sparse development checkout need not fetch unrelated private source.
    missing = "b" * 40
    git("update-index", "--add", "--cacheinfo", "100644", missing, "unrelated.txt")
    partial = git("-c", "user.email=test@example.invalid", "-c", "user.name=Test",
                  "commit-tree", git("write-tree", "--missing-ok"), "-p", base, "-m", "partial")
    git("read-tree", base)
    partial_signal = review.observation(repo, partial, report)
    sparse = review.prepare(**{**args, "revision": partial,
                               "approved_digest": approval_digest("alice", partial_signal)})
    assert git("rev-parse", sparse["branch"] + ":unrelated.txt") == missing
    intake.cancel("alice", result["experiment_id"])
    with pytest.raises(CoworkerError):
        review.prepare(**args)
    sessions.kw["bind"].dispose()


def test_worker_limit_trial_is_inert_after_the_source_changes(trial_source):
    from scripts import evolution_fly_trial as trial
    case = "worker_limits_unclassified"
    original = trial_source(case)
    target = repair.TARGETS[case]
    assert target.path == "services/coworker/evolution_diagnosis.py"
    assert target.test_path == "tests/test_evolution_worker_output_limits.py"
    assert target.first == ("sandbox_output_limit", "sandbox_artifact_limit")
    assert target.remaining == ("sandbox_artifact_limit",)
    first = repair.propose(case, original, target.first, previous=None)
    final = repair.propose(case, original, target.remaining, previous=first)
    assert first.test == final.test and b"sandbox_artifact_limit" in first.test
    assert b"sandbox_output_limit" in first.source and b"sandbox_artifact_limit" not in first.source
    for code in target.first:
        assert final.source.count(code.encode()) == 1
    for changed in (original + b" ", final.source):
        result = trial.run_trial(case, changed, lambda *a, **kw: pytest.fail("unapproved execution"),
                                 active=lambda: True)
        assert result["outcome"] == "source_drift" and result["publication_authorized"] is False
