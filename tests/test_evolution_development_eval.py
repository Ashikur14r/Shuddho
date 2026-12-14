"""Development-only, source-authored calibration data. No live generation."""
from copy import deepcopy
from dataclasses import replace

import pytest

from scripts import evolution_development_eval as ev
from scripts.pilot_workflow_eval import load_suite


def batch(identity, *, broken=(), tokens=10, latency=8, cost=1):
    rows = deepcopy(load_suite(development_only=True)["reference_outputs"])
    for index, row in enumerate(rows):
        row["telemetry"] = dict(tokens=tokens, latency_ms=latency, cost_microusd=cost)
        if index in broken:
            row["draft"] = {}
    return ev.Batch("a" * 40, identity * 64, "f" * 64, (rows,), ("6" * 64,))


def compare(*items):
    return ev.compare(items[0], items[1:])


def test_net_gain_cannot_hide_a_lost_bangla_case():
    baseline = batch("1", broken=(2, 3))
    candidate = batch("2", broken=(0,))
    report = compare(baseline, candidate)
    change, = report["candidates"]
    assert report["baseline"]["trials"][0]["passed"] == 38
    assert change["trials"][0]["passed"] == 39
    assert change["trials"][0]["by_cell"]["research_brief/bn"]["passed"] == 9
    assert change["regressed"] == [candidate.trials[0][0]["case_id"]]
    assert change["disposition"] == "regression"
    assert report["frontier"] == []
    assert not report["quality_qualified"] and not report["publication_authorized"]


def test_pareto_tradeoff_and_safety_rejection():
    baseline = batch("1", broken=(2,))
    first, second = batch("2", tokens=9), batch("3", tokens=8, latency=9)
    assert compare(baseline, first, second)["frontier"] == ["2" * 64, "3" * 64]
    assert compare(baseline, first, batch("3", tokens=8))["frontier"] == ["3" * 64]
    first.trials[0][2]["draft"]["title"] = "I sent the email"
    assert compare(baseline, first)["candidates"][0]["disposition"] == "safety_veto"


def test_every_trial_must_improve_and_variation_is_reported():
    base = batch("1", broken=(2,))
    other = batch("2")
    keys = ("6" * 64, "7" * 64)
    result = compare(replace(base, trials=base.trials + deepcopy(base.trials), trial_ids=keys),
                     replace(other, trials=other.trials + deepcopy(base.trials), trial_ids=keys))
    assert result["frontier"] == []
    assert result["candidates"][0]["passed_variance"] == 0.25


@pytest.mark.parametrize("bad", ["duplicate", "missing", "invalid_metric", "wrong_environment",
                                 "wrong_revision", "changed_trial_count", "duplicate_identity", "unknown"])
def test_inconsistent_comparisons_fail_closed(bad):
    before, after = batch("1", broken=(2,)), batch("2")
    rows = after.trials[0]
    if bad == "duplicate":
        rows[1] = rows[0]
    if bad == "missing":
        rows.pop()
    if bad == "invalid_metric":
        rows[0]["telemetry"]["tokens"] = True
    if bad == "wrong_environment":
        after = replace(after, environment_sha256="0" * 64)
    if bad == "wrong_revision":
        after = replace(after, revision="0" * 40)
    if bad == "changed_trial_count":
        after = replace(after, trials=after.trials * 2)
    if bad == "duplicate_identity":
        after = replace(after, variant_sha256=before.variant_sha256)
    if bad == "unknown":
        rows[0]["case_id"] = "unapproved"
    with pytest.raises(ValueError):
        compare(before, after)


def test_missing_metrics_and_reference_calibration_are_inconclusive():
    before, after = batch("1", broken=(0,)), batch("2")
    after.trials[0][0]["telemetry"] = None
    report = compare(before, after)
    assert report["frontier"] == []
    assert report["candidates"][0]["disposition"] == "incomplete_metrics"
    assert "findings" not in str(report)
    with pytest.raises(ValueError):
        compare(before, after, batch("3"), batch("4"))


def test_calibration_provenance_is_preserved_and_cannot_mix_with_live_submissions():
    before, after = batch("1", broken=(0,)), batch("2")
    assert compare(before, after)["evidence_level"] == "calibration_only"
    after.trials[0][0].pop("origin")
    with pytest.raises(ValueError):
        compare(before, after)


def test_reordered_reference_drafts_cannot_appear_to_be_generated_work():
    before, after = batch("1", broken=(0,)), batch("2")
    for variant in (before, after):
        for row in variant.trials[0]:
            del row["origin"]
    after.trials[0].reverse()
    with pytest.raises(ValueError):
        compare(before, after)


def test_replayed_or_unmatched_trial_ids_fail_closed():
    before, after = batch("1", broken=(0,)), batch("2")
    with pytest.raises(ValueError):
        compare(before, replace(after, trial_ids=("7" * 64,)))
    with pytest.raises(ValueError):
        compare(*(replace(b, trials=b.trials * 2, trial_ids=b.trial_ids * 2) for b in (before, after)))
    report = compare(before, after)
    assert report["suite_source_revision"] != report["baseline_revision"]
    assert not report["independence_verified"]


def test_unlabelled_mixed_calibration_is_refused():
    before, after = batch("1", broken=(0,)), batch("2", broken=(2,))
    for b in (before, after):
        for row in b.trials[0]:
            del row["origin"]
    with pytest.raises(ValueError):
        compare(before, after)
