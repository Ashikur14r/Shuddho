"""Fixed development trials for the Fly image qualification lane.

The worker receives one module and a driver. Expected outputs, the proposer
and the receipt validator stay outside its mount. No provider or shell calls.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import base64
import json

if __package__:
    from . import evolution_repair as repair
    from . import fly_stdio_profile as stdio
else:  # Root-owned, standalone worker image.
    import evolution_repair as repair
    import fly_stdio_profile as stdio


@dataclass(frozen=True)
class Suite:
    driver: str
    cases: list[dict]


def _case(name: str, value, expected) -> dict:
    return {"id": name, "stdin": json.dumps(value), "expected_stdout": json.dumps(expected) + "\n"}


SUITES = {
    "normalized_span": Suite(
        """import json
from target import BanglaNormalizer
text, start, end = json.loads(input())
print(json.dumps(BanglaNormalizer().normalize(text).to_original_span(start, end)))
""",
        [_case("collapsed", ["a  b", 2, 2], [3, 3]),
         _case("expanded", ["ক…খ", 2, 2], [1, 1]),
         _case("crlf", ["আমি\r\nwrite", 3, 4], [3, 5]),
         _case("bn", ["বাংলা", 0, 5], [0, 5]),
         _case("en", [" English ", 0, 7], [1, 8])]),
    "failure_unclassified": Suite(
        """import json
from target import diagnose
print(json.dumps(diagnose(json.loads(input()))))
""",
        [_case(code, code, "sandbox_or_worker_failure")
         for code in ("sandbox_timeout", "sandbox_resource_limit", "sandbox_runner_unavailable")]
        + [_case("provider", "provider_unavailable", "provider_failure"), _case("unknown", "unknown", None)]),
}


SUITES["worker_limits_unclassified"] = Suite(
    SUITES["failure_unclassified"].driver,
    [_case(code, code, "sandbox_or_worker_failure")
     for code in ("sandbox_output_limit", "sandbox_artifact_limit", "sandbox_timeout")]
    + [_case("provider", "provider_unavailable", "provider_failure"),
       _case("unknown", "sandbox_unknown_limit", None)],
)


SUITES["worker_integrity_unclassified"] = Suite(
    SUITES["failure_unclassified"].driver,
    [_case(code, code, "sandbox_or_worker_failure")
     for code in ("sandbox_source_integrity_failed", "sandbox_repository_result_invalid", "sandbox_timeout")]
    + [_case("provider", "provider_unavailable", "provider_failure"),
       _case("unknown", "sandbox_unreviewed_integrity_error", None)],
)


def _plan(suite, source):
    # Reconstruct the exact original manifest, independently of returned counts.
    manifest = {"version": 1, "profile": stdio.PROFILE, "entrypoint": "main.py", "cases": suite.cases}
    raw = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
    files = {"fly-tests.json": raw, "main.py": suite.driver.encode(), "target.py": source}
    plan = stdio.parse_stdio_plan(raw, files, "fly-tests.json", cpu_seconds=5)
    expected = [{"path": path, "sha256": sha256(data).hexdigest(), "byte_size": len(data)}
                for path, data in sorted(files.items())]
    snapshot = {"version": 3, "wall_seconds": 8,
                "files": [dict(row, content_b64=base64.b64encode(files[row["path"]]).decode())
                          for row in expected],
                "runners": [{"kind": stdio.PROFILE, "files": ["fly-tests.json"]}]}
    return plan, expected, sha256(stdio.canonical_bytes(snapshot)).hexdigest()


_ISOLATION = {"executor_contract": stdio.EXECUTOR_CONTRACT, "sandbox_destroyed": True,
              "network_isolated": True, "filesystem_isolated": True,
              "environment_sanitized": True, "cleanup": "verified"}


def _observe(name, suite, source, run_stdio):
    result = run_stdio(name, suite.driver, suite.cases, extra_files={"target.py": source})
    completion = result["completion"]
    snapshot = result["snapshot"]
    plan, expected, snapshot_digest = _plan(suite, source)
    if (snapshot["sha256"] != snapshot_digest or snapshot["files"] != expected or result["execution_id"] != name
            or result["cleanup"] != "verified" or result["attempt"] != 1
            or completion["executor_contract"] != stdio.EXECUTOR_CONTRACT
            or any(completion[k] is not True for k in ("sandbox_destroyed", "network_isolated",
                                                       "filesystem_isolated", "environment_sanitized"))):
        raise ValueError("Fly snapshot or isolation evidence mismatch.")
    receipt = stdio.validate_stdio_receipt(completion["repository_test"], plan, snapshot["sha256"], 1, 65536)
    if receipt["errors"] or completion["exit_code"] != int(bool(receipt["failures"])):
        raise ValueError("Execution errors are not functional evidence.")
    isolation = {key: completion[key] if key != "cleanup" else result[key] for key in _ISOLATION}
    return {"isolation": isolation, "source_sha256": sha256(source).hexdigest(), "snapshot_sha256": snapshot["sha256"],
            "receipt_sha256": sha256(stdio.canonical_bytes(receipt)).hexdigest(),
            "receipt": receipt, "elapsed_ms": completion["elapsed_ms"],
            "failed": [row["id"] for row in receipt["cases"] if not row["passed"]]}


def run_trial(case: str, original: bytes, run_stdio, *, active) -> dict:
    """Run a baseline and at most two trials. Infrastructure errors stop the batch."""
    suite = SUITES[case]
    if active() is not True:
        raise InterruptedError
    if sha256(original).hexdigest() != repair.TARGETS[case].sha256:
        return {"case": case, "outcome": "source_drift", "scope": "controlled_development",
                "source_sha256": sha256(original).hexdigest(), "publication_authorized": False}
    baseline = _observe(case + "-base", suite, original, run_stdio)
    report = {"case": case, "baseline": baseline, "attempts": [], "review_required": True,
              "publication_authorized": False, "scope": "controlled_development"}
    if active() is not True:
        raise InterruptedError
    if not baseline["failed"]:
        return dict(report, outcome="already_passing")
    previous = None
    failed = tuple(baseline["failed"])
    for attempt in (1, 2):
        if active() is not True:
            raise InterruptedError
        proposal = repair.propose(case, original, failed, previous=previous)
        result = _observe(f"{case}-{attempt}", suite, proposal.source, run_stdio)
        if active() is not True:
            raise InterruptedError
        report["attempts"].append(dict(result, patch_sha256=proposal.patch_sha256,
                                       test_sha256=sha256(proposal.test).hexdigest()))
        remaining = tuple(result["failed"])
        if not set(remaining).issubset(failed):
            return dict(report, outcome="regression")
        if not remaining:
            return dict(report, outcome="functional_improvement")
        if remaining != repair.TARGETS[case].remaining:
            break
        previous, failed = proposal, remaining
    return dict(report, outcome="rejected")


def verified_proposal(case: str, original: bytes, report: dict) -> repair.Proposal:
    """Re-derive each exact snapshot and outcome from trusted image artifacts.

    This validates content, not the origin of a report. A trusted operator must
    fetch the artifact from the approved CI run, never accept a model upload.
    """
    if (report.get("case") != case or report.get("scope") != "controlled_development"
            or report.get("outcome") != "functional_improvement"
            or report.get("publication_authorized") is not False or report.get("review_required") is not True
            or type(report.get("attempts")) is not list or len(report["attempts"]) != 2):
        raise ValueError("A complete reviewed trial inventory is required.")
    target = repair.TARGETS[case]
    current, proposal = original, None
    for i, observation in enumerate((report["baseline"], *report["attempts"])):
        plan, _, snapshot = _plan(SUITES[case], current)
        receipt = stdio.validate_stdio_receipt(observation["receipt"], plan, snapshot, 1, 65536)
        failed = tuple(row["id"] for row in receipt["cases"] if not row["passed"])
        if (stdio.canonical_bytes(observation.get("isolation")) != stdio.canonical_bytes(_ISOLATION)
                or receipt["errors"] or observation["failed"] != list(failed)
                or failed != (target.first, target.remaining, ())[i]
                or observation["source_sha256"] != sha256(current).hexdigest()
                or observation["snapshot_sha256"] != snapshot
                or observation["receipt_sha256"] != sha256(stdio.canonical_bytes(receipt)).hexdigest()
                or type(observation["elapsed_ms"]) is not int
                or not sum(row["elapsed_ms"] for row in receipt["cases"]) <= observation["elapsed_ms"] <= 8000):
            raise ValueError("Development trial evidence mismatch.")
        if proposal and (observation["patch_sha256"] != proposal.patch_sha256
                         or observation["test_sha256"] != sha256(proposal.test).hexdigest()):
            raise ValueError("Proposed patch or test identity changed.")
        if i < 2:
            proposal = repair.propose(case, original, failed, previous=proposal)
            current = proposal.source
    return proposal
