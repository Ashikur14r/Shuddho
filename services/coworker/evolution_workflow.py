"""Opt-in Temporal checkpoint ingestion. No production worker registration.

The operator supplies an authorized read-only lookup of immutable evidence.
Workflow history carries opaque IDs, ordinal and status only. A missing or
revoked receipt stops this run. Starting a new run replays the same prefix.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Callable
from uuid import UUID

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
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
    def __init__(self, repo, lookup: Callable[[str, str, int], tuple[str, str, str] | None]):
        self.repo = repo
        self.lookup = lookup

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
