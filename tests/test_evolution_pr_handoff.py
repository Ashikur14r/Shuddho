"""Synthetic trusted-host readbacks; no GitHub credentials or mutations."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest


NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)
BASE = "a" * 40
HEAD = "b" * 40
PATH = "apps/web-editor/src/lib/suggestionAdapter.ts"
TEST = "apps/web-editor/src/lib/suggestionAdapter.test.ts"


def candidate():
    from scripts.evolution_pr_handoff import Candidate, FileChange

    return Candidate("owner", "project", "experiment", "candidate", 123, "main", BASE, HEAD,
                     "c" * 64, "d" * 64, "proposer",
                     (FileChange(PATH, "e" * 64, "f" * 64), FileChange(TEST, None, "1" * 64, before_mode=None)))


def review(c):
    from scripts.evolution_pr_handoff import Review, candidate_sha256

    return Review("reviewer", candidate_sha256(c), "approve", NOW + timedelta(minutes=10))


def handoff(c=None, *, r=None, observed=None, allowed=(PATH, TEST)):
    from scripts.evolution_pr_handoff import prepare_handoff

    c = c or candidate()
    return prepare_handoff(c, review(c) if r is None else r, permitted_paths=allowed,
                           observed_changes=c.changes if observed is None else observed,
                           observed_parent_sha=BASE, now=NOW)


def pr(h, **changes):
    from scripts.evolution_pr_handoff import PullRequest

    return replace(PullRequest(42, 123, 123, "main", h.branch, HEAD, "open", True, False), **changes)


def reconcile(h, prs=(), **changes):
    from scripts.evolution_pr_handoff import reconcile_draft

    inputs = dict(base_sha=BASE, branch_sha=HEAD, pull_requests=prs, uncertain_submission=False)
    inputs.update(changes)
    return reconcile_draft(h, **inputs)


def test_reuses_exact_existing_draft_with_stable_identity():
    h = handoff()
    assert h == handoff()
    assert h.branch.startswith("evolution/review-")
    assert h.branch != handoff(replace(candidate(), experiment_id="other")).branch
    assert h.branch == handoff(replace(candidate(), patch_sha256="9" * 64)).branch
    assert h.candidate_sha256 != handoff(replace(candidate(), patch_sha256="9" * 64)).candidate_sha256
    assert reconcile(h, (pr(h),)).status == "existing_draft"
    assert reconcile(h, (pr(h),)).pull_request_number == 42
    assert reconcile(h, (pr(h),)) == reconcile(h, (pr(h),), uncertain_submission=True)
    assert reconcile(h).status == "draft_absent"


@pytest.mark.parametrize("field,value", [("head_sha", "9" * 40), ("base_sha", "9" * 40),
    ("patch_sha256", "9" * 64), ("evaluation_sha256", "9" * 64), ("repository_id", 124),
    ("owner_id", "different"), ("project_id", "different")])
def test_changed_candidate_requires_new_review(field, value):
    c = candidate()
    with pytest.raises(ValueError):
        handoff(replace(c, **{field: value}), r=review(c))


@pytest.mark.parametrize("field,value", [("reviewer_id", "proposer"), ("reviewer_id", "Proposer"), ("decision", "reject"),
    ("expires_at", NOW), ("expires_at", NOW.replace(tzinfo=None)), ("candidate_sha256", "0" * 64)])
def test_review_must_be_independent_current_and_exact(field, value):
    c = candidate()
    with pytest.raises(ValueError):
        handoff(c, r=replace(review(c), **{field: value}))


def test_rejects_changed_inventory_and_unapproved_paths():
    c = candidate()
    with pytest.raises(ValueError):
        handoff(c, observed=(c.changes[0],))
    with pytest.raises(ValueError):
        handoff(c, observed=(replace(c.changes[0], after_sha256="9" * 64), c.changes[1]))
    with pytest.raises(ValueError):
        handoff(c, allowed=(PATH,))
    with pytest.raises(ValueError):
        handoff(c, observed=(c.changes[0], c.changes[0], c.changes[1]))
    assert handoff(c, observed=tuple(reversed(c.changes))) == handoff(c)


@pytest.mark.parametrize("path", ["../main.py", "/main.py", ".git/config", "a\\b", "a//b", "a/./b"])
def test_rejects_unsafe_paths_even_if_listed(path):
    c = candidate()
    altered = replace(c, changes=(replace(c.changes[0], path=path), c.changes[1]))
    with pytest.raises(ValueError):
        handoff(altered, allowed=(path, TEST))


def test_refuses_deletion_noop_and_wrong_parent():
    from scripts.evolution_pr_handoff import prepare_handoff
    c = candidate()
    for change in (replace(c.changes[0], after_sha256=None),
                   replace(c.changes[0], after_sha256=c.changes[0].before_sha256)):
        with pytest.raises(ValueError):
            handoff(replace(c, changes=(change,)))
    with pytest.raises(ValueError):
        prepare_handoff(c, review(c), permitted_paths=(PATH, TEST), observed_changes=c.changes,
                        observed_parent_sha="9" * 40, now=NOW)


@pytest.mark.parametrize("changes,status", [({"base_sha": "9" * 40}, "base_drift"),
    ({"branch_sha": "9" * 40}, "head_drift"), ({"branch_sha": None}, "branch_missing"),
    ({"pull_requests": None}, "reconcile_required"), ({"uncertain_submission": True}, "reconcile_required")])
def test_unknown_or_changed_provider_state_never_reports_absent(changes, status):
    assert reconcile(handoff(), **changes).status == status


@pytest.mark.parametrize("changes", [{"head_sha": "9" * 40}, {"head_repository_id": 124},
    {"base_repository_id": 124}, {"base_ref": "other"}, {"head_ref": "other"}, {"number": True},
    {"draft": False}, {"state": "closed"}, {"merged": True}])
def test_different_or_finalized_pr_is_not_reused_or_reopened(changes):
    h = handoff()
    result = reconcile(h, (pr(h, **changes),))
    assert result.status == "pr_conflict"
    assert result.pull_request_number is None


def test_multiple_prs_require_reconciliation():
    h = handoff()
    assert reconcile(h, (pr(h), pr(h, number=43))).status == "pr_conflict"


def test_rejects_nonregular_file_and_mode_drift():
    c = candidate()
    for mode in ("120000", "160000", "100755"):
        with pytest.raises(ValueError):
            handoff(c, observed=(replace(c.changes[0], after_mode=mode), c.changes[1]))
        with pytest.raises(ValueError):
            handoff(replace(c, changes=(replace(c.changes[0], after_mode=mode), c.changes[1])))


def test_missing_base_is_unknown_and_invalid_submission_flag_is_rejected():
    h = handoff()
    assert reconcile(h, base_sha=None).status == "reconcile_required"
    with pytest.raises(ValueError):
        reconcile(h, uncertain_submission=1)
