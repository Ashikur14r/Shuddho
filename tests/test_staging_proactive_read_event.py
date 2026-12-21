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
