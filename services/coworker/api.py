from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from contextlib import asynccontextmanager
from typing import Annotated
from urllib.parse import quote, urlparse
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from .auth import Principal, require_principal
from .runtime_identity import build_runtime_identity, qualify_worker_inventory, runtime_manifest_payload
from .container import Container
from .project_schemas import ProjectCreate, ProjectEdit, ProjectRevision, ProjectLink
from .github_repository_schemas import GitHubOAuthFinish, GitHubInstallComplete, GitHubRepositoryBind
from .fly_code_schemas import FlyWorkspaceSync
from .fly_code_schemas import FlyPatchApplyRequest, FlyPatchGenerateRequest, FlyPatchReviewRequest, FlyRepositoryTestRequest
from .fly_repository_tests import SUPPORTED_FLY_TEST_PROFILES
from .conversation_schemas import ConversationReplyCreate, ConversationCreate, ConversationRename, MessageCreate, ConversationDispatchCreate, ConversationCancelRequest, ConversationSteerRequest
from .task_brief_schemas import MAX_TASK_MEMORY_PINS, TaskBriefProposeRequest, TaskBriefPreviewRequest
from .errors import CoworkerError
from .schemas import PreferencesRequest, TaskCreate, UploadRequest
from .skills import available_skills
from .action_schemas import ActionApproval, ActionPrepare, OAuthFinish, OAuthStart
from .agent_schemas import ActionProposalPromotion, ActionProposalReview, AgentRunCreate
from .code_proposal_schemas import CodeProposalEnvelope, CodeProposalHumanDecision, CodeProposalRevocation
from .model_code_producer import ModelCodeProposalService
from .agent_router import qualify_agent_goal
from .goal_schemas import GoalCreate, GoalPatch, GoalRunCreate, GoalTransition
from .suggestion_schemas import PersonalSuggestionPreferences
from .negotiation_schemas import (
    NegotiationCaseCreate,
    NegotiationCasePatch,
    NegotiationCaseTransition,
    NegotiationOfferCreate,
    NegotiationProposalRequest,
    NegotiationProposalReview,
)
from .restaurant_reservation_schemas import (
    RestaurantReservationPrepare,
    RestaurantReservationRequest,
)
from .travel_quote_schemas import TravelBookingBindingRequest, TravelQuoteRequest
from .shopping_cart_schemas import ShoppingCartReviewRequest, ShoppingCheckoutBindingRequest
from .transaction_schemas import (
    TransactionCancel,
    TransactionCreate,
    TransactionReviewConfirm,
    TransactionReviewStart,
    TransactionTermsReplace,
)
from .automation_schemas import AutomationCreate, AutomationPatch, AutomationTransition, WeeklyBriefingCreate
from .notification_schemas import (
    BrowserPushSubscriptionDeactivate,
    BrowserPushSubscriptionUpsert,
    NotificationDigestRead,
    NotificationPreferences,
)
from .memory_schemas import MemoryFactCreate, MemoryFactUpdate
from .recipient_schemas import RecipientUpsert
from .connector_read_schemas import ConnectorReadGrantCreate, ConnectorReadSyncRequest
from .browser_schemas import BrowserFormPrepareCreate, BrowserNavigateCreate, BrowserSessionCreate, BrowserTakeoverCreate, BrowserTakeoverInputCreate, BrowserTakeoverInteractionCreate, BrowserWorkerClaim, BrowserWorkerFailure, BrowserWorkerIdentity, BrowserWorkerNetworkCheck, BrowserWorkerObservation, BrowserWorkerTakeoverHeartbeat
from .sandbox_schemas import (
    SandboxExecutionCreate,
    SandboxSessionCreate,
    SandboxWorkerClaim,
    SandboxWorkerCompletion,
    SandboxWorkerFailure,
    SandboxWorkerIdentity,
)

router = APIRouter(prefix="/api/v1", tags=["coworker"])
preview_router = APIRouter(tags=["sandbox-preview"])


def get_container(request: Request) -> Container:
    return request.app.state.coworker


async def account(request: Request, principal: Annotated[Principal, Depends(require_principal)]):
    container = get_container(request)
    if container.settings.cohort_enforced and principal.account_id not in container.settings.cohort_account_ids:
        raise CoworkerError(
            "cohort_not_enabled",
            "Coworker access is not enabled for this account yet.",
            403,
        )
    await run_in_threadpool(container.repository.ensure_account, principal)
    return principal


Identity = Annotated[Principal, Depends(account)]
Services = Annotated[Container, Depends(get_container)]


def _reconcile_personal_suggestion_delivery(services: Container, owner: str) -> None:
    try:
        services.suggestions.reconcile_delivery(owner)
    except Exception as error:
        logging.getLogger("shuddho.coworker").error(
            "Personal suggestion delivery reconciliation failed error_type=%s",
            type(error).__name__,
        )


def require_browser_worker(request: Request, services: Container) -> None:
    supplied = request.headers.get("X-Shuddho-Browser-Worker-Token", "")
    expected = services.settings.browser_worker_token
    if not expected or not hmac.compare_digest(supplied, expected):
        raise CoworkerError("browser_worker_unauthorized", "Browser worker authentication failed.", 403)


def require_sandbox_worker(request: Request, services: Container) -> None:
    supplied = request.headers.get("X-Shuddho-Sandbox-Worker-Token", "")
    expected = services.settings.sandbox_worker_token
    if not expected or not hmac.compare_digest(supplied, expected):
        raise CoworkerError("sandbox_worker_unauthorized", "Sandbox worker authentication failed.", 403)


@router.post("/shopping-carts/{transaction_id}/checkout-binding", status_code=201)
def create_shopping_checkout_binding(
    transaction_id: UUID,
    payload: ShoppingCheckoutBindingRequest,
    identity: Identity,
    services: Services,
    response: Response,
):
    value, created = services.shopping_carts.create_checkout_binding(
        identity.account_id,
        str(transaction_id),
        payload,
    )
    response.headers["Location"] = f"/api/v1/shopping-carts/{transaction_id}/checkout-binding"
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    return value


@router.get("/shopping-carts/{transaction_id}/checkout-binding")
def get_shopping_checkout_binding(
    transaction_id: UUID,
    identity: Identity,
    services: Services,
):
    return services.shopping_carts.checkout_binding(
        identity.account_id,
        str(transaction_id),
    )


@router.post("/shopping-carts", status_code=201)
def create_shopping_cart_review(
    payload: ShoppingCartReviewRequest,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
):
    value, created = services.shopping_carts.create(
        identity.account_id,
        payload,
        idempotency_key,
    )
    transaction_id = value["transaction"]["id"]
    response.headers["Location"] = f"/api/v1/shopping-carts/{transaction_id}"
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    response.headers["ETag"] = f'"{value["transaction"]["revision"]}"'
    return value


@router.get("/shopping-carts/{transaction_id}")
def get_shopping_cart_review(
    transaction_id: UUID,
    identity: Identity,
    services: Services,
    response: Response,
):
    value = services.shopping_carts.get(identity.account_id, str(transaction_id))
    response.headers["ETag"] = f'"{value["transaction"]["revision"]}"'
    return value


@router.post("/travel-quotes/{transaction_id}/booking-binding", status_code=201)
def create_travel_booking_binding(
    transaction_id: UUID,
    payload: TravelBookingBindingRequest,
    identity: Identity,
    services: Services,
    response: Response,
):
    value, created = services.travel_quotes.create_booking_binding(
        identity.account_id,
        str(transaction_id),
        payload,
    )
    response.headers["Location"] = f"/api/v1/travel-quotes/{transaction_id}/booking-binding"
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    return value


@router.get("/travel-quotes/{transaction_id}/booking-binding")
def get_travel_booking_binding(
    transaction_id: UUID,
    identity: Identity,
    services: Services,
):
    return services.travel_quotes.booking_binding(
        identity.account_id,
        str(transaction_id),
    )


@router.post("/travel-quotes", status_code=201)
def create_travel_quote(
    payload: TravelQuoteRequest,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
):
    value, created = services.travel_quotes.create(
        identity.account_id,
        payload,
        idempotency_key,
    )
    transaction_id = value["transaction"]["id"]
    response.headers["Location"] = f"/api/v1/travel-quotes/{transaction_id}"
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    response.headers["ETag"] = f'"{value["transaction"]["revision"]}"'
    return value


@router.get("/travel-quotes/{transaction_id}")
def get_travel_quote(
    transaction_id: UUID,
    identity: Identity,
    services: Services,
    response: Response,
):
    value = services.travel_quotes.get(identity.account_id, str(transaction_id))
    response.headers["ETag"] = f'"{value["transaction"]["revision"]}"'
    return value


@router.post("/restaurant-reservations", status_code=201)
async def create_restaurant_reservation(
    payload: RestaurantReservationRequest,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
):
    value, created = await services.restaurant_reservations.create(
        identity.account_id,
        payload,
        idempotency_key,
    )
    transaction_id = value["transaction"]["id"]
    response.headers["Location"] = f"/api/v1/restaurant-reservations/{transaction_id}"
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    response.headers["ETag"] = f'"{value["transaction"]["revision"]}"'
    return value


@router.get("/restaurant-reservations/{transaction_id}")
def get_restaurant_reservation(
    transaction_id: UUID,
    identity: Identity,
    services: Services,
    response: Response,
):
    value = services.restaurant_reservations.get(
        identity.account_id,
        str(transaction_id),
    )
    response.headers["ETag"] = f'"{value["transaction"]["revision"]}"'
    return value


@router.post("/restaurant-reservations/{transaction_id}/prepare-action", status_code=201)
def prepare_restaurant_reservation_action(
    transaction_id: UUID,
    payload: RestaurantReservationPrepare,
    identity: Identity,
    services: Services,
    response: Response,
):
    value = services.restaurant_reservations.prepare_action(
        identity.account_id,
        str(transaction_id),
        payload,
    )
    response.headers["Location"] = f'/api/v1/actions/{value["action"]["id"]}'
    return value


@router.post("/transactions", status_code=201)
def create_transaction(
    payload: TransactionCreate,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
):
    value, created = services.transactions.create_public(
        identity.account_id,
        payload,
        idempotency_key,
    )
    response.headers["Location"] = f'/api/v1/transactions/{value["id"]}'
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    response.headers["ETag"] = f'"{value["revision"]}"'
    return value


@router.get("/transactions")
def list_transactions(identity: Identity, services: Services):
    if not services.settings.personal_transactions_enabled:
        return {"enabled": False, "transactions": []}
    return {
        "enabled": True,
        "execution_available": False,
        "transactions": services.transactions.list(identity.account_id),
    }


@router.get("/transactions/{transaction_id}")
def get_transaction(
    transaction_id: UUID,
    identity: Identity,
    services: Services,
    response: Response,
):
    value = services.transactions.review_surface(
        identity.account_id,
        str(transaction_id),
    )
    response.headers["ETag"] = f'"{value["transaction"]["revision"]}"'
    return value


@router.get("/transactions/{transaction_id}/revisions")
def transaction_revisions(
    transaction_id: UUID,
    identity: Identity,
    services: Services,
):
    return {
        "revisions": services.transactions.revisions(
            identity.account_id,
            str(transaction_id),
        )
    }


@router.get("/transactions/{transaction_id}/events")
def transaction_events(
    transaction_id: UUID,
    identity: Identity,
    services: Services,
):
    return {
        "events": services.transactions.events(
            identity.account_id,
            str(transaction_id),
        )
    }


@router.put("/transactions/{transaction_id}/terms")
def replace_transaction_terms(
    transaction_id: UUID,
    payload: TransactionTermsReplace,
    identity: Identity,
    services: Services,
    response: Response,
):
    value = services.transactions.set_terms(
        identity.account_id,
        str(transaction_id),
        payload.expected_revision,
        payload,
    )
    response.headers["ETag"] = f'"{value["transaction"]["revision"]}"'
    return value


@router.post("/transactions/{transaction_id}/review")
def start_transaction_review(
    transaction_id: UUID,
    payload: TransactionReviewStart,
    identity: Identity,
    services: Services,
    response: Response,
):
    value = services.transactions.start_review(
        identity.account_id,
        str(transaction_id),
        payload.expected_revision,
    )
    response.headers["ETag"] = f'"{value["revision"]}"'
    return value


@router.post("/transactions/{transaction_id}/review/confirm")
def confirm_transaction_review(
    transaction_id: UUID,
    payload: TransactionReviewConfirm,
    identity: Identity,
    services: Services,
    response: Response,
):
    value = services.transactions.confirm_review(
        identity.account_id,
        str(transaction_id),
        payload.expected_revision,
        payload.terms_sha256,
    )
    response.headers["ETag"] = f'"{value["transaction"]["revision"]}"'
    return value


@router.post("/transactions/{transaction_id}/cancel")
def cancel_transaction(
    transaction_id: UUID,
    payload: TransactionCancel,
    identity: Identity,
    services: Services,
    response: Response,
):
    value = services.transactions.transition(
        identity.account_id,
        str(transaction_id),
        payload.expected_revision,
        "cancelled",
    )
    response.headers["ETag"] = f'"{value["revision"]}"'
    return value


@router.get("/transactions/{transaction_id}/execution")
def get_transaction_execution(
    transaction_id: UUID,
    identity: Identity,
    services: Services,
):
    return services.transactions.execution_surface(
        identity.account_id,
        str(transaction_id),
    )


@router.post("/transactions/{transaction_id}/execution/sync")
def sync_transaction_execution(
    transaction_id: UUID,
    identity: Identity,
    services: Services,
):
    return services.transactions.sync_external_action(
        identity.account_id,
        str(transaction_id),
    )


@router.post("/transactions/{transaction_id}/reconcile")
async def reconcile_transaction_execution(
    transaction_id: UUID,
    identity: Identity,
    services: Services,
):
    action_id = await run_in_threadpool(
        services.transactions.reconciliation_action_id,
        identity.account_id,
        str(transaction_id),
    )
    await services.actions.reconcile_owned(
        identity.account_id,
        action_id,
    )
    return await run_in_threadpool(
        services.transactions.sync_external_action,
        identity.account_id,
        str(transaction_id),
    )


@router.post("/negotiations", status_code=201)
def create_negotiation_case(
    payload: NegotiationCaseCreate,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
):
    value, created = services.negotiations.create(
        identity.account_id,
        payload,
        idempotency_key,
    )
    response.headers["Location"] = f'/api/v1/negotiations/{value["id"]}'
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    response.headers["ETag"] = f'"{value["revision"]}"'
    return value


@router.get("/negotiations")
def list_negotiation_cases(identity: Identity, services: Services):
    if not services.settings.personal_transactions_enabled:
        return {"enabled": False, "cases": []}
    return {
        "enabled": True,
        "proposals_enabled": (
            services.settings.intelligent_planner_enabled
            and bool(services.settings.deepseek_api_key)
        ),
        "proposal_promotion_enabled": (
            services.settings.negotiation_proposal_promotion_enabled
        ),
        "cases": services.negotiations.list(identity.account_id),
    }


@router.get("/negotiations/{case_id}")
def get_negotiation_case(
    case_id: UUID,
    identity: Identity,
    services: Services,
    response: Response,
):
    value = services.negotiations.get(identity.account_id, str(case_id))
    response.headers["ETag"] = f'"{value["revision"]}"'
    return value


@router.get("/negotiations/{case_id}/revisions")
def negotiation_case_revisions(
    case_id: UUID,
    identity: Identity,
    services: Services,
):
    return {
        "revisions": services.negotiations.revisions(
            identity.account_id,
            str(case_id),
        )
    }


@router.patch("/negotiations/{case_id}")
def patch_negotiation_case(
    case_id: UUID,
    payload: NegotiationCasePatch,
    identity: Identity,
    services: Services,
    response: Response,
):
    value = services.negotiations.update(
        identity.account_id,
        str(case_id),
        payload,
    )
    response.headers["ETag"] = f'"{value["revision"]}"'
    return value


@router.post("/negotiations/{case_id}/transition")
def transition_negotiation_case(
    case_id: UUID,
    payload: NegotiationCaseTransition,
    identity: Identity,
    services: Services,
    response: Response,
):
    value = services.negotiations.transition(
        identity.account_id,
        str(case_id),
        payload,
    )
    response.headers["ETag"] = f'"{value["revision"]}"'
    return value


@router.post("/negotiations/{case_id}/offers", status_code=201)
def append_negotiation_offer(
    case_id: UUID,
    payload: NegotiationOfferCreate,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
):
    value, created = services.negotiations.append_offer(
        identity.account_id,
        str(case_id),
        payload,
        idempotency_key,
    )
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    return value


@router.post("/negotiations/{case_id}/proposals", status_code=201)
async def generate_negotiation_proposal(
    case_id: UUID,
    payload: NegotiationProposalRequest,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
):
    value, created = await services.negotiation_proposals.generate(
        identity.account_id,
        str(case_id),
        payload,
        idempotency_key,
    )
    response.headers["Location"] = (
        f'/api/v1/negotiations/{case_id}/proposals/{value["id"]}'
    )
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    return value


@router.post("/negotiations/{case_id}/proposals/{proposal_id}/dismiss")
def dismiss_negotiation_proposal(
    case_id: UUID,
    proposal_id: UUID,
    payload: NegotiationProposalReview,
    identity: Identity,
    services: Services,
):
    return services.negotiation_proposals.dismiss(
        identity.account_id,
        str(case_id),
        str(proposal_id),
        payload,
    )


@router.post("/negotiations/{case_id}/proposals/{proposal_id}/promote")
def promote_negotiation_proposal(
    case_id: UUID,
    proposal_id: UUID,
    payload: NegotiationProposalReview,
    identity: Identity,
    services: Services,
):
    return services.negotiation_proposals.promote(
        identity.account_id,
        str(case_id),
        str(proposal_id),
        payload,
    )


@router.post("/negotiations/{case_id}/proposals/{proposal_id}/record-confirmed-send")
def record_confirmed_negotiation_send(
    case_id: UUID,
    proposal_id: UUID,
    payload: NegotiationProposalReview,
    identity: Identity,
    services: Services,
    response: Response,
):
    value, created = services.negotiations.record_promoted_send(
        identity.account_id,
        str(case_id),
        str(proposal_id),
        payload,
    )
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    return value


@router.post("/goals", status_code=201)
def create_goal(
    payload: GoalCreate,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
):
    goal, created = services.goals.create(identity.account_id, payload, idempotency_key)
    _reconcile_personal_suggestion_delivery(services, identity.account_id)
    response.headers["Location"] = f'/api/v1/goals/{goal["id"]}'
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    response.headers["ETag"] = f'"{goal["revision"]}"'
    return goal


@router.get("/goals")
def list_goals(identity: Identity, services: Services):
    if not services.settings.personal_goals_enabled:
        return {"enabled": False, "goals": []}
    return {"enabled": True, "goals": services.goals.list(identity.account_id)}


@router.get("/personal-suggestion-preferences")
def get_personal_suggestion_preferences(identity: Identity, services: Services):
    return services.suggestions.preferences(identity.account_id)


@router.put("/personal-suggestion-preferences")
def put_personal_suggestion_preferences(
    payload: PersonalSuggestionPreferences,
    identity: Identity,
    services: Services,
):
    return services.suggestions.save_preferences(identity.account_id, payload)


@router.get("/personal-suggestions")
def list_personal_suggestions(identity: Identity, services: Services):
    return services.suggestions.list_response(identity.account_id)


@router.post("/personal-suggestions/rank")
async def rank_personal_suggestions(identity: Identity, services: Services):
    return await services.suggestion_relevance.rank(identity.account_id)


@router.post("/personal-suggestions/{suggestion_id}/dismiss")
def dismiss_personal_suggestion(
    suggestion_id: str,
    identity: Identity,
    services: Services,
):
    return services.suggestions.dismiss(identity.account_id, suggestion_id)


@router.get("/goals/{goal_id}")
def get_goal(goal_id: UUID, identity: Identity, services: Services, response: Response):
    goal = services.goals.get(identity.account_id, str(goal_id))
    response.headers["ETag"] = f'"{goal["revision"]}"'
    return goal


@router.get("/goals/{goal_id}/revisions")
def goal_revisions(goal_id: UUID, identity: Identity, services: Services):
    return {"revisions": services.goals.revisions(identity.account_id, str(goal_id))}


@router.patch("/goals/{goal_id}")
def patch_goal(goal_id: UUID, payload: GoalPatch, identity: Identity, services: Services, response: Response):
    goal = services.goals.update(identity.account_id, str(goal_id), payload)
    _reconcile_personal_suggestion_delivery(services, identity.account_id)
    response.headers["ETag"] = f'"{goal["revision"]}"'
    return goal


@router.post("/goals/{goal_id}/pause")
def pause_goal(goal_id: UUID, payload: GoalTransition, identity: Identity, services: Services):
    value = services.goals.pause(identity.account_id, str(goal_id), payload.expected_revision)
    _reconcile_personal_suggestion_delivery(services, identity.account_id)
    return value


@router.post("/goals/{goal_id}/resume")
def resume_goal(goal_id: UUID, payload: GoalTransition, identity: Identity, services: Services):
    value = services.goals.resume(identity.account_id, str(goal_id), payload.expected_revision)
    _reconcile_personal_suggestion_delivery(services, identity.account_id)
    return value


@router.post("/goals/{goal_id}/cancel")
def cancel_goal(goal_id: UUID, payload: GoalTransition, identity: Identity, services: Services):
    value = services.goals.cancel(identity.account_id, str(goal_id), payload.expected_revision)
    _reconcile_personal_suggestion_delivery(services, identity.account_id)
    return value


@router.post("/goals/{goal_id}/run", status_code=202)
def run_goal(
    goal_id: UUID,
    payload: GoalRunCreate,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
):
    goal = services.goals.get(identity.account_id, str(goal_id))
    run, created = services.agent.create(
        identity.account_id,
        AgentRunCreate(goal=goal["objective"], document_ids=[], action_ids=[], memory_namespaces=[], output_language=payload.output_language),
        idempotency_key,
        persistent_goal_id=str(goal_id),
        persistent_goal_revision=payload.expected_revision,
    )
    _reconcile_personal_suggestion_delivery(services, identity.account_id)
    response.headers["Location"] = f'/api/v1/agent-runs/{run["id"]}'
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    return run


@router.post("/automations/weekly-briefing", status_code=201)
def create_weekly_briefing(
    payload: WeeklyBriefingCreate,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=112, pattern=r"^[A-Za-z0-9_.:-]+$")],
):
    automation, created = services.automations.create_weekly_briefing(
        services.goals, identity.account_id, payload, idempotency_key,
    )
    _reconcile_personal_suggestion_delivery(services, identity.account_id)
    response.headers["Location"] = f'/api/v1/automations/{automation["id"]}'
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    response.headers["ETag"] = f'"{automation["revision"]}"'
    return automation


@router.post("/automations", status_code=201)
def create_automation(
    payload: AutomationCreate,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
):
    automation, created = services.automations.create(identity.account_id, payload, idempotency_key)
    _reconcile_personal_suggestion_delivery(services, identity.account_id)
    response.headers["Location"] = f'/api/v1/automations/{automation["id"]}'
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    response.headers["ETag"] = f'"{automation["revision"]}"'
    return automation


@router.get("/automations")
def list_automations(identity: Identity, services: Services):
    if not services.settings.automations_enabled:
        return {"enabled": False, "automations": []}
    return {"enabled": True, "automations": services.automations.list(identity.account_id)}


@router.get("/automations/{automation_id}")
def get_automation(automation_id: UUID, identity: Identity, services: Services, response: Response):
    value = services.automations.get(identity.account_id, str(automation_id))
    response.headers["ETag"] = f'"{value["revision"]}"'
    return value


@router.get("/automations/{automation_id}/revisions")
def automation_revisions(automation_id: UUID, identity: Identity, services: Services):
    return {"revisions": services.automations.revisions(identity.account_id, str(automation_id))}


@router.get("/automations/{automation_id}/history")
def automation_history(automation_id: UUID, identity: Identity, services: Services):
    return {
        "history": services.automations.history(
            identity.account_id,
            str(automation_id),
        )
    }


@router.patch("/automations/{automation_id}")
def patch_automation(automation_id: UUID, payload: AutomationPatch, identity: Identity, services: Services, response: Response):
    value = services.automations.update(identity.account_id, str(automation_id), payload)
    _reconcile_personal_suggestion_delivery(services, identity.account_id)
    response.headers["ETag"] = f'"{value["revision"]}"'
    return value


@router.post("/automations/{automation_id}/pause")
def pause_automation(automation_id: UUID, payload: AutomationTransition, identity: Identity, services: Services):
    value = services.automations.pause(identity.account_id, str(automation_id), payload.expected_revision)
    _reconcile_personal_suggestion_delivery(services, identity.account_id)
    return value


@router.post("/automations/{automation_id}/resume")
def resume_automation(automation_id: UUID, payload: AutomationTransition, identity: Identity, services: Services):
    value = services.automations.resume(identity.account_id, str(automation_id), payload.expected_revision)
    _reconcile_personal_suggestion_delivery(services, identity.account_id)
    return value


@router.post("/automations/{automation_id}/cancel")
def cancel_automation(automation_id: UUID, payload: AutomationTransition, identity: Identity, services: Services):
    value = services.automations.cancel(identity.account_id, str(automation_id), payload.expected_revision)
    _reconcile_personal_suggestion_delivery(services, identity.account_id)
    return value


@router.get("/notification-preferences")
def get_notification_preferences(identity: Identity, services: Services):
    return services.notifications.notification_preferences(identity.account_id)


@router.put("/notification-preferences")
def put_notification_preferences(
    payload: NotificationPreferences,
    identity: Identity,
    services: Services,
):
    value = services.notifications.save_notification_preferences(
        identity.account_id,
        payload,
    )
    _reconcile_personal_suggestion_delivery(services, identity.account_id)
    return value


@router.get("/browser-push/config")
def browser_push_config(identity: Identity, services: Services):
    return services.notifications.browser_push_config()


@router.put("/browser-push/subscriptions")
def put_browser_push_subscription(
    payload: BrowserPushSubscriptionUpsert,
    identity: Identity,
    services: Services,
):
    return services.notifications.register_browser_push_subscription(
        identity.account_id, payload
    )


@router.post("/browser-push/subscriptions/status")
def browser_push_subscription_status(
    payload: BrowserPushSubscriptionDeactivate,
    identity: Identity,
    services: Services,
):
    return services.notifications.browser_push_subscription_status(
        identity.account_id, payload
    )


@router.post("/browser-push/subscriptions/deactivate")
def deactivate_browser_push_subscription(
    payload: BrowserPushSubscriptionDeactivate,
    identity: Identity,
    services: Services,
):
    return services.notifications.deactivate_browser_push_subscription(
        identity.account_id, payload
    )


@router.get("/browser-push/deliveries")
def list_browser_push_deliveries(identity: Identity, services: Services):
    if not services.settings.browser_push_enabled:
        return {"enabled": False, "deliveries": []}
    return {
        "enabled": True,
        "deliveries": services.notifications.browser_push_deliveries(
            identity.account_id
        ),
    }


@router.get("/notifications")
def list_notifications(identity: Identity, services: Services):
    if not services.settings.automations_enabled:
        return {"enabled": False, "notifications": []}
    return {"enabled": True, "notifications": services.notifications.notifications(identity.account_id)}


@router.post("/notifications/{notification_id}/read")
def read_notification(notification_id: UUID, identity: Identity, services: Services):
    return services.notifications.mark_read(identity.account_id, str(notification_id))


@router.get("/notification-digests")
def list_notification_digests(identity: Identity, services: Services):
    if not services.settings.automations_enabled:
        return {"enabled": False, "digests": []}
    return {"enabled": True, "digests": services.notifications.notification_digests(identity.account_id)}


@router.post("/notification-digests/{digest_id}/read")
def read_notification_digest(
    digest_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")],
    payload: NotificationDigestRead, identity: Identity, services: Services,
):
    return services.notifications.mark_digest_read(
        identity.account_id, digest_id, [str(value) for value in payload.notification_ids],
    )


@router.get("/memory")
def list_memory(identity: Identity, services: Services):
    return {
        "enabled": services.settings.agent_memory_enabled,
        "facts": services.memory.list(identity.account_id),
        "max_selected_facts": min(MAX_TASK_MEMORY_PINS, services.settings.max_memory_context_facts),
    }


@router.get("/memory-proposals")
def list_memory_proposals(identity: Identity, services: Services):
    return {
        "enabled": services.settings.context_retrieval_enabled and services.settings.agent_memory_enabled,
        "proposals": services.memory.proposals(identity.account_id),
    }


@router.post("/memory-proposals/{proposal_id}/accept")
def accept_memory_proposal(proposal_id: UUID, identity: Identity, services: Services):
    return services.memory.accept_proposal(identity.account_id, str(proposal_id))


@router.post("/memory-proposals/{proposal_id}/reject")
def reject_memory_proposal(proposal_id: UUID, identity: Identity, services: Services):
    return services.memory.reject_proposal(identity.account_id, str(proposal_id))


@router.post("/memory", status_code=201)
def create_memory(payload: MemoryFactCreate, identity: Identity, services: Services):
    return services.memory.create(identity.account_id, payload)


@router.put("/memory/{fact_id}")
def update_memory(fact_id: UUID, payload: MemoryFactUpdate, identity: Identity, services: Services):
    return services.memory.update(identity.account_id, str(fact_id), payload)


@router.delete("/memory/{fact_id}")
def delete_memory(fact_id: UUID, identity: Identity, services: Services):
    return services.memory.delete(identity.account_id, str(fact_id))


@router.get("/projects")
def list_projects(identity: Identity, services: Services):
    return {"items": services.projects.list(identity.account_id)}


@router.post("/projects", status_code=201)
def create_project(payload: ProjectCreate, identity: Identity, services: Services, response: Response,
                   idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]):
    value, created = services.projects.create(identity.account_id, payload, idempotency_key)
    response.status_code = 201 if created else 200
    response.headers["Location"] = f'/api/v1/projects/{value["id"]}'
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    return value


@router.get("/projects/{project_id}")
def get_project(project_id: UUID, identity: Identity, services: Services):
    return services.projects.get(identity.account_id, str(project_id))


@router.patch("/projects/{project_id}")
def edit_project(project_id: UUID, payload: ProjectEdit, identity: Identity, services: Services):
    return services.projects.edit(identity.account_id, str(project_id), payload)


@router.delete("/projects/{project_id}")
def delete_project(project_id: UUID, payload: ProjectRevision, identity: Identity, services: Services):
    return services.projects.delete(identity.account_id, str(project_id), payload.expected_revision)


@router.post("/projects/{project_id}/resources")
def link_project_resource(project_id: UUID, payload: ProjectLink, identity: Identity, services: Services):
    return services.projects.link(identity.account_id, str(project_id), payload)


@router.delete("/projects/{project_id}/resources/{resource_type}/{resource_id}")
def unlink_project_resource(project_id: UUID, resource_type: Annotated[str, Path(pattern="^(conversation|document)$")], resource_id: UUID,
                            payload: ProjectRevision, identity: Identity, services: Services):
    return services.projects.unlink(identity.account_id, str(project_id), resource_type, str(resource_id), payload.expected_revision)


@router.get("/fly/code/status")
def fly_code_status(identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {
        "generation_enabled": services.settings.fly_code_generation_enabled,
        "repository_execution_enabled": services.settings.fly_repository_execution_enabled,
        "automated_repair_enabled": services.settings.fly_automated_repair_enabled,
        "github_write_enabled": False,
        "max_workspace_files": services.settings.fly_max_workspace_files,
        "max_workspace_bytes": services.settings.fly_max_workspace_bytes,
        "max_patch_files": services.settings.fly_max_patch_files,
        "supported_test_profiles": list(SUPPORTED_FLY_TEST_PROFILES),
        "qualified_test_profiles": [],
        "max_repair_attempts": services.settings.fly_max_repair_attempts,
    }


@router.get("/projects/{project_id}/fly/workspace")
async def get_fly_workspace(project_id: UUID, identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(
        services.fly_workspace.get,
        identity.account_id,
        str(project_id),
    )


@router.put("/projects/{project_id}/fly/workspace")
async def sync_fly_workspace(
    project_id: UUID,
    payload: FlyWorkspaceSync,
    identity: Identity,
    services: Services,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(
        services.fly_workspace.sync,
        identity.account_id,
        str(project_id),
        payload,
    )


@router.get("/projects/{project_id}/fly/patch-proposals")
async def list_fly_patch_proposals(project_id: UUID, identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(
        services.fly_code.list_proposals,
        identity.account_id,
        str(project_id),
    )


@router.post("/projects/{project_id}/fly/patch-proposals/generate")
async def generate_fly_patch_proposal(
    project_id: UUID,
    payload: FlyPatchGenerateRequest,
    identity: Identity,
    services: Services,
    request: Request,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return await services.fly_code.generate(
        identity.account_id,
        str(project_id),
        payload,
        request.headers.get("Idempotency-Key", ""),
    )


@router.get("/projects/{project_id}/fly/patch-proposals/{proposal_id}")
async def get_fly_patch_proposal(
    project_id: UUID,
    proposal_id: UUID,
    identity: Identity,
    services: Services,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(
        services.fly_code.get_proposal,
        identity.account_id,
        str(project_id),
        str(proposal_id),
    )


@router.post("/projects/{project_id}/fly/patch-proposals/{proposal_id}/review")
async def review_fly_patch_proposal(
    project_id: UUID,
    proposal_id: UUID,
    payload: FlyPatchReviewRequest,
    identity: Identity,
    services: Services,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(
        services.fly_code.review,
        identity.account_id,
        str(project_id),
        str(proposal_id),
        payload,
    )


@router.post("/projects/{project_id}/fly/patch-proposals/{proposal_id}/apply")
async def apply_fly_patch_proposal(
    project_id: UUID,
    proposal_id: UUID,
    payload: FlyPatchApplyRequest,
    identity: Identity,
    services: Services,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(
        services.fly_code.apply,
        identity.account_id,
        str(project_id),
        str(proposal_id),
        payload.review_sha256,
    )


@router.get("/projects/{project_id}/fly/tests")
async def list_fly_repository_tests(project_id: UUID, identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"items": await run_in_threadpool(services.fly_code.list_tests, identity.account_id, str(project_id))}


@router.post("/projects/{project_id}/fly/tests")
async def run_fly_repository_tests(
    project_id: UUID,
    payload: FlyRepositoryTestRequest,
    identity: Identity,
    services: Services,
    request: Request,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(
        services.fly_code.run_tests, identity.account_id, str(project_id),
        payload, request.headers.get("Idempotency-Key", ""),
    )


@router.get("/projects/{project_id}/fly/tests/{execution_id}")
async def get_fly_repository_test(
    project_id: UUID, execution_id: UUID, identity: Identity, services: Services, response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(services.fly_code.get_test, identity.account_id, str(project_id), str(execution_id))


@router.delete("/projects/{project_id}/fly/tests/{execution_id}")
async def cancel_fly_repository_test(
    project_id: UUID, execution_id: UUID, identity: Identity, services: Services, response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(services.fly_code.cancel_test, identity.account_id, str(project_id), str(execution_id))


@router.post("/projects/{project_id}/fly/tests/{execution_id}/repair")
async def generate_fly_repository_repair(
    project_id: UUID, execution_id: UUID, identity: Identity, services: Services,
    request: Request, response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return await services.fly_code.generate_repair(
        identity.account_id, str(project_id), str(execution_id), request.headers.get("Idempotency-Key", ""),
    )


@router.get("/github/status")
def github_status(identity: Identity, services: Services):
    return {"enabled": services.settings.fly_github_enabled}


@router.post("/projects/{project_id}/github/connect/start")
async def start_github_connection(project_id: UUID, identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(
        services.github.start_connection,
        identity.account_id,
        str(project_id),
    )


@router.post("/github/connect/finish")
async def finish_github_oauth(payload: GitHubOAuthFinish, identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(
        services.github.finish_oauth,
        identity.account_id,
        payload.state,
        payload.code,
    )


@router.post("/github/connect/complete")
async def complete_github_install(payload: GitHubInstallComplete, identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(
        services.github.complete_install,
        identity.account_id,
        payload.state,
        payload.installation_id,
    )


@router.delete("/github/installations/{installation_record_id}")
def disconnect_github_installation(installation_record_id: UUID, identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return services.github.disconnect_installation(identity.account_id, str(installation_record_id))


@router.get("/github/installations")
def list_github_installations(identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return services.github.list_installations(identity.account_id)


@router.get("/github/installations/{installation_record_id}/repositories")
async def list_github_repositories(installation_record_id: UUID, identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(
        services.github.list_repositories,
        identity.account_id,
        str(installation_record_id),
    )


@router.get("/projects/{project_id}/github/repository")
def get_github_repository(project_id: UUID, identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return services.github.get_repository(identity.account_id, str(project_id))


@router.put("/projects/{project_id}/github/repository")
async def bind_github_repository(
    project_id: UUID,
    payload: GitHubRepositoryBind,
    identity: Identity,
    services: Services,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(
        services.github.bind_repository,
        identity.account_id,
        str(project_id),
        payload.installation_record_id,
        payload.repository_id,
        payload.expected_revision,
    )


@router.delete("/projects/{project_id}/github/repository")
def disconnect_github_repository(project_id: UUID, identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return services.github.disconnect_repository(identity.account_id, str(project_id))


@router.get("/projects/{project_id}/github/repository/tree")
async def get_github_repository_tree(project_id: UUID, identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(
        services.github.repository_tree,
        identity.account_id,
        str(project_id),
    )


@router.get("/projects/{project_id}/github/repository/file")
async def get_github_repository_file(
    project_id: UUID,
    path: Annotated[str, Query(min_length=1, max_length=512)],
    commit_sha: Annotated[str, Query(min_length=40, max_length=40, pattern="^[0-9a-f]{40}$")],
    identity: Identity,
    services: Services,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(
        services.github.read_repository_file,
        identity.account_id,
        str(project_id),
        path,
        commit_sha,
    )


@router.get("/runtime-manifest")
def runtime_manifest(
    response: Response,
    principal: Annotated[Principal, Depends(require_principal)],
    services: Services,
    editor_route_support: bool = False,
):
    settings = services.settings
    if (
        settings.cohort_enforced
        and principal.account_id not in settings.cohort_account_ids
    ):
        raise CoworkerError(
            "cohort_not_enabled",
            "Coworker access is not enabled for this account yet.",
            403,
        )
    response.headers["Cache-Control"] = "no-store"
    reviewed_skills = services.repository.reviewed_skill_runtime_manifest()
    if not editor_route_support:
        return runtime_manifest_payload(settings, reviewed_skills)
    # Opt-in API route availability is distinct from configured authority.
    # Keep the canonical v2 response and frozen API/worker v3 identity intact.
    # Older APIs ignore the query; newer editors fail closed if omitted.
    return {
        **runtime_manifest_payload(settings, reviewed_skills),
        "editor_route_support": {
            "conversation_task_briefs": True,  # reviewed propose + preview
            "weekly_briefing_create": True,  # atomic goal + schedule admission
            "document_metadata": True,
            "artifact_metadata": True,
        },
    }


@router.get("/runtime-manifest/v3")
def runtime_manifest_v3(
    response: Response,
    principal: Annotated[Principal, Depends(require_principal)],
    services: Services,
):
    settings = services.settings
    if (settings.environment != "staging" or not settings.cohort_enforced
            or principal.account_id not in settings.cohort_account_ids):
        raise CoworkerError("cohort_not_enabled", "Staging runtime identity is not available for this account.", 403)
    response.headers["Cache-Control"] = "no-store"
    try:
        identity = build_runtime_identity(settings, services.repository)
        workers = services.repository.worker_inventory(task_queue=settings.task_queue)
        fleet = qualify_worker_inventory(identity, workers)
    except ValueError:
        raise CoworkerError("runtime_identity_unavailable", "Staging runtime identity is unavailable.", 503) from None
    return {**identity, **fleet}


@router.get("/transaction-authority-manifest")
def transaction_authority_manifest(
    response: Response,
    principal: Annotated[Principal, Depends(require_principal)],
    services: Services,
):
    settings = services.settings
    if (
        settings.cohort_enforced
        and principal.account_id not in settings.cohort_account_ids
    ):
        raise CoworkerError(
            "cohort_not_enabled",
            "Coworker access is not enabled for this account yet.",
            403,
        )
    response.headers["Cache-Control"] = "no-store"
    return {
        "schema_version": 2,
        "source_revision": settings.source_revision,
        "personal_transactions_enabled": settings.personal_transactions_enabled,
        "restaurant_reservations_enabled": settings.restaurant_reservations_enabled,
        "shopping_checkout_enabled": settings.shopping_checkout_enabled,
        "travel_booking_enabled": settings.travel_booking_enabled,
        "operations": sorted(settings.transaction_operations),
    }


@router.post("/browser-sessions", status_code=201)
def create_browser_session(
    payload: BrowserSessionCreate,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
):
    value, created = services.browser.create(
        identity.account_id,
        payload,
        idempotency_key,
    )
    response.headers["Location"] = f'/api/v1/browser-sessions/{value["id"]}'
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    return value


@router.get("/browser-sessions")
def list_browser_sessions(identity: Identity, services: Services):
    if not services.settings.browser_enabled:
        return {"enabled": False, "sessions": []}
    return {"enabled": True, "sessions": services.browser.list(identity.account_id)}


@router.get("/browser-sessions/{session_id}")
def get_browser_session(session_id: UUID, identity: Identity, services: Services):
    return services.browser.get(identity.account_id, str(session_id))


@router.get("/browser-sessions/{session_id}/commands")
def list_browser_commands(session_id: UUID, identity: Identity, services: Services):
    return {
        "commands": services.browser.list_commands(
            identity.account_id,
            str(session_id),
        )
    }


@router.post("/browser-sessions/{session_id}/navigate", status_code=202)
def prepare_browser_navigation(
    session_id: UUID,
    payload: BrowserNavigateCreate,
    identity: Identity,
    services: Services,
):
    return services.browser.prepare_navigation(
        identity.account_id,
        str(session_id),
        payload,
    )


@router.post("/browser-sessions/{session_id}/prepare-form", status_code=202)
def prepare_browser_form(
    session_id: UUID,
    payload: BrowserFormPrepareCreate,
    identity: Identity,
    services: Services,
):
    return services.browser.prepare_form(
        identity.account_id,
        str(session_id),
        payload,
    )


@router.post("/browser-sessions/{session_id}/takeover")
def request_browser_takeover(
    session_id: UUID,
    payload: BrowserTakeoverCreate,
    identity: Identity,
    services: Services,
):
    return services.browser.request_takeover(
        identity.account_id,
        str(session_id),
        payload.reason,
    )


@router.post("/browser-sessions/{session_id}/takeover-frame", status_code=202)
def prepare_browser_takeover_frame(
    session_id: UUID,
    identity: Identity,
    services: Services,
):
    return services.browser.prepare_takeover_frame(
        identity.account_id,
        str(session_id),
    )


@router.get("/browser-sessions/{session_id}/takeover-frame")
def get_browser_takeover_frame(
    session_id: UUID,
    identity: Identity,
    services: Services,
):
    data, content_type, version = services.browser.get_takeover_frame(
        identity.account_id,
        str(session_id),
    )
    return Response(
        content=data,
        media_type=content_type,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Shuddho-Browser-Frame-Version": str(version),
            "Content-Disposition": "inline",
        },
    )


@router.post("/browser-sessions/{session_id}/takeover-interaction", status_code=202)
def prepare_browser_takeover_interaction(
    session_id: UUID,
    payload: BrowserTakeoverInteractionCreate,
    identity: Identity,
    services: Services,
):
    return services.browser.prepare_takeover_interaction(
        identity.account_id,
        str(session_id),
        payload,
    )


@router.post("/browser-sessions/{session_id}/takeover-input", status_code=202)
def prepare_browser_takeover_input(
    session_id: UUID,
    payload: BrowserTakeoverInputCreate,
    identity: Identity,
    services: Services,
):
    return services.browser.prepare_takeover_input(
        identity.account_id,
        str(session_id),
        payload,
    )


@router.post("/browser-sessions/{session_id}/resume")
def resume_browser_session(session_id: UUID, identity: Identity, services: Services):
    return services.browser.resume(identity.account_id, str(session_id))


@router.delete("/browser-sessions/{session_id}")
def cancel_browser_session(session_id: UUID, identity: Identity, services: Services):
    return services.browser.cancel(identity.account_id, str(session_id))


@router.post("/sandbox-sessions", status_code=201)
def create_sandbox_session(
    payload: SandboxSessionCreate,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
):
    value, created = services.sandbox.create(identity.account_id, payload, idempotency_key)
    response.headers["Location"] = f'/api/v1/sandbox-sessions/{value["id"]}'
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    return value


@router.get("/sandbox-sessions")
def list_sandbox_sessions(identity: Identity, services: Services):
    if not services.settings.code_execution_enabled:
        return {"enabled": False, "sessions": []}
    return {"enabled": True, "sessions": services.sandbox.list(identity.account_id)}


@router.get("/sandbox-sessions/{session_id}")
def get_sandbox_session(session_id: UUID, identity: Identity, services: Services):
    return services.sandbox.get(identity.account_id, str(session_id))


@router.get("/sandbox-sessions/{session_id}/executions")
def list_sandbox_executions(session_id: UUID, identity: Identity, services: Services):
    return {
        "executions": services.sandbox.list_executions(
            identity.account_id,
            str(session_id),
        )
    }


@router.post("/sandbox-sessions/{session_id}/executions", status_code=202)
def prepare_sandbox_execution(
    session_id: UUID,
    payload: SandboxExecutionCreate,
    identity: Identity,
    services: Services,
):
    return services.sandbox.prepare_execution(
        identity.account_id,
        str(session_id),
        payload,
    )


@router.delete("/sandbox-sessions/{session_id}")
def cancel_sandbox_session(session_id: UUID, identity: Identity, services: Services):
    return services.sandbox.cancel(identity.account_id, str(session_id))


@router.get("/sandbox-artifacts/{artifact_id}/preview-url")
def sandbox_artifact_preview_url(
    artifact_id: UUID,
    identity: Identity,
    services: Services,
):
    return services.sandbox.preview_url(identity.account_id, str(artifact_id))


@preview_router.get("/sandbox-preview/{artifact_id}")
def sandbox_artifact_preview(
    artifact_id: UUID,
    request: Request,
    services: Services,
    token: str = Query(min_length=66, max_length=80),
):
    settings = services.settings
    expected_host = urlparse(settings.sandbox_preview_origin).netloc.lower()
    supplied_host = request.headers.get("host", "").lower()
    if not expected_host or supplied_host != expected_host:
        raise CoworkerError(
            "sandbox_preview_origin",
            "Interactive previews are available only on the isolated preview origin.",
            404,
        )
    if (
        request.headers.get("cookie")
        or request.headers.get("authorization")
        or request.headers.get("origin")
    ):
        raise CoworkerError(
            "sandbox_preview_credentials",
            "Workspace credentials and cross-origin API requests are not accepted by the isolated preview origin.",
            400,
        )
    body = services.sandbox.preview_content(str(artifact_id), token)
    return Response(
        body,
        media_type="text/html; charset=utf-8",
        headers={
            "Content-Disposition": 'inline; filename="interactive-preview.html"',
            "Cache-Control": "no-store, max-age=0",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": (
                "default-src 'none'; "
                "script-src 'none'; "
                "style-src 'unsafe-inline'; "
                "img-src data:; "
                "font-src data:; "
                "connect-src 'none'; "
                "media-src 'none'; "
                "object-src 'none'; "
                "frame-src 'none'; "
                "worker-src 'none'; "
                "child-src 'none'; "
                "form-action 'none'; "
                "base-uri 'none'; "
                "frame-ancestors 'none'"
            ),
            "Cross-Origin-Opener-Policy": "same-origin",
            "Cross-Origin-Embedder-Policy": "require-corp",
            "Cross-Origin-Resource-Policy": "same-origin",
            "Origin-Agent-Cluster": "?1",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Permissions-Policy": (
                "accelerometer=(), camera=(), geolocation=(), gyroscope=(), "
                "microphone=(), payment=(), usb=(), clipboard-read=(), clipboard-write=()"
            ),
        },
    )


@router.post("/internal/sandbox-worker/claim")
def claim_sandbox_executions(
    payload: SandboxWorkerClaim,
    request: Request,
    services: Services,
):
    require_sandbox_worker(request, services)
    return {
        "executions": services.sandbox.claim_executions(
            payload.worker_id,
            payload.limit,
            payload.supported_kinds,
            payload.repository_executor_contract,
            payload.repository_executor_contracts,
        )
    }


@router.post("/internal/sandbox-worker/executions/{execution_id}/control")
def sandbox_worker_control(
    execution_id: UUID,
    payload: SandboxWorkerIdentity,
    request: Request,
    services: Services,
):
    require_sandbox_worker(request, services)
    return services.sandbox.worker_control(payload.worker_id, str(execution_id), attempt=payload.attempt)


@router.post("/internal/sandbox-worker/executions/{execution_id}/complete")
def complete_sandbox_execution(
    execution_id: UUID,
    payload: SandboxWorkerCompletion,
    request: Request,
    services: Services,
):
    require_sandbox_worker(request, services)
    return services.sandbox.complete_execution(
        payload.worker_id,
        str(execution_id),
        payload.model_dump(),
    )


@router.post("/internal/sandbox-worker/executions/{execution_id}/fail")
def fail_sandbox_execution(
    execution_id: UUID,
    payload: SandboxWorkerFailure,
    request: Request,
    services: Services,
):
    require_sandbox_worker(request, services)
    return services.sandbox.fail_execution(
        payload.worker_id,
        str(execution_id),
        payload.error_code,
        payload.sandbox_destroyed,
        attempt=payload.attempt,
    )


@router.post("/internal/browser-worker/takeover-heartbeat")
def browser_worker_takeover_heartbeat(
    payload: BrowserWorkerTakeoverHeartbeat,
    request: Request,
    services: Services,
):
    require_browser_worker(request, services)
    return services.browser.heartbeat_takeover_contexts(
        payload.worker_id,
        [str(value) for value in payload.session_ids],
    )


@router.post("/internal/browser-worker/claim")
def claim_browser_commands(payload: BrowserWorkerClaim, request: Request, services: Services):
    require_browser_worker(request, services)
    return {"commands": services.browser.claim_commands(payload.worker_id, payload.limit)}


@router.post("/internal/browser-worker/commands/{command_id}/network-check")
def browser_worker_network_check(
    command_id: UUID,
    payload: BrowserWorkerNetworkCheck,
    request: Request,
    services: Services,
):
    require_browser_worker(request, services)
    return services.browser.validate_worker_network_target(
        payload.worker_id,
        str(command_id),
        payload.url,
        payload.resolved_ips,
    )


@router.post("/internal/browser-worker/commands/{command_id}/control")
def browser_worker_control(
    command_id: UUID,
    payload: BrowserWorkerIdentity,
    request: Request,
    services: Services,
):
    require_browser_worker(request, services)
    return services.browser.worker_control(payload.worker_id, str(command_id))


@router.post("/internal/browser-worker/commands/{command_id}/complete")
async def complete_browser_command(command_id: UUID, request: Request, services: Services):
    # Parse *after* service-token authentication so the existing broker can
    # persist a terminal failure for a legitimately claimed Agent read even
    # when the strict HTTP schema denies its observation with 422.
    require_browser_worker(request, services)
    try:
        raw = await request.json()
    except (ValueError, UnicodeError):
        raise CoworkerError(
            "browser_observation_invalid", "The browser worker sent invalid JSON.", 422,
        ) from None
    if type(raw) is not dict:
        raise CoworkerError(
            "browser_observation_invalid", "The browser worker must send an observation object.", 422,
        )
    try:
        worker = BrowserWorkerIdentity.model_validate({"worker_id": raw.get("worker_id")})
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from None
    try:
        payload = BrowserWorkerObservation.model_validate(raw)
    except ValidationError:
        await run_in_threadpool(
            services.browser.reject_invalid_agent_worker_completion,
            worker.worker_id, str(command_id),
        )
        raise CoworkerError(
            "browser_observation_invalid", "The browser worker sent an invalid observation.", 422,
        ) from None
    return await run_in_threadpool(
        services.browser.complete_command,
        payload.worker_id,
        str(command_id),
        {
            "final_url": payload.final_url,
            "title": payload.title,
            "redirect_chain": payload.redirect_chain,
            "resolved_ips": payload.resolved_ips,
            "prepared_fields": payload.prepared_fields,
            "submission_performed": payload.submission_performed,
            "storage_state": payload.storage_state,
            "takeover_frame_b64": payload.takeover_frame_b64,
            "takeover_frame_content_type": payload.takeover_frame_content_type,
            "interaction_performed": payload.interaction_performed,
        },
    )


@router.post("/internal/browser-worker/commands/{command_id}/fail")
def fail_browser_command(command_id: UUID, payload: BrowserWorkerFailure, request: Request, services: Services):
    require_browser_worker(request, services)
    return services.browser.fail_command(payload.worker_id, str(command_id), payload.error_code)


@router.get("/agent-tools")
def agent_tools(identity: Identity, services: Services):
    return {"enabled": services.settings.agent_runtime_enabled, "tools": services.agent.tools()}


@router.get("/workspace-manifest")
def get_workspace_manifest(identity: Identity, services: Services, response: Response):
    """Owner-scoped context inventory; never includes object-storage keys or memory values."""
    response.headers["Cache-Control"] = "no-store"
    return services.workspace_manifest.get(identity.account_id)


@router.post("/conversations", status_code=201)
def create_conversation(payload: ConversationCreate, identity: Identity, services: Services, response: Response,
                        idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]):
    value, created = services.conversations.create(identity.account_id, payload, idempotency_key)
    response.status_code = 201 if created else 200
    response.headers["Location"] = f'/api/v1/conversations/{value["id"]}'
    response.headers["Idempotent-Replayed"] = str(not created).lower()
    response.headers["Cache-Control"] = "no-store"
    return value


@router.get("/conversations")
def list_conversations(identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"items": services.conversations.list(identity.account_id)}


@router.get("/conversations/{conversation_id}")
def get_conversation(conversation_id: UUID, identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return services.conversations.get(identity.account_id, str(conversation_id))


@router.patch("/conversations/{conversation_id}")
def rename_conversation(
    conversation_id: UUID,
    payload: ConversationRename,
    identity: Identity,
    services: Services,
    response: Response,
):
    value = services.conversations.rename(identity.account_id, str(conversation_id), payload)
    response.headers["Cache-Control"] = "no-store"
    response.headers["ETag"] = f'"{value["updated_at"]}"'
    return value


@router.post("/conversations/{conversation_id}/messages", status_code=201)
def append_conversation_message(conversation_id: UUID, payload: MessageCreate, identity: Identity, services: Services, response: Response):
    value, created = services.conversations.append_message(identity.account_id, str(conversation_id), payload)
    response.status_code = 201 if created else 200
    response.headers["Idempotent-Replayed"] = str(not created).lower()
    response.headers["Cache-Control"] = "no-store"
    return value


@router.get("/conversations/{conversation_id}/messages")
def list_conversation_messages(conversation_id: UUID, identity: Identity, services: Services, response: Response,
                               after: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=100)] = 50):
    response.headers["Cache-Control"] = "no-store"
    return services.conversations.messages(identity.account_id, str(conversation_id), after=after, limit=limit)


@router.delete("/conversations/{conversation_id}")
def delete_conversation(conversation_id: UUID, identity: Identity, services: Services):
    return services.conversations.delete(identity.account_id, str(conversation_id))


@router.post("/conversations/{conversation_id}/messages/{message_id}/reply")
async def reply_to_conversation_message(conversation_id: UUID, message_id: UUID,
    payload: ConversationReplyCreate, identity: Identity, services: Services, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await services.conversation_replies.reply(
        identity.account_id, str(conversation_id), str(message_id), payload.expected_sequence,
        str(payload.project_id) if payload.project_id else None,
    )


@router.post("/conversations/{conversation_id}/messages/{message_id}/reply/stream")
async def stream_reply_to_conversation_message(
    conversation_id: UUID, message_id: UUID, payload: ConversationReplyCreate,
    identity: Identity, services: Services,
):
    claim_result, queue = await services.conversation_replies.prepare_stream(
        identity.account_id, str(conversation_id), str(message_id), payload.expected_sequence,
        str(payload.project_id) if payload.project_id else None,
    )

    async def generate():
        async for event, value in services.conversation_replies.stream_events(claim_result, queue):
            if event == "keepalive":
                yield ": keepalive\n\n"
                continue
            yield (
                f"event: {event}\n"
                f"data: {json.dumps(value, ensure_ascii=False, separators=(',', ':'))}\n\n"
            )

    return StreamingResponse(generate(), media_type="text/event-stream", headers={
        "Cache-Control": "no-store",
        "X-Accel-Buffering": "no",
        "X-Content-Type-Options": "nosniff",
    })


@router.post("/conversations/{conversation_id}/messages/{message_id}/task-brief/propose")
async def propose_conversation_task_brief(
    conversation_id: UUID, message_id: UUID, payload: TaskBriefProposeRequest,
    identity: Identity, services: Services, response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return await services.conversation_task_briefs.propose(
        identity.account_id, str(conversation_id), str(message_id),
        expected_sequence=payload.expected_sequence,
        project_id=str(payload.project_id) if payload.project_id is not None else None,
        reference_message_id=str(payload.reference_message_id) if payload.reference_message_id else None,
    )


@router.post("/conversations/{conversation_id}/messages/{message_id}/task-brief/preview")
def preview_conversation_task_brief(
    conversation_id: UUID, message_id: UUID, payload: TaskBriefPreviewRequest,
    identity: Identity, services: Services, response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return services.conversation_task_briefs.validate(
        identity.account_id, str(conversation_id), str(message_id),
        expected_sequence=payload.expected_sequence, brief=payload.brief,
        project_id=str(payload.project_id) if payload.project_id is not None else None,
        memory_pins=payload.memory_pins if "memory_pins" in payload.model_fields_set else None,
    )


@router.post("/conversations/{conversation_id}/messages/{message_id}/dispatch", status_code=202)
def dispatch_conversation_message(
    conversation_id: UUID, message_id: UUID, payload: ConversationDispatchCreate,
    identity: Identity, services: Services, response: Response,
):
    value, created = services.conversation_dispatch.dispatch(
        identity.account_id, str(conversation_id), str(message_id),
        expected_sequence=payload.expected_sequence, output_language=payload.output_language,
        project_id=str(payload.project_id) if payload.project_id is not None else None,
        reviewed_brief=payload.reviewed_brief, expected_digest=payload.expected_digest,
        memory_pins=payload.memory_pins,
    )
    response.headers["Location"] = f'/api/v1/agent-runs/{value["run_id"]}'
    response.headers["Idempotent-Replayed"] = str(not created).lower()
    response.headers["Cache-Control"] = "no-store"
    response.status_code = 202 if created else 200
    return value


@router.post("/conversations/{conversation_id}/messages/{message_id}/steer")
def steer_conversation_agent(
    conversation_id: UUID, message_id: UUID, payload: ConversationSteerRequest,
    identity: Identity, services: Services, response: Response,
):
    value = services.conversation_dispatch.steer(
        identity.account_id, str(conversation_id), str(message_id),
        expected_sequence=payload.expected_sequence,
        expected_steering_revision=payload.expected_steering_revision,
        instruction=payload.instruction,
    )
    response.headers["Cache-Control"] = "no-store"
    return value


@router.post("/conversations/{conversation_id}/messages/{message_id}/cancel")
def cancel_conversation_agent(
    conversation_id: UUID, message_id: UUID, payload: ConversationCancelRequest,
    identity: Identity, services: Services, response: Response,
):
    value = services.conversation_dispatch.cancel(
        identity.account_id, str(conversation_id), str(message_id),
        expected_sequence=payload.expected_sequence,
        expected_event_sequence=payload.expected_event_sequence,
    )
    response.headers["Cache-Control"] = "no-store"
    return value


@router.get("/conversations/{conversation_id}/activity")
def conversation_activity(
    conversation_id: UUID, identity: Identity, services: Services,
    response: Response, limit: Annotated[int, Query(ge=1, le=100)] = 50,
    after: Annotated[str | None, Query(max_length=64)] = None,
):
    response.headers["Cache-Control"] = "no-store"
    return services.conversation_dispatch.activity(
        identity.account_id, str(conversation_id), after=after, limit=limit,
    )


@router.post("/agent-route")
def qualify_agent_route(payload: AgentRunCreate, identity: Identity, services: Services):
    # This endpoint is intentionally side-effect free. It exists so clients can
    # decide between direct chat, bounded Agent work, Actions, Automations and
    # Transactions without first creating a durable Agent run.
    return qualify_agent_goal(
        payload.goal,
        services.settings,
        has_attached_actions=bool(payload.action_ids),
    ).model_dump(mode="json")


@router.post("/agent-runs", status_code=202)
def create_agent_run(payload: AgentRunCreate, identity: Identity, services: Services, response: Response,
                     idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]):
    if idempotency_key.startswith("conversation:"):
        raise CoworkerError(
            "reserved_request_key", "This request key is reserved for reviewed conversation dispatch.", 409,
        )
    if not services.settings.agent_runtime_enabled:
        raise CoworkerError(
            "agent_runtime_unavailable",
            "Agent runs are not enabled in this workspace yet.",
            409,
        )
    replay = services.agent.public_idempotent_replay(
        identity.account_id,
        payload,
        idempotency_key,
    )
    if replay is not None:
        response.headers["Location"] = f'/api/v1/agent-runs/{replay["id"]}'
        response.headers["Idempotent-Replayed"] = "true"
        response.headers["X-Shuddho-Agent-Route"] = "idempotent_replay"
        return replay

    route = qualify_agent_goal(
        payload.goal,
        services.settings,
        has_attached_actions=bool(payload.action_ids),
    )
    if route.execution != "agent_run":
        status = 422 if route.execution in {"clarify", "unsupported"} else 409
        raise CoworkerError(
            f"agent_route_{route.execution}",
            route.message,
            status,
        )
    run, created = services.agent.create(identity.account_id, payload, idempotency_key)
    response.headers["Location"] = f'/api/v1/agent-runs/{run["id"]}'
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    response.headers["X-Shuddho-Agent-Route"] = route.reason_code
    return run


@router.get("/agent-runs")
def list_agent_runs(identity: Identity, services: Services):
    return {"runs": services.agent.list(identity.account_id)}


@router.get("/agent-runs/{run_id}")
def get_agent_run(run_id: UUID, identity: Identity, services: Services):
    return services.agent.get(identity.account_id, str(run_id))


@router.post("/agent-runs/{run_id}/code-proposals", status_code=201)
def prepare_agent_code_proposal(
    run_id: UUID,
    payload: CodeProposalEnvelope,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[
        str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    ],
):
    """Capture an exact owner-submitted code proposal, never approve it."""
    if idempotency_key.startswith("model-v1:"):
        raise CoworkerError("idempotency_key_reserved", "This model producer key is reserved.", 422)
    value, created = services.agent.prepare_code_proposal(
        identity.account_id, str(run_id), payload, idempotency_key,
    )
    response.headers["Location"] = f'/api/v1/agent-runs/{run_id}/code-proposals/{value["id"]}'
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    response.headers["Cache-Control"] = "no-store"
    return value


@router.post("/agent-runs/{run_id}/code-proposals/generate", status_code=201)
async def generate_model_code_proposal(
    run_id: UUID,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[
        str, Header(min_length=8, max_length=110, pattern=r"^[A-Za-z0-9_.:-]+$")
    ],
):
    """Owner-requested model draft only: no approval, sandbox or execution."""
    value, created = await ModelCodeProposalService(services).generate(
        identity.account_id, str(run_id), idempotency_key,
    )
    response.headers["Location"] = f'/api/v1/agent-runs/{run_id}/code-proposals/{value["id"]}'
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    response.headers["Cache-Control"] = "no-store"
    return value


@router.get("/agent-runs/{run_id}/code-proposals")
def list_reviewable_agent_code_proposals(
    run_id: UUID,
    identity: Identity,
    services: Services,
    response: Response,
):
    """Only current owner-scoped proposal summaries. Source requires explicit GET."""
    response.headers["Cache-Control"] = "no-store"
    return services.agent.list_reviewable_code_proposals(identity.account_id, str(run_id))


@router.get("/agent-runs/{run_id}/code-proposals/{proposal_id}")
def get_agent_code_proposal(
    run_id: UUID,
    proposal_id: UUID,
    identity: Identity,
    services: Services,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    return services.agent.get_code_proposal(
        identity.account_id, str(run_id), str(proposal_id),
    )


@router.post("/agent-runs/{run_id}/code-proposals/{proposal_id}/revoke")
def revoke_agent_code_proposal(
    run_id: UUID,
    proposal_id: UUID,
    payload: CodeProposalRevocation,
    identity: Identity,
    services: Services,
    response: Response,
):
    """Exact-hash owner revocation; no authority to execute generated code."""
    response.headers["Cache-Control"] = "no-store"
    return services.agent.revoke_code_proposal(
        identity.account_id, str(run_id), str(proposal_id), payload.review_sha256,
    )


@router.post("/agent-runs/{run_id}/code-proposals/{proposal_id}/review")
def review_agent_code_proposal(
    run_id: UUID,
    proposal_id: UUID,
    payload: CodeProposalHumanDecision,
    identity: Identity,
    services: Services,
    response: Response,
):
    """Owner's exact human decision; does not authorize any sandbox worker."""
    response.headers["Cache-Control"] = "no-store"
    return services.agent.decide_code_proposal(
        identity.account_id, str(run_id), str(proposal_id), payload,
    )


@router.post(
    "/agent-runs/{run_id}/code-proposals/{proposal_id}/dispatch",
    status_code=201,
)
def dispatch_approved_code_proposal(
    run_id: UUID,
    proposal_id: UUID,
    payload: CodeProposalRevocation,
    identity: Identity,
    services: Services,
    response: Response,
):
    """Owner intent only; requires an existing exact human review plus an independent rollout gate."""
    value, created = services.sandbox.dispatch_reviewed_proposal(
        identity.account_id, str(run_id), str(proposal_id), payload.review_sha256,
    )
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    response.headers["Cache-Control"] = "no-store"
    return value


@router.get("/agent-runs/{run_id}/context")
def agent_run_context(run_id: UUID, identity: Identity, services: Services):
    return services.context.for_run(identity.account_id, str(run_id))


@router.get("/agent-runs/{run_id}/events")
async def agent_run_events(run_id: UUID, request: Request, identity: Identity, services: Services,
                           after: int = Query(default=0, ge=0), stream: bool = False,
                           last_event_id: Annotated[str | None, Header()] = None):
    if last_event_id:
        if not last_event_id.isdecimal() or len(last_event_id) > 12:
            raise CoworkerError("invalid_cursor", "Invalid agent event cursor.")
        after = max(after, int(last_event_id))
    initial = await run_in_threadpool(services.agent.events, identity.account_id, str(run_id), after)
    if not stream:
        return initial

    async def generate():
        cursor = after
        current = initial
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and time.time() < identity.expires_at:
            if await request.is_disconnected():
                return
            for event in current["events"]:
                cursor = event["sequence"]
                yield f'id: {cursor}\nevent: progress\ndata: {json.dumps(event, ensure_ascii=False)}\n\n'
            if current["terminal"]:
                return
            yield ": keepalive\n\n"
            await asyncio.sleep(1)
            current = await run_in_threadpool(services.agent.events, identity.account_id, str(run_id), cursor)

    return StreamingResponse(generate(), media_type="text/event-stream", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no",
    })


@router.post("/agent-runs/{run_id}/cancel")
def cancel_agent_run(run_id: UUID, identity: Identity, services: Services):
    owner = identity.account_id
    run_key = str(run_id)
    current = services.agent.get(owner, run_key)
    sandbox_sessions: list[str] = []
    for step in current["steps"]:
        if step["tool"] != "sandbox.execute_python":
            continue
        resource = services.agent.step_resource(run_key, step["ordinal"])
        if resource and resource.get("resource_type") == "sandbox_session":
            sandbox_sessions.append(str(resource["resource_id"]))
    cancelled = services.agent.cancel(owner, run_key)
    for session_id in sandbox_sessions:
        try:
            services.sandbox.cancel_for_cleanup(owner, session_id)
        except CoworkerError:
            # Agent cancellation remains authoritative even if a stale sandbox
            # session already reached a terminal state.
            pass
    return cancelled


@router.post(
    "/agent-runs/{run_id}/action-proposals/{proposal_id}/promote",
    status_code=201,
)
def promote_action_proposal(
    run_id: UUID,
    proposal_id: UUID,
    payload: ActionProposalPromotion,
    identity: Identity,
    services: Services,
):
    return services.actions.repo.promote_proposal(
        identity.account_id,
        str(run_id),
        str(proposal_id),
        payload.proposal_hash,
        str(payload.connection_id),
    )


@router.post("/agent-runs/{run_id}/action-proposals/{proposal_id}/dismiss")
def dismiss_action_proposal(
    run_id: UUID,
    proposal_id: UUID,
    payload: ActionProposalReview,
    identity: Identity,
    services: Services,
):
    return services.agent.dismiss_action_proposal(
        identity.account_id,
        str(run_id),
        str(proposal_id),
        payload.proposal_hash,
    )


@router.get("/connector-read-grants")
def connector_read_grants(identity: Identity, services: Services):
    if not services.settings.connector_reads_enabled:
        return {"enabled": False, "grants": []}
    return {
        "enabled": True,
        "grants": services.connector_reads.repo.list(identity.account_id),
    }


@router.post("/connector-read-grants", status_code=201)
def create_connector_read_grant(
    payload: ConnectorReadGrantCreate,
    identity: Identity,
    services: Services,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
):
    grant, created = services.connector_reads.repo.create(
        identity.account_id,
        payload,
        idempotency_key,
    )
    response.headers["Location"] = f'/api/v1/connector-read-grants/{grant["id"]}'
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    return grant


@router.delete("/connector-read-grants/{grant_id}")
async def revoke_connector_read_grant(
    grant_id: UUID,
    identity: Identity,
    services: Services,
):
    return await services.connector_reads.revoke(identity.account_id, str(grant_id))


@router.post("/connector-read-grants/{grant_id}/subscribe")
async def subscribe_connector_read_grant(
    grant_id: UUID,
    identity: Identity,
    services: Services,
):
    current = await run_in_threadpool(
        services.connector_reads.repo.latest_subscription,
        identity.account_id,
        str(grant_id),
    )
    if current and current["state"] == "active":
        return current
    return await services.connector_reads.subscribe(
        identity.account_id,
        str(grant_id),
    )


@router.get("/connector-read-grants/{grant_id}/subscription")
async def connector_read_subscription(
    grant_id: UUID,
    identity: Identity,
    services: Services,
):
    return {
        "subscription": await run_in_threadpool(
            services.connector_reads.repo.latest_subscription,
            identity.account_id,
            str(grant_id),
        )
    }


@router.post("/connector-read-grants/{grant_id}/sync")
async def sync_connector_read_grant(
    grant_id: UUID,
    payload: ConnectorReadSyncRequest,
    identity: Identity,
    services: Services,
):
    return await services.connector_reads.sync(
        identity.account_id,
        str(grant_id),
        force_full=payload.force_full,
        max_items=payload.max_items,
    )


@router.get("/connector-read-grants/{grant_id}/snapshots")
def connector_read_snapshots(
    grant_id: UUID,
    identity: Identity,
    services: Services,
):
    return {
        "snapshots": services.connector_reads.repo.snapshots(
            identity.account_id,
            str(grant_id),
        )
    }


@router.post("/connectors/google/gmail/events", status_code=204)
async def google_gmail_events(
    request: Request,
    services: Services,
    authorization: Annotated[str | None, Header()] = None,
):
    body = await request.body()
    if len(body) > 65536:
        raise CoworkerError("connector_push_invalid", "Push payload is too large.", 413)
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError):
        raise CoworkerError("connector_push_invalid", "Invalid Gmail push payload.", 400) from None
    if not isinstance(payload, dict):
        raise CoworkerError("connector_push_invalid", "Invalid Gmail push payload.", 400)
    await services.connector_reads.ingest_gmail_push(authorization, payload)
    return Response(status_code=204)


@router.post("/connectors/google/calendar/events", status_code=204)
async def google_calendar_events(
    services: Services,
    x_goog_channel_id: Annotated[str | None, Header()] = None,
    x_goog_channel_token: Annotated[str | None, Header()] = None,
    x_goog_resource_id: Annotated[str | None, Header()] = None,
    x_goog_message_number: Annotated[str | None, Header()] = None,
    x_goog_resource_state: Annotated[str | None, Header()] = None,
):
    await services.connector_reads.ingest_calendar_push(
        channel_id=x_goog_channel_id or "",
        channel_token=x_goog_channel_token or "",
        resource_id=x_goog_resource_id or "",
        message_number=x_goog_message_number or "",
        resource_state=x_goog_resource_state or "",
    )
    return Response(status_code=204)


@router.post("/connectors/microsoft/events", status_code=202)
async def microsoft_connector_events(
    request: Request,
    services: Services,
    validation_token: Annotated[str | None, Query(alias="validationToken", max_length=1024)] = None,
):
    if validation_token is not None:
        if (
            not services.settings.connector_reads_enabled
            or not services.settings.microsoft_actions_enabled
            or not validation_token
            or any(ord(char) < 32 or ord(char) == 127 for char in validation_token)
        ):
            raise CoworkerError("connector_push_invalid", "Invalid Microsoft validation token.", 400)
        return Response(
            content=validation_token,
            media_type="text/plain",
            status_code=200,
            headers={"Cache-Control": "no-store"},
        )
    body = await request.body()
    if len(body) > 65536:
        raise CoworkerError("connector_push_invalid", "Push payload is too large.", 413)
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError):
        raise CoworkerError("connector_push_invalid", "Invalid Microsoft push payload.", 400) from None
    await services.connector_reads.ingest_microsoft_push(payload)
    return Response(status_code=202)


@router.get("/connections")
def connections(identity: Identity, services: Services):
    return {
        "enabled": services.settings.actions_enabled,
        "reminders_enabled": services.settings.action_reminders_enabled,
        "document_sharing_enabled": services.settings.action_document_sharing_enabled,
        "threading_enabled": services.settings.action_email_threading_enabled,
        "social_publishing_enabled": services.settings.action_social_publishing_enabled,
        "personal_transactions_enabled": services.settings.personal_transactions_enabled,
        "restaurant_reservations_enabled": services.settings.restaurant_reservations_enabled,
        "transaction_operations": sorted(services.settings.transaction_operations),
        "reads_enabled": services.settings.connector_reads_enabled,
        "connections": services.actions.repo.connections(identity.account_id),
    }


@router.get("/action-recipients")
def action_recipients(identity: Identity, services: Services):
    return {
        "enabled": services.settings.action_recipients_enabled,
        "recipients": services.recipients.list(identity.account_id),
    }


@router.post("/action-recipients", status_code=201)
def create_action_recipient(payload: RecipientUpsert, identity: Identity, services: Services):
    return services.recipients.create(identity.account_id, payload)


@router.put("/action-recipients/{recipient_id}")
def update_action_recipient(recipient_id: UUID, payload: RecipientUpsert, identity: Identity, services: Services):
    return services.recipients.update(identity.account_id, str(recipient_id), payload)


@router.delete("/action-recipients/{recipient_id}")
def delete_action_recipient(recipient_id: UUID, identity: Identity, services: Services):
    return services.recipients.delete(identity.account_id, str(recipient_id))


@router.post("/connections/google/start")
async def connect_google(payload: OAuthStart, identity: Identity, services: Services):
    return await services.actions.connect(identity.account_id, payload, "google")


@router.post("/connections/google/finish")
async def finish_google(payload: OAuthFinish, identity: Identity, services: Services):
    return await services.actions.finish_connect(identity.account_id, payload, "google")


@router.post("/connections/microsoft/start")
async def connect_microsoft(payload: OAuthStart, identity: Identity, services: Services):
    return await services.actions.connect(identity.account_id, payload, "microsoft")


@router.post("/connections/microsoft/finish")
async def finish_microsoft(payload: OAuthFinish, identity: Identity, services: Services):
    return await services.actions.finish_connect(identity.account_id, payload, "microsoft")


@router.post("/connections/linkedin/start")
async def connect_linkedin(payload: OAuthStart, identity: Identity, services: Services):
    return await services.actions.connect(identity.account_id, payload, "linkedin")


@router.post("/connections/linkedin/finish")
async def finish_linkedin(payload: OAuthFinish, identity: Identity, services: Services):
    return await services.actions.finish_connect(identity.account_id, payload, "linkedin")


@router.delete("/connections/{connection_id}")
def disconnect(connection_id: UUID, identity: Identity, services: Services):
    return services.actions.repo.disconnect(identity.account_id, str(connection_id))


@router.post("/actions", status_code=201)
def prepare_action(payload: ActionPrepare, identity: Identity, services: Services,
                   idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]):
    return services.actions.repo.prepare(identity.account_id, payload, idempotency_key)


@router.get("/actions")
def list_actions(identity: Identity, services: Services):
    return {"actions": services.actions.repo.list(identity.account_id)}


@router.get("/actions/{action_id}")
def get_action(action_id: UUID, identity: Identity, services: Services):
    return services.actions.repo.get(identity.account_id, str(action_id))


@router.post("/actions/{action_id}/approve", status_code=202)
def approve_action(action_id: UUID, payload: ActionApproval, identity: Identity, services: Services):
    return services.actions.repo.approve(identity.account_id, str(action_id), payload.preview_hash)


@router.post("/actions/{action_id}/cancel")
def cancel_action(action_id: UUID, identity: Identity, services: Services):
    return services.actions.repo.cancel(identity.account_id, str(action_id))


@router.post("/actions/{action_id}/reconcile")
async def reconcile_action(action_id: UUID, identity: Identity, services: Services):
    return await services.actions.reconcile_owned(identity.account_id, str(action_id))


@router.get("/artifacts")
def list_artifacts(identity: Identity, services: Services):
    return {
        "attachments_enabled": services.settings.action_attachments_enabled,
        "document_sharing_enabled": services.settings.action_document_sharing_enabled,
        "artifacts": services.repository.list_artifacts(identity.account_id),
    }


@router.get("/me")
def me(identity: Identity, services: Services):
    return services.repository.ensure_account(identity)


@router.put("/preferences")
def preferences(payload: PreferencesRequest, identity: Identity, services: Services):
    return services.repository.save_preferences(identity.account_id, payload.model_dump())


@router.get("/skills")
def skills(identity: Identity, services: Services):
    artifacts = services.settings.artifact_services_enabled
    return {"skills": available_skills(services.settings.work_services_enabled, artifacts, services.settings.research_services_enabled),
            "upload_formats": ["txt", "docx", "pdf"] + (["csv", "xlsx", "pptx"] if artifacts else [])}


@router.get("/documents")
def documents(identity: Identity, services: Services):
    return {"documents": services.repository.list_documents(identity.account_id)}


@router.post("/documents", status_code=201)
def create_document(payload: UploadRequest, identity: Identity, services: Services,
                    idempotency_key: Annotated[str | None, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")] = None):
    return services.repository.create_upload(identity.account_id, payload, idempotency_key)


@router.get("/documents/{document_id}")
def document_metadata(document_id: UUID, identity: Identity, services: Services):
    item = services.repository.get_upload(identity.account_id, str(document_id))
    return {key: value for key, value in item.items() if key != "object_key"}


@router.delete("/documents/{document_id}", status_code=202)
def delete_document(document_id: UUID, identity: Identity, services: Services):
    return services.repository.delete_document(identity.account_id, str(document_id))


@router.put("/documents/{document_id}/content")
async def upload_content(document_id: UUID, request: Request, identity: Identity, services: Services):
    item = await run_in_threadpool(services.repository.get_upload, identity.account_id, str(document_id))
    body = bytearray()
    try:
        async with asyncio.timeout(30):
            async for chunk in request.stream():
                if len(body) + len(chunk) > min(item["byte_size"], services.settings.max_upload_bytes):
                    raise CoworkerError("upload_size_mismatch", "The upload exceeds its declared file size.", 413)
                body.extend(chunk)
    except TimeoutError:
        raise CoworkerError("upload_timeout", "The file upload timed out. Please try again.", 408) from None
    if len(body) != item["byte_size"] or hashlib.sha256(body).hexdigest() != item["sha256"]:
        raise CoworkerError("upload_mismatch", "The file upload was incomplete or changed. Select the file again.", 409)
    if item["state"] == "uploaded":
        # A response-lost retry must contain the same bytes. Recheck lifetime
        # after reading them, and avoid rewriting an already verified object.
        current = await run_in_threadpool(services.repository.get_upload, identity.account_id, str(document_id))
        return {key: value for key, value in current.items() if key != "object_key"}
    if item["kind"] == "pdf" and not body.startswith(b"%PDF-") or item["kind"] in {"docx", "pptx", "xlsx"} and not body.startswith(b"PK\x03\x04"):
        raise CoworkerError("file_type_mismatch", "The file content does not match its extension.", 415)
    await run_in_threadpool(services.storage.put, item["object_key"], bytes(body), "application/octet-stream")
    return await run_in_threadpool(services.repository.finish_upload, identity.account_id, str(document_id))


@router.get("/documents/{document_id}/content")
async def download_document_content(document_id: UUID, identity: Identity, services: Services):
    item = await run_in_threadpool(services.repository.get_upload, identity.account_id, str(document_id))
    if item["state"] != "uploaded":
        raise CoworkerError("upload_incomplete", "This document upload has not completed.", 409)
    try:
        body = await run_in_threadpool(
            services.storage.get,
            item["object_key"],
            min(item["byte_size"], services.settings.max_upload_bytes),
        )
    except CoworkerError:
        raise
    except Exception as exc:
        raise CoworkerError("document_invalid", "The stored document is unavailable or could not be verified.", 503) from exc
    digest = hashlib.sha256(body).hexdigest()
    if len(body) != item["byte_size"] or not hmac.compare_digest(digest, item["sha256"]):
        raise CoworkerError("document_invalid", "The stored document failed its integrity check. Upload it again.", 503)
    kind = item["kind"].lower()
    media_type = "text/plain; charset=utf-8" if kind == "txt" else "text/csv; charset=utf-8" if kind == "csv" else "application/octet-stream"
    headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(item["filename"], safe=""),
        "ETag": '"' + item["sha256"] + '"',
    }
    return Response(content=body, media_type=media_type, headers=headers)


@router.post("/tasks", status_code=202)
def create_task(payload: TaskCreate, identity: Identity, services: Services, response: Response,
                idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]):
    task, created = services.repository.create_task(identity.account_id, payload, idempotency_key)
    response.headers["Location"] = f'/api/v1/tasks/{task["id"]}'
    response.headers["Idempotent-Replayed"] = "false" if created else "true"
    return task


@router.get("/tasks")
def tasks(identity: Identity, services: Services):
    return {"tasks": services.repository.list_tasks(identity.account_id)}


@router.get("/tasks/{task_id}")
def task(task_id: UUID, identity: Identity, services: Services):
    return services.repository.get_task(identity.account_id, str(task_id))


@router.post("/tasks/{task_id}/cancel")
def cancel(task_id: UUID, identity: Identity, services: Services):
    return services.repository.cancel(identity.account_id, str(task_id))


@router.get("/tasks/{task_id}/events")
async def events(task_id: UUID, request: Request, identity: Identity, services: Services,
                 after: int = Query(default=0, ge=0), stream: bool = False,
                 last_event_id: Annotated[str | None, Header()] = None):
    if last_event_id:
        if not last_event_id.isdecimal() or len(last_event_id) > 12:
            raise CoworkerError("invalid_cursor", "Invalid task event cursor.")
        after = max(after, int(last_event_id))
    initial = await run_in_threadpool(services.repository.events, identity.account_id, str(task_id), after)
    if not stream:
        return initial

    async def generate():
        cursor = after
        current = initial
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and time.time() < identity.expires_at:
            if await request.is_disconnected():
                return
            for event in current["events"]:
                cursor = event["sequence"]
                yield f'id: {cursor}\nevent: progress\ndata: {json.dumps(event, ensure_ascii=False)}\n\n'
            if current["terminal"]:
                return
            yield ": keepalive\n\n"
            await asyncio.sleep(1)
            current = await run_in_threadpool(services.repository.events, identity.account_id, str(task_id), cursor)

    return StreamingResponse(generate(), media_type="text/event-stream", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no",
    })


@router.get("/artifacts/{artifact_id}")
def artifact_metadata(artifact_id: UUID, identity: Identity, services: Services):
    return services.repository.artifact_metadata(identity.account_id, str(artifact_id))


@router.get("/artifacts/{artifact_id}/download")
def download(artifact_id: UUID, identity: Identity, services: Services):
    artifact = services.repository.artifact(identity.account_id, str(artifact_id))
    # Captured browser text can contain private/sensitive content. Unlike
    # ordinary exports, never issue a bearer S3 presigned URL that might
    # remain usable after the source is revoked or the account is erased.
    url = None if artifact.get("artifact_class") == "browser_source" else services.storage.download_url(
        artifact["object_key"], artifact["filename"], artifact["content_type"],
    )
    return {"filename": artifact["filename"], "url": url, "content_path": f"/api/v1/artifacts/{artifact_id}/content" if url is None else None}


@router.delete("/browser-source-artifacts/{artifact_id}")
def erase_browser_source_artifact(artifact_id: UUID, identity: Identity, services: Services):
    # Only this class of server-captured source can be erased here. Other
    # artifacts retain their own retention and approval contracts.
    return services.retention.erase_browser_source(identity.account_id, str(artifact_id))


@router.get("/artifacts/{artifact_id}/content")
def content(artifact_id: UUID, identity: Identity, services: Services):
    artifact = services.repository.artifact(identity.account_id, str(artifact_id))
    body = services.storage.get(artifact["object_key"], min(artifact["byte_size"], 16 * 1024 * 1024))
    if hashlib.sha256(body).hexdigest() != artifact["sha256"]:
        raise CoworkerError("artifact_invalid", "This download could not be verified. Please retry.", 503)
    return Response(body, media_type=artifact["content_type"], headers={
        "Content-Disposition": f'attachment; filename="{artifact["filename"]}"',
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })


def mount(app, container: Container):
    app.state.coworker = container
    app.include_router(router)
    app.include_router(preview_router)

    previous_validation_handler = app.exception_handlers.get(RequestValidationError)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        if not request.url.path.startswith("/api/v1/") and previous_validation_handler:
            return await previous_validation_handler(request, error)
        # Pydantic errors can include the original document or non-JSON values.
        message = ("Check the full email addresses, required content, start/end times and IANA time zone. A time skipped or repeated by daylight saving needs a different time or an explicit UTC offset."
                   if request.url.path.startswith("/api/v1/actions") else "Check the required fields, language code, and file limits.")
        return JSONResponse({"error": {"code": "invalid_request", "message": message},
                             "fields": [list(item["loc"]) for item in error.errors()]}, status_code=422)

    @app.exception_handler(CoworkerError)
    async def coworker_error(_request, error):
        return JSONResponse({"error": {"code": error.code, "message": error.message}}, status_code=error.status_code,
                            headers={"Cache-Control": "no-store"})

    @app.middleware("http")
    async def private_responses(request, call_next):
        if request.url.path.startswith("/api/v1/") and request.method in {"POST", "PUT"} and not request.url.path.endswith("/content"):
            body = bytearray()
            try:
                async with asyncio.timeout(15):
                    async for chunk in request.stream():
                        if len(body) + len(chunk) > 256 * 1024:
                            return JSONResponse({"error": {"code": "request_too_large", "message": "This request is too large."}}, status_code=413)
                        body.extend(chunk)
                request._body = bytes(body)
            except TimeoutError:
                return JSONResponse({"error": {"code": "request_timeout", "message": "The request timed out."}}, status_code=408)
        if not request.url.path.startswith("/api/v1/") and request.headers.get("authorization", "").lower().startswith("bearer "):
            return JSONResponse({"error": {"code": "account_route_required", "message": "Account sessions are accepted only by the workspace API."}}, status_code=400)
        try:
            response = await call_next(request)
        except Exception as error:
            if not request.url.path.startswith("/api/v1/"):
                raise
            logging.getLogger("shuddho.coworker").error("Workspace request unavailable error_type=%s", type(error).__name__)
            return JSONResponse({"error": {"code": "workspace_unavailable", "message": "Your workspace is temporarily unavailable. Please try again."}},
                                status_code=503, headers={"Cache-Control": "no-store"})
        if request.url.path.startswith("/api/v1/"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    previous_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        try:
            async with previous_lifespan(application) as state:
                yield state
        finally:
            container.repository.sessions.kw["bind"].dispose()

    app.router.lifespan_context = lifespan
