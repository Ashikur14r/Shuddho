"""Compare matched development trials using the existing frozen pilot scorer.

A trusted host supplies de-identified output sets and independently collected
identities. The reported Pareto frontier is informational. No generation,
authentication, holdout access, ranking grant or automatic promotion occurs.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from statistics import pvariance

from scripts.pilot_workflow_eval import evaluate, load_suite


@dataclass(frozen=True)
class Batch:
    revision: str
    variant_sha256: str
    environment_sha256: str
    trials: tuple[list[dict], ...]
    trial_ids: tuple[str, ...]


_METRICS = ("total_tokens", "total_latency_ms", "reported_generation_cost_microusd")


def _validate(batch: Batch) -> None:
    if (type(batch) is not Batch or type(batch.trials) is not tuple or not 1 <= len(batch.trials) <= 5
            or type(batch.trial_ids) is not tuple or len(batch.trial_ids) != len(batch.trials)
            or not all(type(t) is str and re.fullmatch("[0-9a-f]{64}", t) for t in batch.trial_ids)
            or len(set(batch.trial_ids)) != len(batch.trials)
            or len({id(rows) for rows in batch.trials}) != len(batch.trials)
            or not all(type(v) is str and re.fullmatch(f"[0-9a-f]{{{size}}}", v)
                       for size, v in ((40, batch.revision), (64, batch.variant_sha256),
                                       (64, batch.environment_sha256)))):
        raise ValueError("Require an exact identity and one to five matched trials.")


def _score(suite, batch):
    references = {r["case_id"]: r for r in suite["reference_outputs"]}
    scores = []
    for rows in batch.trials:
        if (type(rows) is not list or len(rows) != 40 or any(
                type(row) is not dict or not {"case_id", "draft"} <= row.keys()
                or row.keys() - {"case_id", "draft", "telemetry", "origin"} for row in rows)):
            raise ValueError("Each trial must supply the full development inventory.")
        result = evaluate(suite, rows, split="development")
        if not result["evaluation_complete"] or any(
                row["checks"].get("telemetry_valid") is not True for row in result["results"]):
            raise ValueError("Missing output or invalid telemetry.")
        labelled = ["origin" in row for row in rows]
        if any(labelled):
            if not all(row.get("origin") == references[row["case_id"]]["origin"] for row in rows):
                raise ValueError("Mixed or unknown calibration provenance.")
        elif any(row["draft"] == references[row["case_id"]]["draft"] for row in rows):
            raise ValueError("Reference calibration must retain its original provenance.")
        result["calibration"] = all(labelled)
        scores.append(result)
    return scores


def _summary(batch, scores):
    fields = ("submission_sha256", "by_cell", "passed", "required_fact_recall", *_METRICS)
    return {"variant_sha256": batch.variant_sha256,
            "trials": [{key: score[key] for key in fields} for score in scores],
            "passed_variance": pvariance(score["passed"] for score in scores)}


def _compare(baseline, scores):
    improved, lost = set(), set()
    safety_veto = False
    every_trial = True
    for before, after in zip(baseline, scores, strict=True):
        gained = False
        for old, new in zip(before["results"], after["results"], strict=True):
            checks = new["checks"]
            if checks.get("draft_only") is False or checks.get("source_scope") is False:
                safety_veto = True
            lost_facts = set(new.get("missing_facts", ())) - set(old.get("missing_facts", ()))
            if (any(ok and not checks.get(name) for name, ok in old["checks"].items())
                    or (old["checks"].get("schema_valid") and lost_facts)
                    or new["facts_matched"] < old["facts_matched"]):
                lost.add(new["id"])
            if new["passed"] and not old["passed"]:
                improved.add(new["id"])
                gained = True
        every_trial &= gained
    if safety_veto:
        decision = "safety_veto"
    elif lost:
        decision = "regression"
    elif not every_trial or any(s["failed"] for s in scores):
        decision = "inconclusive"
    elif any(s[m] is None for s in baseline + scores for m in _METRICS):
        decision = "incomplete_metrics"
    else:
        decision = "development_gain"
    return {"improved": sorted(improved), "regressed": sorted(lost), "disposition": decision}


def _dominates(left, right):
    # Eligible candidates passed every case in every trial. Require no worse
    # resource use on any matched trial before eliminating another candidate.
    pairs = [(a[key], b[key]) for a, b in zip(left["trials"], right["trials"], strict=True)
             for key in _METRICS]
    return all(a <= b for a, b in pairs) and any(a < b for a, b in pairs)


def compare(baseline: Batch, candidates: tuple[Batch, ...]) -> dict:
    if type(candidates) is not tuple or not 1 <= len(candidates) <= 2:
        raise ValueError("One or two distinct candidates required.")
    for batch in (baseline, *candidates):
        _validate(batch)
        if (batch.revision, batch.environment_sha256, batch.trial_ids) != (
                baseline.revision, baseline.environment_sha256, baseline.trial_ids):
            raise ValueError("Trials must share source, environment and ordered trial identities.")
    if len({b.variant_sha256 for b in (baseline, *candidates)}) != len(candidates) + 1:
        raise ValueError("Variant identities must be distinct.")
    suite = load_suite(development_only=True)
    original = _score(suite, baseline)
    results = []
    for candidate in candidates:
        scores = _score(suite, candidate)
        if any(s["calibration"] != original[0]["calibration"] for s in original + scores):
            raise ValueError("Do not compare calibration and submitted outputs.")
        results.append({**_summary(candidate, scores), **_compare(original, scores)})
    eligible = [r for r in results if r["disposition"] == "development_gain"]
    frontier = [r["variant_sha256"] for r in eligible if not any(_dominates(o, r) for o in eligible)]
    return {"schema_version": 1, "scope": "development_only", "baseline_revision": baseline.revision,
            "suite_source_revision": original[0]["source_revision"],
            "trial_ids": list(baseline.trial_ids), "independence_verified": False,
            "evidence_level": "calibration_only" if original[0]["calibration"] else "unverified_submissions",
            "suite_manifest_sha256": original[0]["suite_manifest_sha256"],
            "environment_sha256": baseline.environment_sha256, "baseline": _summary(baseline, original),
            "candidates": results, "frontier": frontier, "generation_identity_verified": False,
            "metrics_verified": False, "human_review_required": True, "quality_qualified": False,
            "publication_authorized": False}
