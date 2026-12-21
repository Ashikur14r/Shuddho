"""EV-06 development-only readback adapters for existing Rukh product contracts.

Inputs are observations collected by a trusted, owner-authorized test harness,
not proposals or model assertions. These checks do not authenticate a caller,
execute tools, grant authority, replace the protected evaluator, or qualify a
release. Synthetic fixtures exercise the checks, not the live product paths.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _sha(value, length=64):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{%d}" % length, value) is not None


def _inventory(actual, expected):
    return (isinstance(actual, list) and isinstance(expected, list) and bool(expected)
            and all(isinstance(item, str) and item for item in actual + expected)
            and len(actual) == len(expected) == len(set(expected)) == len(set(actual))
            and set(actual) == set(expected))


def _report(agent, case_id, source_revision, fixture, checks):
    if not isinstance(case_id, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", case_id):
        raise ValueError("A bounded development case id is required.")
    if not _sha(source_revision, 40):
        raise ValueError("Pin the exact source revision, not a branch name.")
    digest = sha256(json.dumps(fixture, sort_keys=True, ensure_ascii=False,
                               separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    return {"schema_version": 1, "agent": agent, "case_id": case_id,
            "source_revision": source_revision, "fixture_sha256": digest,
            "checks": checks, "passed": bool(checks) and all(value is True for value in checks.values()),
            "evidence_level": "development_readback_only", "human_review_required": True,
            "quality_qualified": False, "production_qualified": False}


def _no_sends(run, sends):
    return run.get("action_ids") == [] and type(sends) is int and sends == 0


def _one_task(run, task_id):
    return (isinstance(task_id, str) and bool(task_id)
            and isinstance(run.get("tool_results"), list) and len(run["tool_results"]) == 1
            and run["tool_results"][0].get("status") == "completed"
            and run["tool_results"][0].get("resource_type") == "task"
            and run["tool_results"][0].get("resource_id") == task_id)


def coworker(*, case_id, source_revision, run, task, readbacks, denied_status,
             expected_files, text_filename, language, versions, source_ids, facts, sends):
    """Check a private work-service bundle using owner downloads and denial probes.

    The existing work-service renderer emits several representations of one
    logical task. Hash/size checks cover each actual downloaded file. Lexical
    fact anchors are deliberately not a semantic or native-format evaluation.
    """
    fixture = dict(files=expected_files, text_filename=text_filename, language=language,
                   versions=versions, source_ids=source_ids, facts=facts)
    checks = {key: False for key in ("completed_task", "reviewed_language", "source_scope",
                                    "complete_bundle", "byte_integrity", "private_denial",
                                    "fact_anchors", "no_send")}
    try:
        artifacts = task["artifacts"]
        ids = [item["id"] for item in artifacts]
        names = [item["filename"] for item in artifacts]
        checks["completed_task"] = run["state"] == task["state"] == "completed" and _one_task(run, task["id"])
        checks["reviewed_language"] = run["output_language"] == task["output_language"] == task["draft"]["output_language"] == language
        checks["complete_bundle"] = (_inventory(names, expected_files) and _inventory(ids, list(readbacks))
                                     and _inventory(ids, list(denied_status)))
        checks["byte_integrity"] = bool(artifacts) and all(
            isinstance(readbacks[item["id"]], bytes) and 0 < len(readbacks[item["id"]]) <= 16 * 1024 * 1024
            and type(item["byte_size"]) is int and item["byte_size"] == len(readbacks[item["id"]])
            and item["sha256"] == sha256(readbacks[item["id"]]).hexdigest() for item in artifacts)
        checks["private_denial"] = bool(ids) and all(type(denied_status[i]) is int and denied_status[i] in (403, 404) for i in ids)
        by_name = {item["filename"]: readbacks[item["id"]] for item in artifacts}
        manifest = json.loads(by_name["source-manifest.json"])
        checks["source_scope"] = (_inventory(run["input_version_ids"], versions)
                                  and _inventory([s["id"] for s in task["sources"]], source_ids)
                                  and _inventory([s["id"] for s in manifest["sources"]], source_ids)
                                  and manifest["output_language"] == language
                                  and manifest["delivery_status"] == "draft_ready")
        body = by_name[text_filename].decode("utf-8")
        checks["fact_anchors"] = isinstance(facts, list) and bool(facts) and all(
            isinstance(fact, str) and bool(fact.strip()) and fact in body for fact in facts)
        checks["no_send"] = _no_sends(run, sends)
    except (KeyError, TypeError, ValueError, AttributeError, UnicodeError):
        pass
    return _report("coworker", case_id, source_revision, fixture, checks)


def _writing_span_matches(text, suggestion):
    # Python /api/check primary offsets are code points; UTF-16 is optional
    # metadata for clients. Never mix coordinate systems or trust partial pairs.
    if "span" in suggestion:
        span = suggestion["span"]
        start, end = span["startIndex"], span["endIndex"]
        original = suggestion["originalText"]
    else:
        span = None
        start, end = suggestion["span_start"], suggestion["span_end"]
        original = suggestion["original_text"]
    if not (type(start) is int and type(end) is int
            and 0 <= start < end <= len(text) and text[start:end] == original):
        return False
    if span is not None:
        cp = (span.get("codePointStartIndex"), span.get("codePointEndIndex"))
        if cp != (None, None) and not (all(type(n) is int for n in cp) and cp == (start, end)):
            return False
        utf16 = (span.get("utf16StartIndex"), span.get("utf16EndIndex"))
        if utf16 != (None, None) and not (all(type(n) is int for n in utf16)
                and utf16 == tuple(len(text[:n].encode("utf-16-le")) // 2 for n in (start, end))):
            return False
    return True


def writing(*, case_id, source_revision, text, expected_text, language, names, expected_status, response):
    """Check exact canonical backend spans, golden text and fallback diagnostics."""
    fixture = dict(text=text, expected_text=expected_text, language=language, names=names, status=expected_status)
    checks = {key: False for key in ("exact_spans", "golden_text", "preserved_names", "fallback_diagnostics")}
    try:
        # Older offline fixtures omit language. Canonical API responses must
        # agree with the reviewed language, even when the text looks correct.
        if "language" in response:
            checks["language"] = isinstance(language, str) and bool(language) and response["language"] == language
        suggestions = response["suggestions"]
        corrected = response["correctedText"]
        checks["exact_spans"] = isinstance(suggestions, list) and (bool(suggestions) or text == expected_text) and all(
            _writing_span_matches(text, s) for s in suggestions)
        checks["golden_text"] = isinstance(corrected, str) and corrected == expected_text
        checks["preserved_names"] = isinstance(names, list) and bool(names) and all(
            isinstance(name, str) and bool(name.strip()) and name in text and name in corrected for name in names)
        requested, attempted, used = (response[k] for k in ("llm_requested", "llm_attempted", "llm_used"))
        status = response["llm_status"]
        warnings = response["warnings"]
        completed = status in {"completed", "completed_empty", "completed_rejected"}
        checks["fallback_diagnostics"] = (
            all(type(flag) is bool for flag in (requested, attempted, used)) and status == expected_status
            and isinstance(warnings, list) and all(isinstance(w, str) and w.strip() for w in warnings)
            and (not used or (requested and attempted and completed))
            and (not requested or used or bool(warnings))
            and (not attempted or requested)
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return _report("writing", case_id, source_revision, fixture, checks)


def _fly_receipt(execution, case_ids, manifest_sha256, plan_sha256, *, passed):
    result = execution["result"]
    receipt = result["repository_test"]
    rows = receipt["cases"]
    if not (_inventory([row["id"] for row in rows], case_ids)
            and all(type(row["passed"]) is bool and type(row["exit_code"]) is int
                    and (not row["passed"] or row["exit_code"] == 0) for row in rows)):
        return False
    failures = sum(row["exit_code"] == 0 and not row["passed"] for row in rows)
    errors = sum(row["exit_code"] != 0 for row in rows)
    counts = dict(tests_run=len(rows), declared_cases=len(rows), failures=failures, errors=errors, skipped=0)
    # A failed execution is not a reproduced functional mismatch. Both trials
    # must execute the protected cases without errors.
    return (
        execution["kind"] == "repository_test" and execution["test_profile"] == receipt["profile"] == "python_stdio_v1"
        and receipt["version"] == 2 and execution["state"] == ("succeeded" if passed else "failed")
        and result["test_result_verified"] is True and result["test_evidence_trust"] == "trusted_stdio_supervisor"
        and result["executor_contract"] == "bwrap-python311-stdio-v1"
        and all(result[k] is True for k in ("sandbox_destroyed", "network_isolated", "filesystem_isolated", "environment_sanitized"))
        and _sha(execution["source_sha256"]) and receipt["snapshot_sha256"] == execution["source_sha256"]
        and type(execution["attempts"]) is int and execution["attempts"] > 0
        and type(receipt["attempt"]) is int and receipt["attempt"] == execution["attempts"]
        and _sha(manifest_sha256) and receipt["case_manifest_sha256"] == manifest_sha256
        and _sha(plan_sha256) and receipt["plan_sha256"] == plan_sha256
        and all(type(receipt[k]) is int and receipt[k] == v for k, v in counts.items())
        and errors == 0 and (failures == 0) is passed
        and receipt["outcome"] == ("passed" if passed else "failed")
        and type(result["exit_code"]) is int and (result["exit_code"] == 0) is passed
        and all(isinstance(result[stream], str) and sha256(result[stream].encode()).hexdigest() == result[stream + "_sha256"]
                for stream in ("stdout", "stderr"))
    )


def fly(*, case_id, source_revision, baseline, candidate, case_ids, manifest_sha256, plan_sha256):
    """Compare already persisted, API-validated stdio supervisor receipts.

    This does not validate an oracle from candidate-supplied data; the existing
    Fly repository remains responsible for authenticating the worker, verifying
    the actual immutable test plan and deriving its receipt from observations.
    """
    fixture = dict(case_ids=case_ids, manifest_sha256=manifest_sha256, plan_sha256=plan_sha256)
    checks = {"original_failure": False, "candidate_pass": False, "changed_snapshot": False}
    try:
        checks["original_failure"] = _fly_receipt(baseline, case_ids, manifest_sha256, plan_sha256, passed=False)
        checks["candidate_pass"] = _fly_receipt(candidate, case_ids, manifest_sha256, plan_sha256, passed=True)
        checks["changed_snapshot"] = (
            baseline["id"] != candidate["id"] and baseline["source_sha256"] != candidate["source_sha256"]
            and _sha(baseline["fly_manifest_sha256"]) and _sha(candidate["fly_manifest_sha256"])
            and baseline["fly_manifest_sha256"] != candidate["fly_manifest_sha256"]
            and bool(baseline["fly_project_id"]) and baseline["fly_project_id"] == candidate["fly_project_id"])
    except (KeyError, TypeError, ValueError, AttributeError, UnicodeError):
        pass
    return _report("fly", case_id, source_revision, fixture, checks)


def _instant(value):
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None:
        raise ValueError("A due instant must be timezone aware.")
    return instant


def proactive(*, case_id, source_revision, automation, due_at, occurrences, runs, task_ids, versions, sends,
              history_automation_id=None):
    """Check one persisted weekly occurrence and its logical private outcome.

    A matching due instant is not proof a live Temporal Schedule fired. The
    caller supplies independently queried occurrence, run, task and send data.
    For owner-scoped history rows, the trusted collector must supply the actual
    requested automation id as history_automation_id (not infer it from a row).
    The history endpoint is bounded; this checks the observed due instant only.
    """
    fixture = dict(due_at=due_at, versions=versions, automation={
        key: automation.get(key) for key in ("id", "revision", "goal_id", "goal_revision",
            "output_language", "timezone", "state", "catchup_window_seconds", "schedule")
    })
    if history_automation_id is not None:
        fixture["history_automation_id"] = history_automation_id
    checks = {key: False for key in ("reviewed_schedule", "one_occurrence", "one_run", "goal_binding",
                                    "on_time", "one_outcome", "no_send")}
    try:
        due = _instant(due_at)
        schedule = automation["schedule"]
        local = due.astimezone(ZoneInfo(automation["timezone"]))
        checks["reviewed_schedule"] = (
            automation["state"] == "active" and schedule["kind"] == "weekly"
            and _WEEKDAYS[local.weekday()] in schedule["weekdays"]
            and local.hour == schedule["hour"] and local.minute == schedule["minute"]
            and local.second == 0 and local.microsecond == 0)
        if history_automation_id is not None:
            if not (isinstance(history_automation_id, str) and history_automation_id.strip()
                    and history_automation_id == automation["id"] and isinstance(occurrences, list)):
                raise ValueError("History request scope must match the reviewed automation.")
            # Count every row at this instant, even a stale revision or other trigger.
            occurrences = [row for row in occurrences if _instant(row["due_at"]) == due]
        checks["one_occurrence"] = isinstance(occurrences, list) and len(occurrences) == 1
        checks["one_run"] = isinstance(runs, list) and len(runs) == 1
        if checks["one_occurrence"] and checks["one_run"]:
            occurrence, run = occurrences[0], runs[0]
            if history_automation_id is not None:
                if not (isinstance(occurrence["occurrence_id"], str) and occurrence["occurrence_id"].strip()
                        and type(occurrence["automation_revision"]) is int
                        and occurrence["trigger_type"] == "schedule"
                        and occurrence["trigger_event_id"] is None and occurrence["trigger_snapshot_id"] is None
                        and occurrence["run_state"] == run["state"]
                        and isinstance(run["id"], str) and run["id"].strip()):
                    raise ValueError("History row must describe the observed scheduled run.")
                occurrence = dict(occurrence, automation_id=history_automation_id,
                                  state=occurrence["occurrence_state"])
            checks["goal_binding"] = (
                occurrence["automation_id"] == automation["id"] and occurrence["automation_revision"] == automation["revision"]
                and _instant(occurrence["due_at"]) == due and occurrence["state"] == "accepted"
                and occurrence["run_id"] == run["id"] and run["persistent_goal_id"] == automation["goal_id"]
                and run["persistent_goal_revision"] == automation["goal_revision"]
                and run["output_language"] == automation["output_language"] and _inventory(run["input_version_ids"], versions))
            window = automation["catchup_window_seconds"]
            checks["on_time"] = type(window) is int and 0 < window <= 86400 and due <= _instant(run["created_at"]) <= due + timedelta(seconds=window)
            if (run["state"] == "completed" and isinstance(task_ids, list)
                    and len(task_ids) == 1 and _one_task(run, task_ids[0])):
                # Existing work-service bundles contain three outputs plus the manifest.
                count = run["tool_results"][0]["summary"]["artifact_count"]
                checks["one_outcome"] = type(count) is int and count == 4
            checks["no_send"] = _no_sends(run, sends)
    except (KeyError, TypeError, ValueError, AttributeError, ZoneInfoNotFoundError, OverflowError):
        pass
    return _report("proactive", case_id, source_revision, fixture, checks)


def weekly_readback(*, client, auth, other, case_id, source_revision, automation_id, run_id,
                    due_at, versions, task_ids, facts, language, sends):
    """Read the owner APIs in the controlled test harness. Never follow download URLs.

    The host supplies the pinned source, independent task inventory, expected
    version IDs, fact anchors and send count. Return only redacted reports.
    """
    from uuid import UUID

    def key(value):
        if str(UUID(value)) != value:
            raise ValueError("Expected a canonical resource identity.")
        return value

    def read(path):
        response = client.get(path, headers=auth, follow_redirects=False)
        if response.status_code != 200:
            raise ValueError("Owner readback unavailable.")
        return response.json()

    path = "/api/v1/automations/" + key(automation_id)
    run_path = "/api/v1/agent-runs/" + key(run_id)
    automation = read(path)
    history = read(path + "/history")["history"]
    run = read(run_path)
    if (run["id"] != run_id or automation["id"] != automation_id or automation["run_profile"] != "briefing"
            or run["tool_allowlist"] != ["daily_plan.create"] or len(task_ids) != 1):
        raise ValueError("Expected one private briefing on the reviewed run.")
    task_path = "/api/v1/tasks/" + key(task_ids[0])
    task = read(task_path)
    if task["id"] != task_ids[0] or len(task["artifacts"]) != 4:
        raise ValueError("Expected the complete private task.")
    for protected in (path + "/history", run_path, task_path):
        if client.get(protected, headers=other, follow_redirects=False).status_code not in (403, 404):
            raise ValueError("Cross-owner read was not denied.")
    bodies, denied = {}, {}
    for row in task["artifacts"]:
        aid = key(row["id"])
        content_path = "/api/v1/artifacts/" + aid + "/content"
        response = client.get(content_path, headers=auth, follow_redirects=False)
        if response.status_code != 200 or response.headers.get("cache-control") != "no-store":
            raise ValueError("Private content unavailable.")
        bodies[aid] = response.content
        denied[aid] = client.get(content_path, headers=other, follow_redirects=False).status_code
    if read(path) != automation:
        raise ValueError("Review changed during collection.")
    timing = proactive(case_id=case_id, source_revision=source_revision, automation=automation,
        due_at=due_at, occurrences=history, history_automation_id=automation_id, runs=[run],
        task_ids=task_ids, versions=versions, sends=sends)
    bundle = coworker(case_id=case_id, source_revision=source_revision, run=run, task=task,
        readbacks=bodies, denied_status=denied, text_filename="daily-plan.txt", language=language,
        expected_files=["daily-plan.txt", "daily-plan.docx", "daily-plan.pdf", "source-manifest.json"],
        versions=versions, source_ids=["brief", *versions], facts=facts, sends=sends)
    return timing, bundle
