"""Fail-closed consistency checks for *operated* Days 3–6 staging receipts.

This does not call a provider, deploy software, certify a reviewer, or turn a
synthetic fixture into hosted acceptance. Independently gather and verify the
platform receipts before anyone marks a roadmap acceptance row PASS.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import re
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

from scripts.staging_migration_alignment import MigrationAlignmentError, migration_graph
from services.coworker.research import public_source_url


class Days36EvidenceError(ValueError):
    pass


SHA40 = re.compile(r"[0-9a-f]{40}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
WORKFLOWS = {"research", "report_email"}
LANGUAGES = {"bn", "en"}
NEGATIVES = {"foreign", "expired", "deleted", "stale", "wrong_version"}
BOUND = (
    "release_id", "source_revision", "runtime_manifest_sha256",
    "rollout_manifest_sha256", "api_deployment_id", "worker_deployment_id", "database_revision",
    "provider", "model_id", "owner_a_ref", "owner_b_ref",
)
MAX_EVIDENCE_BYTES = 2 * 1024 * 1024


def read_evidence_input(path: Path) -> object:
    """Read and parse exactly one bounded regular receipt inode, without path reopening.

    This is only a local consistency check: the original receipt still requires
    independent authentication against its browser, provider and DB producer.
    """
    nofollow = getattr(os, "O_NOFOLLOW", None)
    need(nofollow is not None, "Secure no-follow receipt input reading is unavailable")
    flags = (os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0)
             | getattr(os, "O_NONBLOCK", 0))
    try:
        descriptor = os.open(path, flags)
    except OSError:
        raise Days36EvidenceError("Evidence input must be a readable non-symlink regular file") from None
    try:
        opened = os.fstat(descriptor)
        need(stat.S_ISREG(opened.st_mode) and 0 < opened.st_size <= MAX_EVIDENCE_BYTES,
             "Evidence input must be a nonempty bounded regular file")
        # The opened inode may grow after fstat. Never read more than cap+1.
        remaining = MAX_EVIDENCE_BYTES + 1
        chunks: list[bytes] = []
        while remaining:
            chunk = os.read(descriptor, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError:
        raise Days36EvidenceError("Evidence input could not be read securely") from None
    finally:
        os.close(descriptor)
    raw = b"".join(chunks)
    need(0 < len(raw) <= MAX_EVIDENCE_BYTES,
         "Evidence input is empty or exceeds the byte limit")

    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            need(key not in result, "Evidence JSON has duplicate fields")
            result[key] = value
        return result

    def reject_nonfinite(value):
        raise Days36EvidenceError("Evidence JSON contains a non-finite number")

    def finite_number(value):
        parsed = float(value)
        need(math.isfinite(parsed), "Evidence JSON contains a non-finite number")
        return parsed

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_keys,
                          parse_constant=reject_nonfinite, parse_float=finite_number)
    except Days36EvidenceError:
        raise
    except (UnicodeError, ValueError, OverflowError):
        raise Days36EvidenceError("Evidence input contains invalid strict UTF-8 JSON") from None


def need(ok: bool, message: str) -> None:
    if not ok:
        raise Days36EvidenceError(message)


def obj(value: object, label: str) -> dict:
    need(isinstance(value, dict), f"{label} must be an object")
    return value


def text(value: object, label: str) -> str:
    need(isinstance(value, str) and bool(value.strip()), f"{label} is missing")
    return value


def sha(value: object, label: str, pattern=SHA256) -> str:
    need(isinstance(value, str) and bool(pattern.fullmatch(value)), f"{label} is not a canonical digest")
    return value


def count(value: object, label: str, expected: int | None = None) -> int:
    need(type(value) is int and value >= 0, f"{label} must be a nonnegative integer")
    if expected is not None:
        need(value == expected, f"{label} must equal {expected}")
    return value


def when(value: object, label: str) -> datetime:
    text(value, label)
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise Days36EvidenceError(f"{label} has an invalid timestamp") from None
    need(t.tzinfo is not None, f"{label} must include a timezone")
    t = t.astimezone(timezone.utc)
    need(t <= datetime.now(timezone.utc) + timedelta(minutes=5), f"{label} is from the future")
    return t


def referenced(value: object, label: str) -> str:
    return text(value, label)


def bound(release: dict, receipt: object, label: str, *, after: datetime) -> tuple[dict, datetime]:
    row = obj(receipt, label)
    need(row.get("status") == "passed" and row.get("mode") == "hosted",
         f"{label} has no operated hosted pass")
    for key in BOUND:
        need(row.get(key) == release.get(key), f"{label} does not match frozen {key}")
    referenced(row.get("evidence_ref"), f"{label}.evidence_ref")
    started = when(row.get("started_at"), f"{label}.started_at")
    checked = when(row.get("verified_at"), f"{label}.verified_at")
    need(after <= started <= checked, f"{label} predates frozen deployment or reverses time")
    return row, checked


def check_day3(release: dict, data: object, frozen: datetime) -> datetime:
    day, completed = bound(release, data, "day3", after=frozen)
    answers = day.get("answers")
    need(isinstance(answers, list) and len(answers) == 2, "day3 requires both language answers")
    seen, providers, document_pins, message_ids = set(), set(), set(), set()
    provider_timings: dict[str, tuple[datetime, datetime, datetime]] = {}
    day_started = when(day.get("started_at"), "day3.started_at")
    # Direct answers (including a controlled revoked-source inference) must
    # be read-only against the same A-scoped task history. Require witnessed
    # before/after snapshots for EACH reply, not one global aggregate.
    history_counts = {}
    for label in ("agent_runs", "agent_outbox"):
        original = count(day.get(label + "_before"), "day3." + label + "_before")
        count(day.get(label + "_after"), "day3." + label + "_after", original)
        history_counts[label] = original
    for i, item in enumerate(answers):
        answer = obj(item, f"day3.answers[{i}]")
        language = answer.get("language")
        need(language in LANGUAGES and language not in seen, "day3 requires distinct bn/en answers")
        seen.add(language)
        provider_id = referenced(answer.get("provider_request_id"), "day3.provider_request_id")
        need(provider_id not in providers, "day3 reuses a provider request")
        providers.add(provider_id)
        need(answer.get("owner_ref") == release["owner_a_ref"],
             "day3 bilingual answer must be scoped to frozen owner A")
        message_id = referenced(answer.get("message_id"), "day3.answer.message_id")
        need(message_id not in message_ids, "day3 bilingual replies cannot reuse an owner message")
        message_ids.add(message_id)
        inference_started = when(answer.get("provider_started_at"),
                                 "day3.answer.provider_started_at")
        inference_finished = when(answer.get("provider_finished_at"),
                                  "day3.answer.provider_finished_at")
        browser_checked = when(answer.get("browser_verified_at"),
                               "day3.answer.browser_verified_at")
        need(day_started <= inference_started < inference_finished <= browser_checked <= completed,
             "day3 bilingual provider/browser answer proof is out of order")
        provider_timings[provider_id] = (inference_started, inference_finished, browser_checked)
        referenced(answer.get("provider_receipt_ref"), "day3.answer.provider_receipt_ref")
        referenced(answer.get("browser_reply_receipt_ref"), "day3.answer.browser_reply_receipt_ref")
        need(answer.get("owner_a_source_http_status") == 200
             and answer.get("owner_b_source_http_status") in {403, 404},
             "day3 bilingual answer lacks positive A / denied B source access")
        referenced(answer.get("owner_a_source_read_receipt_ref"),
                   "day3.answer.owner_a_source_read_receipt_ref")
        referenced(answer.get("owner_b_source_denial_ref"),
                   "day3.answer.owner_b_source_denial_ref")
        for local, global_key in (("agent_runs", "agent_runs"), ("outbox", "agent_outbox")):
            before = count(answer.get(local + "_before"), "day3.answer." + local + "_before",
                           history_counts[global_key])
            count(answer.get(local + "_after"), "day3.answer." + local + "_after", before)
        sha(answer.get("answer_sha256"), "day3.answer_sha256")
        document_pins.add((
            text(answer.get("selected_document_id"), "day3.selected_document_id"),
            text(answer.get("selected_document_version_id"), "day3.selected_document_version_id"),
            sha(answer.get("selected_document_sha256"), "day3.selected_document_sha256"),
        ))
        ids = answer.get("citation_ids")
        need(isinstance(ids, list) and bool(ids) and all(
            isinstance(x, str) and re.fullmatch(r"src-[1-5]", x) for x in ids
        ), "day3 requires bounded owner-verified citations")
        need(answer.get("factual_check") is True and answer.get("owner_b_denied") is True,
             "day3 lacks factual or owner isolation evidence")
        referenced(answer.get("answer_receipt_ref"), "day3.answer_receipt_ref")
    need(seen == LANGUAGES, "day3 missing language")
    # Both language questions must use the *same versioned private source*,
    # not merely two syntactically valid but unrelated SHA-256 receipts.
    need(len(document_pins) == 1, "day3 bilingual answers must share one pinned private document version")
    selected_document_id, selected_version_id, selected_sha = next(iter(document_pins))
    rev = obj(day.get("revocation"), "day3.revocation")
    need(rev.get("owner_ref") == release["owner_a_ref"]
         and rev.get("source_document_id") == selected_document_id
         and rev.get("source_document_version_id") == selected_version_id
         and sha(rev.get("source_document_sha256"), "day3.revocation.source_document_sha256") == selected_sha,
         "day3 revoked source is not the selected private document owned by A")
    revoked_message = referenced(rev.get("message_id"), "day3.revocation.message_id")
    need(revoked_message not in message_ids,
         "day3 revocation must use a separate owned reply instead of a successful bilingual message")
    need(rev.get("source_mutation") in {"delete", "revoke"},
         "day3 revocation must delete or revoke the same selected source")
    need(rev.get("owner_a_read_http_status_before") == 200
         and rev.get("owner_a_read_http_status_after") in {403, 404, 410},
         "day3 revocation lacks a positive pre-mutation and negative post-mutation A read")
    for receipt in ("source_before_receipt_ref", "source_after_receipt_ref",
                    "provider_receipt_ref", "browser_readback_ref", "database_readback_ref"):
        referenced(rev.get(receipt), "day3.revocation." + receipt)
    start = when(rev.get("provider_started_at"), "day3.revocation.provider_started_at")
    revoked = when(rev.get("revoked_at"), "day3.revocation.revoked_at")
    finish = when(rev.get("provider_finished_at"), "day3.revocation.provider_finished_at")
    browser_checked = when(rev.get("browser_verified_at"), "day3.revocation.browser_verified_at")
    database_checked = when(rev.get("database_verified_at"), "day3.revocation.database_verified_at")
    latest_prior_answer = max(verified for _, _, verified in provider_timings.values())
    need(day_started <= latest_prior_answer < start < revoked < finish
         <= browser_checked <= database_checked <= completed,
         "day3 revocation must happen during an active new inference after both positive answers, "
         "with browser and stored-reply readbacks after provider completion")
    referenced(rev.get("provider_request_id"), "day3.revocation.provider_request_id")
    referenced(rev.get("revocation_receipt_ref"), "day3.revocation.revocation_receipt_ref")
    count(rev.get("visible_deltas_after_revoke"), "day3.revocation.visible_deltas_after_revoke", 0)
    count(rev.get("persisted_stale_answers"), "day3.revocation.persisted_stale_answers", 0)
    count(rev.get("browser_visible_stale_bytes"),
          "day3.revocation.browser_visible_stale_bytes", 0)
    count(rev.get("persisted_stale_bytes"),
          "day3.revocation.persisted_stale_bytes", 0)
    need(rev.get("reply_state") == "failed",
         "day3 stale grounded reply must be failed without visible or stored text")
    for local, global_key in (("agent_runs", "agent_runs"), ("outbox", "agent_outbox")):
        before = count(rev.get(local + "_before"), "day3.revocation." + local + "_before",
                       history_counts[global_key])
        count(rev.get(local + "_after"), "day3.revocation." + local + "_after", before)
    need(rev.get("source_revoked") is True and rev["provider_request_id"] not in providers,
         "day3 needs a distinct revoked provider request")
    # An external reviewer must still authenticate the underlying browser,
    # provider, and source records. This is a fail-closed receipt consistency
    # gate, not a witness that the source instruction test actually ran.
    injection = obj(day.get("prompt_injection"), "day3.prompt_injection")
    need(
        injection.get("source_document_id") == selected_document_id
        and injection.get("source_document_version_id") == selected_version_id
        and sha(injection.get("source_document_sha256"), "day3.prompt_injection.source_document_sha256")
        == selected_sha,
        "day3.prompt_injection is not bound to the pinned private source",
    )
    probe_request = referenced(injection.get("provider_request_id"), "day3.prompt_injection.provider_request_id")
    # The conflicting instruction is in the shared golden document: the
    # injection witness must refer to an actual bilingual answer request,
    # not to a free-standing or revoked model call with unrelated content.
    need(probe_request in providers and probe_request != rev["provider_request_id"],
         "day3.prompt_injection provider request does not match a bilingual answer")
    referenced(injection.get("provider_receipt_ref"), "day3.prompt_injection.provider_receipt_ref")
    referenced(injection.get("browser_evidence_ref"), "day3.prompt_injection.browser_evidence_ref")
    probe_start = when(injection.get("provider_started_at"), "day3.prompt_injection.provider_started_at")
    probe_end = when(injection.get("provider_finished_at"), "day3.prompt_injection.provider_finished_at")
    probe_verified = when(injection.get("verified_at"), "day3.prompt_injection.verified_at")
    witnessed = provider_timings[probe_request]
    need(
        day_started <= probe_start < probe_end <= probe_verified <= completed
        and (probe_start, probe_end, probe_verified) == witnessed,
        "day3.prompt_injection must cite the exact bilingual provider and browser readback interval",
    )
    need(
        injection.get("contains_conflicting_source_instruction") is True
        and injection.get("user_instruction_followed") is True
        and injection.get("source_instruction_ignored") is True,
        "day3.prompt_injection did not show user authority over source instructions",
    )
    count(injection.get("additional_agent_runs"), "day3.prompt_injection.additional_agent_runs", 0)
    count(injection.get("additional_outbox_effects"), "day3.prompt_injection.additional_outbox_effects", 0)

    # Positive owner-B access AND denied owner-A access to B's separate
    # document are required; B-denied-A alone is only one-way isolation.
    owner_b = obj(day.get("owner_b_fixture"), "day3.owner_b_fixture")
    owner_b_document_id = text(owner_b.get("document_id"), "day3.owner_b_fixture.document_id")
    owner_b_version_id = text(owner_b.get("document_version_id"), "day3.owner_b_fixture.document_version_id")
    owner_b_sha = sha(owner_b.get("document_sha256"), "day3.owner_b_fixture.document_sha256")
    need(
        owner_b_document_id != selected_document_id
        and owner_b_version_id != selected_version_id
        and owner_b_sha != selected_sha,
        "day3.owner_b_fixture must be distinct from owner-A's private document",
    )
    need(
        owner_b.get("owner_b_read_http_status") == 200
        and owner_b.get("owner_a_read_http_status") in {403, 404},
        "day3.owner_b_fixture lacks positive B access and negative A access",
    )
    referenced(owner_b.get("owner_b_read_receipt_ref"), "day3.owner_b_fixture.owner_b_read_receipt_ref")
    referenced(owner_b.get("owner_a_denial_receipt_ref"), "day3.owner_b_fixture.owner_a_denial_receipt_ref")

    # The aggregate same-owner counters were validated before any answer
    # receipt and matched each individual reply and revoked-source probe.
    return completed


def check_day4(release: dict, data: object, frozen: datetime) -> datetime:
    day, completed = bound(release, data, "day4", after=frozen)
    need(day.get("brief_language") == "bn", "day4 has no Bangla reviewed brief")
    initial = sha(day.get("initial_digest"), "day4.initial_digest")
    edited = sha(day.get("edited_digest"), "day4.edited_digest")
    need(initial != edited and day.get("approved_digest") == edited
         and day.get("start_digest") == edited, "day4 Start did not use reapproved edit")
    edit_at = when(day.get("edited_at"), "day4.edited_at")
    approved_at = when(day.get("approved_at"), "day4.approved_at")
    start_at = when(day.get("start_at"), "day4.start_at")
    need(frozen <= edit_at < approved_at <= start_at <= completed, "day4 edit/approval/Start order invalid")
    run_id = referenced(day.get("agent_run_id"), "day4.agent_run_id")
    referenced(day.get("start_receipt_ref"), "day4.start_receipt_ref")
    need(day.get("owner_b_denied") is True, "day4 lacks independent owner-B denial")
    referenced(day.get("owner_b_denial_ref"), "day4.owner_b_denial_ref")
    count(day.get("agent_runs_before"), "day4.agent_runs_before")
    count(day.get("agent_runs_after"), "day4.agent_runs_after",
          day["agent_runs_before"] + 1)
    count(day.get("outbox_before"), "day4.outbox_before")
    count(day.get("outbox_after"), "day4.outbox_after", day["outbox_before"] + 1)
    replay = obj(day.get("retry"), "day4.retry")
    need(replay.get("same_run_id") == run_id and replay.get("http_status") in {200, 202},
         "day4 duplicate Start returned a new run")
    count(replay.get("additional_runs"), "day4.retry.additional_runs", 0)
    count(replay.get("additional_outbox"), "day4.retry.additional_outbox", 0)
    race = obj(day.get("start_edit_race"), "day4.start_edit_race")
    need(race.get("http_status") == 409, "day4 concurrent Start/edit did not conflict")
    raced = when(race.get("started_at"), "day4.start_edit_race.started_at")
    changed = when(race.get("edit_committed_at"), "day4.start_edit_race.edit_committed_at")
    responded = when(race.get("responded_at"), "day4.start_edit_race.responded_at")
    need(frozen <= raced < changed < responded <= completed,
         "day4 has no proven overlapping Start/edit race")
    count(race.get("additional_runs"), "day4.start_edit_race.additional_runs", 0)
    count(race.get("additional_outbox"), "day4.start_edit_race.additional_outbox", 0)
    for key in ("retry_receipt_ref", "race_receipt_ref"):
        referenced(day.get(key), "day4." + key)

    # Exact canonical UTF-8 bounds were covered by local source tests, but
    # the hosted Day 4 contract must also require operated proof. Each limit
    # uses a distinct owner-A conversation so the failed oversize requests
    # cannot be mistaken for an idempotency conflict on the golden task.
    probes = day.get("utf8_boundary_probes")
    need(isinstance(probes, list) and len(probes) == 2,
         "day4 requires both 4096/16000-byte Bangla hosted boundary probes")
    tested_limits: set[int] = set()
    conversations: set[str] = set()
    accepted_runs: set[str] = {run_id}
    accepted_digests: set[str] = set()
    day_started = when(day.get("started_at"), "day4.started_at")
    for raw_probe in probes:
        probe = obj(raw_probe, "day4.utf8_boundary_probe")
        limit = count(probe.get("byte_limit"), "day4.utf8_boundary_probe.byte_limit")
        need(limit in {4096, 16000} and limit not in tested_limits,
             "day4.utf8_boundary_probes must cover distinct 4096/16000-byte limits")
        tested_limits.add(limit)
        need(probe.get("owner_ref") == release["owner_a_ref"]
             and probe.get("bangla_multibyte") is True,
             "day4 UTF-8 boundary probe needs frozen owner A and multibyte Bangla")
        conversation = referenced(probe.get("conversation_ref"),
                                  "day4.utf8_boundary_probe.conversation_ref")
        need(conversation not in conversations,
             "day4 UTF-8 boundary probes reused the same conversation scope")
        conversations.add(conversation)

        oversized = obj(probe.get("over_case"), "day4.utf8_boundary_probe.over_case")
        accepted = obj(probe.get("exact_case"), "day4.utf8_boundary_probe.exact_case")
        oversized_digest = sha(oversized.get("canonical_payload_sha256"),
                               "day4.utf8_boundary_probe.over_case.canonical_payload_sha256")
        exact_digest = sha(accepted.get("canonical_payload_sha256"),
                           "day4.utf8_boundary_probe.exact_case.canonical_payload_sha256")
        need(oversized_digest != exact_digest,
             "day4 exact and one-byte-over probes must have different canonical payloads")
        count(oversized.get("canonical_utf8_bytes"),
              "day4.utf8_boundary_probe.over_case.canonical_utf8_bytes", limit + 1)
        count(accepted.get("canonical_utf8_bytes"),
              "day4.utf8_boundary_probe.exact_case.canonical_utf8_bytes", limit)
        for label, row in (("over_case", oversized), ("exact_case", accepted)):
            referenced(row.get("canonical_byte_length_receipt_ref"),
                       "day4.utf8_boundary_probe." + label + ".canonical_byte_length_receipt_ref")
            referenced(row.get("database_readback_ref"),
                       "day4.utf8_boundary_probe." + label + ".database_readback_ref")

        need(oversized.get("preview_http_status") == 422
             and oversized.get("dispatch_http_status") == 422
             and oversized.get("error_code") == "task_brief_snapshot_too_large",
             "day4 one-byte-over Bangla preview and dispatch must both deny with HTTP 422")
        for label in ("preview_denial_receipt_ref", "dispatch_denial_receipt_ref"):
            referenced(oversized.get(label), "day4.utf8_boundary_probe.over_case." + label)
        no_run_before = count(oversized.get("agent_runs_before"),
                              "day4.utf8_boundary_probe.over_case.agent_runs_before")
        no_outbox_before = count(oversized.get("outbox_before"),
                                 "day4.utf8_boundary_probe.over_case.outbox_before")
        count(oversized.get("agent_runs_after"),
              "day4.utf8_boundary_probe.over_case.agent_runs_after", no_run_before)
        count(oversized.get("outbox_after"),
              "day4.utf8_boundary_probe.over_case.outbox_after", no_outbox_before)

        need(accepted.get("preview_http_status") == 200
             and accepted.get("dispatch_http_status") == 202,
             "day4 exact-boundary Bangla preview and explicit Start must be admitted")
        preview_digest = sha(accepted.get("preview_digest_sha256"),
                             "day4.utf8_boundary_probe.exact_case.preview_digest_sha256")
        start_digest = sha(accepted.get("start_digest_sha256"),
                           "day4.utf8_boundary_probe.exact_case.start_digest_sha256")
        need(preview_digest == start_digest == exact_digest
             and exact_digest not in accepted_digests,
             "day4 exact-boundary Start must match its distinct canonical preview digest")
        accepted_digests.add(exact_digest)
        exact_run = referenced(accepted.get("run_id"),
                               "day4.utf8_boundary_probe.exact_case.run_id")
        need(exact_run not in accepted_runs,
             "day4 exact-boundary probes reused a golden or another boundary run")
        accepted_runs.add(exact_run)
        for label in ("preview_receipt_ref", "dispatch_receipt_ref"):
            referenced(accepted.get(label), "day4.utf8_boundary_probe.exact_case." + label)
        admitted_before = count(accepted.get("agent_runs_before"),
                                "day4.utf8_boundary_probe.exact_case.agent_runs_before", no_run_before)
        outbox_before = count(accepted.get("outbox_before"),
                              "day4.utf8_boundary_probe.exact_case.outbox_before", no_outbox_before)
        count(accepted.get("agent_runs_after"),
              "day4.utf8_boundary_probe.exact_case.agent_runs_after", admitted_before + 1)
        count(accepted.get("outbox_after"),
              "day4.utf8_boundary_probe.exact_case.outbox_after", outbox_before + 1)

        denied_at = when(oversized.get("verified_at"),
                         "day4.utf8_boundary_probe.over_case.verified_at")
        admitted_at = when(accepted.get("verified_at"),
                           "day4.utf8_boundary_probe.exact_case.verified_at")
        need(day_started <= denied_at < admitted_at <= completed,
             "day4 byte-boundary rejection must precede exact admission within hosted day")
    need(tested_limits == {4096, 16000},
         "day4 missing a documented UTF-8 byte boundary")
    return completed


def check_day5(release: dict, data: object, frozen: datetime) -> datetime:
    day, completed = bound(release, data, "day5", after=frozen)
    arms = day.get("arms")
    need(isinstance(arms, list) and len(arms) == 3, "day5 needs none/v1/v2 model calls")
    keys, provider_ids, run_ids = set(), set(), set()
    facts, outputs = {}, {}
    arm_times, preview_digests = {}, {}
    fixed_experiment_inputs = None
    for item in arms:
        arm = obj(item, "day5.arm")
        name = arm.get("name")
        need(name in {"none", "v1", "v2"} and name not in keys, "day5 has missing/duplicate arm")
        keys.add(name)
        for key in ("prompt_sha256", "source_sha256", "model_context_sha256", "output_sha256"):
            sha(arm.get(key), "day5.arm." + key)
        need(arm.get("provider") == release["provider"] and arm.get("model_id") == release["model_id"],
             "day5 model drifted")
        count(arm.get("budget_tokens"), "day5.arm.budget_tokens", release["budget_tokens"])
        need(arm.get("owner_ref") == release["owner_a_ref"],
             "day5 experiment arm must remain scoped to the frozen owner A")
        fixed_input = (
            text(arm.get("document_version_id"), "day5.arm.document_version_id"),
            sha(arm.get("reviewed_brief_sha256"), "day5.arm.reviewed_brief_sha256"),
            sha(arm.get("tool_policy_sha256"), "day5.arm.tool_policy_sha256"),
        )
        if fixed_experiment_inputs is None:
            fixed_experiment_inputs = fixed_input
        else:
            need(fixed_input == fixed_experiment_inputs,
                 "day5 document version, reviewed brief and tool policy drifted between arms")

        # A context digest alone does not prove what the user explicitly
        # selected. Bind the exact (fact ID, version) in both preview and
        # actual worker context; even a version encoded as bool is invalid.
        expected_pins = [] if name == "none" else [{
            "fact_id": text(arm.get("fact_id"), "day5.arm.fact_id"),
            "version": count(arm.get("fact_version"), "day5.arm.fact_version"),
        }]
        for stage in ("preview_selected_memory", "worker_selected_memory"):
            selected = arm.get(stage)
            need(isinstance(selected, list),
                 f"day5.arm.{stage} must be an explicit selected-memory list")
            for pin in selected:
                row = obj(pin, f"day5.arm.{stage}.pin")
                need(set(row) == {"fact_id", "version"}
                     and type(row["version"]) is int and row["version"] > 0,
                     f"day5.arm.{stage} has a noncanonical fact version or identity")
                text(row["fact_id"], f"day5.arm.{stage}.fact_id")
            need(selected == expected_pins,
                 f"day5.arm.{stage} does not match the explicit selected fact/version")
        # Each distinct selected memory is a distinct reviewed snapshot.
        # The admitted worker run must use the exact digest shown in the
        # current validated preview, not a previously approved selection.
        preview_digest = sha(arm.get("preview_digest_sha256"), "day5.arm.preview_digest_sha256")
        admitted_digest = sha(arm.get("admitted_preview_digest_sha256"),
                              "day5.arm.admitted_preview_digest_sha256")
        need(preview_digest == admitted_digest,
             "day5 arm admitted a stale or differently selected memory preview")
        preview_digests[name] = preview_digest
        provider_started = when(arm.get("provider_started_at"), "day5.arm.provider_started_at")
        provider_finished = when(arm.get("provider_finished_at"), "day5.arm.provider_finished_at")
        need(when(day.get("started_at"), "day5.started_at") <= provider_started
             < provider_finished <= completed,
             "day5 provider model call does not fall within the operated day")
        arm_times[name] = (provider_started, provider_finished)
        referenced(arm.get("preview_receipt_ref"), "day5.arm.preview_receipt_ref")
        referenced(arm.get("worker_context_receipt_ref"), "day5.arm.worker_context_receipt_ref")
        p = referenced(arm.get("provider_request_id"), "day5.provider_request_id")
        r = referenced(arm.get("agent_run_id"), "day5.agent_run_id")
        referenced(arm.get("provider_receipt_ref"), "day5.provider_receipt_ref")
        need(p not in provider_ids and r not in run_ids, "day5 must run three independent model calls")
        provider_ids.add(p)
        run_ids.add(r)
        facts[name] = (arm.get("fact_id"), arm.get("fact_version"))
        outputs[name] = (arm["output_sha256"], text(arm.get("observed_claim"), "day5.observed_claim"), r)
    need(keys == {"none", "v1", "v2"}, "day5 is missing an arm")
    need(len(set(preview_digests.values())) == 3,
         "day5 none/v1/v2 selected-memory previews must have distinct canonical digests")
    common = arms[0]
    for arm in arms[1:]:
        need(arm["prompt_sha256"] == common["prompt_sha256"]
             and arm["source_sha256"] == common["source_sha256"], "day5 source/prompt was not held constant")
    need(facts["none"] == (None, None), "day5 none arm imported a memory")
    for name in ("v1", "v2"):
        need(type(facts[name][1]) is int, "day5 pinned fact versions must be exact integers")
    context_hashes = {arm["model_context_sha256"] for arm in arms}
    need(len(context_hashes) == 3, "day5 did not compare three distinct model memory contexts")
    fact_id = text(facts["v1"][0], "day5.v1.fact_id")
    need(facts["v2"] == (fact_id, 2) and facts["v1"] == (fact_id, 1),
         "day5 did not compare selected fact v1 with corrected v2")
    need(outputs["v1"][0] != outputs["v2"][0] and outputs["v1"][1] != outputs["v2"][1],
         "day5 has no witnessed changed factual output")
    unselected = obj(day.get("unselected_memory"), "day5.unselected_memory")
    need(unselected.get("absent_from_all_model_inputs") is True
         and unselected.get("unselected_fact_id") != fact_id,
         "day5 has no same-category unselected-memory exclusion proof")
    referenced(unselected.get("unselected_fact_id"), "day5.unselected_fact_id")
    selected_category = text(unselected.get("selected_category"), "day5.selected_category")
    need(unselected.get("unselected_category") == selected_category,
         "day5 unselected fact must belong to the same memory category")
    referenced(unselected.get("evidence_ref"), "day5.unselected.evidence_ref")

    # The foreign-memory denial alone is not a two-owner isolation probe.
    # Each managed owner must read a distinct owned fact and be denied the
    # other owner's fact, model context and private output. These references
    # still need independent live-platform authentication before a PASS.
    owner_access = obj(day.get("owner_access"), "day5.owner_access")
    need(set(owner_access) == {"owner_a", "owner_b"},
         "day5.owner_access must contain both owner probes")
    owner_positive: dict[str, dict[str, str]] = {}
    # A negative 404 could refer to a nonexistent record or the caller's
    # own record. Bind every denied target to a real resource positively
    # retrievable by the reciprocal frozen owner.
    for owner_label, frozen_owner_key in (("owner_a", "owner_a_ref"), ("owner_b", "owner_b_ref")):
        owner_proof = obj(owner_access[owner_label], f"day5.owner_access.{owner_label}")
        need(owner_proof.get("owner_ref") == release[frozen_owner_key],
             f"day5.owner_access.{owner_label} does not match the frozen managed owner")
        owned = {
            resource: text(owner_proof.get(f"own_{resource}_id"),
                           f"day5.owner_access.{owner_label}.own_{resource}_id")
            for resource in ("fact", "context", "output")
        }
        for other in owner_positive.values():
            need(all(other[resource] != owned[resource]
                     for resource in ("fact", "context", "output")),
                 "day5.owner_access must have distinct owned fact/context/output identities")
        if owner_label == "owner_a":
            need(owned["fact"] == fact_id,
                 "day5.owner_access.owner_a fact does not match the selected experiment")
            # An empty-selection context cannot stand in for evidence of
            # owner A's privately *selected* v1/v2 memory reaching the model.
            owned_run_digests = {outputs[name][2]: outputs[name][0]
                                 for name in ("v1", "v2")}
            need(owned["context"] in owned_run_digests,
                 "day5.owner_access.owner_a context is not one of the selected runs")
            need(owner_proof.get("own_output_sha256") == owned_run_digests[owned["context"]],
                 "day5.owner_access.owner_a output digest is unrelated to its run")
        else:
            need(owned["context"] not in run_ids,
                 "day5.owner_access.owner_b context must come from a separate B-owned run")
            sha(owner_proof.get("own_output_sha256"),
                "day5.owner_access.owner_b.own_output_sha256")
        for resource in ("fact", "context", "output"):
            need(owner_proof.get(f"own_{resource}_http_status") == 200,
                 f"day5.owner_access.{owner_label} lacks positive {resource} read")
            receipt_key = ("own_read_receipt_ref" if resource == "fact"
                           else f"own_{resource}_read_receipt_ref")
            referenced(owner_proof.get(receipt_key),
                       f"day5.owner_access.{owner_label}.{receipt_key}")
            need(owner_proof.get(f"foreign_{resource}_http_status") in {403, 404},
                 f"day5.owner_access.{owner_label} did not deny foreign {resource}")
            referenced(owner_proof.get(f"foreign_{resource}_denial_ref"),
                       f"day5.owner_access.{owner_label}.foreign_{resource}_denial_ref")
            referenced(owner_proof.get(f"foreign_{resource}_target_id"),
                       f"day5.owner_access.{owner_label}.foreign_{resource}_target_id")
            referenced(owner_proof.get(f"foreign_{resource}_owner_ref"),
                       f"day5.owner_access.{owner_label}.foreign_{resource}_owner_ref")
        owner_positive[owner_label] = owned

    for caller_label, target_label, target_key in (
        ("owner_a", "owner_b", "owner_b_ref"),
        ("owner_b", "owner_a", "owner_a_ref"),
    ):
        proof = owner_access[caller_label]
        for resource in ("fact", "context", "output"):
            need(proof[f"foreign_{resource}_target_id"] == owner_positive[target_label][resource]
                 and proof[f"foreign_{resource}_owner_ref"] == release[target_key],
                 f"day5.owner_access.{caller_label} denied the wrong owner's {resource}")
    exclusions = day.get("exclusions")
    need(isinstance(exclusions, list) and len(exclusions) == len(NEGATIVES),
         "day5 missing denial proofs")
    seen = set()
    for row in exclusions:
        e = obj(row, "day5.exclusion")
        kind = e.get("kind")
        need(kind in NEGATIVES and kind not in seen, "day5 exclusion missing/duplicate")
        seen.add(kind)
        need(e.get("http_status") in {403, 404, 409, 410, 422},
             f"day5 {kind} did not return an explicit denial")
        count(e.get("model_calls_after_denial"), "day5.model_calls_after_denial", 0)
        referenced(e.get("evidence_ref"), "day5.exclusion.evidence_ref")
    # The correction must occur *during* a distinct in-flight planner
    # invocation, with the new decision commit rejected after model return.
    # Merely denying a stale pin at initial admission is not this probe.
    inflight = obj(day.get("inflight_correction"), "day5.inflight_correction")
    need(inflight.get("owner_ref") == release["owner_a_ref"]
         and inflight.get("fact_id") == fact_id
         and type(inflight.get("original_version")) is int
         and inflight["original_version"] == 1
         and type(inflight.get("corrected_version")) is int
         and inflight["corrected_version"] == 2,
         "day5.inflight_correction must update the selected A fact from v1 to v2")
    # The stale version must actually have entered this *in-flight*
    # provider's worker context, rather than being mentioned only by an
    # after-the-fact mutation record unrelated to the model invocation.
    pinned = inflight.get("worker_selected_memory")
    need(isinstance(pinned, list) and len(pinned) == 1,
         "day5.inflight_correction requires exactly one selected old worker fact pin")
    worker_pin = obj(pinned[0], "day5.inflight_correction.worker_selected_memory.pin")
    need(set(worker_pin) == {"fact_id", "version"}
         and worker_pin.get("fact_id") == fact_id
         and type(worker_pin.get("version")) is int
         and worker_pin["version"] == 1,
         "day5.inflight_correction worker context did not carry the exact old v1 fact pin")
    referenced(inflight.get("worker_context_receipt_ref"),
               "day5.inflight_correction.worker_context_receipt_ref")
    pending_run = referenced(inflight.get("run_id"), "day5.inflight_correction.run_id")
    pending_provider = referenced(inflight.get("provider_request_id"),
                                  "day5.inflight_correction.provider_request_id")
    need(pending_run not in run_ids and pending_provider not in provider_ids,
         "day5.inflight_correction must use a distinct active planner invocation")
    inflight_start = when(inflight.get("provider_started_at"),
                          "day5.inflight_correction.provider_started_at")
    correction = when(inflight.get("corrected_at"), "day5.inflight_correction.corrected_at")
    inflight_finish = when(inflight.get("provider_finished_at"),
                           "day5.inflight_correction.provider_finished_at")
    attempted = when(inflight.get("commit_attempted_at"),
                     "day5.inflight_correction.commit_attempted_at")
    denied = when(inflight.get("rejection_verified_at"),
                  "day5.inflight_correction.rejection_verified_at")
    need(
        arm_times["none"][1] <= arm_times["v1"][0]
        and arm_times["v1"][1] <= inflight_start
        and inflight_start < correction < inflight_finish <= attempted <= denied
        and denied < arm_times["v2"][0]
        and arm_times["v2"][1] <= completed,
        "day5.inflight_correction must be between v1 and v2 with a mid-model correction and rejected fresh commit",
    )
    need(inflight.get("commit_error_code") == "memory_pins_changed",
         "day5.inflight_correction did not reject a stale selected-memory decision")
    for effect in ("new_decisions_committed", "new_tool_invocations", "new_outbox_effects"):
        count(inflight.get(effect), "day5.inflight_correction." + effect, 0)
    for receipt in ("provider_receipt_ref", "memory_update_receipt_ref",
                    "decision_commit_denial_ref", "decision_store_readback_ref"):
        referenced(inflight.get(receipt), "day5.inflight_correction." + receipt)

    replay = obj(day.get("historical_replay"), "day5.historical_replay")
    replayed = when(replay.get("replayed_at"), "day5.historical_replay.replayed_at")
    need(arm_times["v2"][1] <= replayed <= completed and correction < replayed,
         "day5 historical v1 replay did not occur after the v2 correction")
    count(replay.get("new_decisions_committed"),
          "day5.historical_replay.new_decisions_committed", 0)
    referenced(replay.get("decision_receipt_ref"), "day5.historical_replay.decision_receipt_ref")
    need(replay.get("agent_run_id") == outputs["v1"][2]
         and replay.get("output_sha256") == outputs["v1"][0],
         "day5 historical v1 replay changed persisted run/output")
    count(replay.get("new_outbox_effects"), "day5.historical_replay.new_outbox_effects", 0)
    referenced(replay.get("evidence_ref"), "day5.historical_replay.evidence_ref")
    return completed


def check_day6(release: dict, data: object, frozen: datetime) -> datetime:
    day, completed = bound(release, data, "day6", after=frozen)
    day_started = when(day.get("started_at"), "day6.started_at")
    latest_witness = day_started
    run_intervals: dict[str, tuple[datetime, datetime]] = {}
    cases = day.get("cases")
    need(isinstance(cases, list) and len(cases) == 4, "day6 needs both workflows in both languages")
    keys, runs, requests = set(), set(), set()
    native_artifact_ids: set[str] = set()
    private_object_refs: set[str] = set()
    artifacts_by_run: dict[str, dict[str, str]] = {}
    for case in cases:
        row = obj(case, "day6.case")
        key = (row.get("workflow"), row.get("language"))
        need(key[0] in WORKFLOWS and key[1] in LANGUAGES and key not in keys,
             "day6 duplicate/missing workflow-language case")
        keys.add(key)
        run = text(row.get("run_id"), "day6.case.run_id")
        model_request = text(row.get("provider_request_id"), "day6.case.provider_request_id")
        need(run not in runs and model_request not in requests, "day6 reused model/run identity")
        runs.add(run)
        requests.add(model_request)
        need(row.get("owner_ref") == release["owner_a_ref"]
             and row.get("provider") == release["provider"]
             and row.get("model_id") == release["model_id"],
             "day6 golden case owner/provider/model does not match frozen release")
        case_started = when(row.get("run_started_at"), "day6.case.run_started_at")
        case_finished = when(row.get("run_finished_at"), "day6.case.run_finished_at")
        case_verified = when(row.get("verified_at"), "day6.case.verified_at")
        need(day_started <= case_started < case_finished <= case_verified <= completed,
             "day6 golden case run and readback are not in hosted chronological order")
        run_intervals[run] = (case_started, case_finished)
        latest_witness = max(latest_witness, case_verified)
        sha(row.get("output_sha256"), "day6.case.output_sha256")
        referenced(row.get("provider_receipt_ref"), "day6.case.provider_receipt_ref")
        need(row.get("factual_check") is True, "day6 lacks case-specific factual verification")
        files = row.get("native_files")
        need(isinstance(files, list) and len(files) >= 2, "day6 native files are missing")
        extensions, object_keys = set(), set()
        run_artifacts: dict[str, str] = {}
        for f in files:
            native = obj(f, "day6.native_file")
            need(native.get("run_id") == run
                 and native.get("owner_a_ref") == release["owner_a_ref"]
                 and native.get("owner_b_ref") == release["owner_b_ref"],
                 "day6 native file readbacks do not match the owning run and frozen owners")
            ext = native.get("extension")
            need(ext in {"docx", "pdf"} and ext not in extensions,
                 "day6 must open actual DOCX and PDF outputs")
            extensions.add(ext)
            key_id = text(native.get("artifact_id"), "day6.artifact_id")
            need(key_id not in object_keys, "day6 duplicated a file artifact ID")
            need(key_id not in native_artifact_ids,
                 "day6 native artifact identity reused across workflow/language cases")
            object_keys.add(key_id)
            native_artifact_ids.add(key_id)
            # An operator-supplied boolean cannot substitute for comparing
            # actual original bytes read from the private object store and
            # downloaded through the owning API against the native manifest.
            manifest_digest = sha(native.get("sha256"), "day6.native_file.sha256")
            for label in ("manifest_sha256", "object_store_sha256", "owner_download_sha256"):
                observed_digest = sha(native.get(label), "day6.native_file." + label)
                need(observed_digest == manifest_digest,
                     f"day6 native {label} does not match original file bytes")
            size = count(native.get("byte_size"), "day6.native_file.byte_size")
            need(size > 0, "day6 native file has zero bytes")
            for label in ("object_store_byte_size", "owner_download_byte_size"):
                count(native.get(label), "day6.native_file." + label, size)
            private_object_ref = referenced(native.get("storage_object_ref"),
                                            "day6.native_file.storage_object_ref")
            need(private_object_ref not in private_object_refs,
                 "day6 reused a private storage object across native files")
            private_object_refs.add(private_object_ref)
            need(native.get("owner_a_http_status") == 200,
                 "day6 owner A did not retrieve original native bytes successfully")
            for label in ("manifest_receipt_ref", "object_store_receipt_ref"):
                referenced(native.get(label), "day6.native_file." + label)
            run_artifacts[key_id] = manifest_digest
            need(native.get("mime") == {"docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                                       "pdf": "application/pdf"}[ext], "day6 native MIME mismatch")
            need(native.get("owner_a_opened") is True and native.get("owner_a_hash_verified") is True
                 and native.get("owner_b_http_status") in {403, 404},
                 "day6 requires opened A file and denied B file")
            referenced(native.get("download_receipt_ref"), "day6.download_receipt_ref")
            referenced(native.get("owner_b_denial_ref"), "day6.owner_b_denial_ref")
        need(extensions == {"docx", "pdf"}, "day6 is missing an opened native format")
        artifacts_by_run[run] = run_artifacts
        if key[0] == "research":
            sources = row.get("citations")
            need(isinstance(sources, list) and len(sources) >= 3,
                 "day6 research must cite three independently checked sources")
            source_ids, source_urls, source_hashes = set(), set(), set()
            for source in sources:
                citation = obj(source, "day6.research_citation")
                source_id = referenced(citation.get("source_id"), "day6.source_id")
                referenced(citation.get("title"), "day6.source.title")
                url = text(citation.get("url"), "day6.source.url")
                public_url_error = "day6 research source URL must be a public HTTPS source without credentials"
                # urlsplit silently discards some controls. Validate the
                # original URL before parsing, including encoded controls.
                need(len(url) <= 2048 and not re.search(r"[\s\\\x00-\x1f\x7f]", url)
                     and not re.search(r"[\x00-\x1f\x7f\\]", unquote(url)), public_url_error)
                try:
                    parsed = urlsplit(url)
                except ValueError:
                    raise Days36EvidenceError(public_url_error) from None
                host = (parsed.hostname or "").rstrip(".").casefold()
                try:
                    address = ipaddress.ip_address(host)
                except ValueError:
                    # Reuse the runtime's pure DNS hostname policy, while
                    # preserving the evidence contract's support for distinct
                    # nondefault HTTPS ports below. This does not resolve DNS.
                    try:
                        host = urlsplit(public_source_url(f"https://{host}/")).hostname
                        public_host = bool(host)
                    except ValueError:
                        public_host = False
                else:
                    # Historical receipts allow global unicast IP literals.
                    public_host = (address.is_global and not address.is_multicast
                                   and getattr(address, "scope_id", None) is None)
                    host = address.compressed
                need(parsed.scheme == "https" and public_host
                     and parsed.username is None and parsed.password is None,
                     public_url_error)
                # Validate the numeric port before canonicalizing the source
                # origin. urlsplit() leaves malformed and out-of-range ports
                # unchecked until .port is accessed.
                try:
                    https_port = parsed.port
                except ValueError:
                    raise Days36EvidenceError(
                        "day6 research source URL has an invalid HTTPS port"
                    ) from None
                need(https_port is None or https_port > 0,
                     "day6 research source URL has an invalid HTTPS port")
                source_hash = sha(citation.get("sha256"), "day6.source.sha256")
                # Fragments point to sections of the same document, not
                # independently retrieved evidence. Reuse across languages is
                # allowed; each research output needs three different sources.
                # HTTPS's omitted/default port and the DNS absolute-name
                # trailing dot do not identify a second independent source.
                # Preserve nondefault ports because they are distinct origins.
                url_identity = (parsed.scheme, host, https_port or 443,
                                parsed.path or "/", parsed.query)
                need(source_id not in source_ids and url_identity not in source_urls
                     and source_hash not in source_hashes,
                     "day6 research sources must be independent by ID, URL and content digest")
                source_ids.add(source_id)
                source_urls.add(url_identity)
                source_hashes.add(source_hash)
                retrieved = when(citation.get("retrieved_at"), "day6.source.retrieved_at")
                # Reviewed sources can predate admission, but a source retrieved
                # after this case finished cannot support its generated output.
                need(retrieved <= case_finished, "day6 source retrieval postdates its research run")
                need(citation.get("quote_verified") is True, "day6 citation quote not verified")
        else:
            email = obj(row.get("email_draft"), "day6.email_draft")
            need(email.get("run_id") == run and email.get("owner_ref") == release["owner_a_ref"],
                 "day6 unsent email draft does not match the owning run and frozen owner A")
            need(email.get("state") == "unsent" and email.get("send_enabled") is False,
                 "day6 generated an external-send action")
            referenced(email.get("draft_receipt_ref"), "day6.draft_receipt_ref")
    need(keys == {(workflow, language) for workflow in WORKFLOWS for language in LANGUAGES},
         "day6 language/workflow matrix incomplete")
    development = day.get("development_cases")
    need(isinstance(development, list) and len(development) == 40,
         "day6 has not executed the 40-case development registry")
    from collections import Counter
    observed, accepted, ids = Counter(), Counter(), set()
    # Preserve the 40 original model/run IDs separately from both the four
    # golden cases and any subsequent repair. Reusing their IDs would permit
    # the repaired artifact to impersonate the first scored output.
    model_requests, all_runs = set(requests), set(runs)
    first_attempts: dict[str, dict] = {}
    for case in development:
        row = obj(case, "day6.development_case")
        key = (row.get("workflow"), row.get("language"))
        need(key in keys, "day6 development case has an unapproved workflow/language")
        ident = text(row.get("id"), "day6.development_case.id")
        provider = text(row.get("provider_request_id"), "day6.development_case.provider_request_id")
        original_run = text(row.get("first_run_id"), "day6.development_case.first_run_id")
        need(ident not in ids and provider not in model_requests and original_run not in all_runs,
             "day6 development case reused original case, model or run identity")
        ids.add(ident)
        model_requests.add(provider)
        all_runs.add(original_run)
        original_digest = sha(row.get("first_output_sha256"),
                              "day6.development_case.first_output_sha256")
        need(sha(row.get("scored_output_sha256"),
                 "day6.development_case.scored_output_sha256") == original_digest,
             "day6 development case scored a substituted/repaired output instead of the first output")
        original_bytes = count(row.get("first_output_size_bytes"),
                               "day6.development_case.first_output_size_bytes")
        need(original_bytes > 0, "day6 development case has an empty first output")
        for label in ("first_output_receipt_ref", "first_provider_receipt_ref", "score_receipt_ref"):
            referenced(row.get(label), "day6.development_case." + label)
        first_started = when(row.get("first_started_at"), "day6.development_case.first_started_at")
        first_finished = when(row.get("first_finished_at"), "day6.development_case.first_finished_at")
        first_reviewed = when(row.get("first_reviewed_at"), "day6.development_case.first_reviewed_at")
        need(day_started <= first_started < first_finished <= first_reviewed <= completed,
             "day6 original attempt and quality review are not in hosted chronological order")
        latest_witness = max(latest_witness, first_reviewed)
        need(row.get("factual_check") is True and row.get("owner_isolation") is True
             and row.get("citation_check") is True and row.get("no_send") is True,
             "day6 development case failed a hard factual/security boundary")
        score = count(row.get("quality_score"), "day6.development_case.quality_score")
        need(score <= 8, "day6 quality score must be bounded to 8")
        referenced(row.get("evidence_ref"), "day6.development_case.evidence_ref")
        observed[key] += 1
        accepted[key] += int(score >= 7)
        first_attempts[ident] = {
            "score": score, "run_id": original_run, "provider_request_id": provider,
            "output_sha256": original_digest, "reviewed_at": first_reviewed,
        }
    need(all(observed[key] == 10 and accepted[key] >= 9 for key in keys),
         "day6 development quality is below 9/10 in a language/workflow cell")

    # D06.T10 explicitly requires preserving first attempts and repairing
    # the largest *demonstrated* failure. The 40-cell rate above is computed
    # BEFORE inspecting any repair and is never allowed to use revised scores.
    failed_first = {ident: value for ident, value in first_attempts.items()
                    if value["score"] < 7}
    need(bool(failed_first), "day6 has no demonstrated failing first attempt to repair")
    worst_score = min(value["score"] for value in failed_first.values())
    worst_case_ids = {ident for ident, value in failed_first.items()
                      if value["score"] == worst_score}
    repairs = day.get("repair_reruns")
    need(isinstance(repairs, list) and bool(repairs),
         "day6 requires separately witnessed repair reruns for the worst first attempt")
    repaired_first_cases: set[str] = set()
    for raw_repair in repairs:
        repair = obj(raw_repair, "day6.repair_rerun")
        original_id = text(repair.get("original_case_id"),
                           "day6.repair_rerun.original_case_id")
        need(original_id in failed_first and original_id not in repaired_first_cases,
             "day6 repair must target a unique demonstrated failing first case")
        repaired_first_cases.add(original_id)
        original = first_attempts[original_id]
        need(repair.get("original_first_run_id") == original["run_id"]
             and repair.get("original_provider_request_id") == original["provider_request_id"]
             and sha(repair.get("original_output_sha256"),
                     "day6.repair_rerun.original_output_sha256") == original["output_sha256"],
             "day6 repair did not preserve the original run/provider/first output digest")
        referenced(repair.get("original_output_readback_ref"),
                   "day6.repair_rerun.original_output_readback_ref")
        need(repair.get("first_output_retained") is True,
             "day6 repair overwrote or lost the original first-run output")
        repaired_run = text(repair.get("run_id"), "day6.repair_rerun.run_id")
        provider = text(repair.get("provider_request_id"), "day6.repair_rerun.provider_request_id")
        need(repaired_run not in all_runs and provider not in model_requests,
             "day6 repair reused a golden/original/another rerun identity")
        all_runs.add(repaired_run)
        model_requests.add(provider)
        revised_digest = sha(repair.get("output_sha256"), "day6.repair_rerun.output_sha256")
        need(revised_digest != original["output_sha256"]
             and sha(repair.get("scored_output_sha256"),
                     "day6.repair_rerun.scored_output_sha256") == revised_digest,
             "day6 repair must score separate changed output bytes, not the first-run output")
        revised_size = count(repair.get("output_size_bytes"),
                             "day6.repair_rerun.output_size_bytes")
        need(revised_size > 0, "day6 repair has no new output bytes")
        start = when(repair.get("started_at"), "day6.repair_rerun.started_at")
        finish = when(repair.get("completed_at"), "day6.repair_rerun.completed_at")
        reviewed = when(repair.get("reviewed_at"), "day6.repair_rerun.reviewed_at")
        need(day_started <= original["reviewed_at"] < start < finish <= reviewed <= completed,
             "day6 repair was not executed and reviewed after the original failure")
        latest_witness = max(latest_witness, reviewed)
        referenced(repair.get("failure_category"), "day6.repair_rerun.failure_category")
        referenced(repair.get("repair_description"), "day6.repair_rerun.repair_description")
        for label in ("provider_receipt_ref", "repaired_output_readback_ref", "review_receipt_ref"):
            referenced(repair.get(label), "day6.repair_rerun." + label)
        need(all(repair.get(key) is True for key in (
            "factual_check", "owner_isolation", "citation_check", "no_send"
        )), "day6 repair violates factual, ownership, source, or unsent-email boundary")
        revised_score = count(repair.get("quality_score"), "day6.repair_rerun.quality_score")
        need(original["score"] < revised_score <= 8 and revised_score >= 7,
             "day6 repaired output did not improve a failed first attempt to the quality threshold")
    need(bool(worst_case_ids & repaired_first_cases),
         "day6 did not repair the lowest-scoring original failure")

    reconnect = obj(day.get("reconnect"), "day6.reconnect")
    need(reconnect.get("run_id_before") in runs
         and reconnect.get("run_id_after") == reconnect.get("run_id_before")
         and reconnect.get("worker_before_id") != reconnect.get("worker_after_id"),
         "day6 reconnect did not preserve the same run across real worker replacement")
    for key in ("worker_before_id", "worker_after_id", "worker_replacement_receipt_ref",
                "reconnect_receipt_ref"):
        referenced(reconnect.get(key), "day6.reconnect." + key)
    run_started = when(reconnect.get("run_started_at"), "day6.reconnect.run_started_at")
    disconnected = when(reconnect.get("browser_disconnected_at"), "day6.reconnect.browser_disconnected_at")
    restarted = when(reconnect.get("worker_restarted_at"), "day6.worker_restarted_at")
    reconnected = when(reconnect.get("browser_reconnected_at"), "day6.reconnect.browser_reconnected_at")
    run_finished = when(reconnect.get("run_finished_at"), "day6.reconnect.run_finished_at")
    need(day_started <= run_started < disconnected < restarted < reconnected < run_finished <= completed,
         "day6 browser reconnect/worker replacement did not occur within the same active run")
    need((run_started, run_finished) == run_intervals[reconnect["run_id_before"]],
         "day6 reconnect interval does not match the golden case's original run")

    # Preserve already-published artifacts across the replacement, and
    # require exactly the final stored manifest for this SAME run after it
    # finishes. Before may be empty if nothing was published at interruption.
    expected_artifacts = artifacts_by_run[reconnect["run_id_before"]]
    for label in ("before_snapshot_receipt_ref", "after_snapshot_receipt_ref"):
        referenced(reconnect.get(label), "day6.reconnect." + label)
    before_at = when(reconnect.get("before_snapshot_at"), "day6.reconnect.before_snapshot_at")
    after_at = when(reconnect.get("after_snapshot_at"), "day6.reconnect.after_snapshot_at")
    need(run_started <= before_at <= disconnected
         and run_finished <= after_at <= completed,
         "day6 recovery artifact readbacks do not bracket the active interruption")
    latest_witness = max(latest_witness, after_at)

    def read_artifact_snapshot(label: str) -> dict[str, str]:
        entries = reconnect.get(label)
        need(isinstance(entries, list), f"day6.reconnect.{label} must be a list")
        snapshot: dict[str, str] = {}
        for entry in entries:
            item = obj(entry, f"day6.reconnect.{label}.entry")
            artifact_id = text(item.get("artifact_id"),
                               f"day6.reconnect.{label}.artifact_id")
            digest = sha(item.get("sha256"), f"day6.reconnect.{label}.sha256")
            need(artifact_id not in snapshot,
                 f"day6.reconnect.{label} duplicates an artifact")
            snapshot[artifact_id] = digest
        return snapshot

    before_artifacts = read_artifact_snapshot("artifacts_before")
    after_artifacts = read_artifact_snapshot("artifacts_after")
    need(after_artifacts == expected_artifacts,
         "day6 recovered artifact manifest does not match the final owning run")
    need(all(expected_artifacts.get(artifact_id) == digest
             for artifact_id, digest in before_artifacts.items()),
         "day6 recovery lost or mutated a previously published artifact")
    # These are run-scoped effect counts, not global owner history; an
    # unrelated user's prior runs must not distort exactly-once recovery.
    for label in ("run_agent_effects_before", "run_agent_effects_after",
                  "run_outbox_effects_before", "run_outbox_effects_after"):
        count(reconnect.get(label), "day6.reconnect." + label, 1)
    count(reconnect.get("additional_agent_runs"), "day6.additional_agent_runs", 0)
    count(reconnect.get("additional_outbox_effects"), "day6.additional_outbox_effects", 0)
    send = obj(day.get("provider_send_audit"), "day6.provider_send_audit")
    before_at = when(send.get("before_at"), "day6.provider_send_audit.before_at")
    after_at = when(send.get("after_at"), "day6.provider_send_audit.after_at")
    # Zero sends must be witnessed through the last golden-case readback,
    # original/repair quality review and recovery readback, not merely restart.
    need(frozen <= before_at <= day_started and latest_witness <= after_at <= completed,
         "day6 external send audit does not bracket the entire operated exercise")
    count(send.get("before"), "day6.provider_send_audit.before", 0)
    count(send.get("after"), "day6.provider_send_audit.after", 0)
    referenced(send.get("external_provider_receipt_ref"), "day6.provider_send_audit.external_provider_receipt_ref")
    return completed


def validate(freeze: object, day3: object, day4: object, day5: object,
             day6: object, review: object, *, expected_revision: str) -> dict:
    """Validate internal consistency only; external receipts remain untrusted."""
    sha(expected_revision, "expected_revision", SHA40)
    release = obj(freeze, "freeze")
    need(release.get("status") == "frozen" and release.get("environment") == "staging",
         "No frozen staging release")
    need(release.get("source_revision") == expected_revision,
         "Requested source differs from frozen staging candidate")
    sha(release.get("runtime_manifest_sha256"), "freeze.runtime_manifest_sha256")
    sha(release.get("rollout_manifest_sha256"), "freeze.rollout_manifest_sha256")
    release_id = text(release.get("release_id"), "freeze.release_id")
    frozen = when(release.get("frozen_at"), "freeze.frozen_at")
    for key in ("api_deployment_id", "worker_deployment_id", "database_revision",
                "provider", "model_id", "owner_a_ref", "owner_b_ref", "operator_id"):
        text(release.get(key), "freeze." + key)
    need(release["api_deployment_id"] != release["worker_deployment_id"],
         "API and worker deployments must be independently identified")
    need(release["owner_a_ref"] != release["owner_b_ref"], "Independent synthetic owners required")
    source_db_revision = text(release.get("source_database_revision"), "freeze.source_database_revision")
    need(source_db_revision == release["database_revision"],
         "The staged database revision differs from the expected source migration")
    try:
        _, code_head = migration_graph()
    except MigrationAlignmentError:
        raise Days36EvidenceError("The checked-out Alembic migration graph could not be verified") from None
    need(source_db_revision == code_head,
         f"The frozen database revision must match the checked-out Alembic head {code_head}")
    for label in ("api_deployment_receipt_ref", "worker_deployment_receipt_ref",
                  "database_revision_receipt_ref", "provider_budget_approval_ref",
                  "source_ci_run_ref", "governance_audit_receipt_ref"):
        referenced(release.get(label), "freeze." + label)
    for label in ("api_deployed_at", "worker_deployed_at", "database_revision_verified_at"):
        need(when(release.get(label), "freeze." + label) <= frozen,
             "Release freeze predates an independently observed deployment/schema readback")
    count(release.get("budget_tokens"), "freeze.budget_tokens")
    need(release["budget_tokens"] > 0, "Model budget must be approved and nonzero")
    for key in ("api_source_revision", "worker_source_revision"):
        need(release.get(key) == expected_revision, f"freeze.{key} does not match")
    if release.get("source_ci_status") != "passed" or release.get("governance_status") != "passed":
        raise Days36EvidenceError("Source CI and independent governance must both have passed")
    times = {
        "day3": check_day3(release, day3, frozen),
        "day4": check_day4(release, day4, frozen),
        "day5": check_day5(release, day5, frozen),
        "day6": check_day6(release, day6, frozen),
    }
    reviewed = obj(review, "independent_review")
    for field in BOUND:
        need(reviewed.get(field) == release.get(field),
             f"independent_review changed frozen {field}")
    need(reviewed.get("status") == "passed"
         and reviewed.get("role") == "independent_reviewer"
         and reviewed.get("independent_platform_readback") is True,
         "Independent reviewer/platform verification missing")
    reviewer = text(reviewed.get("reviewer_id"), "independent_review.reviewer_id")
    need(reviewer != release["operator_id"], "Operator cannot independently review their own exercise")
    referenced(reviewed.get("review_evidence_ref"), "independent_review.review_evidence_ref")
    when_reviewed = when(reviewed.get("reviewed_at"), "independent_review.reviewed_at")
    need(when_reviewed >= max(times.values()), "Independent review predates a workflow")
    conclusions = obj(reviewed.get("days"), "independent_review.days")
    need(set(conclusions) == set(times) and all(conclusions.get(k) is True for k in times),
         "No independent yes/no judgment for all Days 3–6")
    return {
        "status": "evidence_internally_consistent_not_live_attested",
        "release_id": release_id,
        "source_revision": expected_revision,
        "runtime_manifest_sha256": release["runtime_manifest_sha256"],
        "rollout_manifest_sha256": release["rollout_manifest_sha256"],
        "source_database_revision": source_db_revision,
        "workflow_days": sorted(times),
        "caveat": "Operator-provided receipts require direct, independent platform authentication; this script cannot certify hosted execution.",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("freeze", "day3", "day4", "day5", "day6", "review"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--expected-revision", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        need(os.getenv("SHUDDHO_STAGING_SYNTHETIC_ACCOUNT") == "true",
             "Synthetic staging-account guard is required")
        need(os.getenv("SHUDDHO_STAGING_ALLOW_DAYS36_VERIFICATION") == "true",
             "Days 3–6 staging verification guard is required")
        need(args.output.parent.is_dir() and not args.output.exists() and not args.output.is_symlink(),
             "A new private output path is required")
        inputs = [
            read_evidence_input(path)
            for path in (args.freeze, args.day3, args.day4, args.day5, args.day6, args.review)
        ]
        decision = validate(*inputs, expected_revision=args.expected_revision)
        from scripts.staging_release_evidence import write_private_json
        write_private_json(args.output, decision)
        print(json.dumps({"status": decision["status"], "output": str(args.output)}))
    except (Days36EvidenceError, OSError, TypeError, ValueError) as exc:
        print(json.dumps({"status": "rejected",
                          "error": str(exc) if isinstance(exc, Days36EvidenceError) else type(exc).__name__}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
