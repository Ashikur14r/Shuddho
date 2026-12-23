from pathlib import Path

import pytest

from scripts.mandatory_test_gate import check_report


@pytest.mark.parametrize("case", ["", "<testcase><skipped/></testcase>", "<testcase><failure/></testcase>", "<testcase><error/></testcase>"])
def test_empty_or_unexecuted_safety_suite_is_rejected(tmp_path: Path, case: str):
    report = tmp_path / "result.xml"
    report.write_text(f"<testsuites><testsuite>{case}</testsuite></testsuites>")
    with pytest.raises(ValueError):
        check_report(report)


def test_executed_success_is_accepted(tmp_path: Path):
    report = tmp_path / "result.xml"
    report.write_text('<testsuites><testsuite><testcase name="expiry"/><testcase name="lost_response"/></testsuite></testsuites>')
    assert check_report(report) == (2, 0)


def test_unrelated_success_cannot_replace_mandatory_safety_collection(tmp_path: Path):
    report = tmp_path / "result.xml"
    report.write_text('<testsuite><testcase classname="tests.test_mandatory_test_gate" name="helper"/></testsuite>')
    with pytest.raises(ValueError, match="required module"):
        check_report(report, required_module="tests.test_transaction_chaos_qualification")


def test_coworker_requires_evolution_and_owner_binding_evidence():
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml").read_text()
    job = workflow.split("\n  coworker:\n", 1)[1].split("\n  browser-qualification:\n", 1)[0]
    section = job.split("      - name: Require Evolution and staging owner-binding coverage\n", 1)
    assert len(section) == 2, "The Coworker job must gate Evolution and staging owner-binding coverage"
    step = section[1].split("\n      - name:", 1)[0]
    assert 'SHUDDHO_TEMPORAL_TESTS: "true"' in section[0]
    for module in (
        "test_evolution_weekly_readback",
        "test_evolution_recovery",
        "test_evolution_workflow",
        "test_staging_operator_owner_binding",
    ):
        assert f"tests/{module}.py" in step
        assert f"--required-module tests.{module}" in step
    artifact = section[1].split("      - name: Keep Evolution and staging owner-binding evidence\n", 1)[1]
    artifact = artifact.split("\n      - name:", 1)[0]
    assert "if: always()" in artifact
    assert "path: ${{ runner.temp }}/evolution-owner-binding-required.xml" in artifact
