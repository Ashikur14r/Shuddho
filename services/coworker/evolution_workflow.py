"""Opt-in Temporal checkpoint ingestion. No production worker registration.

The operator supplies an authorized read-only lookup of immutable evidence.
Workflow history carries opaque IDs, ordinal and status only. A missing or
revoked receipt stops this run. Starting a new run replays the same prefix.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Callable
from uuid import UUID

from temporalio import activity, workflow
from temporalio.common import RetryPolicy, WorkflowIDConflictPolicy
from temporalio.exceptions import ApplicationError

from .errors import CoworkerError


def _check_ids(value: dict) -> None:
    try:
        if (type(value) is dict and set(value) == {"experiment_id", "candidate_id"}
                and all(type(v) is str and str(UUID(v)) == v for v in value.values())):
            return
    except ValueError:
        pass
    raise ApplicationError("Invalid development identity.", non_retryable=True)


class DevelopmentActivities:
    def __init__(self, repo, lookup: Callable[[str, str, int], tuple[str, str, str] | None],
                 *, authorized_owner: Callable[[str, str], str | None] | None = None):
        self.repo = repo
        self.lookup = lookup
        self.authorized_owner = authorized_owner

    @activity.defn(name="shuddho_evolution_resume_v2")
    def resume(self, identity: dict) -> str:
        """Read one new receipt. Only the host records publication and approval."""
        _check_ids(identity)
        exp, cid = identity["experiment_id"], identity["candidate_id"]
        try:
            owner = self.authorized_owner(exp, cid) if self.authorized_owner else None
            if not owner:
                return "blocked"
            snapshot, selected, exhausted = self.repo.resume_snapshot(owner, exp)
            candidates = snapshot["candidates"]
            item = next((c for c in candidates if c["id"] == cid), None)
            if item is None or (selected is not None and selected != cid):
                return "superseded"
            state = snapshot["state"]
            if state == "candidate_generated" and item["state"] != "generated":
                return "superseded"
            if state == "ci_failed" and exhausted:
                return "budget_exhausted"
            if state not in {"candidate_generated", "coding", "testing", "repairing",
                             "evaluation_pending", "evaluation_passed"}:
                return state
            sequence = len(item.get("history", []))
            if sequence >= 16:
                return "budget_exhausted"
            observation = self.lookup(exp, cid, sequence)
            if observation is None:
                return "blocked"
            observed_owner, step, digest = observation
            if (observed_owner != owner or self.authorized_owner(exp, cid) != owner
                    or step not in {"coding", "testing", "repairing", "evaluation_pending",
                                    "evaluation_passed", "evaluation_rejected", "review_pending",
                                    "failed", "rejected"}):
                raise ValueError
            return self.repo.checkpoint(owner, exp, cid, sequence, step, digest,
                                        expected_candidates=tuple(c["id"] for c in candidates))["state"]
        except CoworkerError as error:
            if error.code == "evolution_candidates_changed":
                return "superseded"
            if error.code == "evolution_candidate_limit":
                return "budget_exhausted"
            if error.code == "evolution_cancelled":
                return "cancelled"
            raise ApplicationError("Development observation refused.", non_retryable=True) from None
        except (ValueError, TypeError):
            raise ApplicationError("Invalid development receipt.", non_retryable=True) from None
        except Exception:
            raise ApplicationError("Development observation unavailable.") from None

    @activity.defn(name="shuddho_evolution_observe_v1")
    def advance(self, value: dict) -> str:
        identity = dict(value)
        sequence = identity.pop("sequence", None)
        _check_ids(identity)
        if type(sequence) is not int or not 0 <= sequence < 16:
            raise ApplicationError("Invalid observation sequence.", non_retryable=True)
        exp, candidate = identity["experiment_id"], identity["candidate_id"]
        try:
            observation = self.lookup(exp, candidate, sequence)
            if observation is None:
                return "blocked"
            owner, state, digest = observation
            self.repo.checkpoint(owner, exp, candidate, sequence, state, digest)
            return state
        except CoworkerError:
            raise ApplicationError("Development observation refused.", non_retryable=True) from None
        except Exception:
            # Never send provider errors or evidence through workflow history.
            raise ApplicationError("Development observation unavailable.") from None


@workflow.defn(name="shuddho_evolution_development_v1")
class DevelopmentWorkflow:
    @workflow.run
    async def run(self, identity: dict) -> str:
        _check_ids(identity)
        for sequence in range(16):
            state = await workflow.execute_activity(
                "shuddho_evolution_observe_v1", {**identity, "sequence": sequence},
                start_to_close_timeout=timedelta(seconds=30),
                schedule_to_close_timeout=timedelta(seconds=65),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
            if state not in {"coding", "testing", "evaluation_pending", "evaluation_passed"}:
                return state
        return "budget_exhausted"


@workflow.defn(name="shuddho_evolution_development_v2")
class DevelopmentResumeWorkflow:
    """Use the same experiment/candidate after a restart, without replaying work.

    Only the trusted development worker registers v2. Host events can request
    a fresh read, never carry decisions. Existing v1 histories are unchanged.
    """

    def __init__(self):
        self._refresh = False

    @workflow.signal
    def refresh(self) -> None:
        self._refresh = True

    @workflow.run
    async def run(self, identity: dict) -> str:
        _check_ids(identity)
        for _ in range(32):
            self._refresh = False
            state = await workflow.execute_activity(
                "shuddho_evolution_resume_v2", identity,
                start_to_close_timeout=timedelta(seconds=30),
                schedule_to_close_timeout=timedelta(seconds=65),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
            if state in {"coding", "testing", "repairing", "evaluation_pending", "evaluation_passed"}:
                continue
            if state not in {"review_pending", "pr_ready", "pr_opened", "ci_failed",
                             "awaiting_human_approval", "approved"}:
                return state
            try:
                await workflow.wait_condition(lambda: self._refresh, timeout=timedelta(days=1))
            except asyncio.TimeoutError:
                return state
        return "budget_exhausted"


async def start_development(client, identity: dict, *, task_queue: str):
    """Trusted development host only. Reconnect duplicate triggers to one open observer."""
    _check_ids(identity)
    return await client.start_workflow(
        DevelopmentResumeWorkflow.run, identity,
        id="evolution-" + identity["experiment_id"] + "-" + identity["candidate_id"],
        task_queue=task_queue, id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        execution_timeout=timedelta(days=7),
    )
