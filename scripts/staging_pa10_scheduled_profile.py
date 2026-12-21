from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from uuid import NAMESPACE_URL, uuid5

import httpx

from services.coworker.automation_schemas import schedule_id

if __package__:
    from .staging_prerequisite_preflight import PreflightFailure, _validate_https_endpoint
else:
    from staging_prerequisite_preflight import PreflightFailure, _validate_https_endpoint


STATE_SCHEMA_VERSION = 1
LEGACY_PROFILE_EVIDENCE_SCHEMA_VERSION = 1
BRIEFING_EVIDENCE_SCHEMA_VERSION = 2
DAILY_BRIEFING_EVIDENCE_SCHEMA_VERSION = 4
PRODUCTION_NAMES = {"prod", "production"}
SCENARIOS = {
    "daily_coworker": {"profile": "briefing", "schedule": {"daily"}},
    "weekly_coworker": {"profile": "briefing", "schedule": {"weekly"}},
    "deadline_coworker": {"profile": "deadline", "schedule": {"daily", "weekly"}},
    "goal_driven_proactivity": {"profile": "proactive", "schedule": {"daily", "weekly"}},
}


class ScheduledProfileProbeFailure(RuntimeError):
    pass


def require_one_completion_notification(notices: object) -> dict:
    """Require one persisted owner notification for a completed briefing occurrence."""
    if not isinstance(notices, list) or len(notices) != 1:
        raise ScheduledProfileProbeFailure(
            "Expected exactly one completion notification for the scheduled occurrence."
        )
    notice = notices[0]
    if (
        not isinstance(notice, dict)
        or not isinstance(notice.get("id"), str)
        or not notice["id"].strip()
        or notice.get("kind") != "automation_completed"
    ):
        raise ScheduledProfileProbeFailure(
            "Expected exactly one completion notification for the scheduled occurrence."
        )
    return notice


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def require_future_expiry(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ScheduledProfileProbeFailure("Recurring briefing must have an explicit expiry.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ScheduledProfileProbeFailure("Recurring briefing expiry is not a valid ISO timestamp.") from None
    if parsed.tzinfo is None or parsed.astimezone(timezone.utc) <= datetime.now(timezone.utc):
        raise ScheduledProfileProbeFailure("Recurring briefing expiry must be a future timezone-aware timestamp.")
    return value


def require_guard() -> None:
    if os.environ.get("SHUDDHO_STAGING_ALLOW_SCHEDULED_PROFILES", "").lower() != "true":
        raise ScheduledProfileProbeFailure(
            "Set SHUDDHO_STAGING_ALLOW_SCHEDULED_PROFILES=true only in approved controlled staging."
        )
    if os.environ.get("SHUDDHO_STAGING_SYNTHETIC_ACCOUNT", "").lower() != "true":
        raise ScheduledProfileProbeFailure(
            "Set SHUDDHO_STAGING_SYNTHETIC_ACCOUNT=true only for a synthetic staging account."
        )


def env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise ScheduledProfileProbeFailure(f"{name} is required.")
    return value


def clean_origin(value: str) -> str:
    # Enforce the shared public-host/control-character/port checks *before*
    # sending the synthetic owner's bearer token to the staging API.
    try:
        _validate_https_endpoint(value, "SHUDDHO_STAGING_API_BASE_URL")
    except PreflightFailure as error:
        raise ScheduledProfileProbeFailure(str(error)) from None
    parsed = urlparse(value)
    if parsed.path not in {"", "/"} or "?" in value or "#" in value:
        raise ScheduledProfileProbeFailure(
            "SHUDDHO_STAGING_API_BASE_URL must be a clean HTTPS origin."
        )
    return value[:-1] if parsed.path == "/" else value


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_json(path: Path, label: str) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ScheduledProfileProbeFailure(
            f"Could not read {label}: {type(error).__name__}"
        ) from None
    if not isinstance(value, dict):
        raise ScheduledProfileProbeFailure(f"{label} must contain a JSON object.")
    return value


def require_fresh_evidence_path(path: Path) -> None:
    """Reject a reused receipt or state name before any authenticated request."""
    try:
        path.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        raise ScheduledProfileProbeFailure(
            f"Could not inspect private operator evidence destination: {type(error).__name__}."
        ) from None
    raise ScheduledProfileProbeFailure("Refusing to overwrite existing private operator evidence.")


def write_private_evidence(path: Path, evidence: dict) -> None:
    """Publish complete private operator evidence once, including after a race."""
    if __package__:
        from .staging_release_evidence import write_private_bytes
    else:
        from staging_release_evidence import write_private_bytes
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = (json.dumps(evidence, indent=2) + "\n").encode("utf-8")
        write_private_bytes(path, payload)
    except FileExistsError:
        raise ScheduledProfileProbeFailure(
            "Refusing to overwrite existing private operator evidence."
        ) from None
    except OSError as error:
        raise ScheduledProfileProbeFailure(
            f"Could not commit private operator evidence: {type(error).__name__}."
        ) from None


def require_publishable_evidence_path(path: Path) -> None:
    """Exercise private publication before a pause, without claiming its receipt."""
    require_fresh_evidence_path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Restrict the probe to a fresh private directory on the same filesystem.
        # Reuse the receipt writer (exclusive link plus file/directory sync),
        # including its failure sanitization and cleanup of partial writes.
        with tempfile.TemporaryDirectory(prefix=".pa10-preflight-", dir=path.parent) as directory:
            write_private_evidence(Path(directory) / "probe.json", {"preflight": True})
        if os.name == "posix":
            # The actual receipt writer must sync the output parent too.
            descriptor = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    except OSError as error:
        raise ScheduledProfileProbeFailure(
            f"Could not preflight private operator evidence destination: {type(error).__name__}."
        ) from None
    # A competing writer may have claimed the receipt while probing. The
    # final write still refuses replacement: filesystem and POST are not atomic.
    require_fresh_evidence_path(path)


def auth(token: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + token}


def json_object(response: httpx.Response, label: str) -> dict:
    if response.status_code != 200:
        raise ScheduledProfileProbeFailure(
            f"{label} returned HTTP {response.status_code}; expected 200."
        )
    try:
        value = response.json()
    except ValueError:
        raise ScheduledProfileProbeFailure(f"{label} did not return JSON.") from None
    if not isinstance(value, dict):
        raise ScheduledProfileProbeFailure(f"{label} returned an unexpected shape.")
    return value


def read_daily_runtime(client: httpx.Client, token: str) -> tuple[dict, dict]:
    from scripts.staging_release_freeze import StagingReleaseFreezeError, json_object as read_manifest
    from scripts.staging_restored_api_access import (
        RestoredAPIReadbackFailure, _validate_expected_runtime, _verify_v3_runtime,
    )
    from services.coworker.runtime_identity import WORKER_IDENTITY_KEYS

    approved_digest = env("SHUDDHO_STAGING_RUNTIME_MANIFEST_SHA256")
    if re.fullmatch(r"[0-9a-f]{64}", approved_digest) is None:
        raise ScheduledProfileProbeFailure(
            "SHUDDHO_STAGING_RUNTIME_MANIFEST_SHA256 must be the approved lowercase SHA-256."
        )
    try:
        with client.stream(
            "GET", "/api/v1/runtime-manifest/v3",
            headers={**auth(token), "Accept-Encoding": "identity"},
        ) as response:
            manifest = read_manifest(response, "daily briefing v3 runtime manifest")
        expected = {key: manifest.get(key) for key in WORKER_IDENTITY_KEYS}
        # The operator-reviewed digest binds all observed fields to the approved
        # candidate. Reuse the WP02 verifier for canonical identity and fleet parity.
        expected["runtime_manifest_sha256"] = approved_digest
        _validate_expected_runtime(expected, manifest.get("source_revision"))
        readback = _verify_v3_runtime(manifest, expected)
    except (StagingReleaseFreezeError, RestoredAPIReadbackFailure) as error:
        raise ScheduledProfileProbeFailure(f"Daily briefing v3 runtime readback rejected: {error}") from None
    return manifest, {
        **readback["runtime_identity"],
        "runtime_manifest_sha256": readback["runtime_manifest_sha256"],
        "worker_inventory_sha256": readback["worker_inventory_sha256"],
    }


def release_identity(
    client: httpx.Client,
    token: str,
    rollout_path: Path,
    provider_policy_path: Path,
    *,
    require_v3: bool = False,
) -> dict:
    rollout = load_json(rollout_path, "rollout manifest")
    load_json(provider_policy_path, "provider-policy plan")
    release_id = rollout.get("release_id")
    if not isinstance(release_id, str) or not release_id.strip():
        raise ScheduledProfileProbeFailure("Rollout manifest release_id is required.")
    runtime_identity = {}
    if require_v3:
        manifest, runtime_identity = read_daily_runtime(client, token)
    else:
        manifest = json_object(
            client.get("/api/v1/runtime-manifest", headers=auth(token)),
            "runtime manifest",
        )
    environment = env("SHUDDHO_STAGING_EXPECTED_ENVIRONMENT").strip()
    if environment.lower() in PRODUCTION_NAMES:
        raise ScheduledProfileProbeFailure(
            "SHUDDHO_STAGING_EXPECTED_ENVIRONMENT must identify non-production."
        )
    if manifest.get("environment") != environment:
        raise ScheduledProfileProbeFailure(
            "Runtime environment does not match the expected staging environment."
        )
    revision = manifest.get("source_revision")
    if (
        not isinstance(revision, str)
        or len(revision) != 40
        or revision != revision.lower()
        or any(char not in "0123456789abcdef" for char in revision)
    ):
        raise ScheduledProfileProbeFailure(
            "Runtime manifest must expose a full lowercase source revision."
        )
    capabilities = manifest.get("capabilities")
    if (
        not isinstance(capabilities, dict)
        or capabilities.get("automations") is not True
        or capabilities.get("personal_goals") is not True
    ):
        raise ScheduledProfileProbeFailure(
            "Automations and personal goals must be enabled in controlled staging."
        )
    deployment_reference = env("SHUDDHO_STAGING_DEPLOYMENT_REFERENCE").strip()
    if not deployment_reference:
        raise ScheduledProfileProbeFailure(
            "SHUDDHO_STAGING_DEPLOYMENT_REFERENCE must not be blank."
        )
    return {
        "release_id": release_id.strip(),
        "source_revision": revision,
        "environment": environment,
        "deployment_reference": deployment_reference,
        "rollout_manifest_sha256": sha256_file(rollout_path),
        "provider_policy_sha256": sha256_file(provider_policy_path),
        **runtime_identity,
    }


def load_authorized_daily_scope(client: httpx.Client, token: str, automation: dict) -> dict:
    """Bind the daily briefing's read scope to the current owner-scoped goal."""
    goal_id = automation.get("goal_id")
    revision = automation.get("goal_revision")
    grants = automation.get("connector_read_grant_ids")
    if not isinstance(goal_id, str) or not goal_id.strip() or type(revision) is not int or revision < 1:
        raise ScheduledProfileProbeFailure("Daily briefing automation has no pinned owner goal/revision.")
    if grants != []:
        raise ScheduledProfileProbeFailure("Day 7 permits document-only reads, not connector grants.")
    goal = json_object(client.get(f"/api/v1/goals/{goal_id}", headers=auth(token)),
                       "owner-approved daily briefing goal")
    if (goal.get("id") != goal_id or type(goal.get("revision")) is not int
            or goal["revision"] != revision
            or goal.get("state") != "active"):
        raise ScheduledProfileProbeFailure("Owner-approved goal identity/revision/state changed.")
    project_id = goal.get("project_id")
    if not isinstance(project_id, str) or not project_id.strip():
        raise ScheduledProfileProbeFailure(
            "Day 7 goal must be bound to an explicit owner-owned project ID."
        )
    resources = goal.get("authorized_resources")
    if (not isinstance(resources, list) or not 1 <= len(resources) <= 5
            or any(not isinstance(resource, dict)
                   or resource.get("kind") != "document"
                   or not isinstance(resource.get("reference"), str)
                   or not resource["reference"].strip() for resource in resources)):
        raise ScheduledProfileProbeFailure(
            "Day 7 goal must authorize one to five selected documents only."
        )
    documents = [resource["reference"] for resource in resources]
    if len(set(documents)) != len(documents):
        raise ScheduledProfileProbeFailure("Owner-approved goal contains duplicate documents.")
    project = json_object(
        client.get(f"/api/v1/projects/{project_id}", headers=auth(token)),
        "owner-approved briefing project",
    )
    if project.get("id") != project_id:
        raise ScheduledProfileProbeFailure("Owner-approved project identity changed.")
    project_resources = project.get("resources")
    if not isinstance(project_resources, list):
        raise ScheduledProfileProbeFailure("Owner-approved project resources have an unexpected shape.")
    linked_documents = {
        resource.get("resource_id")
        for resource in project_resources
        if isinstance(resource, dict) and resource.get("resource_type") == "document"
        and isinstance(resource.get("resource_id"), str)
    }
    if not set(documents).issubset(linked_documents):
        raise ScheduledProfileProbeFailure(
            "Every approved briefing document must remain linked to the selected project."
        )
    return {"goal_id": goal_id, "goal_revision": revision, "project_id": project_id,
            "authorized_document_ids": documents}


def require_daily_run_scope(document_ids: object, scope: dict) -> None:
    """Reject Agent run document reads outside exactly the pinned goal scope."""
    approved = scope.get("authorized_document_ids")
    if (not isinstance(document_ids, list) or not document_ids
            or any(not isinstance(item, str) or not item.strip() for item in document_ids)
            or len(set(document_ids)) != len(document_ids)
            or not isinstance(approved, list) or document_ids != approved):
        raise ScheduledProfileProbeFailure(
            "Daily briefing Agent run did not use exactly the owner-approved documents."
        )


DAILY_ARTIFACT_NAMES = frozenset({
    "daily-plan.docx", "daily-plan.pdf", "daily-plan.txt", "source-manifest.json",
})


def read_daily_artifact_receipt(client: httpx.Client, token: str, run: dict,
                                output_language: str) -> dict:
    """Read only the completed run's receipt-bound, owner-private outputs.

    Preserve hashes and identities, not document bytes or provider URLs. The
    rendered manifest verifies source provenance; semantic content still
    requires an independent human review of the edited source and briefing.
    """
    results = run.get("tool_results")
    if (not isinstance(results, list) or len(results) != 1
            or not isinstance(results[0], dict)):
        raise ScheduledProfileProbeFailure("Daily briefing requires one completed task receipt.")
    result = results[0]
    task_id = result.get("resource_id")
    summary = result.get("summary")
    if (result.get("tool") != "daily_plan.create" or result.get("status") != "completed"
            or result.get("resource_type") != "task"
            or not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", task_id)
            or not isinstance(summary, dict) or summary.get("task_state") != "completed"
            or type(summary.get("artifact_count")) is not int
            or summary["artifact_count"] != len(DAILY_ARTIFACT_NAMES)):
        raise ScheduledProfileProbeFailure("Daily briefing completed task receipt is invalid.")
    task = json_object(client.get(f"/api/v1/tasks/{task_id}", headers=auth(token)),
                       "daily briefing task")
    if (task.get("id") != task_id or task.get("state") != "completed"
            or task.get("skill_id") != "daily_plan"
            or run.get("output_language") != output_language
            or task.get("output_language") != output_language):
        raise ScheduledProfileProbeFailure("Daily briefing task identity, state or language changed.")
    rows = task.get("artifacts")
    if not isinstance(rows, list) or len(rows) != len(DAILY_ARTIFACT_NAMES):
        raise ScheduledProfileProbeFailure("Daily briefing requires exactly one artifact per output.")
    pins: dict[str, dict] = {}
    ids: set[str] = set()
    for item in rows:
        if not isinstance(item, dict):
            raise ScheduledProfileProbeFailure("Daily briefing artifact metadata is invalid.")
        name, artifact_id, digest, size = (item.get(key) for key in ("filename", "id", "sha256", "byte_size"))
        if (not isinstance(name, str) or name not in DAILY_ARTIFACT_NAMES or name in pins
                or not isinstance(artifact_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", artifact_id)
                or artifact_id in ids or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or type(size) is not int or not 0 < size <= 16 * 1024 * 1024):
            raise ScheduledProfileProbeFailure("Daily briefing artifact identity or metadata is invalid.")
        # The canonical API content route enforces owner scope and server-side
        # hash validation. Never follow a bearer download URL outside the API.
        response = client.get(f"/api/v1/artifacts/{artifact_id}/content", headers=auth(token))
        body = response.content
        if (response.status_code != 200 or len(body) != size
                or hashlib.sha256(body).hexdigest() != digest):
            raise ScheduledProfileProbeFailure("Daily briefing artifact bytes changed or were inaccessible.")
        if name == "source-manifest.json":
            try:
                manifest = json.loads(body)
            except (ValueError, UnicodeError):
                raise ScheduledProfileProbeFailure("Daily briefing artifact source manifest is invalid.") from None
            if (not isinstance(manifest, dict) or manifest.get("skill_id") != "daily_plan"
                    or manifest.get("output_language") != output_language
                    or manifest.get("delivery_status") != "draft_ready"
                    or not isinstance(manifest.get("sources"), list)):
                raise ScheduledProfileProbeFailure("Daily briefing artifact source manifest is invalid.")
            sources = manifest["sources"]
            docs = [source for source in sources if isinstance(source, dict) and "document_id" in source]
            expected = dict(zip(run["document_ids"], run["input_version_ids"]))
            if (any(not isinstance(source, dict) for source in sources)
                    or len(docs) != len(expected)
                    or any(not isinstance(source.get("document_id"), str)
                           or not isinstance(source.get("id"), str) for source in docs)
                    or {source["document_id"]: source["id"] for source in docs} != expected):
                raise ScheduledProfileProbeFailure("Daily briefing artifact source pins do not match the run.")
        pins[name] = {"id": artifact_id, "sha256": digest, "byte_size": size}
        ids.add(artifact_id)
    return {"task_id": task_id, "artifacts": pins}


DAILY_PREPARED_PROFILE_FIELDS = (
    "timezone", "schedule", "run_profile", "output_language",
    "quiet_hours", "overlap_policy", "catchup_window_seconds",
)


def require_daily_policy(profile: dict) -> None:
    """Reject a non-contract pilot policy before preparing or accepting evidence."""
    # The gate imports load_json from this module, so load the shared validator
    # lazily, after both modules have finished initialization.
    if __package__:
        from .staging_day7_two_day_gate import GateFailure, require_daily_calendar
    else:
        from staging_day7_two_day_gate import GateFailure, require_daily_calendar
    try:
        require_daily_calendar(profile)
    except GateFailure as error:
        raise ScheduledProfileProbeFailure(f"Daily briefing policy rejected: {error}") from None


def require_prepared_daily_profile(prepared: dict, automation: dict) -> None:
    """Bind the live scheduled profile to the exact owner-approved snapshot.

    An applied revision alone does not prove the actual daily time, locale,
    quiet hours or delivery policy still matches the reviewed preparation.
    Missing fields fail closed; none are inferred from a prepared receipt.
    """
    if (
        not isinstance(prepared, dict)
        or not isinstance(automation, dict)
        or any(
            field not in prepared
            or field not in automation
            or prepared[field] != automation[field]
            for field in DAILY_PREPARED_PROFILE_FIELDS
        )
    ):
        raise ScheduledProfileProbeFailure(
            "Daily briefing schedule or delivery policy drifted from the prepared owner-approved profile."
        )
    # Equal values are not proof of validity (e.g. 3600.0 == 3600).
    require_daily_policy(prepared)
    require_daily_policy(automation)


def load_owned(
    client: httpx.Client,
    token: str,
    automation_id: str,
    scenario: str,
) -> dict:
    me = json_object(client.get("/api/v1/me", headers=auth(token)), "staging account")
    owner_id = str(me.get("account_id") or "")
    if not owner_id:
        raise ScheduledProfileProbeFailure("Synthetic account has no account_id.")

    payload = json_object(
        client.get("/api/v1/automations", headers=auth(token)),
        "automations",
    )
    if payload.get("enabled") is not True:
        raise ScheduledProfileProbeFailure("Automations are disabled.")
    rows = payload.get("automations")
    if not isinstance(rows, list):
        raise ScheduledProfileProbeFailure("Automation list has an unexpected shape.")
    selected = [
        item for item in rows
        if str(item.get("id") or "") == automation_id and item.get("state") == "active"
    ]
    if len(selected) != 1:
        raise ScheduledProfileProbeFailure(
            "Expected one active owner-scoped automation with the requested id."
        )
    automation = selected[0]
    contract = SCENARIOS[scenario]
    schedule = automation.get("schedule")
    if (
        automation.get("run_profile") != contract["profile"]
        or not isinstance(schedule, dict)
        or schedule.get("kind") not in contract["schedule"]
    ):
        raise ScheduledProfileProbeFailure(
            f"Automation does not match the {scenario} profile/schedule contract."
        )

    if scenario in {"daily_coworker", "weekly_coworker"}:
        require_future_expiry(automation.get("expires_at"))
        if (
            type(automation.get("revision")) is not int
            or automation["revision"] < 1
            or type(automation.get("schedule_applied_revision")) is not int
            or automation["schedule_applied_revision"] != automation["revision"]
            or automation.get("schedule_applied_enabled") is not True
            or automation.get("schedule_error_code")
        ):
            raise ScheduledProfileProbeFailure(
                "Temporal worker has not applied the active automation revision."
            )
    daily_scope = (
        load_authorized_daily_scope(client, token, automation)
        if scenario == "daily_coworker" else {}
    )
    history = json_object(
        client.get(f"/api/v1/automations/{automation_id}/history", headers=auth(token)),
        "automation history",
    ).get("history")
    notices = json_object(
        client.get("/api/v1/notifications", headers=auth(token)),
        "notifications",
    ).get("notifications")
    if not isinstance(history, list) or not isinstance(notices, list):
        raise ScheduledProfileProbeFailure(
            "Scheduled-profile evidence endpoints returned an unexpected shape."
        )
    return {
        "owner_id": owner_id,
        "automation": automation,
        "daily_scope": daily_scope,
        "history": history,
        "notifications": notices,
    }


def prepare(args: argparse.Namespace) -> dict:
    require_guard()
    require_fresh_evidence_path(args.state)
    base_url = clean_origin(env("SHUDDHO_STAGING_API_BASE_URL"))
    token = env("SHUDDHO_STAGING_TOKEN_A")
    with httpx.Client(base_url=base_url, timeout=20, follow_redirects=False, trust_env=False) as client:
        release = release_identity(
            client, token, args.rollout, args.provider_policy_plan,
            require_v3=args.scenario == "daily_coworker",
        )
        current = load_owned(client, token, args.automation_id, args.scenario)
    revision = current["automation"].get("revision")
    if type(revision) is not int or revision < 1:
        raise ScheduledProfileProbeFailure("Active automation revision is invalid.")
    if args.scenario == "daily_coworker":
        require_daily_policy(current["automation"])
    state = {
        "schema_version": STATE_SCHEMA_VERSION,
        "evidence_kind": "pa10_scheduled_profile",
        "scenario": args.scenario,
        "release": release,
        "synthetic_account_label": env(
            "SHUDDHO_STAGING_SYNTHETIC_ACCOUNT_LABEL"
        ).strip(),
        "owner_id": current["owner_id"],
        "automation_id": args.automation_id,
        "automation_revision": revision,
        "timezone": current["automation"]["timezone"],
        "schedule": current["automation"]["schedule"],
        "run_profile": current["automation"]["run_profile"],
        "output_language": current["automation"]["output_language"],
        "quiet_hours": current["automation"].get("quiet_hours"),
        "overlap_policy": current["automation"].get("overlap_policy"),
        "catchup_window_seconds": current["automation"].get("catchup_window_seconds"),
        "expires_at": current["automation"].get("expires_at"),
        "schedule_applied_revision": current["automation"].get("schedule_applied_revision"),
        "schedule_applied_enabled": current["automation"].get("schedule_applied_enabled"),
        **current["daily_scope"],
        "baseline_occurrence_ids": sorted(
            str(item.get("occurrence_id"))
            for item in current["history"]
            if item.get("occurrence_id") is not None
        ),
        "baseline_notification_ids": sorted(
            str(item.get("id"))
            for item in current["notifications"]
            if item.get("id") is not None
        ),
        "prepared_at": utcnow_iso(),
    }
    write_private_evidence(args.state, state)
    return state


def verify(args: argparse.Namespace) -> dict:
    require_guard()
    state = load_json(args.state, "scheduled-profile state")
    if type(state.get("schema_version")) is not int or state["schema_version"] != STATE_SCHEMA_VERSION:
        raise ScheduledProfileProbeFailure(
            "Scheduled-profile state has an unexpected schema."
        )
    scenario = str(state.get("scenario") or "")
    if scenario not in SCENARIOS:
        raise ScheduledProfileProbeFailure("Scheduled-profile scenario is unsupported.")
    base_url = clean_origin(env("SHUDDHO_STAGING_API_BASE_URL"))
    token = env("SHUDDHO_STAGING_TOKEN_A")
    source_edit_path = getattr(args, "source_edit_receipt", None)
    if scenario == "daily_coworker" and args.prior_evidence is not None:
        if source_edit_path is None:
            raise ScheduledProfileProbeFailure(
                "Second natural-day verification requires an independently reviewed source-edit receipt."
            )
    elif source_edit_path is not None:
        raise ScheduledProfileProbeFailure(
            "A source-edit receipt is permitted only for a second daily briefing verification."
        )
    revision = state.get("automation_revision")
    if type(revision) is not int or revision < 1:
        raise ScheduledProfileProbeFailure("Prepared automation revision is invalid.")
    require_fresh_evidence_path(args.output)
    source_edit = (load_json(source_edit_path, "authorized source-edit receipt")
                   if source_edit_path is not None else None)
    old_occurrences = set(state.get("baseline_occurrence_ids") or [])
    old_notices = set(state.get("baseline_notification_ids") or [])
    deadline = time.monotonic() + max(1, args.timeout)
    last_error: ScheduledProfileProbeFailure | None = None

    with httpx.Client(base_url=base_url, timeout=20, follow_redirects=False, trust_env=False) as client:
        while time.monotonic() < deadline:
            try:
                release = release_identity(
                    client, token, args.rollout, args.provider_policy_plan,
                    require_v3=scenario == "daily_coworker",
                )
                if release != state.get("release"):
                    raise ScheduledProfileProbeFailure(
                        "Deployed release identity changed between prepare and verify."
                    )
                current = load_owned(
                    client, token, str(state["automation_id"]), scenario
                )
                if current["owner_id"] != state.get("owner_id"):
                    raise ScheduledProfileProbeFailure(
                        "Synthetic account identity changed during the scenario."
                    )
                daily_scope = current["daily_scope"] if scenario == "daily_coworker" else {}
                if scenario == "daily_coworker":
                    if (not daily_scope
                            or type(state.get("goal_revision")) is not int
                            or type(daily_scope.get("goal_revision")) is not int
                            or any(state.get(field) != daily_scope.get(field) for field in (
                                "goal_id", "goal_revision", "project_id", "authorized_document_ids"
                            ))):
                        raise ScheduledProfileProbeFailure(
                            "Owner-approved goal revision or selected document scope changed since preparation."
                        )
                if scenario == "daily_coworker":
                    require_prepared_daily_profile(state, current["automation"])
                if (type(current["automation"].get("revision")) is not int
                        or current["automation"]["revision"] != revision):
                    raise ScheduledProfileProbeFailure(
                        "Automation revision changed during the scenario."
                    )
                if (
                    current["automation"].get("expires_at") != state.get("expires_at")
                    or type(state.get("schedule_applied_revision")) is not int
                    or state["schedule_applied_revision"] != revision
                    or type(current["automation"].get("schedule_applied_revision")) is not int
                    or current["automation"]["schedule_applied_revision"] != revision
                    or current["automation"].get("schedule_applied_enabled") is not True
                ):
                    raise ScheduledProfileProbeFailure(
                        "Automation expiry or Temporal applied schedule state changed during the scenario."
                    )
                history = [
                    item for item in current["history"]
                    if str(item.get("occurrence_id") or "") not in old_occurrences
                ]
                if len(history) != 1:
                    raise ScheduledProfileProbeFailure(
                        f"Expected exactly one new logical occurrence; found {len(history)}."
                    )
                occurrence = history[0]
                if occurrence.get("trigger_type") != "schedule":
                    raise ScheduledProfileProbeFailure(
                        "Scheduled-profile occurrence did not use the schedule trigger."
                    )
                occurrence_revision = occurrence.get("automation_revision")
                if scenario == "daily_coworker" and (
                    type(occurrence_revision) is not int or occurrence_revision != revision
                ):
                    raise ScheduledProfileProbeFailure(
                        "Daily briefing occurrence revision does not match the approved schedule revision."
                    )
                if occurrence.get("occurrence_state") != "accepted":
                    raise ScheduledProfileProbeFailure(
                        f"Occurrence state is {occurrence.get('occurrence_state')!r}; expected 'accepted'."
                    )
                if occurrence.get("run_state") != "completed":
                    raise ScheduledProfileProbeFailure(
                        "Scheduled-profile Agent run is not completed."
                    )
                occurrence_id = str(occurrence.get("occurrence_id") or "")
                run_id = str(occurrence.get("run_id") or "")
                if not occurrence_id or not run_id:
                    raise ScheduledProfileProbeFailure(
                        "Scheduled-profile occurrence is missing its occurrence/run identity."
                    )
                # Count every *new* notice from this automation before
                # narrowing to the expected occurrence. Otherwise a notice
                # linked to an unexpected/duplicate occurrence is silently
                # hidden and the daily "one owner delivery" probe can pass.
                new_automation_notices = [
                    item for item in current["notifications"]
                    if str(item.get("id") or "") not in old_notices
                    and str(item.get("automation_id") or "") == str(state["automation_id"])
                ]
                if scenario == "daily_coworker" and (
                    len(new_automation_notices) != 1
                    or str(new_automation_notices[0].get("occurrence_id") or "") != occurrence_id
                ):
                    raise ScheduledProfileProbeFailure(
                        "Daily briefing has an unexpected new notification for the automation."
                    )
                notices = [
                    item for item in new_automation_notices
                    if str(item.get("occurrence_id") or "") == occurrence_id
                ]
                notification_evidence = {}
                if state.get("run_profile") != SCENARIOS[scenario]["profile"]:
                    raise ScheduledProfileProbeFailure(
                        "Prepared run profile does not match the scheduled-profile scenario."
                    )
                if state.get("run_profile") == "briefing":
                    completion_notice = require_one_completion_notification(notices)
                    evidence_schema_version = (
                        DAILY_BRIEFING_EVIDENCE_SCHEMA_VERSION if scenario == "daily_coworker"
                        else BRIEFING_EVIDENCE_SCHEMA_VERSION
                    )
                    notification_evidence = {
                        "completion_notification_id": str(completion_notice["id"]),
                        "new_notification_count": len(notices),
                    }
                else:
                    profile = SCENARIOS[scenario]["profile"]
                    # notify_run_completed leaves occurrence_id null for these
                    # profiles: their start notice owns that unique DB binding.
                    # Its stable completion ID binds the exact profile/run/occurrence.
                    completion_id = str(uuid5(
                        NAMESPACE_URL,
                        f"shuddho:{profile}-complete:{occurrence_id}:{run_id}",
                    ))
                    started = [item for item in notices if item.get("kind") == "automation_started"]
                    completed = [
                        item for item in new_automation_notices
                        if item.get("kind") == "automation_completed"
                        and item.get("id") == completion_id
                        and "occurrence_id" in item and item["occurrence_id"] is None
                    ]
                    if (
                        len(new_automation_notices) != 2
                        or len(started) != 1 or len(completed) != 1
                        or not isinstance(started[0].get("id"), str)
                        or not started[0]["id"].strip()
                        or started[0]["id"] == completion_id
                    ):
                        raise ScheduledProfileProbeFailure(
                            "Expected exactly one occurrence-bound start notice and "
                            "one run-bound completion notice."
                        )
                    evidence_schema_version = LEGACY_PROFILE_EVIDENCE_SCHEMA_VERSION
                    notification_evidence = {
                        "started_notification_id": str(started[0]["id"]),
                        "completion_notification_id": str(completed[0]["id"]),
                        "new_notification_count": len(new_automation_notices),
                    }
                daily_occurrence_evidence = {}
                pin_evidence = {}
                if scenario == "daily_coworker":
                    temporal_schedule_id = schedule_id(state["automation_id"])
                    daily_occurrence_evidence = {
                        "temporal_schedule_id": temporal_schedule_id,
                        "occurrence_automation_revision": occurrence_revision,
                        "new_occurrence_count": len(history),
                        "new_run_count": len({
                            str(item.get("run_id")) for item in history if item.get("run_id")
                        }),
                    }
                    run = json_object(
                        client.get(f"/api/v1/agent-runs/{run_id}", headers=auth(token)),
                        "daily briefing Agent run",
                    )
                    versions = run.get("input_version_ids")
                    documents = run.get("document_ids")
                    if (str(run.get("id")) != run_id or run.get("state") != "completed"
                            or not isinstance(versions, list) or not versions
                            or not isinstance(documents, list) or len(documents) != len(versions)
                            or any(not isinstance(v, str) or not v for v in versions + documents)
                            or len(set(versions)) != len(versions)
                            or len(set(documents)) != len(documents)):
                        raise ScheduledProfileProbeFailure(
                            "Daily briefing Agent run has no complete immutable document-version pins."
                        )
                    require_daily_run_scope(documents, daily_scope)
                    pin_evidence = {
                        **daily_scope,
                        "input_version_ids": versions,
                        "document_ids": documents,
                    }
                    if args.prior_evidence is not None:
                        prior = load_json(args.prior_evidence, "prior daily briefing evidence")
                        if (type(prior.get("schema_version")) is not int
                                or prior["schema_version"] != DAILY_BRIEFING_EVIDENCE_SCHEMA_VERSION
                                or prior.get("evidence_kind") != "pa10_scheduled_profile"
                                or prior.get("status") != "passed"
                                or prior.get("scenario") != "daily_coworker"
                                or prior.get("release") != release
                                or prior.get("owner_id") != state.get("owner_id")
                                or prior.get("automation_id") != state.get("automation_id")
                                or prior.get("temporal_schedule_id") != temporal_schedule_id
                                or type(prior.get("occurrence_automation_revision")) is not int
                                or prior["occurrence_automation_revision"] != revision
                                or any(prior.get(field) != daily_scope.get(field) for field in (
                                    "goal_id", "goal_revision", "project_id", "authorized_document_ids"
                                ))
                                or not isinstance(prior.get("input_version_ids"), list)
                                or not prior["input_version_ids"]):
                            raise ScheduledProfileProbeFailure(
                                "Prior daily briefing evidence must match the receipt schema, release, "
                                "owner, automation and schedule revision."
                            )
                        prior_run = json_object(
                            client.get(
                                f'/api/v1/agent-runs/{prior["run_id"]}', headers=auth(token),
                            ),
                            "prior daily briefing Agent run",
                        )
                        old_versions = prior_run.get("input_version_ids")
                        if (str(prior_run.get("id")) != str(prior["run_id"])
                                or prior_run.get("state") != "completed"
                                or old_versions != prior["input_version_ids"]
                                or prior_run.get("document_ids") != daily_scope["authorized_document_ids"]):
                            raise ScheduledProfileProbeFailure(
                                "Original Day 7 document pins were not preserved at Day 8 verification."
                            )
                        pin_evidence["prior_run_input_version_ids"] = old_versions
                        old_artifact_receipt = read_daily_artifact_receipt(
                            client, token, prior_run, state["output_language"],
                        )
                        if old_artifact_receipt != prior.get("artifact_readback"):
                            raise ScheduledProfileProbeFailure(
                                "Original Day 7 artifact identity/bytes changed or have no original readback."
                            )
                        pin_evidence["prior_run_artifact_readback"] = old_artifact_receipt
                    pin_evidence["artifact_readback"] = read_daily_artifact_receipt(
                        client, token, run, state["output_language"],
                    )

                evidence = {
                    "schema_version": evidence_schema_version,
                    "evidence_kind": "pa10_scheduled_profile",
                    "scenario": scenario,
                    "status": "passed",
                    "release": release,
                    "synthetic_account_label": state["synthetic_account_label"],
                    "owner_id": state["owner_id"],
                    "automation_id": state["automation_id"],
                    "automation_revision": state["automation_revision"],
                    "timezone": state["timezone"],
                    "schedule": state["schedule"],
                    "run_profile": state["run_profile"],
                    "output_language": state["output_language"],
                    "quiet_hours": state["quiet_hours"],
                    "overlap_policy": state["overlap_policy"],
                    "catchup_window_seconds": state["catchup_window_seconds"],
                    "expires_at": state["expires_at"],
                    "schedule_applied_revision": state["schedule_applied_revision"],
                    "schedule_applied_enabled": state["schedule_applied_enabled"],
                    "prepared_at": state["prepared_at"],
                    "verified_at": utcnow_iso(),
                    "occurrence_id": occurrence_id,
                    "due_at": occurrence.get("due_at"),
                    "run_id": run_id,
                    **daily_occurrence_evidence,
                    **pin_evidence,
                    "run_state": "completed",
                    "run_updated_at": occurrence.get("run_updated_at"),
                    **notification_evidence,
                    "operator_case_reference": args.operator_case_reference.strip(),
                }
                if source_edit is not None:
                    evidence["authorized_source_edit"] = source_edit
                if not evidence["operator_case_reference"]:
                    raise ScheduledProfileProbeFailure(
                        "A durable operator case/reference is required."
                    )
            except ScheduledProfileProbeFailure as error:
                last_error = error
                time.sleep(max(1, args.poll_interval))
            else:
                # A publication failure is permanent for this output name;
                # never poll or replace a competing operator receipt.
                write_private_evidence(args.output, evidence)
                return evidence
    raise last_error or ScheduledProfileProbeFailure(
        "Scheduled-profile evidence did not become available before timeout."
    )



def require_live_daily_receipts(
    client: httpx.Client, token: str, current: dict, first: dict, second: dict,
) -> None:
    """Rebind offline receipts to owner-scoped persisted effects before pause.

    Matching receipt IDs as independent sets after the mutation cannot prove
    which run and notice belonged to each occurrence, or that source pins are
    genuine. Temporal timer provenance still needs independent server logs.
    """
    history = current["history"]
    notices = current["notifications"]
    automation_id = first["automation_id"]
    if (
        len(history) != 2
        or any(not isinstance(item, dict) for item in history)
        or any(not isinstance(item, dict) for item in notices)
    ):
        raise ScheduledProfileProbeFailure(
            "Pre-pause live receipt readback must contain exactly two daily occurrences."
        )
    own_notices = [item for item in notices if item.get("automation_id") == automation_id]
    if len(own_notices) != 2:
        raise ScheduledProfileProbeFailure(
            "Pre-pause live receipt readback must contain exactly two completion notices."
        )
    for receipt in (first, second):
        occurrences = [item for item in history if item.get("occurrence_id") == receipt["occurrence_id"]]
        completion = [item for item in own_notices if item.get("id") == receipt["completion_notification_id"]]
        if (
            len(occurrences) != 1
            or occurrences[0].get("run_id") != receipt["run_id"]
            or occurrences[0].get("due_at") != receipt["due_at"]
            or type(occurrences[0].get("automation_revision")) is not int
            or occurrences[0]["automation_revision"] != receipt["occurrence_automation_revision"]
            or occurrences[0].get("trigger_type") != "schedule"
            or occurrences[0].get("occurrence_state") != "accepted"
            or occurrences[0].get("run_state") != "completed"
            or len(completion) != 1
            or completion[0].get("occurrence_id") != receipt["occurrence_id"]
            or completion[0].get("kind") != "automation_completed"
        ):
            raise ScheduledProfileProbeFailure(
                "Pre-pause live receipt readback does not match the recorded occurrence, run and completion notice."
            )
        from scripts.staging_day7_two_day_gate import GateFailure, timestamp

        try:
            updated_at = timestamp(occurrences[0].get("run_updated_at"), "live run_updated_at")
            if (updated_at > timestamp(receipt.get("verified_at"), "verified_at")
                    or updated_at < timestamp(receipt.get("due_at"), "due_at")
                    or ("run_updated_at" in receipt and
                        updated_at != timestamp(receipt["run_updated_at"], "receipt run_updated_at"))):
                raise GateFailure("Run completion did not precede the claimed verification.")
        except GateFailure as error:
            raise ScheduledProfileProbeFailure(
                f"Pre-pause live receipt timing readback rejected: {error}"
            ) from None
        run = json_object(
            client.get(f'/api/v1/agent-runs/{receipt["run_id"]}', headers=auth(token)),
            "pre-pause daily run readback",
        )
        if (
            run.get("id") != receipt["run_id"]
            or run.get("state") != "completed"
            or run.get("document_ids") != receipt["document_ids"]
            or run.get("input_version_ids") != receipt["input_version_ids"]
        ):
            raise ScheduledProfileProbeFailure(
                "Pre-pause daily run readback does not match immutable source pins."
            )
        if ("artifact_readback" in receipt and
                read_daily_artifact_receipt(client, token, run, receipt["output_language"])
                != receipt["artifact_readback"]):
            raise ScheduledProfileProbeFailure(
                "Pre-pause daily artifact readback does not match immutable output identity/bytes."
            )


def pause_two_day(args: argparse.Namespace) -> dict:
    """Pause only an owner-scoped synthetic daily schedule with two-day evidence."""
    from scripts.staging_day7_two_day_gate import GateFailure, verify_two_day

    require_guard()
    require_fresh_evidence_path(args.output)
    state = load_json(args.state, "Day 8 scheduled-profile state")
    if type(state.get("schema_version")) is not int or state["schema_version"] != STATE_SCHEMA_VERSION:
        raise ScheduledProfileProbeFailure("Two-day pause requires the exact prepared-state schema.")
    if state.get("scenario") != "daily_coworker":
        raise ScheduledProfileProbeFailure("Two-day pause requires the daily_coworker profile.")
    case_ref = args.operator_case_reference.strip()
    if not case_ref:
        raise ScheduledProfileProbeFailure("A durable operator case reference is required.")
    first = load_json(args.first_evidence, "Day 7 passed evidence")
    second = load_json(args.second_evidence, "Day 8 passed evidence")
    revision = state.get("automation_revision")
    if (type(revision) is not int or revision < 1
            or type(state.get("schedule_applied_revision")) is not int
            or state["schedule_applied_revision"] != revision
            or state.get("schedule_applied_enabled") is not True):
        raise ScheduledProfileProbeFailure("Prepared active automation revision is invalid.")
    base_url = clean_origin(env("SHUDDHO_STAGING_API_BASE_URL"))
    token = env("SHUDDHO_STAGING_TOKEN_A")
    with httpx.Client(base_url=base_url, timeout=20, follow_redirects=False, trust_env=False) as client:
        release = release_identity(client, token, args.rollout, args.provider_policy_plan, require_v3=True)
        if release != state.get("release"):
            raise ScheduledProfileProbeFailure("Release changed before two-day pause.")
        current = load_owned(client, token, str(state["automation_id"]), "daily_coworker")
        automation = current["automation"]
        if (current["owner_id"] != state.get("owner_id")
                or type(automation.get("revision")) is not int
                or automation["revision"] != revision
                or type(automation.get("schedule_applied_revision")) is not int
                or automation["schedule_applied_revision"] != revision
                or automation.get("schedule_applied_enabled") is not True):
            raise ScheduledProfileProbeFailure("Owner or revision changed before two-day pause.")
        # The pause itself is a state mutation. Before POSTing, prove the
        # live schedule/delivery policy still matches *both* dated receipts
        # and the owner-approved preparation, not only its revision number.
        for prepared in (state, first, second):
            require_prepared_daily_profile(prepared, current["automation"])
        daily_scope = current["daily_scope"]
        if (not daily_scope
                or type(daily_scope.get("goal_revision")) is not int
                or any(type(item.get("goal_revision")) is not int for item in (state, first, second))
                or any(item.get(field) != daily_scope.get(field)
                       for item in (state, first, second)
                       for field in ("goal_id", "goal_revision", "project_id", "authorized_document_ids"))
                or any(item.get("expires_at") != current["automation"].get("expires_at")
                       for item in (state, first, second))):
            raise ScheduledProfileProbeFailure(
                "Live owner-approved goal scope or revision changed before two-day pause."
            )
        evidence = {
            **daily_scope,
            "status": "paused", "release": release,
            "synthetic_account_label": state["synthetic_account_label"],
            "owner_id": state["owner_id"], "automation_id": state["automation_id"],
            "temporal_schedule_id": schedule_id(state["automation_id"]),
            "expires_at": current["automation"].get("expires_at"),
            "previous_revision": revision,
            "operator_case_reference": case_ref,
        }
        # This temporary object is only a preflight placeholder and is never
        # written as evidence. Actual pause time/revision are read back below.
        evidence["paused_revision"] = revision + 1
        evidence["paused_at"] = utcnow_iso()
        evidence["schedule_applied_revision"] = revision + 1
        evidence["schedule_applied_enabled"] = False
        try:
            preflight = verify_two_day(first, second, evidence, require_paused_opportunity=False)
        except GateFailure as error:
            raise ScheduledProfileProbeFailure(
                f"Two-day evidence rejected before pause: {error}"
            ) from None
        # Legacy v4 receipts remain readable for historical reconciliation,
        # but they cannot authorize a new mutation without proving original
        # private output identity and bytes. In particular, stripping every
        # artifact field must not bypass the live artifact readback below.
        if not preflight["artifact_readback_verified"]:
            raise ScheduledProfileProbeFailure(
                "Two-day pause requires both original private artifact readbacks."
            )
        require_live_daily_receipts(client, token, current, first, second)
        evidence["paused_at"] = utcnow_iso()
        try:
            verify_two_day(first, second, evidence, require_paused_opportunity=False)
        except GateFailure as error:
            raise ScheduledProfileProbeFailure(f"Two-day evidence rejected before pause: {error}") from None
        # Verify the destination supports private, exclusive publication,
        # including a final collision check immediately before the POST.
        require_publishable_evidence_path(args.output)
        paused = json_object(
            client.post(
                f'/api/v1/automations/{state["automation_id"]}/pause',
                headers=auth(token), json={"expected_revision": revision},
            ), "pause synthetic automation",
        )
        if (paused.get("state") != "paused"
                or type(paused.get("revision")) is not int
                or paused["revision"] != revision + 1):
            raise ScheduledProfileProbeFailure(
                "Pause did not persist the exact next synthetic automation revision."
            )
        observed = None
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            observed = json_object(
                client.get(f'/api/v1/automations/{state["automation_id"]}', headers=auth(token)),
                "read back paused automation",
            )
            if (type(observed.get("revision")) is not int
                    or observed["revision"] != revision + 1):
                raise ScheduledProfileProbeFailure("Paused automation revision changed before readback.")
            if (
                observed.get("state") == "paused"
                and type(observed.get("schedule_applied_revision")) is int
                and observed["schedule_applied_revision"] == revision + 1
                and observed.get("schedule_applied_enabled") is False
                and not observed.get("schedule_error_code")
                and observed.get("id") == state["automation_id"]
            ):
                break
            time.sleep(2)
        else:
            raise ScheduledProfileProbeFailure(
                "Temporal worker did not apply the paused automation revision before timeout."
            )
        if paused["revision"] != observed["revision"]:
            raise ScheduledProfileProbeFailure("Pause response and readback revisions disagree.")
        # Do not certify an applied pause if its readback quietly changed
        # owner-approved timing, quiet hours or briefing delivery settings.
        require_prepared_daily_profile(state, observed)
        evidence["schedule_applied_revision"] = observed.get("schedule_applied_revision")
        evidence["schedule_applied_enabled"] = observed.get("schedule_applied_enabled")
        evidence["paused_revision"] = observed["revision"]
        evidence["paused_at"] = utcnow_iso()
        # Baseline only after the pause is applied, so a later read-only check
        # can compare the *same owner's* stored occurrence/run/notice identities.
        history = json_object(
            client.get(f'/api/v1/automations/{state["automation_id"]}/history',
                       headers=auth(token)), "pause history baseline",
        ).get("history")
        notices = json_object(
            client.get("/api/v1/notifications", headers=auth(token)),
            "pause notification baseline",
        ).get("notifications")
        if not isinstance(history, list) or not isinstance(notices, list):
            raise ScheduledProfileProbeFailure("Pause baseline endpoints returned invalid lists.")
        occurrence_ids = sorted({
            item["occurrence_id"] for item in history if isinstance(item, dict)
            and isinstance(item.get("occurrence_id"), str) and item["occurrence_id"]
        })
        run_ids = sorted({
            item["run_id"] for item in history if isinstance(item, dict)
            and isinstance(item.get("run_id"), str) and item["run_id"]
        })
        notification_ids = sorted({
            item["id"] for item in notices if isinstance(item, dict)
            and item.get("automation_id") == state["automation_id"]
            and isinstance(item.get("id"), str) and item["id"]
        })
        # This newly approved synthetic daily routine must have exactly the
        # Day 7/8 natural occurrences, admitted runs and completion notices
        # when paused. Extra IDs (even if present before this readback) could
        # otherwise be laundered into the baseline and conceal unintended
        # admissions/deliveries during the pause transition.
        own_notices = [
            item for item in notices if isinstance(item, dict)
            and item.get("automation_id") == state["automation_id"]
        ]
        if (len(history) != 2 or len(own_notices) != 2
                or any(not isinstance(item, dict) for item in history)
                or any(not isinstance(item, dict) for item in notices)
                or set(occurrence_ids) != {first["occurrence_id"], second["occurrence_id"]}
                or set(run_ids) != {first["run_id"], second["run_id"]}
                or set(notification_ids) != {
                    first["completion_notification_id"],
                    second["completion_notification_id"],
                }):
            raise ScheduledProfileProbeFailure(
                "Pause baseline must contain exactly the two observed occurrences, "
                "runs and completion notifications; unexpected activity blocks acceptance."
            )
        evidence.update({
            "pause_baseline_occurrence_ids": occurrence_ids,
            "pause_baseline_run_ids": run_ids,
            "pause_baseline_notification_ids": notification_ids,
        })
        try:
            verify_two_day(first, second, evidence, require_paused_opportunity=False)
        except GateFailure as error:
            raise ScheduledProfileProbeFailure(f"Post-pause evidence rejected: {error}") from None
    write_private_evidence(args.output, evidence)
    return evidence


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Collect release-bound evidence for one Agent-backed scheduled PA-10 profile occurrence. "
            "The separate one-notice reminder gate is intentionally not represented here. "
            "Repeat with fresh evidence for DST, edits, pause/resume, quiet-hours and other cases."
        )
    )
    sub = parser.add_subparsers(dest="command", required=True)
    prepare_parser = sub.add_parser("prepare")
    prepare_parser.add_argument("--scenario", choices=sorted(SCENARIOS), required=True)
    prepare_parser.add_argument("--automation-id", required=True)
    prepare_parser.add_argument("--rollout", type=Path, required=True)
    prepare_parser.add_argument("--provider-policy-plan", type=Path, required=True)
    prepare_parser.add_argument("--state", type=Path, required=True)

    verify_parser = sub.add_parser("verify")
    verify_parser.add_argument("--rollout", type=Path, required=True)
    verify_parser.add_argument("--provider-policy-plan", type=Path, required=True)
    verify_parser.add_argument("--state", type=Path, required=True)
    verify_parser.add_argument("--operator-case-reference", required=True)
    verify_parser.add_argument("--output", type=Path, required=True)
    verify_parser.add_argument("--timeout", type=int, default=300)
    verify_parser.add_argument("--poll-interval", type=int, default=3)
    verify_parser.add_argument("--prior-evidence", type=Path, default=None,
                               help="Day 7 evidence; recheck original version pins during Day 8 verify")
    verify_parser.add_argument("--source-edit-receipt", type=Path, default=None,
                               help="Operator-reviewed source edit between natural daily firings")
    pause_parser = sub.add_parser("pause-two-day")
    pause_parser.add_argument("--rollout", type=Path, required=True)
    pause_parser.add_argument("--provider-policy-plan", type=Path, required=True)
    pause_parser.add_argument("--state", type=Path, required=True)
    pause_parser.add_argument("--first-evidence", type=Path, required=True)
    pause_parser.add_argument("--second-evidence", type=Path, required=True)
    pause_parser.add_argument("--operator-case-reference", required=True)
    pause_parser.add_argument("--output", type=Path, required=True)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    try:
        if args.command == "prepare":
            result = prepare(args)
        elif args.command == "verify":
            result = verify(args)
        else:
            result = pause_two_day(args)
    except (httpx.HTTPError, ScheduledProfileProbeFailure) as error:
        print(json.dumps({"status": "failed", "error": str(error)}, indent=2))
        raise SystemExit(1) from None
    if args.command == "prepare":
        print(json.dumps({
            "status": "prepared",
            "state": str(args.state),
            "scenario": result["scenario"],
            "automation_id": result["automation_id"],
            "release": result["release"],
            "next": (
                "Allow exactly one reviewed synthetic scheduled occurrence through Temporal, "
                "retain the operator case reference, then run verify."
            ),
        }, indent=2))
    elif args.command == "verify":
        print(json.dumps({
            "status": result["status"],
            "scenario": result["scenario"],
            "output": str(args.output),
            "occurrence_id": result["occurrence_id"],
            "run_id": result["run_id"],
            "completion_notification_id": result["completion_notification_id"],
        }, indent=2))
    else:
        print(json.dumps({"status": result["status"],
                          "automation_id": result["automation_id"],
                          "paused_revision": result["paused_revision"],
                          "output": str(args.output)}, indent=2))


if __name__ == "__main__":
    main()
