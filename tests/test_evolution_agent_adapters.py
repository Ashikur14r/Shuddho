from copy import deepcopy
from hashlib import sha256
import json

import pytest

from scripts import evolution_agent_adapters as adapters

REV = "a" * 40
CASE = {"case_id": "synthetic-01", "source_revision": REV}


def digest(body):
    return sha256(body).hexdigest()


def coworker_inputs():
    files = {
        "brief.docx": b"synthetic docx receipt",
        "brief.pdf": b"synthetic pdf receipt",
        "brief.txt": "Maya: 12 revisiones; 300 BDT.".encode(),
        "source-manifest.json": json.dumps({"output_language": "es", "sources": [{"id": "brief"}, {"id": "v1"}, {"id": "v2"}], "delivery_status": "draft_ready"}).encode(),
    }
    artifacts = [{"id": str(i), "filename": name, "sha256": digest(body), "byte_size": len(body)}
                 for i, (name, body) in enumerate(files.items())]
    task = {"id": "t1", "state": "completed", "output_language": "es", "draft": {"output_language": "es"},
            "sources": [{"id": "brief"}, {"id": "v1"}, {"id": "v2"}], "artifacts": artifacts}
    run = {"state": "completed", "output_language": "es", "input_version_ids": ["v1", "v2"], "action_ids": [],
           "tool_results": [{"status": "completed", "resource_type": "task", "resource_id": "t1"}]}
    return dict(run=run, task=task, readbacks={a["id"]: files[a["filename"]] for a in artifacts},
                denied_status={a["id"]: 404 for a in artifacts}, expected_files=list(files), text_filename="brief.txt",
                language="es", versions=["v1", "v2"], source_ids=["brief", "v1", "v2"],
                facts=["Maya", "12", "300 BDT"], sends=0)


def test_coworker_checks_private_readback_bundle():
    evidence = adapters.coworker(**CASE, **coworker_inputs())
    assert evidence["passed"] and evidence["checks"]["fact_anchors"]
    assert not evidence["quality_qualified"]
    assert "Maya" not in json.dumps(evidence)


@pytest.mark.parametrize("defect", ["tamper", "unauthorized", "missing_fact", "wrong_source"])
def test_coworker_rejects_invalid_readback(defect):
    args = coworker_inputs()
    if defect == "tamper":
        args["readbacks"]["0"] += b"!"
    elif defect == "unauthorized":
        args["denied_status"]["0"] = 200
    elif defect == "missing_fact":
        args["facts"].append("19 December")
    else:
        args["run"]["input_version_ids"] = ["v1", "other"]
    assert not adapters.coworker(**CASE, **args)["passed"]


def writing_inputs():
    text = "😀 Maya has recieve 300 BDT."
    start = text.index("recieve")
    return dict(text=text, expected_text="😀 Maya has receive 300 BDT.", language="en", names=["Maya", "300 BDT"],
                expected_status="failed", response={"correctedText": "😀 Maya has receive 300 BDT.",
                "suggestions": [{"span_start": start, "span_end": start + 7, "original_text": "recieve"}],
                "llm_requested": True, "llm_attempted": True, "llm_used": False, "llm_status": "failed", "warnings": ["llm_failed"]})


def test_writing_checks_unicode_spans_and_explicit_fallback():
    assert adapters.writing(**CASE, **writing_inputs())["passed"]


@pytest.mark.parametrize("defect", ["utf16_offset", "meaning", "hidden_fallback"])
def test_writing_rejects_regressions(defect):
    args = writing_inputs()
    if defect == "utf16_offset":
        args["response"]["suggestions"][0]["span_start"] += 1
    elif defect == "meaning":
        args["response"]["correctedText"] = "Maya has received 500 BDT."
    else:
        args["response"]["warnings"] = []
    assert not adapters.writing(**CASE, **args)["passed"]


def fly_execution(passed):
    source = ("b" if passed else "a") * 64
    result = {"test_result_verified": True, "test_evidence_trust": "trusted_stdio_supervisor",
              "executor_contract": "bwrap-python311-stdio-v1",
              "sandbox_destroyed": True, "network_isolated": True, "filesystem_isolated": True,
              "environment_sanitized": True, "exit_code": 0 if passed else 1,
              "stdout": "summary", "stderr": "", "stdout_sha256": digest(b"summary"), "stderr_sha256": digest(b""),
              "repository_test": {"version": 2, "profile": "python_stdio_v1", "snapshot_sha256": source, "attempt": 1,
                  "case_manifest_sha256": "c" * 64, "plan_sha256": "d" * 64,
                  "tests_run": 1, "declared_cases": 1, "failures": 0 if passed else 1, "errors": 0, "skipped": 0,
                  "outcome": "passed" if passed else "failed", "cases": [{"id": "regression", "passed": passed, "exit_code": 0}]}}
    return {"id": "after" if passed else "before", "kind": "repository_test", "state": "succeeded" if passed else "failed",
            "source_sha256": source, "fly_manifest_sha256": source, "fly_project_id": "project", "attempts": 1,
            "test_profile": "python_stdio_v1", "result": result}


def fly_inputs():
    return dict(baseline=fly_execution(False), candidate=fly_execution(True), case_ids=["regression"],
                manifest_sha256="c" * 64, plan_sha256="d" * 64)


def test_fly_checks_failed_baseline_and_isolated_candidate_receipt():
    assert adapters.fly(**CASE, **fly_inputs())["passed"]


@pytest.mark.parametrize("defect", ["untrusted", "changed_oracle", "skipped", "unchanged_source"])
def test_fly_rejects_invalid_comparison(defect):
    args = fly_inputs()
    if defect == "untrusted":
        args["candidate"]["result"]["test_result_verified"] = False
    elif defect == "changed_oracle":
        args["candidate"]["result"]["repository_test"]["plan_sha256"] = "e" * 64
    elif defect == "skipped":
        args["candidate"]["result"]["repository_test"]["skipped"] = 1
    else:
        args["candidate"]["source_sha256"] = args["baseline"]["source_sha256"]
    assert not adapters.fly(**CASE, **args)["passed"]


def proactive_inputs():
    due = "2026-12-17T03:00:00+00:00"
    automation = {"id": "a1", "revision": 2, "goal_id": "g1", "goal_revision": 3, "output_language": "ar",
                  "timezone": "Asia/Dhaka", "state": "active", "catchup_window_seconds": 3600,
                  "schedule": {"kind": "weekly", "weekdays": ["thu"], "hour": 9, "minute": 0}}
    run = {"id": "r1", "persistent_goal_id": "g1", "persistent_goal_revision": 3, "output_language": "ar",
           "state": "completed", "input_version_ids": ["v1"], "action_ids": [], "created_at": due,
           "tool_results": [{"status": "completed", "resource_type": "task", "resource_id": "t1",
                             "summary": {"artifact_count": 4}}]}
    return dict(automation=automation, due_at=due, occurrences=[{"id": "o1", "automation_id": "a1",
                "automation_revision": 2, "due_at": due, "run_id": "r1", "state": "accepted"}],
                runs=[run], task_ids=["t1"], versions=["v1"], sends=0)


def test_proactive_checks_reviewed_weekly_occurrence_not_natural_schedule():
    report = adapters.proactive(**CASE, **proactive_inputs())
    assert report["passed"]
    assert report["evidence_level"] == "development_readback_only"


@pytest.mark.parametrize("defect", ["duplicate", "stale", "paused", "wrong_due", "send"])
def test_proactive_rejects_invalid_outcomes(defect):
    args = proactive_inputs()
    if defect == "duplicate":
        args["runs"].append(deepcopy(args["runs"][0]))
    elif defect == "stale":
        args["runs"][0]["persistent_goal_revision"] = 2
    elif defect == "paused":
        args["automation"]["state"] = "paused"
    elif defect == "wrong_due":
        args["automation"]["schedule"]["hour"] = 10
    else:
        args["sends"] = 1
    assert not adapters.proactive(**CASE, **args)["passed"]


def test_report_rejects_unpinned_revision():
    with pytest.raises(ValueError):
        adapters.writing(case_id="synthetic-01", source_revision="main", **writing_inputs())


def test_fly_rejects_wrong_executor_contract():
    args = fly_inputs()
    args["candidate"]["result"]["executor_contract"] = "bwrap-python311-unittest-v2"
    assert not adapters.fly(**CASE, **args)["passed"]


def test_proactive_fixture_digest_binds_reviewed_schedule_and_revision():
    first = proactive_inputs()
    second = deepcopy(first)
    second["automation"]["goal_revision"] = 4
    second["runs"][0]["persistent_goal_revision"] = 4
    old = adapters.proactive(**CASE, **first)
    new = adapters.proactive(**CASE, **second)
    assert old["passed"] and new["passed"]
    assert old["fixture_sha256"] != new["fixture_sha256"]


@pytest.mark.parametrize("artifact_count", [0, 3, 5, None])
def test_proactive_rejects_completed_run_without_exact_private_artifact_bundle(artifact_count):
    args = proactive_inputs()
    args["runs"][0]["tool_results"][0]["summary"] = {"artifact_count": artifact_count}
    assert not adapters.proactive(**CASE, **args)["passed"]


def canonical_writing_inputs():
    args = writing_inputs()
    legacy = args["response"]["suggestions"][0]
    start, end = legacy["span_start"], legacy["span_end"]
    args["response"]["suggestions"] = [{"originalText": legacy["original_text"],
        "span": {"startIndex": start, "endIndex": end, "codePointStartIndex": start,
                 "codePointEndIndex": end, "utf16StartIndex": None, "utf16EndIndex": None}}]
    return args


@pytest.mark.parametrize("explicit_offsets", [True, False])
def test_writing_accepts_canonical_api_codepoint_spans(explicit_offsets):
    args = canonical_writing_inputs()
    span = args["response"]["suggestions"][0]["span"]
    if explicit_offsets:
        span.update(utf16StartIndex=span["startIndex"] + 1, utf16EndIndex=span["endIndex"] + 1)
    else:
        span.update(codePointStartIndex=None, codePointEndIndex=None)
    assert adapters.writing(**CASE, **args)["passed"]


@pytest.mark.parametrize("defect", ["primary_offset", "partial_codepoint", "wrong_utf16", "partial_utf16", "wrong_original"])
def test_writing_rejects_inconsistent_canonical_api_spans(defect):
    args = canonical_writing_inputs()
    suggestion = args["response"]["suggestions"][0]
    span = suggestion["span"]
    if defect == "primary_offset":
        span["startIndex"] += 1
    elif defect == "partial_codepoint":
        span["codePointEndIndex"] = None
    elif defect == "wrong_utf16":
        span.update(utf16StartIndex=span["startIndex"], utf16EndIndex=span["endIndex"])
    elif defect == "partial_utf16":
        span["utf16StartIndex"] = span["startIndex"] + 1
    else:
        suggestion["originalText"] = "receive"
    assert not adapters.writing(**CASE, **args)["passed"]



def proactive_history_inputs():
    args = proactive_inputs()
    args["history_automation_id"] = args["automation"]["id"]
    args["occurrences"] = [{
        "occurrence_id": "o1", "automation_revision": 2, "due_at": args["due_at"],
        "occurrence_state": "accepted", "trigger_type": "schedule",
        "trigger_event_id": None, "trigger_snapshot_id": None, "reason": None,
        "run_id": "r1", "run_state": "completed", "run_message": "Private result",
        "run_updated_at": args["due_at"],
    }]
    return args


@pytest.mark.parametrize("language", ["es", "ar"])
def test_proactive_accepts_owner_scoped_automation_history(language):
    args = proactive_history_inputs()
    args["automation"]["output_language"] = args["runs"][0]["output_language"] = language
    prior = dict(args["occurrences"][0], occurrence_id="o0", run_id="r0",
                 due_at="2026-12-10T03:00:00+00:00")
    args["occurrences"].append(prior)
    report = adapters.proactive(**CASE, **args)
    assert report["passed"] and report["checks"]["goal_binding"]
    assert report["evidence_level"] == "development_readback_only"
    assert not report["quality_qualified"] and not report["production_qualified"]
    assert "Private result" not in json.dumps(report)


@pytest.mark.parametrize("defect", [
    "wrong_scope", "unbound_scope", "duplicate_due", "wrong_due", "wrong_revision",
    "event", "meeting", "hidden_event", "missing_trigger", "blank_occurrence",
    "wrong_run", "wrong_run_state", "unaccepted", "malformed_prior", "paused", "send",
])
def test_proactive_rejects_invalid_automation_history(defect):
    args = proactive_history_inputs()
    row = args["occurrences"][0]
    if defect == "wrong_scope":
        args["history_automation_id"] = "other-automation"
    elif defect == "unbound_scope":
        args.pop("history_automation_id")
    elif defect == "duplicate_due":
        args["occurrences"].append(dict(row, occurrence_id="o2", automation_revision=1))
    elif defect == "wrong_due":
        row["due_at"] = "2026-12-17T04:00:00+00:00"
    elif defect == "wrong_revision":
        row["automation_revision"] = 1
    elif defect == "event":
        row.update(trigger_type="event", trigger_event_id="event-1")
    elif defect == "meeting":
        row.update(trigger_type="meeting", trigger_snapshot_id="snapshot-1")
    elif defect == "hidden_event":
        row["trigger_event_id"] = "event-1"
    elif defect == "missing_trigger":
        row.pop("trigger_snapshot_id")
    elif defect == "blank_occurrence":
        row["occurrence_id"] = " "
    elif defect == "wrong_run":
        row["run_id"] = "r2"
    elif defect == "wrong_run_state":
        row["run_state"] = "running"
    elif defect == "unaccepted":
        row["occurrence_state"] = "skipped"
    elif defect == "malformed_prior":
        args["occurrences"].append(dict(row, due_at="not-a-date"))
    elif defect == "paused":
        args["automation"]["state"] = "paused"
    else:
        args["sends"] = 1
    assert not adapters.proactive(**CASE, **args)["passed"]


def test_proactive_history_digest_binds_observed_request_scope():
    args = proactive_history_inputs()
    first = adapters.proactive(**CASE, **args)
    args["history_automation_id"] = "other-automation"
    second = adapters.proactive(**CASE, **args)
    assert first["passed"] and not second["passed"]
    assert first["fixture_sha256"] != second["fixture_sha256"]


@pytest.mark.parametrize("with_functional_failure", [False, True])
def test_fly_rejects_baseline_execution_errors(with_functional_failure):
    args = fly_inputs()
    baseline = args["baseline"]["result"]["repository_test"]
    baseline.update(failures=0, errors=1)
    baseline["cases"][0]["exit_code"] = 1
    if with_functional_failure:
        args["case_ids"].append("functional")
        for report, passed in ((baseline, False), (args["candidate"]["result"]["repository_test"], True)):
            report.update(tests_run=2, declared_cases=2, failures=int(not passed))
            report["cases"].append({"id": "functional", "passed": passed, "exit_code": 0})
    evidence = adapters.fly(**CASE, **args)
    assert not evidence["checks"]["original_failure"]
    assert evidence["checks"]["candidate_pass"]
    assert not evidence["passed"]
