"""Exercise real Git and SQL. Only the existing unit-test Fly receipt is synthetic."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import subprocess

import pytest

pytest.importorskip("sqlalchemy")
from scripts import evolution_repair as repair
from scripts.evolution_fly_trial import run_trial
from scripts.evolution_review import observation, prepare
from services.coworker.errors import CoworkerError
from services.coworker.evolution_intake import EvolutionIntake, approval_digest
from tests.test_evolution_intake import sessions
from tests.test_evolution_repair import _synthetic_runner, trial_source


def git(repo, *args):
    return subprocess.check_output(["git", "-c", "user.name=Development", "-c",
                                    "user.email=fixture@example.invalid", *args], cwd=repo).decode().strip()


@pytest.fixture
def prepared(tmp_path, trial_source, sessions):
    repo = tmp_path / "source"
    repo.mkdir()
    case = "normalized_span"
    original = trial_source(case)
    target = repair.TARGETS[case]
    git(repo, "init", "-q")
    (repo / target.path).parent.mkdir(parents=True)
    (repo / target.path).write_bytes(original)
    git(repo, "add", target.path)
    git(repo, "commit", "-qm", "baseline")
    base = git(repo, "rev-parse", "HEAD")
    trial = run_trial(case, original, _synthetic_runner, active=lambda: True)
    intake = EvolutionIntake(sessions, enabled=True)
    event = observation(repo, base, trial)
    result = prepare(repository=repo, revision=base, owner="alice", intake=intake, report=trial,
                     approved_digest=approval_digest("alice", event))
    return repo, intake, result, trial


def remember(prepared):
    from scripts.evolution_cycle import record_outcome
    repo, intake, result, report = prepared
    return record_outcome(intake, "alice", result["experiment_id"], result["candidate_id"],
                          repository=repo, report=report)


def test_cycle_recovers_a_verified_attempt_after_restart_without_reauthorizing_it(prepared):
    from scripts.evolution_cycle import next_cycle
    repo, intake, result, report = prepared
    ids = ("alice", result["experiment_id"], result["candidate_id"])
    with pytest.raises(ValueError):
        next_cycle(intake, *ids, repository=repo, revision=result["head_sha"])
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(set(pool.map(lambda _: remember(prepared), range(8)))) == 1
    fresh = EvolutionIntake(intake.sessions, enabled=True)
    plan = next_cycle(fresh, *ids, repository=repo, revision=result["head_sha"])
    assert plan["action"] == "retest_existing" and plan["approval"] == "pending"
    assert plan["test"] == repair.TARGETS["normalized_span"].test_path
    assert plan["failure_counts"] == [3, 1, 0]
    assert plan["patch_sha256"] == result["patch_sha256"]
    assert plan["publication_authorized"] is False and "receipt" not in str(plan)
    assert fresh.get(*ids[:2])["state"] == "review_pending"
    assert next_cycle(fresh, *ids, repository=repo, revision=result["base_sha"])["action"] == "fresh_evidence_required"
    with pytest.raises(CoworkerError):
        next_cycle(fresh, "bob", *ids[1:], repository=repo, revision=result["head_sha"])
    with pytest.raises(ValueError):
        next_cycle(fresh, *ids, repository=repo, revision="main")
    intake.cancel(*ids[:2])
    with pytest.raises(ValueError):
        next_cycle(fresh, *ids, repository=repo, revision=result["head_sha"])


def test_changed_or_wrong_trial_cannot_seed_next_cycle(prepared):
    repo, intake, result, report = prepared
    original = remember(prepared)
    changed = deepcopy(report)
    changed["attempts"][1]["elapsed_ms"] += 1
    with pytest.raises(ValueError):
        remember((repo, intake, result, changed))
    with pytest.raises(ValueError):
        remember((repo, intake, {**result, "candidate_id": "other"}, report))
    assert remember(prepared) == original


def test_review_package_binds_real_local_commit_parent_bytes_and_regression(prepared):
    from scripts.evolution_cycle import review_package
    repo, intake, result, report = prepared
    args = dict(repository=repo, report=report, intake=intake, owner="alice", experiment_id=result["experiment_id"],
                candidate_id=result["candidate_id"], project_id="dev", repository_id=123, proposer_id="generator")
    package = review_package(**args)
    assert package.candidate.head_sha == result["head_sha"]
    assert package.candidate.patch_sha256 == result["patch_sha256"]
    assert len(package.candidate.changes) == 2
    assert package.candidate.changes[1].before_mode is None
    assert package.tree_sha == git(repo, "rev-parse", result["head_sha"] + "^{tree}")
    different = git(repo, "commit-tree", package.tree_sha, "-p", result["base_sha"], "-m", "changed")
    git(repo, "update-ref", "refs/heads/" + result["branch"], different)
    with pytest.raises(ValueError):
        review_package(**args)
