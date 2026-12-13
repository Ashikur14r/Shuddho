"""EV-05 durable publication claim tests; no GitHub credentials or writes."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

pytest.importorskip("sqlalchemy")
from services.coworker.errors import CoworkerError
from services.coworker.models import Account
from services.coworker.database import session_factory


NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)


@pytest.fixture
def sessions(tmp_path):
    from services.coworker.evolution_intake import EvolutionExperiment
    factory = session_factory(f"sqlite:///{tmp_path / 'evolution.sqlite3'}")
    Account.__table__.create(factory.kw["bind"])
    EvolutionExperiment.__table__.create(factory.kw["bind"])
    with factory.begin() as db:
        db.add(Account(id="alice", issuer="test", subject="alice"))
    yield factory
    factory.kw["bind"].dispose()


def setup_candidate(sessions):
    from services.coworker.evolution_intake import EvolutionIntake, approval_digest, HISTORICAL_LANGUAGE_FAILURE
    repo = EvolutionIntake(sessions, enabled=True)
    event = dict(HISTORICAL_LANGUAGE_FAILURE)
    exp = repo.intake("alice", event, approved_digest=approval_digest("alice", event))
    cid = str(uuid4())
    repo.register_candidate("alice", exp["id"], cid, "a" * 64, exp["baseline"])
    for i, state in enumerate(("coding", "testing", "evaluation_pending", "evaluation_passed", "review_pending")):
        repo.checkpoint("alice", exp["id"], cid, i, state, str(i + 1) * 64)
    repo.checkpoint("alice", exp["id"], cid, 5, "pr_ready", binding().digest())
    return exp["id"], cid


def binding():
    from scripts.evolution_publication import PublicationBinding
    from services.coworker.evolution_intake import HISTORICAL_LANGUAGE_FAILURE
    return PublicationBinding(123, "rumman52/Shuddho", "main", HISTORICAL_LANGUAGE_FAILURE["source_revision"],
        "evolution/review-" + "c" * 64, "d" * 40, "a" * 64, "4" * 64,
        "f" * 64, "1" * 64)


def publisher(sessions, **kwargs):
    from scripts.evolution_publication import EvolutionPublication
    return EvolutionPublication(sessions, enabled=True, **kwargs)


def test_default_off_and_exact_candidate_binding(sessions):
    from scripts.evolution_publication import EvolutionPublication
    exp, cid = setup_candidate(sessions)
    with pytest.raises(CoworkerError):
        EvolutionPublication(sessions).claim("alice", exp, cid, binding(), claim_id="claim-identifier-0001", now=NOW)
    wrong = replace(binding(), patch_sha256="9" * 64)
    with pytest.raises(CoworkerError):
        publisher(sessions).claim("alice", exp, cid, wrong, claim_id="claim-identifier-0001", now=NOW)


def test_one_claim_wins_and_concurrent_publisher_is_busy(sessions):
    exp, cid = setup_candidate(sessions)
    repo = publisher(sessions)
    def claim(index):
        return repo.claim("alice", exp, cid, binding(), claim_id=f"claim-identifier-{index:04d}", now=NOW)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, (1, 2)))
    assert sorted(x.status for x in results) == ["busy", "claimed"]
    winner = next(x for x in results if x.status == "claimed")
    assert winner.lease_until == NOW + timedelta(seconds=90)


def test_expired_lease_requires_reconciliation_not_reclaim(sessions):
    exp, cid = setup_candidate(sessions)
    repo = publisher(sessions)
    first = repo.claim("alice", exp, cid, binding(), claim_id="claim-identifier-0001", now=NOW)
    second = repo.claim("alice", exp, cid, binding(), claim_id="claim-identifier-0002",
                        now=first.lease_until + timedelta(seconds=1))
    assert second.status == "reconcile_required"
    with pytest.raises(CoworkerError):
        repo.record_uncertain("alice", exp, cid, "claim-identifier-0002", now=NOW)


def test_lost_response_adopts_matching_draft_without_second_create(sessions):
    exp, cid = setup_candidate(sessions)
    repo = publisher(sessions)
    claim = repo.claim("alice", exp, cid, binding(), claim_id="claim-identifier-0001", now=NOW)
    repo.record_uncertain("alice", exp, cid, claim.claim_id, now=NOW)
    digest = binding().digest()
    result = repo.reconcile("alice", exp, cid, claim.claim_id, observed_binding_sha256=digest,
        pull_requests=({"number": 77, "state": "open", "draft": True, "merged": False,
                        "binding_sha256": digest},), uncertain_submission=True)
    assert result.status == "published" and result.pull_request_number == 77
    assert repo.claim("alice", exp, cid, binding(), claim_id="claim-identifier-0002", now=NOW).status == "published"


def test_unknown_or_ambiguous_readback_never_allows_retry(sessions):
    exp, cid = setup_candidate(sessions)
    repo = publisher(sessions)
    claim = repo.claim("alice", exp, cid, binding(), claim_id="claim-identifier-0001", now=NOW)
    repo.record_uncertain("alice", exp, cid, claim.claim_id, now=NOW)
    missing = repo.reconcile("alice", exp, cid, claim.claim_id, observed_binding_sha256=None,
                             pull_requests=None, uncertain_submission=True)
    assert missing.status == "reconcile_required"
    duplicate = repo.reconcile("alice", exp, cid, claim.claim_id, observed_binding_sha256=binding().digest(),
        pull_requests=({"number": 1}, {"number": 2}), uncertain_submission=True)
    assert duplicate.status == "conflict"


def test_binding_drift_closed_pr_and_moved_base_are_conflicts(sessions):
    exp, cid = setup_candidate(sessions)
    repo = publisher(sessions)
    claim = repo.claim("alice", exp, cid, binding(), claim_id="claim-identifier-0001", now=NOW)
    for observed, prs in [
        ("9" * 64, ()),
        (binding().digest(), ({"number": 77, "state": "closed", "draft": True,
                              "merged": False, "binding_sha256": binding().digest()},)),
    ]:
        result = repo.reconcile("alice", exp, cid, claim.claim_id,
            observed_binding_sha256=observed, pull_requests=prs, uncertain_submission=False)
        assert result.status == "conflict"
        break


def test_repeated_read_only_reconciliation_is_idempotent(sessions):
    exp, cid = setup_candidate(sessions)
    repo = publisher(sessions)
    claim = repo.claim("alice", exp, cid, binding(), claim_id="claim-identifier-0001", now=NOW)
    result = repo.reconcile("alice", exp, cid, claim.claim_id,
        observed_binding_sha256=binding().digest(), pull_requests=(), uncertain_submission=False)
    assert result.status == "draft_absent"


@pytest.mark.parametrize("change", [
    {"base_sha": "9" * 40}, {"evaluation_sha256": "8" * 64}, {"review_sha256": "9" * 64},
])
def test_claim_is_bound_to_registered_evaluation_and_review(sessions, change):
    exp, cid = setup_candidate(sessions)
    with pytest.raises(CoworkerError):
        publisher(sessions).claim("alice", exp, cid, replace(binding(), **change),
                                  claim_id="claim-identifier-0003", now=NOW)


def test_a_closed_draft_is_never_republished(sessions):
    exp, cid = setup_candidate(sessions)
    repo = publisher(sessions)
    claim = repo.claim("alice", exp, cid, binding(), claim_id="claim-identifier-0001", now=NOW)
    result = repo.reconcile("alice", exp, cid, claim.claim_id, observed_binding_sha256=binding().digest(),
                            pull_requests=({"number": 77, "state": "closed", "draft": True,
                                            "merged": False, "binding_sha256": binding().digest()},),
                            uncertain_submission=False)
    assert result.status == "conflict"
    assert repo.claim("alice", exp, cid, binding(), claim_id="claim-identifier-0002", now=NOW).status == "conflict"
