"""The proposer emits inert source. Only the isolated Fly lane executes proposals."""
from hashlib import sha256
from pathlib import Path

import pytest

from scripts import evolution_repair as repair

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("case", ["normalized_span", "failure_unclassified"])
def test_source_exact_separate_tests_and_bounded_repair(case):
    contract = repair.TARGETS[case]
    content = (ROOT / contract.path).read_bytes()
    anchor = sha256(content).hexdigest()
    # A fixed baseline reproduced independently even after a reviewed fix lands.
    if anchor != contract.sha256:
        with pytest.raises(ValueError):
            repair.propose(case, content, contract.first, previous=None)
        return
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


@pytest.mark.parametrize("case", ["normalized_span", "failure_unclassified"])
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


def test_worker_error_does_not_trigger_a_repair_or_pass():
    from scripts import evolution_fly_trial as trial
    source = (ROOT / repair.TARGETS["normalized_span"].path).read_bytes()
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
