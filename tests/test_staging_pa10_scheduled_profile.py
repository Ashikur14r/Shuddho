from __future__ import annotations

import pytest

from scripts import staging_pa10_scheduled_profile as probe


@pytest.mark.parametrize("defect", [
    None, "missing_pin", "invalid_pin", "legacy_only", "same_sha_new_build",
    "same_sha_new_model", "same_sha_new_queue", "wrong_worker",
])
def test_daily_prepare_binds_the_approved_v3_runtime(monkeypatch, tmp_path, defect):
    from argparse import Namespace
    from copy import deepcopy

    import httpx
    from test_staging_release_freeze import prepared, runtime

    from services.coworker.runtime_identity import canonical_sha256

    reviewed = prepared(tmp_path)
    reviewed["declared_capabilities"].update(conversations=True, projects=True)
    approved = runtime(reviewed)
    observed = deepcopy(approved)
    changed = {
        "same_sha_new_build": {"expected_build_digest": "c" * 64},
        "same_sha_new_model": {"expected_model_id": "deepseek-other"},
        "same_sha_new_queue": {"expected_task_queue": "other-documents"},
    }
    if defect in changed:
        observed = runtime(reviewed | changed[defect])
    if defect == "wrong_worker":
        observed["worker_inventory"][0]["model_id"] = "deepseek-other"
        observed["worker_inventory_sha256"] = canonical_sha256(observed["worker_inventory"])
        # Even a matching manifest pin cannot qualify an inconsistent fleet.
        approved = observed

    monkeypatch.setenv("SHUDDHO_STAGING_ALLOW_SCHEDULED_PROFILES", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_SYNTHETIC_ACCOUNT", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_API_BASE_URL", "https://stage.example.test")
    monkeypatch.setenv("SHUDDHO_STAGING_TOKEN_A", "synthetic-token")
    monkeypatch.setenv("SHUDDHO_STAGING_SYNTHETIC_ACCOUNT_LABEL", "synthetic-owner")
    monkeypatch.setenv("SHUDDHO_STAGING_EXPECTED_ENVIRONMENT", "staging")
    monkeypatch.setenv("SHUDDHO_STAGING_DEPLOYMENT_REFERENCE", reviewed["deployment_reference"])
    digest = canonical_sha256(approved)
    monkeypatch.setenv("SHUDDHO_STAGING_RUNTIME_MANIFEST_SHA256", digest)
    if defect == "missing_pin":
        monkeypatch.delenv("SHUDDHO_STAGING_RUNTIME_MANIFEST_SHA256")
    elif defect == "invalid_pin":
        monkeypatch.setenv("SHUDDHO_STAGING_RUNTIME_MANIFEST_SHA256", digest.upper())

    requests = []

    def transport(request):
        requests.append(request.url.path)
        if request.url.path == "/api/v1/runtime-manifest/v3":
            if defect == "legacy_only":
                return httpx.Response(404)
            return httpx.Response(200, json=observed)
        assert request.url.path == "/api/v1/runtime-manifest"
        return httpx.Response(200, json={
            "schema_version": 2,
            "source_revision": approved["source_revision"],
            "environment": "staging",
            "capabilities": approved["capabilities"],
        })

    real_client = httpx.Client

    def staging_client(**options):
        assert options.get("trust_env") is False
        assert options.get("follow_redirects") is False
        return real_client(**options, transport=httpx.MockTransport(transport))

    monkeypatch.setattr(probe.httpx, "Client", staging_client)
    monkeypatch.setattr(probe, "load_owned", lambda *_args: {
        "owner_id": "synthetic-owner",
        "automation": {
            **PREPARED_DAILY_PROFILE,
            "revision": 1, "expires_at": "2030-01-01T00:00:00+00:00",
            "schedule_applied_revision": 1, "schedule_applied_enabled": True,
        },
        "daily_scope": {
            "goal_id": "goal-1", "goal_revision": 1, "project_id": "project-1",
            "authorized_document_ids": ["doc-1"],
        },
        "history": [], "notifications": [],
    })
    args = Namespace(
        scenario="daily_coworker", automation_id="automation-1",
        rollout=tmp_path / "rollout.json", provider_policy_plan=tmp_path / "policy.json",
        state=tmp_path / "state.json",
    )
    if defect is None:
        release = probe.prepare(args)["release"]
        assert release["runtime_manifest_sha256"] == digest
        for field in ("build_digest", "schema_revision", "model_provider", "model_id",
                      "task_queue", "runtime_identity_sha256", "worker_inventory_sha256"):
            assert release[field] == approved[field]
        assert args.state.is_file()
    else:
        with pytest.raises(probe.ScheduledProfileProbeFailure):
            probe.prepare(args)
        assert not args.state.exists()
    if defect in {"missing_pin", "invalid_pin"}:
        assert requests == []
    else:
        assert requests == ["/api/v1/runtime-manifest/v3"]


def test_guard_fails_closed(monkeypatch):
    monkeypatch.delenv("SHUDDHO_STAGING_ALLOW_SCHEDULED_PROFILES", raising=False)
    monkeypatch.delenv("SHUDDHO_STAGING_SYNTHETIC_ACCOUNT", raising=False)
    with pytest.raises(probe.ScheduledProfileProbeFailure, match="ALLOW_SCHEDULED_PROFILES"):
        probe.require_guard()


@pytest.mark.parametrize(("scenario", "has_prior", "has_edit", "error"), [
    ("daily_coworker", True, False, "requires an independently reviewed source-edit"),
    ("daily_coworker", False, True, "permitted only for a second daily"),
    ("weekly_coworker", False, True, "permitted only for a second daily"),
])
def test_source_edit_receipt_is_required_only_for_second_daily_probe(
    monkeypatch, tmp_path, scenario, has_prior, has_edit, error,
):
    # These config failures must occur before any authenticated network call.
    from argparse import Namespace
    import json

    state = tmp_path / "state.json"
    state.write_text(json.dumps({"schema_version": 1, "scenario": scenario}))
    monkeypatch.setenv("SHUDDHO_STAGING_ALLOW_SCHEDULED_PROFILES", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_SYNTHETIC_ACCOUNT", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_API_BASE_URL", "https://stage.example.test")
    monkeypatch.setenv("SHUDDHO_STAGING_TOKEN_A", "fake-token")
    monkeypatch.setattr(probe.httpx, "Client", lambda **_: (_ for _ in ()).throw(
        AssertionError("no network before source-edit configuration is validated")))
    args = Namespace(
        state=state,
        prior_evidence=tmp_path / "day7.json" if has_prior else None,
        source_edit_receipt=tmp_path / "edit.json" if has_edit else None,
    )
    with pytest.raises(probe.ScheduledProfileProbeFailure, match=error):
        probe.verify(args)


def test_second_day_verify_parser_exposes_source_edit_receipt():
    parsed = probe.build_parser().parse_args([
        "verify", "--rollout", "rollout.json", "--provider-policy-plan", "plan.json",
        "--state", "state.json", "--operator-case-reference", "CASE-7",
        "--output", "day8.json", "--prior-evidence", "day7.json",
        "--source-edit-receipt", "edit.json",
    ])
    assert str(parsed.source_edit_receipt) == "edit.json"


def test_scenario_contracts_are_explicit_and_bounded():
    assert probe.SCENARIOS["daily_coworker"] == {
        "profile": "briefing",
        "schedule": {"daily"},
    }
    assert probe.SCENARIOS["weekly_coworker"] == {
        "profile": "briefing",
        "schedule": {"weekly"},
    }
    assert probe.SCENARIOS["deadline_coworker"]["profile"] == "deadline"
    assert probe.SCENARIOS["goal_driven_proactivity"]["profile"] == "proactive"


def test_future_expiry_rejects_missing_naive_or_past_values():
    with pytest.raises(probe.ScheduledProfileProbeFailure, match="explicit expiry"):
        probe.require_future_expiry(None)
    with pytest.raises(probe.ScheduledProfileProbeFailure, match="timezone-aware"):
        probe.require_future_expiry("2030-01-01T00:00:00")
    with pytest.raises(probe.ScheduledProfileProbeFailure, match="future"):
        probe.require_future_expiry("2020-01-01T00:00:00+00:00")
    assert probe.require_future_expiry("2030-01-01T00:00:00+00:00")


def test_clean_origin_rejects_non_https_or_path():
    assert probe.clean_origin("https://stage.example.test") == "https://stage.example.test"
    for value in (
        "http://stage.example.test",
        "https://stage.example.test/api",
        "https://user:pass@stage.example.test",
    ):
        with pytest.raises(probe.ScheduledProfileProbeFailure):
            probe.clean_origin(value)



@pytest.mark.parametrize("unsafe_origin", [
    "https://localhost",
    "https://127.0.0.1",
    "https://10.0.0.1",
    "https://192.168.1.1",
    "https://stage.example.test\t",
    "https://stage.example.test\n",
    "https://stage.example.test:99999",
    "https://stage.example.test///",
    "https://stage.example.test?",
    "https://stage.example.test#",
])
def test_clean_origin_rejects_unsafe_credential_destinations(unsafe_origin):
    # The daily briefing probe sends SHUDDHO_STAGING_TOKEN_A to this origin.
    with pytest.raises(probe.ScheduledProfileProbeFailure, match="SHUDDHO_STAGING_API_BASE_URL"):
        probe.clean_origin(unsafe_origin)


def test_clean_origin_accepts_single_slash_and_valid_tls_port():
    assert probe.clean_origin("https://stage.example.test/") == "https://stage.example.test"
    assert probe.clean_origin("https://stage.example.test:443/") == "https://stage.example.test:443"


def test_simple_reminder_is_not_misclassified_as_agent_backed_goal_run():
    assert "scheduled_reminder" not in probe.SCENARIOS


def test_one_completion_notification_contract_accepts_one_completed_notice():
    notice = {"id": "notice-1", "kind": "automation_completed"}
    assert probe.require_one_completion_notification([notice]) is notice


@pytest.mark.parametrize("notices", [
    [],
    [{"id": "start-1", "kind": "automation_started"}],
    [{"id": "done-1", "kind": "automation_completed"},
     {"id": "done-2", "kind": "automation_completed"}],
    [{"id": "start-1", "kind": "automation_started"},
     {"id": "done-1", "kind": "automation_completed"}],
    [{"kind": "automation_completed"}],
])
def test_one_completion_notification_contract_rejects_noncanonical_notices(notices):
    with pytest.raises(probe.ScheduledProfileProbeFailure,
                       match="exactly one completion notification"):
        probe.require_one_completion_notification(notices)


class _ScopeResponse:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


@pytest.mark.parametrize("change", [
    "connector", "memory", "stale_revision", "float_revision", "empty_documents", "wrong_goal",
    "missing_project", "unlinked_project_document",
])
def test_daily_scope_fails_closed_on_unapproved_read_authority(change):
    automation = {
        "goal_id": "goal-1", "goal_revision": 2,
        "connector_read_grant_ids": [],
    }
    goal = {"id": "goal-1", "revision": 2, "state": "active", "project_id": "project-1",
            "authorized_resources": [{"kind": "document", "reference": "doc-1"}]}
    project = {"id": "project-1", "resources": [
        {"resource_type": "document", "resource_id": "doc-1", "title": "Doc 1"},
    ]}
    if change == "connector":
        automation["connector_read_grant_ids"] = ["external-read-grant"]
    elif change == "memory":
        goal["authorized_resources"].append({"kind": "memory_namespace", "reference": "private"})
    elif change == "stale_revision":
        goal["revision"] = 3
    elif change == "float_revision":
        goal["revision"] = 2.0
    elif change == "empty_documents":
        goal["authorized_resources"] = []
    elif change == "wrong_goal":
        goal["id"] = "goal-2"
    elif change == "missing_project":
        goal["project_id"] = None
    elif change == "unlinked_project_document":
        project["resources"] = []

    class Client:
        def get(self, path, **kwargs):
            assert kwargs["headers"]["Authorization"] == "Bearer synthetic-token"
            if path == "/api/v1/goals/goal-1":
                return _ScopeResponse(goal)
            if path == "/api/v1/projects/project-1":
                return _ScopeResponse(project)
            raise AssertionError(f"Unexpected GET {path}")

    with pytest.raises(probe.ScheduledProfileProbeFailure):
        probe.load_authorized_daily_scope(Client(), "synthetic-token", automation)


def test_daily_scope_is_bound_to_live_owner_goal_and_pinned_documents():
    automation = {"goal_id": "goal-1", "goal_revision": 2,
                  "connector_read_grant_ids": []}
    goal = {"id": "goal-1", "revision": 2, "state": "active", "project_id": "project-1",
            "authorized_resources": [{"kind": "document", "reference": "doc-1"},
                                     {"kind": "document", "reference": "doc-2"}]}
    project = {"id": "project-1", "resources": [
        {"resource_type": "document", "resource_id": "doc-1"},
        {"resource_type": "document", "resource_id": "doc-2"},
    ]}

    class Client:
        def get(self, path, **kwargs):
            return _ScopeResponse(goal if path == "/api/v1/goals/goal-1" else project)

    scope = probe.load_authorized_daily_scope(Client(), "synthetic-token", automation)
    assert scope == {"goal_id": "goal-1", "goal_revision": 2, "project_id": "project-1",
                     "authorized_document_ids": ["doc-1", "doc-2"]}
    probe.require_daily_run_scope(["doc-1", "doc-2"], scope)
    with pytest.raises(probe.ScheduledProfileProbeFailure):
        probe.require_daily_run_scope(["doc-1", "not-approved"], scope)


def test_verify_rejects_unapproved_daily_run_pins_before_writing_evidence(monkeypatch, tmp_path):
    from argparse import Namespace
    import json

    class Response:
        status_code = 200

        def json(self):
            return {"id": "run-1", "state": "completed",
                    "document_ids": ["doc-evil"], "input_version_ids": ["v-evil"]}

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, path, **_kwargs):
            assert path == "/api/v1/agent-runs/run-1"
            return Response()

    release = {"release_id": "release-1"}
    state = {
        "schema_version": 1, "scenario": "daily_coworker",
        "release": release, "owner_id": "owner-1", "automation_id": "automation-1",
        "automation_revision": 1, "timezone": "Asia/Dhaka",
        "schedule": {"kind": "daily", "hour": 8, "minute": 0, "weekdays": []},
        "run_profile": "briefing", "output_language": "en",
        "quiet_hours": {"start": "22:00", "end": "07:00"},
        "overlap_policy": "skip", "catchup_window_seconds": 3600,
        "expires_at": "2030-01-01T00:00:00+00:00",
        "schedule_applied_revision": 1, "schedule_applied_enabled": True,
        "synthetic_account_label": "test-synthetic", "prepared_at": "2026-11-12T01:30:00Z",
        "baseline_occurrence_ids": [], "baseline_notification_ids": [],
        "goal_id": "goal-1", "goal_revision": 1, "project_id": "project-1",
        "authorized_document_ids": ["doc-1"],
    }
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state))
    current = {
        "owner_id": "owner-1", "automation": {
            "revision": 1, "expires_at": "2030-01-01T00:00:00+00:00",
            "schedule_applied_revision": 1, "schedule_applied_enabled": True,
            "timezone": state["timezone"], "schedule": state["schedule"],
            "run_profile": state["run_profile"], "output_language": state["output_language"],
            "quiet_hours": state["quiet_hours"], "overlap_policy": state["overlap_policy"],
            "catchup_window_seconds": state["catchup_window_seconds"],
        },
        "daily_scope": {"goal_id": "goal-1", "goal_revision": 1, "project_id": "project-1",
                        "authorized_document_ids": ["doc-1"]},
        "history": [{"occurrence_id": "occ-1", "trigger_type": "schedule", "automation_revision": 1,
                     "occurrence_state": "accepted", "run_state": "completed",
                     "run_id": "run-1", "due_at": "2026-11-12T02:00:00Z"}],
        "notifications": [
            {"id": "done", "automation_id": "automation-1", "occurrence_id": "occ-1",
             "kind": "automation_completed"},
        ],
    }
    monkeypatch.setenv("SHUDDHO_STAGING_ALLOW_SCHEDULED_PROFILES", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_SYNTHETIC_ACCOUNT", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_API_BASE_URL", "https://stage.example.test")
    monkeypatch.setenv("SHUDDHO_STAGING_TOKEN_A", "fake-token")
    monkeypatch.setattr(probe.httpx, "Client", lambda **_kwargs: Client())
    monkeypatch.setattr(probe, "release_identity", lambda *_args, **_kwargs: release)
    monkeypatch.setattr(probe, "load_owned", lambda *_args: current)
    clock = iter((0, 0, 2))
    monkeypatch.setattr(probe.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(probe.time, "sleep", lambda *_args: None)
    args = Namespace(
        state=path, rollout=tmp_path / "rollout.json",
        provider_policy_plan=tmp_path / "plan.json",
        output=tmp_path / "evidence.json", prior_evidence=None,
        operator_case_reference="CASE-7", timeout=1, poll_interval=1,
    )
    with pytest.raises(probe.ScheduledProfileProbeFailure,
                       match="owner-approved documents"):
        probe.verify(args)
    assert not args.output.exists()


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX mode contract")
def test_scheduled_profile_prepare_state_is_private_with_umask_022(
    monkeypatch, tmp_path,
):
    """Real prepare() must not expose owner, automation or document scope."""
    import argparse
    import os
    import stat

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    snapshot = {
        "owner_id": "owner-synthetic",
        "automation": {
            "revision": 1, "timezone": "Asia/Dhaka",
            "schedule": {"kind": "daily", "hour": 8, "minute": 0, "weekdays": []},
            "run_profile": "briefing", "output_language": "en",
            "quiet_hours": {"start": "22:00", "end": "07:00"},
            "overlap_policy": "skip", "catchup_window_seconds": 3600,
            "expires_at": "2030-01-01T00:00:00+00:00",
            "schedule_applied_revision": 1, "schedule_applied_enabled": True,
        },
        "daily_scope": {
            "goal_id": "goal-1", "goal_revision": 1, "project_id": "project-1",
            "authorized_document_ids": ["private-doc-1"],
        },
        "history": [], "notifications": [],
    }
    monkeypatch.setattr(probe, "require_guard", lambda: None)
    monkeypatch.setattr(probe, "clean_origin", lambda origin: origin)
    monkeypatch.setattr(probe, "env", lambda name: {
        "SHUDDHO_STAGING_API_BASE_URL": "https://stage.example.test",
        "SHUDDHO_STAGING_TOKEN_A": "synthetic-token",
        "SHUDDHO_STAGING_SYNTHETIC_ACCOUNT_LABEL": "synthetic-label",
    }[name])
    monkeypatch.setattr(probe.httpx, "Client", lambda **_kwargs: Client())
    monkeypatch.setattr(probe, "release_identity", lambda *_args, **_kwargs: {"release_id": "release-1"})
    monkeypatch.setattr(probe, "load_owned", lambda *_args: snapshot)
    state_path = tmp_path / "schedule-state.json"
    args = argparse.Namespace(
        scenario="daily_coworker", automation_id="automation-1",
        rollout=tmp_path / "rollout.json",
        provider_policy_plan=tmp_path / "provider.json", state=state_path,
    )
    old_mask = os.umask(0o022)
    try:
        result = probe.prepare(args)
    finally:
        os.umask(old_mask)
    assert result["owner_id"] == "owner-synthetic"
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    assert "private-doc-1" in state_path.read_text(encoding="utf-8")


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX private publication contract")
@pytest.mark.parametrize("kind", ["original", "existing_report", "symlink", "dangling_symlink", "hardlink"])
def test_scheduled_profile_private_writer_preserves_existing_evidence(tmp_path, kind):
    import os

    original = tmp_path / "day7.json"
    original.write_bytes(b'{"original":true}\n')
    original.chmod(0o644)
    if kind == "original":
        output = original
    else:
        output = tmp_path / "day8.json"
        if kind == "existing_report":
            output.write_bytes(b'{"earlier":true}\n')
        elif kind == "symlink":
            output.symlink_to(original)
        elif kind == "dangling_symlink":
            output.symlink_to(tmp_path / "absent.json")
        else:
            os.link(original, output)
    before = output.lstat()
    existing_bytes = output.read_bytes() if kind != "dangling_symlink" else None
    with pytest.raises(probe.ScheduledProfileProbeFailure, match="existing private operator evidence"):
        probe.write_private_evidence(output, {"run_id": "day8"})
    assert original.read_bytes() == b'{"original":true}\n'
    assert output.lstat().st_ino == before.st_ino
    assert output.lstat().st_mode == before.st_mode
    if existing_bytes is not None:
        assert output.read_bytes() == existing_bytes
    else:
        assert output.is_symlink() and not output.exists()


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX file mode contract")
def test_scheduled_profile_private_writer_publishes_new_receipt(tmp_path):
    import json
    import stat

    output = tmp_path / "day8.json"
    probe.write_private_evidence(output, {"run_id": "day8"})
    assert json.loads(output.read_bytes()) == {"run_id": "day8"}
    assert stat.S_IMODE(output.stat().st_mode) == 0o600


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX atomicity contract")
def test_scheduled_profile_private_writer_preserves_competing_receipt(monkeypatch, tmp_path):
    import os

    output = tmp_path / "day8.json"
    probe.require_fresh_evidence_path(output)
    native_link = os.link

    def competing_link(source, target):
        output.write_bytes(b'{"other":true}\n')
        native_link(source, target)

    monkeypatch.setattr(os, "link", competing_link)
    with pytest.raises(probe.ScheduledProfileProbeFailure, match="existing private operator evidence"):
        probe.write_private_evidence(output, {"run_id": "day8"})
    assert output.read_bytes() == b'{"other":true}\n'
    assert list(tmp_path.iterdir()) == [output]


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX atomicity contract")
def test_scheduled_profile_private_writer_failed_commit_leaves_no_partial(monkeypatch, tmp_path):
    import os

    output = tmp_path / "schedule-state.json"

    def deny_link(*_args, **_kwargs):
        raise OSError("synthetic-private-path-token")

    monkeypatch.setattr(os, "link", deny_link)
    with pytest.raises(probe.ScheduledProfileProbeFailure, match="private operator evidence") as exc:
        probe.write_private_evidence(output, {"owner_id": "synthetic-owner"})
    assert "synthetic-private-path-token" not in str(exc.value)
    assert not output.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("command", ["prepare", "verify", "pause_two_day"])
@pytest.mark.parametrize("kind", ["file", "dangling_symlink"])
def test_scheduled_profile_rejects_reused_destination_before_network(monkeypatch, tmp_path, command, kind):
    import argparse
    import json

    state = tmp_path / "state.json"
    state.write_text(json.dumps({
        "schema_version": 1, "scenario": "daily_coworker", "automation_revision": 1,
        "schedule_applied_revision": 1, "schedule_applied_enabled": True,
    }), encoding="utf-8")
    original = tmp_path / "day7.json"
    original.write_bytes(b'{"original":true}\n')
    output = original
    if kind == "dangling_symlink":
        output = tmp_path / "occupied.json"
        output.symlink_to(tmp_path / "absent.json")
    before = output.lstat()
    monkeypatch.setenv("SHUDDHO_STAGING_ALLOW_SCHEDULED_PROFILES", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_SYNTHETIC_ACCOUNT", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_API_BASE_URL", "https://stage.example.test")
    monkeypatch.setenv("SHUDDHO_STAGING_TOKEN_A", "synthetic-token")
    monkeypatch.setattr(probe.httpx, "Client", lambda **_kwargs: pytest.fail("no authenticated requests allowed"))
    args = argparse.Namespace(
        scenario="daily_coworker", automation_id="automation-1",
        state=output if command == "prepare" else state, output=output,
        rollout=tmp_path / "rollout.json", provider_policy_plan=tmp_path / "policy.json",
        prior_evidence=None, source_edit_receipt=None, first_evidence=original,
        second_evidence=original, operator_case_reference="CASE-7", timeout=1, poll_interval=1,
    )
    with pytest.raises(probe.ScheduledProfileProbeFailure, match="existing private operator evidence"):
        getattr(probe, command)(args)
    assert original.read_bytes() == b'{"original":true}\n'
    assert output.lstat().st_ino == before.st_ino


@pytest.mark.parametrize(("case", "error"), [
    ("new_unmatched_same_automation", "unexpected new notification"),
    ("new_notice_other_automation", None),
    ("old_notice_in_prepared_baseline", None),
    ("missing_occurrence_revision", "occurrence revision"),
    ("different_occurrence_revision", "occurrence revision"),
    ("boolean_occurrence_revision", "occurrence revision"),
    ("float_occurrence_revision", "occurrence revision"),
    ("second_day", None),
    ("prior_artifact_replaced", "Original Day 7 artifact"),
    ("prior_artifact_unpinned", "Original Day 7 artifact"),
    ("legacy_prior_schema", "Prior daily briefing evidence"),
    ("prior_different_schedule", "Prior daily briefing evidence"),
    ("prior_different_revision", "Prior daily briefing evidence"),
])
def test_daily_verify_binds_schedule_history_and_counts_scoped_notices(
    monkeypatch, tmp_path, case, error,
):
    from argparse import Namespace
    import json

    release = {"release_id": "synthetic-release"}
    existing = {
        "id": "old-notice", "automation_id": "automation-1",
        "occurrence_id": "old-occ", "kind": "automation_completed",
    }
    extra = {
        "id": "extra-notice",
        "automation_id": (
            "automation-other" if case == "new_notice_other_automation" else "automation-1"
        ),
        "occurrence_id": "unexpected-occurrence",
        "kind": "automation_completed",
    }
    state = {
        "schema_version": 1, "scenario": "daily_coworker",
        "release": release, "owner_id": "owner-1", "automation_id": "automation-1",
        "automation_revision": 1, "timezone": "Asia/Dhaka",
        "schedule": {"kind": "daily", "hour": 8, "minute": 0, "weekdays": []},
        "run_profile": "briefing", "output_language": "en",
        "quiet_hours": {"start": "22:00", "end": "07:00"},
        "overlap_policy": "skip", "catchup_window_seconds": 3600,
        "expires_at": "2030-01-01T00:00:00+00:00",
        "schedule_applied_revision": 1, "schedule_applied_enabled": True,
        "synthetic_account_label": "synthetic-owner",
        "prepared_at": "2026-11-12T01:30:00+00:00",
        "baseline_occurrence_ids": [],
        "baseline_notification_ids": (
            ["old-notice"] if case == "old_notice_in_prepared_baseline" else []
        ),
        "goal_id": "goal-1", "goal_revision": 1, "project_id": "project-1",
        "authorized_document_ids": ["doc-1"],
    }
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    current = {
        "owner_id": "owner-1",
        "automation": {
            "revision": 1,
            "expires_at": "2030-01-01T00:00:00+00:00",
            "schedule_applied_revision": 1, "schedule_applied_enabled": True,
            "timezone": state["timezone"], "schedule": state["schedule"],
            "run_profile": state["run_profile"], "output_language": state["output_language"],
            "quiet_hours": state["quiet_hours"], "overlap_policy": state["overlap_policy"],
            "catchup_window_seconds": state["catchup_window_seconds"],
        },
        "daily_scope": {
            "goal_id": "goal-1", "goal_revision": 1,
            "project_id": "project-1", "authorized_document_ids": ["doc-1"],
        },
        "history": [{
            "occurrence_id": "occ-1", "trigger_type": "schedule",
            "automation_revision": 1,
            "occurrence_state": "accepted", "run_state": "completed",
            "run_id": "run-1", "due_at": "2026-11-12T02:00:00+00:00",
        }],
        "notifications": [
            {"id": "completed-1", "automation_id": "automation-1",
             "occurrence_id": "occ-1", "kind": "automation_completed"},
            existing if case == "old_notice_in_prepared_baseline" else extra,
        ],
    }
    revisions = {
        "missing_occurrence_revision": None,
        "different_occurrence_revision": 2,
        "boolean_occurrence_revision": True,
        "float_occurrence_revision": 1.0,
    }
    if case in revisions:
        current["notifications"].pop()
        if revisions[case] is None:
            del current["history"][0]["automation_revision"]
        else:
            current["history"][0]["automation_revision"] = revisions[case]
    prior_path = source_edit_path = None
    prior_changes = {
        "second_day": {},
        "prior_artifact_replaced": {},
        "prior_artifact_unpinned": {},
        "legacy_prior_schema": {"schema_version": 3},
        "prior_different_schedule": {"temporal_schedule_id": "shuddho-automation-other"},
        "prior_different_revision": {"occurrence_automation_revision": 2},
    }
    if case in prior_changes:
        current["notifications"].pop()
        prior = {
            **current["daily_scope"],
            "schema_version": 4, "evidence_kind": "pa10_scheduled_profile",
            "status": "passed", "scenario": "daily_coworker", "release": release,
            "owner_id": "owner-1", "automation_id": "automation-1",
            "temporal_schedule_id": "shuddho-automation-automation-1",
            "occurrence_automation_revision": 1,
            "run_id": "prior-run", "input_version_ids": ["v1"],
            **prior_changes[case],
        }
        if case != "prior_artifact_unpinned":
            _, prior_task, _ = _daily_artifact_fixture("prior-run", "v1")
            prior["artifact_readback"] = {"task_id": prior_task["id"], "artifacts": {
                item["filename"]: {key: item[key] for key in ("id", "sha256", "byte_size")}
                for item in prior_task["artifacts"]
            }}
            if case == "prior_artifact_replaced":
                prior["artifact_readback"]["artifacts"]["daily-plan.txt"]["sha256"] = "0" * 64
        prior_path = tmp_path / "day7.json"
        prior_path.write_text(json.dumps(prior), encoding="utf-8")
        source_edit_path = tmp_path / "source-edit.json"
        source_edit_path.write_text(json.dumps({
            "document_id": "doc-1", "previous_version_id": "v1", "new_version_id": "v2",
        }), encoding="utf-8")

    import httpx

    current_run, _, current_responses = _daily_artifact_fixture("run-1", "v2" if prior_path else "v1")
    prior_run, _, prior_responses = _daily_artifact_fixture("prior-run", "v1")
    artifact_responses = current_responses | prior_responses

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, path, **_kwargs):
            if path == "/api/v1/agent-runs/prior-run":
                assert case in {"second_day", "prior_artifact_replaced", "prior_artifact_unpinned"}
                return _ScopeResponse(prior_run)
            if path == "/api/v1/agent-runs/run-1":
                return _ScopeResponse(current_run)
            item = artifact_responses[path]
            return httpx.Response(200, content=item) if isinstance(item, bytes) else _ScopeResponse(item)

    monkeypatch.setenv("SHUDDHO_STAGING_ALLOW_SCHEDULED_PROFILES", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_SYNTHETIC_ACCOUNT", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_API_BASE_URL", "https://stage.example.test")
    monkeypatch.setenv("SHUDDHO_STAGING_TOKEN_A", "synthetic-token")
    monkeypatch.setattr(probe.httpx, "Client", lambda **_kwargs: Client())
    monkeypatch.setattr(probe, "release_identity", lambda *_args, **_kwargs: release)
    monkeypatch.setattr(probe, "load_owned", lambda *_args: current)
    clock = iter((0, 0, 2))
    monkeypatch.setattr(probe.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(probe.time, "sleep", lambda *_args: None)
    args = Namespace(
        state=state_path, rollout=tmp_path / "rollout.json",
        provider_policy_plan=tmp_path / "provider.json",
        output=tmp_path / "verified.json", prior_evidence=prior_path,
        source_edit_receipt=source_edit_path,
        operator_case_reference="CASE-7", timeout=1, poll_interval=1,
    )
    if error is None:
        report = probe.verify(args)
        assert report["status"] == "passed"
        assert report["schema_version"] == 4
        assert report["new_notification_count"] == 1
        assert report["temporal_schedule_id"] == "shuddho-automation-automation-1"
        assert report["occurrence_automation_revision"] == 1
        assert report["artifact_readback"]["task_id"] == "task-run-1"
        assert set(report["artifact_readback"]["artifacts"]) == probe.DAILY_ARTIFACT_NAMES
        if prior_path is not None:
            assert report["prior_run_artifact_readback"] == prior["artifact_readback"]
            assert report["prior_run_input_version_ids"] == ["v1"]
            assert report["input_version_ids"] == ["v2"]
        assert args.output.exists()
    else:
        with pytest.raises(
            probe.ScheduledProfileProbeFailure,
            match=error,
        ):
            probe.verify(args)
        assert not args.output.exists()


PREPARED_DAILY_PROFILE = {
    "timezone": "Asia/Dhaka",
    "schedule": {"kind": "daily", "hour": 8, "minute": 0, "weekdays": []},
    "run_profile": "briefing",
    "output_language": "en",
    "quiet_hours": {"start": "22:00", "end": "07:00"},
    "overlap_policy": "skip",
    "catchup_window_seconds": 3600,
}


def test_daily_prepared_profile_accepts_identical_owner_authorized_runtime_readback():
    from copy import deepcopy

    state = deepcopy(PREPARED_DAILY_PROFILE)
    automation = deepcopy(PREPARED_DAILY_PROFILE)
    probe.require_prepared_daily_profile(state, automation)


@pytest.mark.parametrize(("field", "unexpected"), [
    ("timezone", "UTC"),
    ("schedule", {"kind": "daily", "hour": 9, "minute": 0, "weekdays": []}),
    ("run_profile", "deadline"),
    ("output_language", "bn"),
    ("quiet_hours", {"start": "23:00", "end": "07:00"}),
    ("overlap_policy", "allow"),
    ("catchup_window_seconds", 7200),
])
def test_daily_prepared_profile_rejects_unrevisioned_policy_drift(
    field, unexpected,
):
    from copy import deepcopy

    state = deepcopy(PREPARED_DAILY_PROFILE)
    automation = deepcopy(PREPARED_DAILY_PROFILE)
    automation[field] = unexpected
    with pytest.raises(probe.ScheduledProfileProbeFailure, match="prepared|drift"):
        probe.require_prepared_daily_profile(state, automation)


@pytest.mark.parametrize("missing", [
    "timezone", "schedule", "run_profile", "output_language",
    "quiet_hours", "overlap_policy", "catchup_window_seconds",
])
def test_daily_prepared_profile_rejects_incomplete_runtime_or_evidence_scope(missing):
    from copy import deepcopy

    state = deepcopy(PREPARED_DAILY_PROFILE)
    automation = deepcopy(PREPARED_DAILY_PROFILE)
    automation.pop(missing)
    with pytest.raises(probe.ScheduledProfileProbeFailure, match="prepared|drift"):
        probe.require_prepared_daily_profile(state, automation)


@pytest.mark.parametrize("defect", ["timezone", "state_schema", "state_revision", "live_revision", "live_applied", "state_goal", "live_goal"])
def test_day7_verify_invokes_prepared_profile_readback_gate(monkeypatch, tmp_path, defect):
    """A changed policy or malformed numeric identity must block an otherwise valid receipt."""
    from argparse import Namespace
    from copy import deepcopy
    import json

    release = {"release_id": "synthetic-release"}
    state = {
        "schema_version": 1, "scenario": "daily_coworker",
        "release": release, "owner_id": "owner-1",
        "automation_id": "automation-1", "automation_revision": 1,
        **deepcopy(PREPARED_DAILY_PROFILE),
        "expires_at": "2030-01-01T00:00:00+00:00",
        "schedule_applied_revision": 1, "schedule_applied_enabled": True,
        "synthetic_account_label": "synthetic-owner",
        "prepared_at": "2026-11-12T01:30:00+00:00",
        "baseline_occurrence_ids": [], "baseline_notification_ids": [],
        "goal_id": "goal-1", "goal_revision": 1, "project_id": "project-1",
        "authorized_document_ids": ["doc-1"],
    }
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    current = {
        "owner_id": "owner-1",
        "automation": {
            **deepcopy(PREPARED_DAILY_PROFILE),
            "timezone": "UTC" if defect == "timezone" else PREPARED_DAILY_PROFILE["timezone"],
            "revision": 1,
            "expires_at": "2030-01-01T00:00:00+00:00",
            "schedule_applied_revision": 1, "schedule_applied_enabled": True,
        },
        "daily_scope": {
            "goal_id": "goal-1", "goal_revision": 1,
            "project_id": "project-1", "authorized_document_ids": ["doc-1"],
        },
        "history": [{
            "occurrence_id": "occ-1", "trigger_type": "schedule",
            "automation_revision": 1,
            "occurrence_state": "accepted", "run_state": "completed",
            "run_id": "run-1", "due_at": "2026-11-12T02:00:00+00:00",
        }],
        "notifications": [{
            "id": "completed-1", "automation_id": "automation-1",
            "occurrence_id": "occ-1", "kind": "automation_completed",
        }],
    }

    if defect == "state_schema":
        state["schema_version"] = True
    elif defect == "state_revision":
        state["automation_revision"] = 1.9
    elif defect == "live_revision":
        current["automation"]["revision"] = 1.9
    elif defect == "live_applied":
        current["automation"]["schedule_applied_revision"] = 1.0
    elif defect == "state_goal":
        state["goal_revision"] = True
    elif defect == "live_goal":
        current["daily_scope"]["goal_revision"] = 1.0
    state_path.write_text(json.dumps(state), encoding="utf-8")

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, path, **_kwargs):
            assert path == "/api/v1/agent-runs/run-1"
            return _ScopeResponse({
                "id": "run-1", "state": "completed",
                "document_ids": ["doc-1"], "input_version_ids": ["v1"],
            })

    monkeypatch.setenv("SHUDDHO_STAGING_ALLOW_SCHEDULED_PROFILES", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_SYNTHETIC_ACCOUNT", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_API_BASE_URL", "https://stage.example.test")
    monkeypatch.setenv("SHUDDHO_STAGING_TOKEN_A", "synthetic-token")
    monkeypatch.setattr(probe.httpx, "Client", lambda **_kwargs: Client())
    monkeypatch.setattr(probe, "release_identity", lambda *_args, **_kwargs: release)
    monkeypatch.setattr(probe, "load_owned", lambda *_args: current)
    clock = iter((0, 0, 2))
    monkeypatch.setattr(probe.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(probe.time, "sleep", lambda *_args: None)
    args = Namespace(
        state=state_path, rollout=tmp_path / "rollout.json",
        provider_policy_plan=tmp_path / "provider.json",
        output=tmp_path / "verified.json", prior_evidence=None,
        operator_case_reference="CASE-7", timeout=1, poll_interval=1,
    )
    with pytest.raises(probe.ScheduledProfileProbeFailure, match="[Rr]evision|schema|prepared|drift|Temporal applied"):
        probe.verify(args)
    assert not args.output.exists()


@pytest.mark.parametrize(("field", "invalid"), [
    ("timezone", "Invalid/Zone"),
    ("timezone", 123),
    ("schedule", {"kind": "daily", "hour": True, "minute": 0, "weekdays": []}),
    ("schedule", {"kind": "daily", "hour": 8, "minute": 60, "weekdays": []}),
    ("schedule", {"kind": "daily", "hour": 8, "minute": 0}),
    ("schedule", {"kind": "daily", "hour": 8, "minute": 0, "weekdays": ["mon"]}),
    ("schedule", {"kind": "daily", "hour": 8, "minute": 0, "weekdays": [], "extra": True}),
    ("quiet_hours", None),
    ("quiet_hours", {"start": "22:00", "end": "22:00"}),
    ("quiet_hours", {"start": "25:00", "end": "07:00"}),
    ("overlap_policy", "buffer_one"),
    ("catchup_window_seconds", 60),
    ("catchup_window_seconds", 7200),
    ("catchup_window_seconds", 3600.0),
])
def test_matching_daily_profile_must_still_meet_pilot_contract(field, invalid):
    from copy import deepcopy

    state = deepcopy(PREPARED_DAILY_PROFILE)
    state[field] = invalid
    with pytest.raises(probe.ScheduledProfileProbeFailure, match="Daily briefing"):
        probe.require_prepared_daily_profile(state, deepcopy(state))


def test_daily_profile_rejects_equal_but_wrongly_typed_prepared_value():
    from copy import deepcopy

    state = deepcopy(PREPARED_DAILY_PROFILE)
    state["catchup_window_seconds"] = 3600.0
    with pytest.raises(probe.ScheduledProfileProbeFailure, match="Daily briefing"):
        probe.require_prepared_daily_profile(state, deepcopy(PREPARED_DAILY_PROFILE))


def test_prepare_rejects_noncontract_daily_policy_before_writing_state(monkeypatch, tmp_path):
    from argparse import Namespace
    from copy import deepcopy

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    snapshot = {
        "owner_id": "synthetic-owner",
        "automation": {
            **deepcopy(PREPARED_DAILY_PROFILE),
            "revision": 1,
            "expires_at": "2030-01-01T00:00:00+00:00",
            "schedule_applied_revision": 1,
            "schedule_applied_enabled": True,
            "catchup_window_seconds": 60,
        },
        "daily_scope": {
            "goal_id": "goal-1", "goal_revision": 1, "project_id": "project-1",
            "authorized_document_ids": ["doc-1"],
        },
        "history": [], "notifications": [],
    }
    monkeypatch.setenv("SHUDDHO_STAGING_ALLOW_SCHEDULED_PROFILES", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_SYNTHETIC_ACCOUNT", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_API_BASE_URL", "https://stage.example.test")
    monkeypatch.setenv("SHUDDHO_STAGING_TOKEN_A", "synthetic-token")
    monkeypatch.setenv("SHUDDHO_STAGING_SYNTHETIC_ACCOUNT_LABEL", "synthetic-owner")
    monkeypatch.setattr(probe.httpx, "Client", lambda **_kwargs: Client())
    monkeypatch.setattr(probe, "release_identity", lambda *_args, **_kwargs: {"release_id": "release-1"})
    monkeypatch.setattr(probe, "load_owned", lambda *_args: snapshot)
    state = tmp_path / "state.json"
    args = Namespace(
        scenario="daily_coworker", automation_id="automation-1",
        rollout=tmp_path / "rollout.json",
        provider_policy_plan=tmp_path / "provider.json", state=state,
    )
    with pytest.raises(probe.ScheduledProfileProbeFailure, match="Daily briefing"):
        probe.prepare(args)
    assert not state.exists()



@pytest.mark.parametrize(("field", "invalid"), [("revision", True), ("revision", 1.0), ("schedule_applied_revision", True), ("schedule_applied_revision", 1.0), ("revision", None)])
def test_load_owned_rejects_untyped_active_schedule_revision_before_goal_read(field, invalid):
    automation = {**PREPARED_DAILY_PROFILE, "id": "automation-1", "state": "active",
                  "revision": 1, "schedule_applied_revision": 1, "schedule_applied_enabled": True,
                  "expires_at": "2030-01-01T00:00:00+00:00"}
    automation[field] = invalid

    class Client:
        def get(self, path, **kwargs):
            if path == "/api/v1/me":
                return _ScopeResponse({"account_id": "owner-1"})
            if path == "/api/v1/automations":
                return _ScopeResponse({"enabled": True, "automations": [automation]})
            raise AssertionError("Malformed revision must block before reading goal or history")

    with pytest.raises(probe.ScheduledProfileProbeFailure, match="revision"):
        probe.load_owned(Client(), "synthetic-token", "automation-1", "daily_coworker")


@pytest.mark.parametrize(("scenario", "profile", "completion_id", "other_run_id", "other_profile_id"), [
    ("deadline_coworker", "deadline", "dbc3053b-deab-5405-a7c7-97d19cb3b674",
     "92d85460-083a-5904-bba9-c3df7c3a0a33", "cf09f435-9c1d-5c63-b024-0ef3ba1f40a2"),
    ("goal_driven_proactivity", "proactive", "cf09f435-9c1d-5c63-b024-0ef3ba1f40a2",
     "d2f4f4f7-93d1-5765-9d63-e01c9681c544", "dbc3053b-deab-5405-a7c7-97d19cb3b674"),
])
@pytest.mark.parametrize("case", [
    "matching", "unrelated_automation", "prepared_baseline",
    "missing_completion", "missing_started", "duplicate_completion", "duplicate_started",
    "different_run", "different_profile", "different_automation", "different_start_occurrence",
    "completion_has_occurrence", "completion_missing_occurrence", "extra_same_automation",
    "empty_started_id", "reused_notice_id", "prepared_profile_changed", "briefing_profile_substitution",
])
def test_verify_deadline_and_proactive_producer_notification_bindings(
    monkeypatch, tmp_path, scenario, profile, completion_id, other_run_id, other_profile_id, case,
):
    """Exercise the full collector with the producer's two distinct notice bindings."""
    from argparse import Namespace
    import json

    import httpx

    release = {"release_id": "synthetic-release"}
    state = {
        "schema_version": 1, "scenario": scenario, "release": release,
        "owner_id": "owner-1", "automation_id": "automation-1", "automation_revision": 1,
        "timezone": "Asia/Dhaka", "schedule": {"kind": "daily", "hour": 8, "minute": 0},
        "run_profile": profile, "output_language": "bn", "quiet_hours": None,
        "overlap_policy": "skip", "catchup_window_seconds": 3600,
        "expires_at": "2030-01-01T00:00:00+00:00", "schedule_applied_revision": 1,
        "schedule_applied_enabled": True, "synthetic_account_label": "synthetic-owner",
        "prepared_at": "2026-11-12T01:30:00+00:00", "baseline_occurrence_ids": [],
        "baseline_notification_ids": ["old-notice"] if case == "prepared_baseline" else [],
    }
    automation = {
        "id": "automation-1", "state": "active", "revision": 1,
        **{key: state[key] for key in (
            "timezone", "schedule", "run_profile", "output_language", "quiet_hours",
            "overlap_policy", "catchup_window_seconds", "expires_at",
            "schedule_applied_revision", "schedule_applied_enabled",
        )},
    }
    # These fields mirror NotificationRepository.notifications. The completion
    # deliberately has no occurrence binding: the start owns that unique slot.
    started = {
        "id": "started-1", "automation_id": "automation-1", "occurrence_id": "occ-1",
        "kind": "automation_started", "title": "Scheduled work started",
        "message": "Your personal agent started the scheduled bounded run.",
        "state": "delivered", "visible_at": "2026-11-12T02:00:00+00:00",
        "read_at": None, "created_at": "2026-11-12T02:00:00+00:00",
    }
    completed = {
        **started, "id": completion_id, "occurrence_id": None, "kind": "automation_completed",
        "title": "Deadline recovery plan ready" if profile == "deadline" else "Goal-driven coworker update ready",
        "message": "Your private result is ready to review in Shuddho.",
        "visible_at": "2026-11-12T02:01:00+00:00", "created_at": "2026-11-12T02:01:00+00:00",
    }
    notices = [started, completed]
    if case in {"unrelated_automation", "prepared_baseline", "extra_same_automation"}:
        notices.append({
            **completed, "id": "old-notice" if case == "prepared_baseline" else "extra-notice",
            "automation_id": "automation-other" if case == "unrelated_automation" else "automation-1",
            "occurrence_id": "other-occurrence",
        })
    elif case == "missing_completion":
        notices.remove(completed)
    elif case == "missing_started":
        notices.remove(started)
    elif case == "duplicate_completion":
        notices.append(dict(completed))
    elif case == "duplicate_started":
        notices.append(dict(started))
    elif case == "different_run":
        completed["id"] = other_run_id
    elif case == "different_profile":
        completed["id"] = other_profile_id
    elif case == "different_automation":
        completed["automation_id"] = "automation-other"
    elif case == "different_start_occurrence":
        started["occurrence_id"] = "other-occurrence"
    elif case == "completion_has_occurrence":
        completed["occurrence_id"] = "occ-1"
    elif case == "completion_missing_occurrence":
        del completed["occurrence_id"]
    elif case == "empty_started_id":
        started["id"] = ""
    elif case == "reused_notice_id":
        started["id"] = completion_id
    elif case == "prepared_profile_changed":
        state["run_profile"] = "proactive" if profile == "deadline" else "deadline"
    elif case == "briefing_profile_substitution":
        state["run_profile"] = "briefing"
        notices.remove(started)
        completed["occurrence_id"] = "occ-1"
        completed["id"] = "unbound-completion"

    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    responses = {
        "/api/v1/me": {"account_id": "owner-1"},
        "/api/v1/automations": {"enabled": True, "automations": [automation]},
        "/api/v1/automations/automation-1/history": {"history": [{
            "occurrence_id": "occ-1", "automation_revision": 1, "trigger_type": "schedule",
            "occurrence_state": "accepted", "run_state": "completed", "run_id": "run-1",
            "due_at": "2026-11-12T02:00:00+00:00", "run_updated_at": "2026-11-12T02:01:00+00:00",
        }]},
        "/api/v1/notifications": {"notifications": notices},
    }

    def transport(request):
        assert request.method == "GET"
        assert request.headers["authorization"] == "Bearer synthetic-token"
        return httpx.Response(200, json=responses[request.url.path])

    client = httpx.Client

    def staging_client(**kwargs):
        assert kwargs.get("trust_env") is False
        assert kwargs.get("follow_redirects") is False
        return client(transport=httpx.MockTransport(transport), **kwargs)

    monkeypatch.setattr(probe.httpx, "Client", staging_client)
    monkeypatch.setattr(probe, "release_identity", lambda *_args, **_kwargs: release)
    monkeypatch.setenv("SHUDDHO_STAGING_ALLOW_SCHEDULED_PROFILES", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_SYNTHETIC_ACCOUNT", "true")
    monkeypatch.setenv("SHUDDHO_STAGING_API_BASE_URL", "https://stage.example.test")
    monkeypatch.setenv("SHUDDHO_STAGING_TOKEN_A", "synthetic-token")
    clock = iter((0, 0, 2))
    monkeypatch.setattr(probe.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(probe.time, "sleep", lambda *_args: None)
    args = Namespace(
        state=state_path, rollout=tmp_path / "rollout.json", provider_policy_plan=tmp_path / "provider.json",
        output=tmp_path / "verified.json", prior_evidence=None, source_edit_receipt=None,
        operator_case_reference="CASE-PROFILE-NOTICES", timeout=1, poll_interval=1,
    )
    if case in {"matching", "unrelated_automation", "prepared_baseline"}:
        report = probe.verify(args)
        assert report["status"] == "passed"
        assert report["schema_version"] == 1
        assert report["new_notification_count"] == 2
        assert report["started_notification_id"] == "started-1"
        assert report["completion_notification_id"] == completion_id
        assert report["run_id"] == "run-1" and report["occurrence_id"] == "occ-1"
        assert report["output_language"] == "bn"
        assert json.loads(args.output.read_text(encoding="utf-8")) == report
    else:
        with pytest.raises(probe.ScheduledProfileProbeFailure):
            probe.verify(args)
        assert not args.output.exists()


def _daily_artifact_fixture(run_id, version):
    import hashlib
    import json

    docs = ["doc-1"]
    files = {
        "daily-plan.docx": b"docx artifact",
        "daily-plan.pdf": b"pdf artifact",
        "daily-plan.txt": ("updated text from " + version).encode(),
        "source-manifest.json": json.dumps({
            "skill_id": "daily_plan", "output_language": "en",
            "delivery_status": "draft_ready",
            "sources": [{"id": version, "document_id": docs[0]}],
        }).encode(),
    }
    task = {
        "id": "task-" + run_id, "state": "completed", "skill_id": "daily_plan", "output_language": "en",
        "artifacts": [{
            "id": run_id + "-" + str(index), "filename": name,
            "byte_size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        } for index, (name, data) in enumerate(files.items())],
    }
    run = {
        "id": run_id, "state": "completed", "output_language": "en",
        "document_ids": docs, "input_version_ids": [version],
        "tool_results": [{
            "tool": "daily_plan.create", "status": "completed", "resource_type": "task",
            "resource_id": task["id"], "summary": {"task_state": "completed", "artifact_count": 4},
        }],
    }
    response_bodies = {"/api/v1/artifacts/" + item["id"] + "/content": files[item["filename"]]
                       for item in task["artifacts"]}
    response_bodies["/api/v1/tasks/" + task["id"]] = task
    return run, task, response_bodies


@pytest.mark.parametrize("defect", [None, "missing_task", "duplicate_output", "missing_output",
                                     "tampered_bytes", "wrong_source_pin", "wrong_language"])
def test_daily_artifact_readback_keeps_only_owner_bound_hashes(defect):
    import hashlib
    import json
    import httpx

    run, task, responses = _daily_artifact_fixture("run-1", "v1")
    if defect == "missing_task":
        run["tool_results"] = []
    elif defect == "duplicate_output":
        task["artifacts"][1]["filename"] = task["artifacts"][0]["filename"]
    elif defect == "missing_output":
        task["artifacts"].pop()
    elif defect == "tampered_bytes":
        responses["/api/v1/artifacts/run-1-2/content"] = b"changed after completion"
    elif defect == "wrong_source_pin":
        path = "/api/v1/artifacts/run-1-3/content"
        manifest = json.loads(responses[path])
        manifest["sources"][0]["id"] = "wrong-version"
        responses[path] = json.dumps(manifest).encode()
        task["artifacts"][3].update(byte_size=len(responses[path]),
                                    sha256=hashlib.sha256(responses[path]).hexdigest())
    elif defect == "wrong_language":
        task["output_language"] = "ar"

    def transport(request):
        assert request.method == "GET"
        assert request.headers["authorization"] == "Bearer synthetic-token"
        value = responses[request.url.path]
        return (httpx.Response(200, content=value) if isinstance(value, bytes)
                else httpx.Response(200, json=value))

    with httpx.Client(base_url="https://stage.example.test", transport=httpx.MockTransport(transport)) as client:
        if defect is None:
            receipt = probe.read_daily_artifact_receipt(client, "synthetic-token", run, "en")
            assert receipt == {"task_id": task["id"], "artifacts": {
                item["filename"]: {key: item[key] for key in ("id", "sha256", "byte_size")}
                for item in task["artifacts"]
            }}
            assert "updated text" not in json.dumps(receipt)
        else:
            with pytest.raises(probe.ScheduledProfileProbeFailure, match="artifact|task|language|source"):
                probe.read_daily_artifact_receipt(client, "synthetic-token", run, "en")
