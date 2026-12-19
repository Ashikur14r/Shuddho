"""Run separately from the interactive writing API: python -m services.coworker.worker."""
from __future__ import annotations

import asyncio
import logging
import signal
from datetime import datetime, timedelta

from temporalio import activity
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError
from temporalio.worker import Worker

from .config import Settings
from .container import Container
from .drafting import DraftFailure
from .errors import CoworkerError
from .migrate import DatabaseReadinessError, check as check_database_revision
from .repository import TERMINAL
from .models import utcnow
from .agent_planning_model import PlannerFailure
from .agent_runtime import AgentRuntime
from .automation_scheduler import AutomationScheduleReconciler
from .runner import DocumentRunner
from .workflow import AgentWorkflow, AgentWorkflowV2, AgentWorkflowV3, ApprovedActionWorkflow, AutomationOccurrenceWorkflow, ReportEmailWorkflow, ResearchWorkflow, WorkServicesWorkflow

logger = logging.getLogger("shuddho.coworker")
TRANSIENT_CAPACITY_ERRORS = {"provider_capacity_busy", "workspace_provider_busy"}


def _agent_error_is_retryable(error: CoworkerError) -> bool:
    """Keep Temporal retries bounded by each typed error contract."""
    return error.code in TRANSIENT_CAPACITY_ERRORS or (
        isinstance(error, PlannerFailure) and error.retryable
    )


class ActionActivities:
    def __init__(self, service):
        self.service = service

    @activity.defn(name="shuddho_execute_action_v1")
    async def execute(self, action_id: str):
        try:
            await self.service.execute(action_id)
        except Exception:
            # Never serialize OAuth tokens or recipient/content into failures.
            raise ApplicationError("The action worker was interrupted.", type="action_interrupted") from None

    @activity.defn(name="shuddho_action_interrupted_v1")
    async def interrupted(self, action_id: str):
        try:
            await asyncio.to_thread(self.service.repo.finish, action_id, "outcome_unknown", error_code="worker_interrupted")
        except Exception:
            raise ApplicationError("Could not record action status.", type="action_status_unavailable") from None


class AutomationActivities:
    def __init__(self, repository):
        self.repository = repository

    @activity.defn(name="shuddho_accept_automation_occurrence_v1")
    async def accept(self, value: dict):
        try:
            due_at = datetime.fromisoformat(str(value["due_at"]).replace("Z", "+00:00"))
            result = await asyncio.to_thread(
                self.repository.accept_occurrence,
                str(value["automation_id"]),
                int(value["revision"]),
                due_at,
            )
        except CoworkerError as error:
            raise ApplicationError(error.message, type=error.code, non_retryable=True) from None
        except Exception:
            raise ApplicationError("Could not accept the scheduled occurrence.", type="automation_accept_unavailable") from None
        if result.get("state") == "suppressed" and result.get("reason") == "not_due":
            raise ApplicationError("Scheduled occurrence is not due on the admission clock.", type="automation_not_due")
        return result


class Activities:
    def __init__(self, runner: DocumentRunner):
        self.runner = runner

    @activity.defn(name="shuddho_document_phase_v1")
    async def phase(self, value: dict):
        return await self.run_phase(value, legacy=True)

    @activity.defn(name="shuddho_work_phase_v1")
    async def work_phase(self, value: dict):
        return await self.run_phase(value, legacy=False)

    @activity.defn(name="shuddho_research_phase_v1")
    async def research_phase(self, value: dict):
        return await self.run_phase(value, legacy=False, research=True)

    async def checked_phase(self, value: dict, legacy: bool, research: bool = False):
        task = await asyncio.to_thread(self.runner.repo.worker_task, value["task_id"], False)
        if (task["workflow_version"] == "report_email_v1") != legacy or (task["skill_id"] == "research") != research:
            raise CoworkerError("workflow_version", "The task was routed to an incompatible workflow. Please contact support.")
        await self.runner.phase(value["task_id"], value["phase"])

    async def run_phase(self, value: dict, *, legacy: bool, research: bool = False):
        task_id = value["task_id"]
        operation = asyncio.create_task(self.checked_phase(value, legacy, research))
        try:
            while True:
                activity.heartbeat()
                done, _ = await asyncio.wait({operation}, timeout=1)
                if done:
                    await operation
                    return
                task = await asyncio.to_thread(self.runner.repo.worker_task, task_id, False)
                if task["state"] not in {"completed", "needs_input"}:
                    await asyncio.to_thread(self.runner.repo.worker_task, task_id)
        except CoworkerError as error:
            retryable = (
                error.code in TRANSIENT_CAPACITY_ERRORS
                or isinstance(error, DraftFailure) and error.retryable
            )
            raise ApplicationError(
                error.message, type=error.code, non_retryable=not retryable
            ) from None
        except asyncio.CancelledError:
            raise
        except Exception:
            # Keep SQL parameters, source text, object keys, and provider bodies
            # out of Temporal failures and application logs.
            logger.error("Coworker phase failed task=%s phase=%s", task_id, value["phase"])
            raise ApplicationError("A task service was unavailable. Please try again.", type="task_service_unavailable") from None
        finally:
            if not operation.done():
                operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)

    @activity.defn(name="shuddho_document_failed_v1")
    async def failed(self, value: dict):
        try:
            await asyncio.to_thread(self.runner.repo.fail, value["task_id"], value["code"], value["message"])
        except Exception:
            raise ApplicationError("Could not update task status.", type="status_unavailable") from None


class AgentActivities:
    def __init__(self, runtime: AgentRuntime):
        self.runtime = runtime

    @activity.defn(name="shuddho_agent_plan_v1")
    async def plan(self, run_id: str):
        try:
            return await self.runtime.plan_for_worker(run_id)
        except CoworkerError as error:
            raise ApplicationError(
                error.message, type=error.code,
                non_retryable=not _agent_error_is_retryable(error),
            ) from None
        except Exception:
            logger.error("Agent planning failed run=%s", run_id)
            raise ApplicationError("Agent planning is temporarily unavailable.", type="agent_planning_unavailable") from None

    @activity.defn(name="shuddho_agent_replan_v1")
    async def replan(self, value: dict):
        try:
            return await self.runtime.replan(
                value["run_id"], int(value["from_ordinal"]), str(value.get("reason", "capability_changed"))
            )
        except CoworkerError as error:
            raise ApplicationError(
                error.message, type=error.code,
                non_retryable=not _agent_error_is_retryable(error),
            ) from None
        except Exception:
            logger.error("Agent replanning failed run=%s", value.get("run_id"))
            raise ApplicationError("Agent replanning is temporarily unavailable.", type="agent_replanning_unavailable") from None

    @activity.defn(name="shuddho_agent_decide_v3")
    async def decide_v3(self, run_id: str):
        try:
            info = activity.info() if activity.in_activity() else None
            key = f"{info.workflow_run_id}/{info.activity_id}" if info is not None else None
            return await self.runtime.decide_v3(run_id, activity_key=key)
        except CoworkerError as error:
            raise ApplicationError(
                error.message, type=error.code,
                non_retryable=not _agent_error_is_retryable(error),
            ) from None
        except Exception:
            logger.error("Agent Runtime v3 decision failed run=%s", run_id)
            raise ApplicationError(
                "Agent Runtime v3 planning is temporarily unavailable.",
                type="agent_v3_planning_unavailable",
            ) from None

    @activity.defn(name="shuddho_agent_readiness_v2")
    async def readiness(self, value: dict):
        try:
            return await asyncio.to_thread(
                self.runtime.repo.runnable_steps, str(value["run_id"]), int(value["limit"])
            )
        except CoworkerError as error:
            raise ApplicationError(error.message, type=error.code, non_retryable=True) from None
        except Exception:
            logger.error("Agent readiness failed run=%s", value.get("run_id"))
            raise ApplicationError("Agent scheduling is temporarily unavailable.", type="agent_scheduling_unavailable") from None

    @activity.defn(name="shuddho_agent_step_v1")
    async def step(self, value: dict):
        run_id, ordinal = value["run_id"], int(value["ordinal"])
        operation = asyncio.create_task(self.runtime.execute_step(run_id, ordinal))
        try:
            while True:
                activity.heartbeat()
                done, _ = await asyncio.wait({operation}, timeout=1)
                if done:
                    return await operation
        except CoworkerError as error:
            retryable = (
                error.code in TRANSIENT_CAPACITY_ERRORS
                or isinstance(error, DraftFailure) and error.retryable
            )
            raise ApplicationError(
                error.message, type=error.code, non_retryable=not retryable
            ) from None
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Agent step failed run=%s ordinal=%s", run_id, ordinal)
            raise ApplicationError("The tool provider is unavailable.", type="provider_unavailable") from None
        finally:
            if not operation.done():
                operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)

    @activity.defn(name="shuddho_agent_complete_v1")
    async def complete(self, run_id: str):
        try:
            await asyncio.to_thread(self.runtime.complete, run_id)
        except CoworkerError as error:
            raise ApplicationError(error.message, type=error.code, non_retryable=True) from None
        except Exception:
            raise ApplicationError("Could not finalize the agent run.", type="agent_status_unavailable") from None

    @activity.defn(name="shuddho_agent_failed_v1")
    async def failed(self, value: dict):
        try:
            await asyncio.to_thread(self.runtime.fail, value["run_id"], value["code"], value["message"])
        except Exception:
            raise ApplicationError("Could not record agent status.", type="agent_status_unavailable") from None


class Dispatcher:
    def __init__(self, container: Container, client, worker_id: str | None = None):
        self.container, self.client = container, client
        self.worker_id = worker_id
        self.automation_schedules = AutomationScheduleReconciler(client, container.settings.task_queue)

    async def dispatch_agent_run(self, run_id: str):
        # This method is also called by operator/test helpers, so enforce the
        # same durable claim boundary as the normal outbox loop.
        await asyncio.to_thread(
            self.container.repository.require_active_worker_claim,
            worker_id=self.worker_id,
            claim_type="agent_dispatch",
            resource_id=run_id,
        )
        agent = self.container.agent
        run = await asyncio.to_thread(agent.worker_run, run_id)
        if run["state"] not in {"completed", "failed", "cancelled", "needs_input", "blocked"}:
            try:
                runtime_version = int(run.get("runtime_version", 0))
                if runtime_version == 3:
                    workflow_entry = AgentWorkflowV3.run
                    workflow_input = {"run_id": run_id}
                elif runtime_version == 2:
                    workflow_entry = AgentWorkflowV2.run
                    workflow_input = {
                        "run_id": run_id,
                        "max_parallel_steps": self.container.settings.max_agent_parallel_steps,
                    }
                elif runtime_version == 1:
                    workflow_entry = AgentWorkflow.run
                    workflow_input = run_id
                else:
                    # Migration-safe legacy behavior: rows created before PA-03
                    # retain the old deployment-time v1/v2 routing rule.
                    parallel = (
                        self.container.settings.agent_dependency_graph_enabled
                        and self.container.settings.agent_parallel_execution_enabled
                    )
                    workflow_entry = AgentWorkflowV2.run if parallel else AgentWorkflow.run
                    workflow_input = (
                        {"run_id": run_id, "max_parallel_steps": self.container.settings.max_agent_parallel_steps}
                        if parallel else run_id
                    )
                await self.client.start_workflow(
                    workflow_entry, workflow_input, id="shuddho-agent-" + run_id,
                    task_queue=self.container.settings.task_queue,
                    execution_timeout=timedelta(seconds=self.container.settings.agent_run_timeout_seconds),
                    id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                    rpc_timeout=timedelta(seconds=10),
                )
            except WorkflowAlreadyStartedError:
                pass
        await asyncio.to_thread(agent.delivered, run_id)

    async def _dispatch_claim_batch(self, claim_type: str, resource_ids: list[str], operation):
        """Run claimed work and close all claims, including rows not attempted after a failure."""
        completed: set[str] = set()
        try:
            for resource_id in resource_ids:
                try:
                    await operation(resource_id)
                finally:
                    if self.worker_id is not None:
                        await asyncio.to_thread(
                            self.container.repository.complete_worker_claim,
                            worker_id=self.worker_id,
                            claim_type=claim_type,
                            resource_id=resource_id,
                        )
                    completed.add(resource_id)
        finally:
            # A batch is claimed atomically. If one dispatch fails, release the
            # remaining claims without marking their outbox rows delivered; they
            # become eligible for a safe retry after their ordinary lease ends.
            if self.worker_id is not None:
                for resource_id in resource_ids:
                    if resource_id not in completed:
                        await asyncio.to_thread(
                            self.container.repository.complete_worker_claim,
                            worker_id=self.worker_id,
                            claim_type=claim_type,
                            resource_id=resource_id,
                        )

    async def dispatch_browser_push(self, notifications):
        if not self.container.settings.browser_push_enabled:
            return
        delivery_ids = await asyncio.to_thread(
            notifications.claim_browser_push_deliveries,
            self.container.settings.browser_push_max_in_flight,
        )
        if not delivery_ids:
            return
        await asyncio.gather(*(
            asyncio.to_thread(notifications.deliver_browser_push, delivery_id)
            for delivery_id in delivery_ids
        ))

    async def tick(self):
        # Cooperative drain: finish any already accepted Temporal work, but
        # stop this dispatcher from claiming another queued item.
        if self.worker_id is not None:
            worker_state = await asyncio.to_thread(
                self.container.repository.heartbeat_worker, self.worker_id,
            )
            if worker_state != "running":
                return
        repo = self.container.repository
        actions = self.container.actions.repo
        agent = self.container.agent
        automations = self.container.automations
        # Reconciliation runs even while the feature kill switch is off so
        # previously active Temporal Schedules are paused and remain recoverable.
        for desired in await asyncio.to_thread(automations.claim_reconciliation):
            try:
                enabled = await self.automation_schedules.apply(desired)
                await asyncio.to_thread(
                    automations.reconciliation_applied,
                    desired["id"],
                    int(desired["desired_revision"]),
                    enabled,
                )
            except Exception:
                logger.exception("Automation schedule reconciliation failed.")
                await asyncio.to_thread(
                    automations.reconciliation_failed,
                    desired["id"],
                    int(desired["desired_revision"]),
                    "temporal_schedule_unavailable",
                )
        if self.container.settings.automations_enabled:
            for buffered in await asyncio.to_thread(automations.claim_buffered_occurrences):
                try:
                    if buffered.get("event_id"):
                        await asyncio.to_thread(
                            automations.accept_event_occurrence,
                            str(buffered["automation_id"]),
                            int(buffered["revision"]),
                            str(buffered["event_id"]),
                        )
                    elif buffered.get("snapshot_id") and buffered.get("meeting_start_at"):
                        await asyncio.to_thread(
                            automations.accept_meeting_occurrence,
                            str(buffered["automation_id"]),
                            int(buffered["revision"]),
                            str(buffered["snapshot_id"]),
                            datetime.fromisoformat(str(buffered["meeting_start_at"]).replace("Z", "+00:00")),
                            utcnow(),
                        )
                    else:
                        await asyncio.to_thread(
                            automations.accept_occurrence,
                            str(buffered["automation_id"]),
                            int(buffered["revision"]),
                            datetime.fromisoformat(str(buffered["due_at"]).replace("Z", "+00:00")),
                        )
                except Exception:
                    logger.exception("Buffered automation occurrence could not resume.")
        # Accepted notification work remains visible even after the originating
        # capability is disabled; delivery itself grants no new execution authority.
        notifications = self.container.notifications
        for notification_id in await asyncio.to_thread(notifications.claim_notifications):
            await asyncio.to_thread(notifications.deliver_notification, notification_id)
        action_ids = await asyncio.to_thread(
            actions.claim_outbox, worker_id=self.worker_id,
        )

        async def dispatch_action(action_id: str):
            try:
                await self.client.start_workflow(
                    ApprovedActionWorkflow.run, action_id, id="shuddho-action-" + action_id,
                    task_queue=self.container.settings.task_queue, execution_timeout=timedelta(minutes=6),
                    id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE, rpc_timeout=timedelta(seconds=10),
                )
            except WorkflowAlreadyStartedError:
                pass
            await asyncio.to_thread(actions.delivered, action_id)

        await self._dispatch_claim_batch("action_dispatch", action_ids, dispatch_action)
        if self.container.settings.connector_reads_enabled:
            for subscription in await asyncio.to_thread(
                self.container.connector_reads.repo.claim_renewals
            ):
                await self.container.connector_reads.renew_subscription(subscription)
            for event in await asyncio.to_thread(
                self.container.connector_reads.repo.claim_events
            ):
                await self.container.connector_reads.process_event(event)
        # Deadline reconciliation is independent of the feature flag so accepted
        # work cannot remain indefinitely active after a Temporal/process timeout.
        await asyncio.to_thread(agent.expire_due_runs)
        if self.container.settings.agent_runtime_enabled:
            run_ids = await asyncio.to_thread(
                agent.claim_outbox, worker_id=self.worker_id,
            )
            await self._dispatch_claim_batch(
                "agent_dispatch", run_ids, self.dispatch_agent_run,
            )
        await asyncio.to_thread(repo.expire_tasks)
        task_ids = await asyncio.to_thread(
            repo.claim_outbox, worker_id=self.worker_id,
        )

        async def dispatch_task(task_id: str):
            task = await asyncio.to_thread(repo.worker_task, task_id, False)
            if task["state"] not in TERMINAL:
                try:
                    await self.client.start_workflow(
                        (ReportEmailWorkflow.run if task["skill_id"] == "report_email" else
                         ResearchWorkflow.run if task["skill_id"] == "research" else WorkServicesWorkflow.run),
                        task_id, id="shuddho-task-" + task_id,
                        task_queue=self.container.settings.task_queue,
                        execution_timeout=timedelta(seconds=self.container.settings.task_timeout_seconds),
                        id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                        rpc_timeout=timedelta(seconds=10),
                    )
                except WorkflowAlreadyStartedError:
                    pass  # Crash after engine acceptance, before outbox acknowledgement.
            await asyncio.to_thread(repo.delivered, task_id)

        await self._dispatch_claim_batch("task_dispatch", task_ids, dispatch_task)
        # Optional browser push runs after core dispatch and is bounded/concurrent,
        # so slow push providers cannot starve actions, connector work, Agent runs, or tasks.
        await self.dispatch_browser_push(notifications)

    async def run(self, stop: asyncio.Event):
        cleanup_at = 0
        while not stop.is_set():
            try:
                await self.tick()
                now = asyncio.get_running_loop().time()
                if now >= cleanup_at:
                    for key in await asyncio.to_thread(self.container.repository.expired_uploads):
                        await asyncio.to_thread(self.container.storage.delete, key)
                        await asyncio.to_thread(self.container.repository.upload_cleaned, key)
                    await asyncio.to_thread(
                        self.container.retention.cleanup_expired_sandbox_artifacts
                    )
                    await asyncio.to_thread(
                        self.container.retention.cleanup_expired_code_proposals
                    )
                    cleanup_at = now + 300
            except Exception:
                logger.error("Coworker dispatch unavailable; pending tasks remain queued.")
            try:
                await asyncio.wait_for(stop.wait(), timeout=2)
            except TimeoutError:
                pass


async def _worker_registry_heartbeat(container, worker_id: str, stop: asyncio.Event) -> None:
    try:
        while not stop.is_set():
            state = await asyncio.to_thread(
                container.repository.heartbeat_worker, worker_id,
            )
            if state in {"draining", "lost", "drained"}:
                stop.set()
                return
            try:
                await asyncio.wait_for(stop.wait(), timeout=3)
            except TimeoutError:
                pass
    finally:
        # Losing registry liveness must also stop dispatch/polling. The
        # exception still propagates, so shutdown cannot certify a drain.
        stop.set()


async def main():
    from dotenv import load_dotenv
    load_dotenv()
    settings = Settings.from_env()
    if settings.environment != "development" and not settings.source_revision:
        raise RuntimeError("A deployment-attested source revision is required outside development.")
    # Deploy-time checks do not cover direct launch, restart, or external workers.
    # Verify the actual schema before constructing clients or polling Temporal.
    try:
        await asyncio.to_thread(check_database_revision, settings.database_url)
    except DatabaseReadinessError:
        raise
    except Exception as error:
        raise DatabaseReadinessError(
            f"Coworker database readiness failed ({type(error).__name__})."
        ) from None
    container = Container.create(settings)
    try:
        client = await Client.connect(settings.temporal_address, namespace=settings.temporal_namespace,
                                      api_key=settings.temporal_api_key or None, tls=settings.temporal_tls)
        activities = Activities(DocumentRunner(container))
        action_activities = ActionActivities(container.actions)
        agent_activities = AgentActivities(AgentRuntime(container, DocumentRunner(container)))
        automation_activities = AutomationActivities(container.automations)
        stop = asyncio.Event()
        worker_id = await asyncio.to_thread(
            container.repository.register_worker,
            task_queue=settings.task_queue,
            source_revision=settings.source_revision,
        )
        loop = asyncio.get_running_loop()
        for name in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(name, stop.set)
            except NotImplementedError:
                pass
        async with Worker(client, task_queue=settings.task_queue, workflows=[ReportEmailWorkflow, WorkServicesWorkflow, ResearchWorkflow, ApprovedActionWorkflow, AutomationOccurrenceWorkflow, AgentWorkflow, AgentWorkflowV2, AgentWorkflowV3],
                          activities=[activities.phase, activities.work_phase, activities.research_phase, activities.failed, action_activities.execute, action_activities.interrupted,
                                      agent_activities.plan, agent_activities.replan, agent_activities.decide_v3, agent_activities.readiness, agent_activities.step, agent_activities.complete, agent_activities.failed, automation_activities.accept],
                          # Four short deterministic steps: replay is inexpensive.
                          # Avoid affinity to a departed worker during rollouts.
                          max_cached_workflows=0, max_concurrent_activities=4,
                          graceful_shutdown_timeout=timedelta(seconds=20)):
            heartbeat_task = None
            try:
                heartbeat_task = asyncio.create_task(
                    _worker_registry_heartbeat(container, worker_id, stop)
                )
                await Dispatcher(container, client, worker_id).run(stop)
            finally:
                stop.set()
                if heartbeat_task is not None:
                    await heartbeat_task
        # Worker.__aexit__ awaits Temporal shutdown. Publishing earlier would
        # allow selection/migration while this worker still polls or executes.
        # Any dispatch, heartbeat, cancellation or shutdown error skips this.
        await asyncio.to_thread(
            container.repository.mark_worker_drained, worker_id,
        )
    finally:
        container.repository.sessions.kw["bind"].dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
