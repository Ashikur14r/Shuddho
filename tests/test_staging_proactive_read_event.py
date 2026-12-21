from __future__ import annotations

import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import pytest

from scripts import staging_proactive_read_event as probe


def test_guard_requires_explicit_staging_and_synthetic_account(monkeypatch):
    monkeypatch.delenv("SHUDDHO_STAGING_ALLOW_PROACTIVE_READ_EVENTS", raising=False)
    monkeypatch.delenv("SHUDDHO_STAGING_SYNTHETIC_ACCOUNT", raising=False)
    with pytest.raises(probe.ProactiveReadProbeFailure, match="ALLOW_PROACTIVE_READ_EVENTS"):
        probe.require_guard()

    monkeypatch.setenv("SHUDDHO_STAGING_ALLOW_PROACTIVE_READ_EVENTS", "true")
    with pytest.raises(probe.ProactiveReadProbeFailure, match="SYNTHETIC_ACCOUNT"):
        probe.require_guard()

    monkeypatch.setenv("SHUDDHO_STAGING_SYNTHETIC_ACCOUNT", "true")
    probe.require_guard()


def test_require_https_base_rejects_non_https_and_credentials():
    assert probe.require_https_base("https://staging.example.test/") == "https://staging.example.test"
    with pytest.raises(probe.ProactiveReadProbeFailure, match="clean HTTPS"):
        probe.require_https_base("http://staging.example.test")
    with pytest.raises(probe.ProactiveReadProbeFailure, match="clean HTTPS"):
        probe.require_https_base("https://user:pass@staging.example.test")


def test_rollout_identity_hashes_exact_release_files(tmp_path: Path, monkeypatch):
    rollout = tmp_path / "rollout.json"
    policy = tmp_path / "provider-policy.json"
    rollout.write_text(json.dumps({"release_id": "staging-20261001"}) + "\n", encoding="utf-8")
    policy.write_text(json.dumps({"schema_version": 1}) + "\n", encoding="utf-8")
    monkeypatch.setenv("SHUDDHO_STAGING_DEPLOYMENT_REFERENCE", "render:staging-deploy-123")
    value = probe.rollout_identity(rollout, policy)
    assert value["release_id"] == "staging-20261001"
    assert len(value["rollout_manifest_sha256"]) == 64
    assert len(value["provider_policy_sha256"]) == 64
    assert value["deployment_reference"] == "render:staging-deploy-123"


def test_select_grant_requires_exact_active_provider_capability():
    grants = [
        {
            "id": "grant-google-email",
            "provider": "google",
            "capability": "email_read",
            "state": "active",
        },
        {
            "id": "grant-google-calendar",
            "provider": "google",
            "capability": "calendar_read",
            "state": "active",
        },
    ]
    assert probe.select_grant(grants, "google", "email_read", None)["id"] == "grant-google-email"
    with pytest.raises(probe.ProactiveReadProbeFailure, match="exactly one"):
        probe.select_grant(grants + [grants[0] | {"id": "duplicate"}], "google", "email_read", None)


def test_select_automation_requires_exact_trigger_grant():
    automations = [
        {
            "id": "automation-1",
            "state": "active",
            "run_profile": "email",
            "schedule": {"kind": "event", "grant_id": "grant-1"},
            "connector_read_grant_ids": ["grant-1"],
        },
        {
            "id": "automation-2",
            "state": "active",
            "run_profile": "email",
            "schedule": {"kind": "event", "grant_id": "grant-2"},
            "connector_read_grant_ids": ["grant-1", "grant-2"],
        },
    ]
    assert probe.select_automation(automations, "grant-1", "email_read", None)["id"] == "automation-1"


def test_transition_evidence_requires_one_completed_occurrence_and_completion_notice():
    completion_id = str(uuid5(NAMESPACE_URL, "shuddho:email-complete:occ-new:run-new"))
    state = {
        "capability": "email_read",
        "automation_id": "automation-1",
        "baseline": {
            "snapshot_signatures": ["old|1|abc"],
            "snapshot_ids": ["old"],
            "occurrence_ids": ["occ-old"],
            "notification_ids": ["notice-old"],
            "run_ids": ["run-old"],
        },
    }
    current = {
        "snapshots": [
            {"id": "new", "provider_version": "2", "sha256": "def"},
            {"id": "old", "provider_version": "1", "sha256": "abc"},
        ],
        "history": [
            {
                "occurrence_id": "occ-new",
                "trigger_type": "event",
                "trigger_event_id": "provider-event-row-1",
                "trigger_snapshot_id": None,
                "run_id": "run-new",
                "run_state": "completed",
            },
            {
                "occurrence_id": "occ-old",
                "trigger_type": "event",
                "trigger_event_id": "provider-event-old",
                "trigger_snapshot_id": None,
                "run_id": "run-old",
                "run_state": "completed",
            },
        ],
        "notifications": [
            {
                "id": "notice-start",
                "automation_id": "automation-1",
                "occurrence_id": "occ-new",
                "kind": "automation_started",
            },
            {
                "id": completion_id,
                "automation_id": "automation-1",
                "occurrence_id": None,
                "kind": "automation_completed",
            },
            {
                "id": "notice-old",
                "automation_id": "automation-1",
                "occurrence_id": "occ-old",
                "kind": "automation_completed",
            },
        ],
        "runs": [{"id": "run-new"}, {"id": "run-old"}],
    }
    evidence = probe.transition_evidence(state, current)
    assert evidence["occurrence_id"] == "occ-new"
    assert evidence["run_id"] == "run-new"
    assert evidence["completion_notification_id"] == completion_id
    assert evidence["started_notification_id"] == "notice-start"
    assert evidence["trigger_event_id"] == "provider-event-row-1"
    assert evidence["new_snapshot_ids"] == ["new"]


def test_transition_evidence_rejects_duplicate_new_occurrences():
    state = {
        "capability": "email_read",
        "automation_id": "automation-1",
        "baseline": {
            "snapshot_signatures": [],
            "snapshot_ids": [],
            "occurrence_ids": [],
            "notification_ids": [],
            "run_ids": [],
        },
    }
    current = {
        "snapshots": [{"id": "new", "provider_version": "1", "sha256": "abc"}],
        "history": [
            {"occurrence_id": "occ-1", "trigger_type": "event", "run_id": "run-1", "run_state": "completed"},
            {"occurrence_id": "occ-2", "trigger_type": "event", "run_id": "run-2", "run_state": "completed"},
        ],
        "notifications": [],
        "runs": [{"id": "run-1"}, {"id": "run-2"}],
    }
    with pytest.raises(probe.ProactiveReadProbeFailure, match="exactly one"):
        probe.transition_evidence(state, current)


@pytest.mark.parametrize("capability,profile,trigger", [
    ("email_read", "email", "event"),
    ("calendar_read", "meeting", "meeting"),
])
@pytest.mark.parametrize("defect", [
    None, "duplicate_start", "extra_completion", "wrong_completion_id",
    "completion_claims_occurrence", "missing_start", "missing_run",
])
def test_transition_evidence_matches_real_start_finish_contract(capability, profile, trigger, defect):
    occurrence_id, run_id = "occ-real", "run-real"
    completion_id = str(uuid5(NAMESPACE_URL, f"shuddho:{profile}-complete:{occurrence_id}:{run_id}"))
    state = {
        "capability": capability,
        "automation_id": "automation-1",
        "baseline": {
            "snapshot_signatures": [], "snapshot_ids": [], "occurrence_ids": [],
            "notification_ids": [], "run_ids": [],
        },
    }
    current = {
        "snapshots": [{"id": "new", "provider_version": "1", "sha256": "abc"}],
        "history": [{
            "occurrence_id": occurrence_id, "trigger_type": trigger,
            "trigger_event_id": "event-real" if trigger == "event" else None,
            "trigger_snapshot_id": "new" if trigger == "meeting" else None,
            "run_id": run_id, "run_state": "completed",
        }],
        "notifications": [
            {"id": "start-real", "automation_id": "automation-1",
             "occurrence_id": occurrence_id, "kind": "automation_started"},
            {"id": completion_id, "automation_id": "automation-1",
             "occurrence_id": None, "kind": "automation_completed"},
            # Other automations should not inflate the count.
            {"id": "other-notice", "automation_id": "automation-2",
             "occurrence_id": "other-occ", "kind": "automation_completed"},
        ],
        "runs": [{"id": run_id}],
    }
    if defect == "duplicate_start":
        current["notifications"].append({**current["notifications"][0], "id": "duplicate-start"})
    elif defect == "extra_completion":
        current["notifications"].append({**current["notifications"][1], "id": "unrelated-completion"})
    elif defect == "wrong_completion_id":
        current["notifications"][1]["id"] = "wrong-completion"
    elif defect == "completion_claims_occurrence":
        current["notifications"][1]["occurrence_id"] = occurrence_id
    elif defect == "missing_start":
        current["notifications"].pop(0)
    elif defect == "missing_run":
        current["runs"] = []
    if defect:
        with pytest.raises(probe.ProactiveReadProbeFailure):
            probe.transition_evidence(state, current)
    else:
        evidence = probe.transition_evidence(state, current)
        assert evidence["occurrence_id"] == occurrence_id
        assert evidence["run_id"] == run_id
        assert evidence["completion_notification_id"] == completion_id
        assert evidence["started_notification_id"] == "start-real"
        assert evidence["new_notification_count"] == 2


def test_runtime_context_rejects_wrong_reviewed_source_revision(monkeypatch):
    import httpx

    monkeypatch.setenv("SHUDDHO_STAGING_EXPECTED_ENVIRONMENT", "staging")
    monkeypatch.setenv("SHUDDHO_STAGING_EXPECTED_SOURCE_REVISION", "a" * 40)
    manifest = {
        "environment": "staging",
        "source_revision": "b" * 40,
        "capabilities": dict.fromkeys(
            ("coworker", "personal_goals", "automations", "runtime_v3", "connector_reads"), True
        ),
    }
    with httpx.Client(
        base_url="https://staging.example.test",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=manifest)),
    ) as client:
        with pytest.raises(probe.ProactiveReadProbeFailure, match="approved source revision"):
            probe.runtime_context(client, "synthetic-token", {"release_id": "reviewed"})
        manifest["source_revision"] = "a" * 40
        assert probe.runtime_context(client, "synthetic-token", {"release_id": "reviewed"})[
            "source_revision"
        ] == "a" * 40


@pytest.mark.parametrize("url", [
    "https://staging.example.test/private",
    "https://staging.example.test?",
    "https://staging.example.test#",
    "https://staging.example.test:65536",
    "https://127.0.0.1",
    "https://staging.example.test\n",
])
def test_require_https_base_rejects_ambiguous_origins(url):
    with pytest.raises(probe.ProactiveReadProbeFailure):
        probe.require_https_base(url)


@pytest.mark.parametrize("defect", ["expired", "wrong_grant", "wrong_connection", "missing_expiry"])
def test_load_owned_state_rejects_inactive_or_misbound_subscription(defect):
    import httpx

    grant = {"id": "grant", "connection_id": "connection", "provider": "google",
             "capability": "email_read", "state": "active"}
    subscription = {
        "id": "sub", "grant_id": "grant", "connection_id": "connection",
        "provider": "google", "capability": "email_read", "state": "active",
        "expires_at": "2099-01-01T00:00:00+00:00", "generation": 1,
    }
    if defect == "expired":
        subscription["expires_at"] = "2000-01-01T00:00:00+00:00"
    elif defect == "wrong_grant":
        subscription["grant_id"] = "other-grant"
    elif defect == "wrong_connection":
        subscription["connection_id"] = "other-connection"
    else:
        subscription["expires_at"] = None
    response_data = {
        "/api/v1/me": {"account_id": "owner"},
        "/api/v1/connector-read-grants": {"enabled": True, "grants": [grant]},
        "/api/v1/connector-read-grants/grant/subscription": {"subscription": subscription},
        "/api/v1/automations": {"enabled": True, "automations": [{
            "id": "automation", "state": "active", "run_profile": "email",
            "schedule": {"kind": "event", "grant_id": "grant"},
            "connector_read_grant_ids": ["grant"], "revision": 1, "quiet_hours": None,
        }]},
        "/api/v1/connector-read-grants/grant/snapshots": {"snapshots": []},
        "/api/v1/automations/automation/history": {"history": []},
        "/api/v1/notifications": {"notifications": []},
        "/api/v1/agent-runs": {"runs": []},
    }
    with httpx.Client(
        base_url="https://staging.example.test",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=response_data[request.url.path])),
    ) as client:
        with pytest.raises(probe.ProactiveReadProbeFailure, match="subscription"):
            probe.load_owned_state(client, "synthetic-token", provider="google",
                                   capability="email_read", grant_id=None, automation_id=None)


@pytest.mark.parametrize("enabled", [True, False])
def test_push_receipt_counts_are_distinct_from_notices_and_provider_sends(enabled):
    import httpx

    deliveries = [
        {"id": "delivery-1", "notification_id": "notice-start", "attempts": 2, "state": "provider_accepted"},
        {"id": "delivery-2", "notification_id": "notice-start", "attempts": 1, "state": "outcome_unknown"},
        {"id": "delivery-3", "notification_id": "notice-complete", "attempts": 0, "state": "suppressed"},
        {"id": "unrelated", "notification_id": "unrelated-notice", "attempts": 7, "state": "provider_accepted"},
    ]
    request_paths = []

    def respond(request):
        request_paths.append(request.url.path)
        value = {"enabled": enabled}
        if request.url.path == "/api/v1/browser-push/deliveries":
            value["deliveries"] = deliveries
        return httpx.Response(200, json=value)

    with httpx.Client(base_url="https://staging.example.test", transport=httpx.MockTransport(respond)) as client:
        observed = probe.observe_browser_push(client, "synthetic-token", {"notice-start", "notice-complete"})
    assert observed["browser_push_provider_send_count"] is None
    if enabled:
        assert observed["browser_push_observed_delivery_count"] == 3
        assert observed["browser_push_observed_claim_attempt_count"] == 3
        assert observed["browser_push_observed_provider_accepted_count"] == 1
        assert observed["browser_push_observation_complete"] is False
    else:
        assert observed["browser_push_observed_delivery_count"] is None
        assert observed["browser_push_observed_claim_attempt_count"] is None
        assert observed["browser_push_observed_provider_accepted_count"] is None
        assert request_paths == ["/api/v1/browser-push/config"]


@pytest.mark.parametrize("defect", ["duplicate_id", "negative_attempts", "boolean_attempts"])
def test_push_receipt_rejects_ambiguous_correlated_counts(defect):
    import httpx

    deliveries = [{"id": "delivery", "notification_id": "notice", "attempts": 1, "state": "provider_accepted"}]
    if defect == "duplicate_id":
        deliveries.append(deliveries[0].copy())
    else:
        deliveries[0]["attempts"] = -1 if defect == "negative_attempts" else True

    def respond(request):
        return httpx.Response(200, json={"enabled": True, "deliveries": deliveries})

    with httpx.Client(base_url="https://staging.example.test", transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(probe.ProactiveReadProbeFailure, match="push delivery"):
            probe.observe_browser_push(client, "synthetic-token", {"notice"})


def test_rollout_identity_rejects_ambiguous_manifest(tmp_path, monkeypatch):
    rollout = tmp_path / "rollout.json"
    policy = tmp_path / "policy.json"
    rollout.write_text('{"release_id":"approved","release_id":"substituted"}', encoding="utf-8")
    policy.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("SHUDDHO_STAGING_DEPLOYMENT_REFERENCE", "render:staging")
    with pytest.raises(probe.ProactiveReadProbeFailure, match="manifest"):
        probe.rollout_identity(rollout, policy)


def test_prepare_verify_binds_authority_and_preserves_private_receipts(tmp_path, monkeypatch):
    import argparse
    import httpx

    for name, value in {
        "SHUDDHO_STAGING_ALLOW_PROACTIVE_READ_EVENTS": "true",
        "SHUDDHO_STAGING_SYNTHETIC_ACCOUNT": "true",
        "SHUDDHO_STAGING_API_BASE_URL": "https://staging.example.test",
        "SHUDDHO_STAGING_TOKEN_A": "synthetic-token",
        "SHUDDHO_STAGING_SYNTHETIC_ACCOUNT_LABEL": "provider-read-test",
        "SHUDDHO_STAGING_DEPLOYMENT_REFERENCE": "render:reviewed-release",
        "SHUDDHO_STAGING_EXPECTED_ENVIRONMENT": "staging",
        "SHUDDHO_STAGING_EXPECTED_SOURCE_REVISION": "a" * 40,
    }.items():
        monkeypatch.setenv(name, value)

    rollout = tmp_path / "rollout.json"
    policy = tmp_path / "policy.json"
    state = tmp_path / "state.json"
    output = tmp_path / "output.json"
    rollout.write_text('{"release_id":"reviewed"}', encoding="utf-8")
    policy.write_text('{"schema_version":1}', encoding="utf-8")
    completion = str(uuid5(NAMESPACE_URL, "shuddho:email-complete:occ:run"))
    values = {
        "/api/v1/runtime-manifest": {
            "environment": "staging", "source_revision": "a" * 40,
            "capabilities": dict.fromkeys(
                ("coworker", "personal_goals", "automations", "runtime_v3", "connector_reads"), True
            ),
        },
        "/api/v1/me": {"account_id": "owner"},
        "/api/v1/connector-read-grants": {"enabled": True, "grants": [{
            "id": "grant", "connection_id": "connection", "provider": "google",
            "capability": "email_read", "state": "active",
        }]},
        "/api/v1/connector-read-grants/grant/subscription": {"subscription": {
            "id": "sub", "grant_id": "grant", "connection_id": "connection",
            "provider": "google", "capability": "email_read", "state": "active",
            "expires_at": "2099-01-01T00:00:00+00:00", "generation": 1,
        }},
        "/api/v1/automations": {"enabled": True, "automations": [{
            "id": "automation", "state": "active", "run_profile": "email",
            "schedule": {"kind": "event", "grant_id": "grant"},
            "connector_read_grant_ids": ["grant"], "revision": 1, "quiet_hours": None,
        }]},
        "/api/v1/connector-read-grants/grant/snapshots": {"snapshots": []},
        "/api/v1/automations/automation/history": {"history": []},
        "/api/v1/notifications": {"notifications": []},
        "/api/v1/agent-runs": {"runs": []},
        "/api/v1/agent-runs/run/context": {"items": [{"provenance": {"snapshot_id": "changed"}}]},
        "/api/v1/browser-push/config": {"enabled": True},
        "/api/v1/browser-push/deliveries": {"enabled": True, "deliveries": [{
            "id": "push", "notification_id": completion, "attempts": 2,
            "state": "provider_accepted",
        }]},
    }
    request_paths = []

    def respond(request):
        request_paths.append(request.url.path)
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer synthetic-token"
        return httpx.Response(200, json=values[request.url.path])

    real_client = httpx.Client
    monkeypatch.setattr(probe.httpx, "Client", lambda **kwargs: real_client(
        transport=httpx.MockTransport(respond), **kwargs
    ))
    prepared_args = argparse.Namespace(
        provider="google", capability="email_read", rollout=rollout,
        provider_policy_plan=policy, state=state, grant_id=None, automation_id=None,
    )
    probe.prepare(prepared_args)
    prepared_bytes = state.read_bytes()
    before_requests = len(request_paths)
    with pytest.raises(probe.ProactiveReadProbeFailure, match="overwrite"):
        probe.prepare(prepared_args)
    assert state.read_bytes() == prepared_bytes
    assert len(request_paths) == before_requests

    values["/api/v1/connector-read-grants/grant/snapshots"]["snapshots"] = [
        {"id": "changed", "provider_version": "1", "sha256": "abc"},
    ]
    values["/api/v1/automations/automation/history"]["history"] = [{
        "occurrence_id": "occ", "trigger_type": "event", "trigger_event_id": "evt",
        "run_id": "run", "run_state": "completed",
    }]
    values["/api/v1/agent-runs"]["runs"] = [{"id": "run"}]
    values["/api/v1/notifications"]["notifications"] = [
        {"id": "started", "automation_id": "automation", "occurrence_id": "occ",
         "kind": "automation_started"},
        {"id": completion, "automation_id": "automation", "occurrence_id": None,
         "kind": "automation_completed"},
    ]
    verify_args = argparse.Namespace(
        rollout=rollout, provider_policy_plan=policy, state=state,
        output=output, timeout=1, poll_interval=1,
    )
    evidence = probe.verify(verify_args)
    assert evidence["new_notification_count"] == 2
    assert evidence["notification_count_scope"] == "owner_visible_inbox_at_readback"
    assert evidence["browser_push_observed_claim_attempt_count"] == 2
    assert evidence["browser_push_provider_send_count"] is None
    assert evidence["release"]["source_revision"] == "a" * 40
    assert evidence["run_context_snapshot_ids"] == ["changed"]
    original_output = output.read_bytes()
    before_requests = len(request_paths)
    with pytest.raises(probe.ProactiveReadProbeFailure, match="overwrite"):
        probe.verify(verify_args)
    assert output.read_bytes() == original_output
    assert len(request_paths) == before_requests
    assert state.read_bytes() == prepared_bytes
