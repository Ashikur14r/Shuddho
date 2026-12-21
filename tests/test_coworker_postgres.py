"""Concurrency guarantees must run against PostgreSQL, not SQLite."""
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Event, get_ident
from uuid import uuid4

import pytest

pytest.importorskip("sqlalchemy")
pytestmark = [pytest.mark.coworker_integration, pytest.mark.skipif(not os.getenv("SHUDDHO_TEST_POSTGRES_URL"), reason="Dedicated PostgreSQL test database required")]

from sqlalchemy import event, func, inspect, select, text
from services.coworker.auth import Principal
from services.coworker.config import Settings
from services.coworker.connector_reads import ConnectorReadRepository
from services.coworker.connector_registry import connector_read_capability
from services.coworker.database import session_factory
from services.coworker.errors import CoworkerError
from services.coworker.migrate import upgrade
from services.coworker.models import (
    Account,
    Connection,
    ConnectorCursor,
    ConnectorEvent,
    ConnectorReadGrant,
    ConnectorSnapshot,
    ConnectorSubscription,
    Project,
    SandboxExecution,
    SandboxSession,
    utcnow,
)
from services.coworker.permission_gateway import PermissionGateway
from services.coworker.repository import Repository
from services.coworker.schemas import TaskCreate


@pytest.fixture
def repository():
    url = os.environ["SHUDDHO_TEST_POSTGRES_URL"]
    settings = Settings(database_url=url, auth_issuer="https://identity.example.test/auth/v1", environment="development", storage_backend="local")
    upgrade(url)
    repo = Repository(session_factory(url), settings)
    yield repo
    repo.sessions.kw["bind"].dispose()


def owner(repo):
    return repo.ensure_account(Principal(repo.settings.auth_issuer, str(uuid4()), 9999999999))["account_id"]


def test_migrations_use_private_schema_and_repeat_safely(repository):
    upgrade(repository.settings.database_url)
    with repository.sessions() as db:
        assert db.scalar(text("SELECT current_schema()")) == "shuddho_coworker"
        assert db.scalar(text("SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_name LIKE 'cw_%'")) == 0
        tables = set(inspect(db.bind).get_table_names(schema="shuddho_coworker"))
        assert "cw_tasks" in tables
        assert {"cw_conversations", "cw_conversation_messages"} <= tables
        assert "cw_agent_code_reviews" in tables
        sandbox_columns = {
            column["name"] for column in inspect(db.bind).get_columns(
                "cw_sandbox_executions", schema="shuddho_coworker",
            )
        }
        assert "agent_code_proposal_id" in sandbox_columns
        indexes = {
            idx["name"]: idx for idx in inspect(db.bind).get_indexes(
                "cw_sandbox_executions", schema="shuddho_coworker",
            )
        }
        assert indexes["ix_cw_sandbox_executions_agent_code_proposal_id"]["unique"] is True
        assert {
            "cw_transactions",
            "cw_transaction_revisions",
            "cw_transaction_events",
            "cw_transaction_execution_links",
            "cw_transaction_terms",
            "cw_transaction_reconciliation_evidence",
            "cw_restaurant_reservation_intents",
            "cw_travel_quote_intents",
            "cw_travel_quote_verifications",
            "cw_shopping_cart_intents",
            "cw_shopping_cart_verifications",
            "cw_shopping_checkout_bindings",
            "cw_travel_booking_bindings",
        } <= tables
        columns = {
            column["name"]
            for column in inspect(db.bind).get_columns(
                "cw_transactions",
                schema="shuddho_coworker",
            )
        }
        assert "current_terms_revision" in columns
        link_columns = {
            column["name"]
            for column in inspect(db.bind).get_columns(
                "cw_transaction_execution_links",
                schema="shuddho_coworker",
            )
        }
        assert {
            "terms_revision",
            "terms_sha256",
            "preview_hash",
            "provider",
            "action_kind",
        } <= link_columns


def test_connected_snapshot_read_serializes_with_grant_revocation(
    repository, monkeypatch
):
    owner_id = owner(repository)
    settings = replace(repository.settings, connector_reads_enabled=True)
    permissions = PermissionGateway(repository.sessions, settings)
    reads = ConnectorReadRepository(repository.sessions, settings, permissions)
    spec = connector_read_capability("google", "email_read")
    connection_id = str(uuid4())
    grant_id = str(uuid4())
    now = utcnow()

    with repository.sessions.begin() as db:
        db.add(Connection(
            id=connection_id,
            owner_id=owner_id,
            provider="google",
            capability="email_read",
            subject="postgres-read-subject",
            email="postgres-read@example.test",
            scopes=list(spec.required_scopes),
            token_ciphertext="sealed-test-credential",
            active=True,
        ))
        # This test seeds a deliberately minimal graph without ORM relationships.
        # Flush each parent before adding its FK-dependent child so correctness
        # does not rely on incidental SQLAlchemy unit-of-work ordering.
        db.flush()
        db.add(ConnectorReadGrant(
            id=grant_id,
            owner_id=owner_id,
            connection_id=connection_id,
            idempotency_key="postgres-read-" + grant_id,
            fingerprint="a" * 64,
            provider="google",
            capability="email_read",
            operation=spec.operation,
            contract_version=spec.version,
            audience=spec.audience,
            required_scopes=list(spec.required_scopes),
            purpose="agent_context",
            destination="planner_context",
            state="active",
            expires_at=now + timedelta(hours=1),
        ))
        db.flush()
        db.add(ConnectorCursor(
            grant_id=grant_id,
            owner_id=owner_id,
            connection_id=connection_id,
            provider="google",
            capability="email_read",
            cursor="cursor-1",
            generation=1,
            state="active",
        ))
        db.add(ConnectorSnapshot(
            id=str(uuid4()),
            owner_id=owner_id,
            grant_id=grant_id,
            connection_id=connection_id,
            provider="google",
            capability="email_read",
            provider_resource_id="message-1",
            provider_version="1",
            content_sha256="b" * 64,
            payload={"subject": "private snapshot"},
            state="active",
        ))

    authorization_held = Event()
    release_snapshot_read = Event()
    revoke_started = Event()
    revoke_lock_attempted = Event()
    revoke_thread_id = []
    original_validate = permissions.validate_read_grant_in_session
    original_revoke = reads.revoke
    engine = repository.sessions.kw["bind"]

    def pause_after_validation(db, current_owner, current_grant, *, audience):
        result = original_validate(
            db, current_owner, current_grant, audience=audience
        )
        authorization_held.set()
        if not release_snapshot_read.wait(timeout=10):
            raise AssertionError("test did not release the protected snapshot read")
        return result

    def observed_revoke(current_owner, current_grant):
        revoke_thread_id.append(get_ident())
        revoke_started.set()
        return original_revoke(current_owner, current_grant)

    def observe_revoke_lock(
        _connection, _cursor, statement, _parameters, _context, _executemany
    ):
        if (
            revoke_thread_id
            and get_ident() == revoke_thread_id[0]
            and "cw_connector_read_grants" in statement
            and "FOR UPDATE" in statement.upper()
        ):
            revoke_lock_attempted.set()

    monkeypatch.setattr(
        permissions, "validate_read_grant_in_session", pause_after_validation
    )
    monkeypatch.setattr(reads, "revoke", observed_revoke)
    event.listen(engine, "before_cursor_execute", observe_revoke_lock)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            read_future = pool.submit(reads.snapshots, owner_id, grant_id)
            try:
                assert authorization_held.wait(timeout=5)
                revoke_future = pool.submit(reads.revoke, owner_id, grant_id)
                assert revoke_started.wait(timeout=5)
                assert revoke_lock_attempted.wait(timeout=5)
                # Revoke must wait on the grant lock held by the snapshot transaction.
                with pytest.raises(TimeoutError):
                    revoke_future.result(timeout=0.2)
            finally:
                release_snapshot_read.set()
            snapshots = read_future.result(timeout=5)
            revoked = revoke_future.result(timeout=5)
    finally:
        release_snapshot_read.set()
        event.remove(engine, "before_cursor_execute", observe_revoke_lock)

    assert snapshots[0]["payload"] == {"subject": "private snapshot"}
    assert revoked["state"] == "revoked"
    with repository.sessions() as db:
        persisted = db.get(ConnectorReadGrant, grant_id)
        assert persisted is not None
        assert persisted.state == "revoked"


def test_simultaneous_retries_share_one_task_and_usage_record(repository):
    identity = owner(repository)
    request = TaskCreate(instruction="Create report", notes="12 reviews completed.")
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: repository.create_task(identity, request, "same-key"), range(6)))
    assert len({task["id"] for task, _created in results}) == 1
    assert sum(created for _task, created in results) == 1


def test_active_task_limit_is_atomic(repository):
    repository.settings = replace(repository.settings, max_active_tasks=1)
    identity = owner(repository)
    def submit(_index):
        try:
            return repository.create_task(identity, TaskCreate(instruction="Create report", notes="Source"), str(uuid4()))[0]["state"]
        except CoworkerError as error:
            return error.code
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(submit, range(6)))
    assert results.count("queued") == 1
    assert results.count("active_task_limit") == 5


def test_daily_token_reservation_and_settlement_are_atomic(repository):
    repository.settings = replace(repository.settings, daily_token_budget=10000)
    identity = owner(repository)
    tasks = [repository.create_task(identity, TaskCreate(instruction="Create report", notes="Source"), str(uuid4()))[0] for _ in range(2)]
    def reserve(task):
        try:
            return task["id"], repository.reserve_model(task["id"], 6000)
        except CoworkerError as error:
            return task["id"], error.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        values = list(pool.map(reserve, tasks))
    assert sorted(str(result) for _, result in values) == ["1", "daily_limit"]
    task_id = next(task_id for task_id, value in values if value == 1)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: repository.settle_model(task_id, 1, 100, 10, "completed"), range(4)))
    with repository.sessions() as db:
        assert db.scalar(text("SELECT allocated_tokens FROM cw_daily_usage WHERE owner_id=:owner"), {"owner": identity}) == 100


def test_paid_search_reservation_is_atomic_under_duplicate_delivery(repository):
    repository.settings = replace(repository.settings, research_services_enabled=True)
    task = repository.create_task(owner(repository), TaskCreate(skill_id="research", instruction="Compare the evidence",
                                                                research={"query": "public project update"}), str(uuid4()))[0]
    def reserve(_index):
        try:
            repository.reserve_search(task["id"])
            return "reserved"
        except CoworkerError as error:
            return error.code
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(reserve, range(6)))
    assert results.count("reserved") == 1 and results.count("search_outcome_unknown") == 5


def action_repository(repository):
    import base64
    from services.coworker.action_repository import ActionRepository
    settings = replace(repository.settings, actions_enabled=True,
                       connector_encryption_key=base64.urlsafe_b64encode(b"\x22" * 32).decode())
    return ActionRepository(repository.sessions, settings)


def test_simultaneous_action_previews_approvals_and_execution_claims(repository):
    from action_samples import connected, action_request
    actions, identity = action_repository(repository), owner(repository)
    connection = connected(actions, identity)
    request = action_request(connection)

    # PostgreSQL renders stored instants in the reader's session timezone.
    @event.listens_for(repository.sessions.kw["bind"], "begin")
    def use_dhaka_timezone(connection):
        connection.exec_driver_sql("SET LOCAL TIME ZONE 'Asia/Dhaka'")

    with ThreadPoolExecutor(max_workers=6) as pool:
        previews = list(pool.map(lambda _: actions.prepare(identity, request, "same-action-key"), range(6)))
    assert len({p["id"] for p in previews}) == 1
    value = previews[0]
    assert all(p == value for p in previews)
    with ThreadPoolExecutor(max_workers=6) as pool:
        approvals = list(pool.map(lambda _: actions.approve(identity, value["id"], value["preview_hash"]), range(6)))
    assert len({p["approved_at"] for p in approvals}) == 1
    assert all(p == approvals[0] for p in approvals)
    with ThreadPoolExecutor(max_workers=6) as pool:
        claims = list(pool.map(lambda _: actions.claim_execution(value["id"]), range(6)))
    assert sum(claim is not None for claim in claims) == 1
    actions.finish(value["id"], "failed", error_code="simulated_rejection")
    finished = actions.get(identity, value["id"])
    assert finished["finished_at"] and finished["audit"]
    event.remove(repository.sessions.kw["bind"], "begin", use_dhaka_timezone)

    @event.listens_for(repository.sessions.kw["bind"], "begin")
    def use_utc_timezone(connection):
        connection.exec_driver_sql("SET LOCAL TIME ZONE 'UTC'")

    assert actions.get(identity, value["id"]) == finished
    assert actions.claim_execution(value["id"]) is None


def test_daily_action_approval_limit_is_atomic(repository):
    from action_samples import connected, action_request
    actions, identity = action_repository(repository), owner(repository)
    actions.settings = replace(actions.settings, max_daily_actions=1)
    connection = connected(actions, identity)
    values = [actions.prepare(identity, action_request(connection), str(uuid4())) for _ in range(6)]
    def approve(value):
        try:
            return actions.approve(identity, value["id"], value["preview_hash"])["state"]
        except CoworkerError as error:
            return error.code
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(approve, values))
    assert results.count("queued") == 1 and results.count("action_limit") == 5



def test_structured_memory_limit_is_atomic(repository):
    from services.coworker.memory_repository import MemoryRepository
    from services.coworker.memory_schemas import MemoryFactCreate
    settings = replace(repository.settings, agent_memory_enabled=True, max_memory_facts=1)
    memory = MemoryRepository(repository.sessions, settings)
    identity = owner(repository)

    def create(index):
        try:
            return memory.create(identity, MemoryFactCreate(
                namespace="preferences",
                key=f"preference-{index}",
                value=f"value-{index}",
                language="en",
            ))["key"]
        except CoworkerError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(create, range(6)))
    assert sum(value.startswith("preference-") for value in results) == 1
    assert results.count("memory_limit") == 5



def test_agent_planner_call_limit_and_daily_budget_are_atomic(repository):
    from services.coworker.agent_repository import AgentRepository
    from services.coworker.agent_schemas import AgentRunCreate
    settings = replace(repository.settings, agent_runtime_enabled=True,
                       max_agent_planner_calls=1, agent_planner_token_budget=1000,
                       daily_token_budget=5000)
    agent = AgentRepository(repository.sessions, settings)
    identity = owner(repository)
    run, _ = agent.create(identity, AgentRunCreate(
        goal="Prepare a professional update.", output_language="en"
    ), "planner-race")

    def reserve(_index):
        try:
            return agent.reserve_planner(run["id"], 1000)["call"]
        except CoworkerError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(reserve, range(6)))
    assert results.count(1) == 1
    assert results.count("planner_call_limit") == 5
    agent.release_planner_capacity(run["id"], 1)
    with repository.sessions() as db:
        allocated = db.scalar(text(
            "SELECT allocated_tokens FROM cw_daily_usage WHERE owner_id=:owner"
        ), {"owner": identity})
        assert allocated == 1000


def test_provider_global_capacity_is_atomic_across_workspaces(repository):
    settings = replace(
        repository.settings,
        daily_token_budget=500000,
        task_token_budget=100000,
        provider_max_concurrent_calls=1,
        provider_max_concurrent_per_workspace=1,
        provider_max_reserved_tokens=200000,
        provider_max_reserved_tokens_per_workspace=100000,
    )
    repository.settings = settings
    owners = [owner(repository), owner(repository)]
    tasks = [
        repository.create_task(
            identity,
            TaskCreate(instruction="Create report", notes="Source"),
            str(uuid4()),
        )[0]
        for identity in owners
    ]

    def reserve(task):
        try:
            return task["id"], repository.reserve_model(task["id"], 10000)
        except CoworkerError as error:
            return task["id"], error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, tasks))

    assert sum(value == 1 for _task_id, value in results) == 1
    assert sum(value == "provider_capacity_busy" for _task_id, value in results) == 1

    admitted = next(task_id for task_id, value in results if value == 1)
    blocked = next(task_id for task_id, value in results if value == "provider_capacity_busy")
    repository.settle_model(admitted, 1, 100, 10, "completed")
    assert repository.reserve_model(blocked, 10000) == 1
    repository.settle_model(blocked, 1, 100, 10, "completed")


def test_provider_workspace_fair_share_is_atomic(repository):
    repository.settings = replace(
        repository.settings,
        daily_token_budget=500000,
        task_token_budget=100000,
        provider_max_concurrent_calls=4,
        provider_max_concurrent_per_workspace=1,
        provider_max_reserved_tokens=400000,
        provider_max_reserved_tokens_per_workspace=100000,
    )
    identity = owner(repository)
    tasks = [
        repository.create_task(
            identity,
            TaskCreate(instruction="Create report", notes="Source"),
            str(uuid4()),
        )[0]
        for _ in range(2)
    ]

    def reserve(task):
        try:
            return repository.reserve_model(task["id"], 10000)
        except CoworkerError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, tasks))

    assert results.count(1) == 1
    assert results.count("workspace_provider_busy") == 1
    admitted = next(task for task in tasks if repository.get_task(identity, task["id"])["usage"]["model_attempts"] == 1)
    repository.settle_model(admitted["id"], 1, 100, 10, "completed")


def test_expired_provider_lease_releases_shared_capacity(repository):
    repository.settings = replace(
        repository.settings,
        daily_token_budget=500000,
        task_token_budget=100000,
        provider_max_concurrent_calls=1,
        provider_max_concurrent_per_workspace=1,
        provider_max_reserved_tokens=200000,
        provider_max_reserved_tokens_per_workspace=100000,
    )
    first_owner, second_owner = owner(repository), owner(repository)
    first = repository.create_task(
        first_owner, TaskCreate(instruction="Create report", notes="Source"), str(uuid4())
    )[0]
    second = repository.create_task(
        second_owner, TaskCreate(instruction="Create report", notes="Source"), str(uuid4())
    )[0]
    assert repository.reserve_model(first["id"], 10000) == 1

    with repository.sessions.begin() as db:
        db.execute(text(
            "UPDATE cw_provider_leases SET expires_at = now() - interval '1 second'"
        ))

    assert repository.reserve_model(second["id"], 10000) == 1
    repository.settle_model(second["id"], 1, 100, 10, "completed")


def test_planner_and_draft_share_one_provider_capacity_pool(repository):
    from services.coworker.agent_repository import AgentRepository
    from services.coworker.agent_schemas import AgentRunCreate

    settings = replace(
        repository.settings,
        agent_runtime_enabled=True,
        intelligent_planner_enabled=True,
        max_agent_planner_calls=2,
        agent_planner_token_budget=20000,
        daily_token_budget=500000,
        task_token_budget=100000,
        provider_max_concurrent_calls=1,
        provider_max_concurrent_per_workspace=1,
        provider_max_reserved_tokens=200000,
        provider_max_reserved_tokens_per_workspace=100000,
    )
    repository.settings = settings
    agent = AgentRepository(repository.sessions, settings)
    planner_owner = owner(repository)
    task_owner = owner(repository)
    run, _ = agent.create(
        planner_owner,
        AgentRunCreate(goal="Prepare a professional update.", output_language="en"),
        "shared-provider-pool",
    )
    task = repository.create_task(
        task_owner,
        TaskCreate(instruction="Create report", notes="Source"),
        str(uuid4()),
    )[0]

    reservation = agent.reserve_planner(run["id"], 10000)
    with pytest.raises(CoworkerError) as blocked:
        repository.reserve_model(task["id"], 10000)
    assert blocked.value.code == "provider_capacity_busy"

    agent.release_planner_capacity(run["id"], reservation["call"])
    assert repository.reserve_model(task["id"], 10000) == 1
    repository.settle_model(task["id"], 1, 100, 10, "completed")


def test_global_provider_daily_budget_is_atomic_across_workspaces(repository):
    with repository.sessions() as db:
        baseline = db.scalar(text(
            "SELECT COALESCE(allocated_tokens, 0) FROM cw_provider_daily_usage WHERE day = to_char(now() at time zone 'utc', 'YYYY-MM-DD')"
        )) or 0
    repository.settings = replace(
        repository.settings,
        daily_token_budget=500000,
        task_token_budget=100000,
        provider_max_concurrent_calls=4,
        provider_max_concurrent_per_workspace=2,
        provider_max_reserved_tokens=400000,
        provider_max_reserved_tokens_per_workspace=200000,
        provider_daily_token_budget=int(baseline) + 15000,
    )
    identities = [owner(repository), owner(repository)]
    tasks = [
        repository.create_task(
            identity,
            TaskCreate(instruction="Create report", notes="Source"),
            str(uuid4()),
        )[0]
        for identity in identities
    ]

    def reserve(task):
        try:
            return task["id"], repository.reserve_model(task["id"], 10000)
        except CoworkerError as error:
            return task["id"], error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, tasks))

    assert sum(value == 1 for _task_id, value in results) == 1
    assert sum(value == "provider_daily_budget" for _task_id, value in results) == 1
    admitted = next(task_id for task_id, value in results if value == 1)
    repository.settle_model(admitted, 1, 100, 10, "completed")


def test_known_usage_reduces_global_daily_reservation(repository):
    with repository.sessions() as db:
        baseline = db.scalar(text(
            "SELECT COALESCE(allocated_tokens, 0) FROM cw_provider_daily_usage WHERE day = to_char(now() at time zone 'utc', 'YYYY-MM-DD')"
        )) or 0
    repository.settings = replace(
        repository.settings,
        daily_token_budget=500000,
        task_token_budget=100000,
        provider_daily_token_budget=int(baseline) + 50000,
    )
    identity = owner(repository)
    task = repository.create_task(
        identity,
        TaskCreate(instruction="Create report", notes="Source"),
        str(uuid4()),
    )[0]
    repository.reserve_model(task["id"], 10000)
    repository.settle_model(task["id"], 1, 250, 10, "completed")
    with repository.sessions() as db:
        total = db.scalar(text(
            "SELECT allocated_tokens FROM cw_provider_daily_usage WHERE day = to_char(now() at time zone 'utc', 'YYYY-MM-DD')"
        ))
    assert total == int(baseline) + 250


def test_browser_push_active_device_limit_is_atomic(repository):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from services.coworker.notification_repository import NotificationRepository
    from services.coworker.notification_schemas import BrowserPushSubscriptionUpsert
    from services.coworker.web_push import b64url_encode

    settings = replace(
        repository.settings,
        agent_runtime_enabled=True,
        personal_goals_enabled=True,
        automations_enabled=True,
        browser_push_enabled=True,
        max_browser_push_subscriptions=2,
        web_push_vapid_private_key=b64url_encode((1).to_bytes(32, "big")),
        web_push_vapid_subject="mailto:ops@example.test",
        web_push_encryption_key=b64url_encode(b"p" * 32),
    )
    identity = owner(repository)
    notifications = NotificationRepository(repository.sessions, settings)
    ua = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    p256dh = b64url_encode(ua)
    auth = b64url_encode(b"a" * 16)

    def register(index):
        try:
            notifications.register_browser_push_subscription(
                identity,
                BrowserPushSubscriptionUpsert(
                    endpoint=f"https://fcm.googleapis.com/fcm/send/postgres-{index}",
                    p256dh=p256dh,
                    auth=auth,
                    expiration_time=None,
                ),
            )
            return "active"
        except CoworkerError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(register, range(6)))

    assert results.count("active") == 2
    assert results.count("browser_push_subscription_limit") == 4
    with repository.sessions() as db:
        assert db.scalar(text(
            "SELECT count(*) FROM cw_browser_push_subscriptions WHERE owner_id=:owner AND active"
        ), {"owner": identity}) == 2


def test_concurrent_conversation_creation_and_message_replay_accept_once(repository):
    from threading import Barrier
    from services.coworker.conversation_repository import ConversationRepository
    from services.coworker.conversation_schemas import ConversationCreate, MessageCreate
    repo = ConversationRepository(repository.sessions, replace(repository.settings, conversations_enabled=True))
    identity = owner(repository)
    barrier = Barrier(6)
    def create(_):
        barrier.wait(timeout=10)
        return repo.create(identity, ConversationCreate(title="Project"), "conversation-race-key")
    with ThreadPoolExecutor(max_workers=6) as pool:
        created = list(pool.map(create, range(6)))
    assert len({item[0]["id"] for item in created}) == 1
    assert sum(item[1] for item in created) == 1
    conversation_id = created[0][0]["id"]
    barrier = Barrier(6)
    def append(_):
        barrier.wait(timeout=10)
        return repo.append_message(identity, conversation_id, MessageCreate(text="Create a report", client_request_key="message-race-key"))
    with ThreadPoolExecutor(max_workers=6) as pool:
        messages = list(pool.map(append, range(6)))
    assert len({item[0]["id"] for item in messages}) == 1
    assert sum(item[1] for item in messages) == 1
    assert repo.get(identity, conversation_id)["message_sequence"] == 1


def test_concurrent_independent_conversation_messages_preserve_sequence(repository):
    from services.coworker.conversation_repository import ConversationRepository
    from services.coworker.conversation_schemas import ConversationCreate, MessageCreate
    repo = ConversationRepository(repository.sessions, replace(repository.settings, conversations_enabled=True))
    identity = owner(repository)
    conversation, _ = repo.create(identity, ConversationCreate(title="Project"), "conversation-sequence")
    with ThreadPoolExecutor(max_workers=6) as pool:
        messages = list(pool.map(lambda index: repo.append_message(identity, conversation["id"], MessageCreate(text=f"Message {index}", client_request_key=f"message-independent-{index}")), range(6)))
    assert sorted(item[0]["sequence"] for item in messages) == [1, 2, 3, 4, 5, 6]
    assert all(item[1] for item in messages)


def test_conversation_mutations_wait_for_account_lock_before_child_lock(repository):
    from threading import Event
    from sqlalchemy import event, select
    from services.coworker.models import Account
    from services.coworker.conversation_repository import ConversationRepository
    from services.coworker.conversation_schemas import ConversationCreate, MessageCreate
    repo = ConversationRepository(repository.sessions, replace(repository.settings, conversations_enabled=True))
    identity = owner(repository)
    engine = repository.sessions.kw["bind"]
    for operation in ("append", "delete"):
        conversation, _ = repo.create(identity, ConversationCreate(title="Project"), "conversation-lock-" + operation)
        attempted = Event()
        observed = []
        def before_cursor(_conn, _cursor, statement, _params, _context, _many):
            if "FOR UPDATE" in statement and not observed:
                observed.append("account" if "cw_accounts" in statement else "child")
                attempted.set()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with repository.sessions.begin() as db:
                # Match erasure's first lock. The other request must wait here
                # without holding a conversation lock that erasure needs next.
                db.scalar(select(Account).where(Account.id == identity).with_for_update())
                event.listen(engine, "before_cursor_execute", before_cursor)
                try:
                    if operation == "append":
                        future = pool.submit(repo.append_message, identity, conversation["id"], MessageCreate(text="Message", client_request_key="message-lock-key"))
                    else:
                        future = pool.submit(repo.delete, identity, conversation["id"])
                    assert attempted.wait(10)
                finally:
                    event.remove(engine, "before_cursor_execute", before_cursor)
            # Release account before checking/awaiting, so a regression never
            # leaves the pool blocked during cleanup.
            result = future.result(timeout=10)
            assert result is not None
            assert observed == ["account"]


def test_concurrent_conversation_dispatch_is_one_agent_run_and_one_outbox(repository):
    """PostgreSQL owner lock serializes repeated admission of one reviewed message."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from sqlalchemy import select
    from services.coworker.agent_repository import AgentRepository
    from services.coworker.conversation_dispatch import ConversationDispatchService
    from services.coworker.conversation_repository import ConversationRepository
    from services.coworker.conversation_schemas import ConversationCreate, MessageCreate
    from services.coworker.models import AgentOutbox, AgentRun
    settings = replace(repository.settings, conversations_enabled=True, agent_runtime_enabled=True, work_services_enabled=True)
    agent = AgentRepository(repository.sessions, settings)
    conversations = ConversationRepository(repository.sessions, settings)
    dispatch = ConversationDispatchService(repository.sessions, settings, agent)
    identity = owner(repository)
    conversation, _ = conversations.create(identity, ConversationCreate(title="Report"), "postgres-cw06-conversation")
    message, _ = conversations.append_message(
        identity, conversation["id"],
        MessageCreate(text="Create a detailed report about quarterly sales", client_request_key="postgres-cw06-message"),
    )
    gate = Barrier(6)
    def launch(_):
        gate.wait(timeout=10)
        return dispatch.dispatch(identity, conversation["id"], message["id"], expected_sequence=1)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(launch, range(6)))
    ids = [item[0]["run_id"] for item in results]
    assert len(set(ids)) == 1
    assert sum(item[1] for item in results) == 1
    with repository.sessions() as db:
        assert db.scalar(select(AgentRun.id).where(AgentRun.owner_id == identity)) == ids[0]
        assert db.get(AgentOutbox, ids[0]) is not None


def test_agent_browser_cancel_and_worker_control_are_serialized_on_postgres(repository):
    """Cancellation and worker polls share session-first row locking, not deadlocks."""
    import base64
    from threading import Barrier
    from services.coworker.agent_repository import AgentRepository
    from services.coworker.agent_schemas import AgentRunCreate
    from services.coworker.browser import BrowserRepository
    from services.coworker.browser_schemas import BrowserSessionCreate

    settings = replace(
        repository.settings,
        actions_enabled=True,
        # Browser use requires the existing connector trust boundary, which
        # in turn requires a syntactically valid development OAuth config.
        # These values are inert test fixtures, never usable provider secrets.
        google_client_id="simulated-client-id",
        google_client_secret="simulated-client-secret",
        google_redirect_uri="http://127.0.0.1:5173/oauth/google/callback",
        connector_encryption_key=base64.urlsafe_b64encode(b"1" * 32).decode(),
        connector_trust_boundary_enabled=True,
        agent_runtime_enabled=True,
        intelligent_planner_enabled=True,
        agent_runtime_v3_enabled=True,
        browser_enabled=True,
        agent_browser_read_enabled=True,
        browser_worker_token="postgres-browser-worker-token-0123456789abcdef",
    )
    settings.validate()
    identity = owner(repository)
    agent = AgentRepository(repository.sessions, settings)
    browser = BrowserRepository(repository.sessions, settings)
    run, _ = agent.create(
        identity, AgentRunCreate(goal="Read https://example.com/article"), str(uuid4()),
    )
    ordinal = agent.append_v3_step(
        identity, run["id"], "browser.read", "Read the user's exact URL",
    )
    agent.begin_invocation(run["id"], ordinal)
    session, _ = browser.create(
        identity, BrowserSessionCreate(purpose="research", start_url="https://example.com/article"),
        f"agent:{run['id']}:{ordinal}", agent_origin=True,
    )
    agent.link_invocation_resource(run["id"], ordinal, "browser_session", session["id"])
    command = browser.prepare_agent_read(identity, session["id"], "https://example.com/article")
    assert [item["id"] for item in browser.claim_commands("postgres-worker")] == [command["id"]]

    ready = Barrier(2)
    def cancel():
        ready.wait(timeout=10)
        return agent.cancel(identity, run["id"])
    def poll():
        ready.wait(timeout=10)
        return browser.worker_control("postgres-worker", command["id"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        cancelled = pool.submit(cancel)
        control = pool.submit(poll)
        result_cancel = cancelled.result(timeout=20)
        result_control = control.result(timeout=20)
    assert result_cancel["state"] == "cancelled"
    assert result_control["action"] in {"continue", "stop"}
    assert browser.get(identity, session["id"])["state"] == "cancelled"
    assert browser.list_commands(identity, session["id"])[0]["state"] == "cancelled"
    assert browser.worker_control("postgres-worker", command["id"])["action"] == "stop"


def test_agent_browser_receipt_and_revocation_share_session_first_locks_on_postgres(repository):
    """One concurrent winner: browser receipt commits OR revocation, never a deadlock."""
    import base64
    from threading import Barrier
    from services.coworker.agent_repository import AgentRepository
    from services.coworker.agent_schemas import AgentRunCreate
    from services.coworker.browser import BrowserRepository
    from services.coworker.browser_schemas import BrowserSessionCreate

    settings = replace(
        repository.settings,
        actions_enabled=True,
        google_client_id="simulated-client-id",
        google_client_secret="simulated-client-secret",
        google_redirect_uri="http://127.0.0.1:5173/oauth/google/callback",
        connector_encryption_key=base64.urlsafe_b64encode(b"1" * 32).decode(),
        connector_trust_boundary_enabled=True,
        agent_runtime_enabled=True,
        intelligent_planner_enabled=True,
        agent_runtime_v3_enabled=True,
        browser_enabled=True,
        agent_browser_read_enabled=True,
        browser_worker_token="postgres-browser-worker-token-0123456789abcdef",
    )
    settings.validate()
    identity = owner(repository)
    agent = AgentRepository(repository.sessions, settings)
    browser = BrowserRepository(repository.sessions, settings)
    run, _ = agent.create(
        identity, AgentRunCreate(goal="Read https://example.com/article"), str(uuid4()),
    )
    ordinal = agent.append_v3_step(
        identity, run["id"], "browser.read", "Read the exact user URL",
    )
    agent.begin_invocation(run["id"], ordinal)
    session, _ = browser.create(
        identity, BrowserSessionCreate(purpose="research", start_url="https://example.com/article"),
        f"agent:{run['id']}:{ordinal}", agent_origin=True,
    )
    agent.link_invocation_resource(run["id"], ordinal, "browser_session", session["id"])
    command = browser.prepare_agent_read(identity, session["id"], "https://example.com/article")
    assert [item["id"] for item in browser.claim_commands("pg-receipt-worker")] == [command["id"]]
    completed = browser.complete_command("pg-receipt-worker", command["id"], {
        "final_url": "https://example.com/article", "title": "Read-only source",
        "redirect_chain": [], "resolved_ips": {"example.com": ["93.184.216.34"]},
        "submission_performed": False,
    })
    assert completed["state"] == "succeeded"

    ready = Barrier(2)
    def settle():
        ready.wait(timeout=10)
        try:
            agent.finish_invocation(
                run["id"], ordinal, "browser_command", command["id"],
                {"observation_scope": "metadata_only", "observation_trust": "untrusted"},
            )
            return "verified"
        except CoworkerError as error:
            return error.code
    def revoke():
        ready.wait(timeout=10)
        return browser.cancel(identity, session["id"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        settled = pool.submit(settle)
        revoked = pool.submit(revoke)
        result = settled.result(timeout=20)
        revoked_result = revoked.result(timeout=20)
    final_state = browser.get(identity, session["id"])["state"]
    assert final_state == revoked_result["state"]
    if result == "verified":
        assert final_state == "completed"
        receipts = agent.verified_observations(identity, run["id"])
        assert len(receipts) == 1
        assert receipts[0]["tool"] == "browser.read"
    else:
        assert result == "browser_session_closed"
        assert final_state == "cancelled"
        assert agent.verified_observations(identity, run["id"]) == []
    assert len(browser.list_commands(identity, session["id"])) == 1


def test_agent_browser_receipt_sql_locks_session_before_command_on_postgres(repository):
    """Inspect real PostgreSQL SELECT FOR UPDATE order; prevent the previous P1 inversion."""
    import base64
    import re
    from sqlalchemy import event
    from services.coworker.agent_repository import AgentRepository
    from services.coworker.agent_schemas import AgentRunCreate
    from services.coworker.browser import BrowserRepository
    from services.coworker.browser_schemas import BrowserSessionCreate

    settings = replace(
        repository.settings,
        actions_enabled=True,
        google_client_id="simulated-client-id",
        google_client_secret="simulated-client-secret",
        google_redirect_uri="http://127.0.0.1:5173/oauth/google/callback",
        connector_encryption_key=base64.urlsafe_b64encode(b"1" * 32).decode(),
        connector_trust_boundary_enabled=True,
        agent_runtime_enabled=True,
        intelligent_planner_enabled=True,
        agent_runtime_v3_enabled=True,
        browser_enabled=True,
        agent_browser_read_enabled=True,
        browser_worker_token="postgres-browser-worker-token-0123456789abcdef",
    )
    settings.validate()
    identity = owner(repository)
    agent = AgentRepository(repository.sessions, settings)
    browser = BrowserRepository(repository.sessions, settings)
    run, _ = agent.create(
        identity, AgentRunCreate(goal="Read https://example.com/article"), str(uuid4()),
    )
    ordinal = agent.append_v3_step(identity, run["id"], "browser.read", "Read source")
    agent.begin_invocation(run["id"], ordinal)
    session, _ = browser.create(
        identity, BrowserSessionCreate(purpose="research", start_url="https://example.com/article"),
        f"agent:{run['id']}:{ordinal}", agent_origin=True,
    )
    agent.link_invocation_resource(run["id"], ordinal, "browser_session", session["id"])
    cmd = browser.prepare_agent_read(identity, session["id"], "https://example.com/article")
    assert [item["id"] for item in browser.claim_commands("pg-order-worker")] == [cmd["id"]]
    assert browser.complete_command("pg-order-worker", cmd["id"], {
        "final_url": "https://example.com/article",
        "title": "Source title",
        "redirect_chain": [],
        "resolved_ips": {"example.com": ["93.184.216.34"]},
        "submission_performed": False,
    })["state"] == "succeeded"

    locks = []
    def on_execute(_connection, _cursor, statement, _parameters, _context, _many):
        sql = " ".join(statement.lower().split())
        if "for update" not in sql:
            return
        for kind in ("session", "command"):
            table = "cw_browser_sessions" if kind == "session" else "cw_browser_commands"
            if re.search(r"\bfrom\s+(?:[a-z0-9_]+\.)?" + table + r"\b", sql):
                locks.append(kind)
                break

    engine = repository.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", on_execute)
    try:
        agent.finish_invocation(
            run["id"], ordinal, "browser_command", cmd["id"],
            {"observation_scope": "metadata_only", "observation_trust": "untrusted"},
        )
    finally:
        event.remove(engine, "before_cursor_execute", on_execute)

    assert "session" in locks, locks
    assert "command" in locks, locks
    assert locks.index("session") < locks.index("command"), locks
    assert browser.get(identity, session["id"])["state"] == "completed"
    assert len(agent.verified_observations(identity, run["id"])) == 1


def test_postgres_agent_browser_expiry_between_capture_and_receipt_denies_stale_result(tmp_path):
    """Exercise the CW-09 final receipt/expiry race under actual PostgreSQL locks."""
    import asyncio

    from test_agent_browser_tool import enabled_agent_browser
    from test_coworker import account
    from services.coworker.agent_runtime import AgentRuntime
    from services.coworker.agent_schemas import AgentRunCreate
    from services.coworker.container import Container
    from services.coworker.models import BrowserCommand, BrowserSession, utcnow
    from datetime import timedelta

    url = os.environ["SHUDDHO_TEST_POSTGRES_URL"]
    settings = Settings(
        database_url=url, auth_issuer="https://identity.example.test/auth/v1",
        environment="development", storage_backend="local",
        local_storage_path=tmp_path / "objects",
    )
    upgrade(url)
    service = Container.create(settings)
    try:
        enabled_agent_browser(service)
        identity = account(service, "cw09-pg-expiry-" + str(uuid4()))
        run, _ = service.agent.create(
            identity, AgentRunCreate(goal="Read https://example.com/article"),
            "cw09-postgres-late-receipt-" + str(uuid4()),
        )
        ordinal = service.agent.append_v3_step(
            identity, run["id"], "browser.read", "Read exactly the owned public URL",
        )
        runtime = AgentRuntime(service, None)
        assert asyncio.run(runtime.execute_step(run["id"], ordinal)) == {"status": "executing"}
        session_id = service.agent.step_resource(run["id"], ordinal)["resource_id"]
        command = service.browser.claim_commands("cw09-pg-expiry-worker")[0]
        service.browser.complete_command("cw09-pg-expiry-worker", command["id"], {
            "final_url": "https://example.com/article",
            "title": "Already captured",
            "resolved_ips": {"example.com": ["93.184.216.34"]},
            "page_text": "Captured untrusted browser body",
        })
        assert service.browser.read_agent_capture(
            identity, session_id, command["id"],
        )["text"] == "Captured untrusted browser body"
        with service.repository.sessions.begin() as db:
            session = db.get(BrowserSession, session_id)
            session.expires_at = utcnow() - timedelta(seconds=1)
        with pytest.raises(CoworkerError) as denied:
            service.agent.finish_invocation(
                run["id"], ordinal, "browser_command", command["id"],
                {"observation_scope": "captured_text_excerpt", "observation_trust": "untrusted"},
            )
        assert denied.value.code == "browser_session_closed"
        assert service.agent.verified_observations(identity, run["id"]) == []
        assert service.browser.get(identity, session_id)["state"] == "expired"
        with service.repository.sessions() as db:
            persisted = db.get(BrowserCommand, command["id"])
            assert "agent_page_text_sealed" not in (persisted.result or {})
    finally:
        service.repository.sessions.kw["bind"].dispose()


def test_postgres_agent_source_artifact_commits_with_verified_browser_receipt(tmp_path):
    """A real PG Agent receipt points to precisely one owned private object."""
    import asyncio
    import hashlib

    from test_agent_browser_tool import enabled_agent_browser
    from test_coworker import account
    from services.coworker.agent_runtime import AgentRuntime
    from services.coworker.agent_schemas import AgentRunCreate
    from services.coworker.browser_sources import browser_source_identity
    from services.coworker.container import Container
    from services.coworker.models import Artifact, BrowserCommand

    url = os.environ["SHUDDHO_TEST_POSTGRES_URL"]
    settings = Settings(
        database_url=url, auth_issuer="https://identity.example.test/auth/v1",
        environment="development", storage_backend="local",
        local_storage_path=tmp_path / "source-objects",
    )
    upgrade(url)
    service = Container.create(settings)
    try:
        enabled_agent_browser(service)
        identity = account(service, "cw09-source-pg-" + str(uuid4()))
        other = account(service, "cw09-source-other-" + str(uuid4()))
        run, _ = service.agent.create(
            identity, AgentRunCreate(goal="Read https://example.com/article"),
            "cw09-source-artifact-" + str(uuid4()),
        )
        ordinal = service.agent.append_v3_step(
            identity, run["id"], "browser.read", "Read and retain the exact source",
        )
        runtime = AgentRuntime(service, None)
        assert asyncio.run(runtime.execute_step(run["id"], ordinal)) == {"status": "executing"}
        command = service.browser.claim_commands("source-pg-worker")[0]
        body = "বাংলা গবেষণা and an untrusted public page"
        service.browser.complete_command("source-pg-worker", command["id"], {
            "final_url": "https://example.com/article",
            "title": "Captured",
            "resolved_ips": {"example.com": ["93.184.216.34"]},
            "page_text": body,
        })
        assert asyncio.run(runtime.execute_step(run["id"], ordinal)) == {"status": "completed"}
        summaries = service.agent.verified_observations(identity, run["id"])
        assert len(summaries) == 1
        summary = summaries[0]["summary"]
        source_id, object_key, _ = browser_source_identity(identity, command["id"])
        assert summary["artifact_id"] == source_id
        assert summary["artifact_sha256"] == hashlib.sha256(body.encode("utf-8")).hexdigest()
        assert service.storage.get(object_key, 8192).decode("utf-8") == body
        assert service.repository.artifact(identity, source_id)["object_key"] == object_key
        with pytest.raises(CoworkerError) as denied:
            service.repository.artifact(other, source_id)
        assert denied.value.status_code == 404
        with service.repository.sessions() as db:
            artifact = db.get(Artifact, source_id)
            assert artifact is not None and artifact.artifact_class == "browser_source"
            assert "agent_page_text_sealed" not in db.get(BrowserCommand, command["id"]).result
        assert asyncio.run(runtime.execute_step(run["id"], ordinal)) == {"status": "completed"}
        with service.repository.sessions() as db:
            assert db.get(Artifact, source_id).sha256 == summary["artifact_sha256"]
        service.agent.complete_run(run["id"])
        deleted = service.retention.erase_browser_source(identity, source_id)
        assert deleted["metadata_erased"] is True
        assert deleted["object_deleted"] is True
        with pytest.raises(CoworkerError):
            service.repository.artifact(identity, source_id)
        assert service.agent.verified_observations(identity, run["id"])[0]["summary"]["source_deleted"] is True
        with pytest.raises(FileNotFoundError):
            service.storage.get(object_key, 8192)
    finally:
        service.repository.sessions.kw["bind"].dispose()


def test_postgres_agent_sandbox_receipt_rechecks_exact_source_and_output_atomically(tmp_path):
    """Final receipt commit must deny altered Agent code and forged observation."""
    import asyncio

    from sqlalchemy import select
    from test_coworker import account
    from test_sandbox_control_plane import enable_sandbox, completion_observation
    from services.coworker.container import Container
    from services.coworker.agent_runtime import AgentRuntime
    from services.coworker.agent_schemas import AgentRunCreate
    from services.coworker.models import SandboxExecution, ToolInvocation, ToolReceipt

    url = os.environ["SHUDDHO_TEST_POSTGRES_URL"]
    settings = Settings(
        database_url=url, auth_issuer="https://identity.example.test/auth/v1",
        environment="development", storage_backend="local",
        local_storage_path=tmp_path / "sandbox-source-objects",
    )
    upgrade(url)
    service = Container.create(settings)
    try:
        base = enable_sandbox(service)
        enabled = replace(base, agent_sandbox_tool_enabled=True)
        enabled.validate()
        service.settings = enabled
        service.repository.settings = enabled
        service.agent.settings = enabled
        service.sandbox.settings = enabled

        identity = account(service, "cw10-source-binding-pg-" + str(uuid4()))
        original = "print(101)"
        run, _ = service.agent.create(
            identity,
            AgentRunCreate(goal="Run exactly this code.\n\n```python\n" + original + "\n```"),
            "cw10-identity-pg-" + str(uuid4()),
        )
        ordinal = service.agent.append_v3_step(
            identity, run["id"], "sandbox.execute_python", "Execute exact source",
        )
        runtime = AgentRuntime(service, None)
        assert asyncio.run(runtime.execute_step(run["id"], ordinal)) == {"status": "executing"}
        claim = service.sandbox.claim_executions("cw10-pg-sandbox-worker", limit=10)
        resource = service.agent.step_resource(run["id"], ordinal)
        prepared_id = service.sandbox.list_executions(identity, resource["resource_id"])[0]["id"]
        own_claim = next(item for item in claim if item["id"] == prepared_id)
        assert own_claim["source"] == original
        completed = service.sandbox.complete_execution(
            "cw10-pg-sandbox-worker", own_claim["id"], {
                **completion_observation(), "stdout": "101\n",
            },
        )
        assert completed["state"] == "succeeded"
        result = completed["result"]
        bound_summary = {
            "sandbox_state": "succeeded", "exit_code": 0,
            "sandbox_destroyed": True,
            "stdout_sha256": result["stdout_sha256"],
            "stderr_sha256": result["stderr_sha256"],
            "stdout_excerpt": "101\n", "stderr_excerpt": "",
            "output_trust": "untrusted", "artifact_id": None,
            "artifact_sha256": None,
        }

        with service.repository.sessions.begin() as db:
            invocation = db.scalar(select(ToolInvocation).where(
                ToolInvocation.run_id == run["id"],
                ToolInvocation.owner_id == identity,
            ))
            assert invocation is not None
            invocation_id = invocation.id
            invocation.arguments = {"source": "print(999)"}

        with pytest.raises(CoworkerError) as altered:
            service.agent.finish_invocation(
                run["id"], ordinal, "sandbox_execution", own_claim["id"], bound_summary,
            )
        assert altered.value.code == "sandbox_source_binding_mismatch"

        with service.repository.sessions.begin() as db:
            invocation = db.get(ToolInvocation, invocation_id)
            invocation.arguments = {"source": original}

        # Simulate a busy execution, including an older in-flight worker.
        # Agent receipt must fail fast (SKIP LOCKED) instead of deadlocking
        # or fabricating an observation while retaining the session lock.
        with service.repository.sessions.begin() as locker:
            held = locker.scalar(select(SandboxExecution).where(
                SandboxExecution.id == own_claim["id"],
            ).with_for_update())
            assert held is not None
            with pytest.raises(CoworkerError) as busy:
                service.agent.finish_invocation(
                    run["id"], ordinal, "sandbox_execution",
                    own_claim["id"], bound_summary,
                )
            assert busy.value.code == "sandbox_source_binding_mismatch"

        with pytest.raises(CoworkerError) as forged:
            service.agent.finish_invocation(
                run["id"], ordinal, "sandbox_execution", own_claim["id"],
                {**bound_summary, "stdout_excerpt": "FORGED"},
            )
        assert forged.value.code == "sandbox_receipt_unverified"
        with service.repository.sessions() as db:
            assert db.get(ToolReceipt, invocation_id) is None

        assert asyncio.run(runtime.execute_step(run["id"], ordinal)) == {"status": "completed"}
        assert service.agent.verified_observations(identity, run["id"])[0]["summary"]["stdout_excerpt"] == "101\n"
    finally:
        service.repository.sessions.kw["bind"].dispose()


def test_postgres_sandbox_worker_claim_rejects_changed_source_before_execution(tmp_path):
    """Real PostgreSQL claim refuses altered queued code even at equal length."""
    from test_coworker import account
    from test_sandbox_control_plane import enable_sandbox, create_session
    from services.coworker.container import Container
    from services.coworker.models import SandboxExecution, SandboxSession
    from services.coworker.sandbox_schemas import SandboxExecutionCreate

    url = os.environ["SHUDDHO_TEST_POSTGRES_URL"]
    settings = Settings(
        database_url=url,
        auth_issuer="https://identity.example.test/auth/v1",
        environment="development",
        storage_backend="local",
        local_storage_path=tmp_path / "claim-integrity-objects",
    )
    upgrade(url)
    service = Container.create(settings)
    try:
        enable_sandbox(service)
        identity = account(service, "cw10-claim-integrity-pg-" + str(uuid4()))
        session = create_session(service, identity, "claim-integrity-" + str(uuid4()))
        original = "print(101)"
        execution = service.sandbox.prepare_execution(
            identity, session["id"], SandboxExecutionCreate(source=original),
        )
        with service.repository.sessions.begin() as db:
            row = db.get(SandboxExecution, execution["id"])
            spec = dict(row.request_spec)
            spec["source"] = "print(999)"
            assert len(spec["source"].encode("utf-8")) == row.source_bytes
            row.request_spec = spec

        claims = service.sandbox.claim_executions("cw10-claim-integrity-worker", limit=10)
        assert all(item["id"] != execution["id"] for item in claims)
        with service.repository.sessions() as db:
            row = db.get(SandboxExecution, execution["id"])
            assert row.state == "failed"
            assert row.error_code == "sandbox_source_integrity_failed"
            assert row.request_spec == {"source_scrubbed": True}
            assert row.claimed_by is None
            assert row.lease_until is None
            owned = db.get(SandboxSession, session["id"])
            assert owned.state == "failed"
        assert all(
            item["id"] != execution["id"]
            for item in service.sandbox.claim_executions("cw10-claim-integrity-retry", limit=10)
        )
    finally:
        service.repository.sessions.kw["bind"].dispose()


def test_postgres_terminal_sandbox_session_blocks_prior_worker_result(tmp_path):
    """A sibling integrity failure closes the real PostgreSQL worker authority."""
    from test_coworker import account
    from test_sandbox_control_plane import (
        completion_observation, create_session, enable_sandbox,
    )
    from services.coworker.container import Container
    from services.coworker.models import SandboxExecution, SandboxSession
    from services.coworker.sandbox_schemas import SandboxExecutionCreate

    url = os.environ["SHUDDHO_TEST_POSTGRES_URL"]
    settings = Settings(
        database_url=url,
        auth_issuer="https://identity.example.test/auth/v1",
        environment="development",
        storage_backend="local",
        local_storage_path=tmp_path / "cw10-terminal-guard",
    )
    upgrade(url)
    service = Container.create(settings)
    try:
        enable_sandbox(service)
        identity = account(service, "terminal-worker-pg-" + str(uuid4()))
        session = create_session(service, identity, "terminal-worker-" + str(uuid4()))
        first = service.sandbox.prepare_execution(
            identity, session["id"], SandboxExecutionCreate(source="print(101)"),
        )
        claimed = service.sandbox.claim_executions("cw10-terminal-first", limit=10)
        assert any(item["id"] == first["id"] for item in claimed)

        second = service.sandbox.prepare_execution(
            identity, session["id"], SandboxExecutionCreate(source="print(202)"),
        )
        with service.repository.sessions.begin() as db:
            row = db.get(SandboxExecution, second["id"])
            spec = dict(row.request_spec)
            spec["source"] = "print(999)"
            row.request_spec = spec

        assert all(
            item["id"] != second["id"]
            for item in service.sandbox.claim_executions("cw10-terminal-second", limit=10)
        )
        with service.repository.sessions() as db:
            assert db.get(SandboxSession, session["id"]).state == "failed"

        with pytest.raises(CoworkerError) as rejected:
            service.sandbox.complete_execution(
                "cw10-terminal-first", first["id"], completion_observation(),
            )
        assert rejected.value.code == "sandbox_session_closed"

        with service.repository.sessions() as db:
            former = db.get(SandboxExecution, first["id"])
            parent = db.get(SandboxSession, session["id"])
            assert former.state == "failed"
            assert former.error_code == "sandbox_session_closed"
            assert former.request_spec == {"source_scrubbed": True}
            assert former.claimed_by is None
            assert former.lease_until is None
            assert former.result == {}
            assert parent.state == "failed"
            assert parent.cleanup_state == "required"
    finally:
        service.repository.sessions.kw["bind"].dispose()

def test_postgres_cw10_inert_code_proposal_replay_is_atomic(repository):
    """Same review identity cannot produce two persisted code rows under racing workers."""
    import hashlib
    from datetime import timedelta
    from uuid import UUID

    from sqlalchemy import select
    from services.coworker.agent_repository import AgentRepository
    from services.coworker.agent_schemas import AgentRunCreate
    from services.coworker.code_proposal_schemas import CodeComputeLimits, CodeProposalEnvelope
    from services.coworker.models import AgentCodeProposal, utcnow

    settings = replace(
        repository.settings,
        agent_runtime_enabled=True,
        intelligent_planner_enabled=True,
        agent_runtime_v3_enabled=True,
        artifact_services_enabled=True,
        code_execution_enabled=True,
        agent_sandbox_tool_enabled=True,
        sandbox_worker_token="postgres-sandbox-worker-token-0123456789abcdef",
        sandbox_preview_origin="https://sandbox-preview.example.test",
        sandbox_preview_secret="postgres-sandbox-preview-secret-0123456789abcdef",
    )
    settings.validate()
    agent = AgentRepository(repository.sessions, settings)
    identity = owner(repository)
    run, created = agent.create(
        identity, AgentRunCreate(goal="Compute owned source data in a sandbox."),
        "postgres-code-run-" + str(uuid4()),
    )
    assert created is True
    source = "print('inert')\n"
    created_at = utcnow()
    proposal = CodeProposalEnvelope(
        owner_id=identity, run_id=UUID(run["id"]),
        source=source, source_sha256=hashlib.sha256(source.encode("utf-8")).hexdigest(),
        input_versions=(),
        limits=CodeComputeLimits(
            cpu_seconds=5, wall_seconds=15, memory_mb=128,
            disk_mb=32, stdout_bytes=1024,
        ),
        created_at=created_at,
        expires_at=created_at + timedelta(minutes=5),
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(
            lambda _: agent.prepare_code_proposal(
                identity, run["id"], proposal, "identical-postgres-code",
            ),
            range(4),
        ))
    assert len({item["id"] for item, _created in results}) == 1
    assert sum(created for _item, created in results) == 1
    assert all(item["approval_granted"] is False for item, _created in results)
    assert all(item["code_executed"] is False for item, _created in results)

    with repository.sessions() as db:
        rows = db.scalars(select(AgentCodeProposal).where(
            AgentCodeProposal.run_id == run["id"],
            AgentCodeProposal.owner_id == identity,
        )).all()
        assert len(rows) == 1
        assert rows[0].state == "unreviewed"
        assert rows[0].snapshot["source"] == source

def test_postgres_owned_code_proposal_erased_before_agent_run_fk(repository):
    """Account erasure must remove retained private code before its parent run."""
    from datetime import timedelta
    from services.coworker.agent_repository import AgentRepository
    from services.coworker.agent_schemas import AgentRunCreate
    from services.coworker.models import (
        Account, AgentCodeProposal, AgentRun, utcnow,
    )
    from services.coworker.retention import RetentionService

    owned = owner(repository)
    settings = replace(repository.settings, agent_runtime_enabled=True)
    agent = AgentRepository(repository.sessions, settings)
    run, created = agent.create(
        owned,
        AgentRunCreate(goal="Review privately scoped generated Python."),
        "postgres-code-proposal-erasure-" + str(uuid4()),
    )
    assert created
    row_id = str(uuid4())
    with repository.sessions.begin() as db:
        saved_run = db.get(AgentRun, run["id"])
        saved_run.state = "cancelled"
        saved_run.cancel_requested = True
        db.add(AgentCodeProposal(
            id=row_id,
            run_id=run["id"],
            owner_id=owned,
            idempotency_key="private-code-" + str(uuid4()),
            review_sha256="a" * 64,
            snapshot={"source": "print('private source')"},
            state="unreviewed",
            created_at=utcnow(),
            expires_at=utcnow() + timedelta(minutes=5),
        ))

    # No object-store rows are present, so the erasure does not touch this stub.
    result = RetentionService(repository.sessions, object()).erase_account(owned)
    assert result["database_erased"] is True
    with repository.sessions() as db:
        assert db.get(AgentCodeProposal, row_id) is None
        assert db.get(AgentRun, run["id"]) is None
        assert db.get(Account, owned) is None

def test_postgres_exact_human_review_fk_erases_with_account(repository):
    """Migration 0057 and FK deletion order are verified against PostgreSQL."""
    from datetime import timedelta
    from services.coworker.agent_repository import AgentRepository
    from services.coworker.agent_schemas import AgentRunCreate
    from services.coworker.models import (
        Account, AgentCodeProposal, AgentCodeReview, AgentRun, utcnow,
    )
    from services.coworker.retention import RetentionService

    identity = owner(repository)
    service = AgentRepository(
        repository.sessions, replace(repository.settings, agent_runtime_enabled=True),
    )
    run, created = service.create(
        identity, AgentRunCreate(goal="Review a bounded inert source proposal."),
        "postgres-reviewed-code-" + str(uuid4()),
    )
    assert created is True
    proposal_id = str(uuid4())
    now = utcnow()
    with repository.sessions.begin() as db:
        agent_run = db.get(AgentRun, run["id"])
        agent_run.state = "cancelled"
        agent_run.cancel_requested = True
        db.add(AgentCodeProposal(
            id=proposal_id, run_id=run["id"], owner_id=identity,
            idempotency_key="human-review-" + str(uuid4()),
            review_sha256="d" * 64, snapshot={"source": "print('private')"},
            state="unreviewed", created_at=now,
            expires_at=now + timedelta(minutes=5),
        ))
        db.flush()
        db.add(AgentCodeReview(
            proposal_id=proposal_id, run_id=run["id"], owner_id=identity,
            review_sha256="d" * 64, decision="approve",
            decided_at=now, expires_at=now + timedelta(minutes=2),
            revoked_at=None,
        ))
    with repository.sessions() as db:
        assert db.get(AgentCodeReview, proposal_id).decision == "approve"
    outcome = RetentionService(repository.sessions, object()).erase_account(identity)
    assert outcome["database_erased"] is True
    with repository.sessions() as db:
        assert db.get(AgentCodeReview, proposal_id) is None
        assert db.get(AgentCodeProposal, proposal_id) is None
        assert db.get(AgentRun, run["id"]) is None
        assert db.get(Account, identity) is None


def test_agent_decision_latency_migration_is_applied(repository):
    with repository.sessions() as db:
        columns = {
            column["name"]
            for column in inspect(db.bind).get_columns(
                "cw_agent_decisions",
                schema="shuddho_coworker",
            )
        }
    assert "latency_ms" in columns


def test_postgres_memory_pin_locks_serialize_correction_and_deletion(repository):
    """Selected pins remain locked through the calling persistence transaction."""
    from sqlalchemy import select
    from sqlalchemy.exc import DBAPIError
    from services.coworker.memory_repository import MemoryRepository, require_current_memory_pins
    from services.coworker.memory_schemas import MemoryFactCreate
    from services.coworker.models import MemoryFact, Workspace

    settings = replace(repository.settings, agent_memory_enabled=True)
    identity = owner(repository)
    memory = MemoryRepository(repository.sessions, settings)
    selected = [
        memory.create(identity, MemoryFactCreate(
            namespace="project", key=f"pin-{i}", value=f"Synthetic fact {i}.",
        ))
        for i in range(2)
    ]
    unrelated = memory.create(identity, MemoryFactCreate(
        namespace="project", key="unselected", value="Unselected synthetic fact.",
    ))
    ordered = sorted(selected, key=lambda fact: fact["id"], reverse=True)
    pins = [{"fact_id": fact["id"], "expected_version": fact["version"]} for fact in ordered]

    with repository.sessions.begin() as db:
        workspace_id = db.scalar(select(Workspace.id).where(Workspace.owner_id == identity))
        resolved = require_current_memory_pins(db, identity, workspace_id, pins, settings)
        assert [row.id for row in resolved] == [fact["id"] for fact in ordered]
        # NOWAIT exercises the actual PostgreSQL lock used by correction and
        # deletion, without sleeps or hanging the CI runner on a missing lock.
        for fact in selected:
            with pytest.raises(DBAPIError) as denied:
                with repository.sessions.begin() as concurrent:
                    concurrent.scalar(select(MemoryFact).where(
                        MemoryFact.id == fact["id"],
                    ).with_for_update(nowait=True))
            assert getattr(denied.value.orig, "sqlstate", None) == "55P03"
        with repository.sessions.begin() as concurrent:
            assert concurrent.scalar(select(MemoryFact).where(
                MemoryFact.id == unrelated["id"],
            ).with_for_update(nowait=True)).id == unrelated["id"]

    # After the outer commit, the selected rows are no longer locked.
    with repository.sessions.begin() as db:
        for fact in selected:
            assert db.scalar(select(MemoryFact).where(
                MemoryFact.id == fact["id"],
            ).with_for_update(nowait=True)).id == fact["id"]


def test_postgres_memory_pin_validation_refreshes_cached_version(repository):
    from sqlalchemy import select
    from services.coworker.memory_repository import MemoryRepository, require_current_memory_pins
    from services.coworker.memory_schemas import MemoryFactCreate, MemoryFactUpdate
    from services.coworker.models import MemoryFact, Workspace

    settings = replace(repository.settings, agent_memory_enabled=True)
    identity = owner(repository)
    memory = MemoryRepository(repository.sessions, settings)
    fact = memory.create(identity, MemoryFactCreate(
        namespace="project", key="version", value="Synthetic version one.",
    ))
    with repository.sessions.begin() as db:
        workspace_id = db.scalar(select(Workspace.id).where(Workspace.owner_id == identity))
        cached = db.get(MemoryFact, fact["id"])
        assert cached.version == 1
        assert memory.update(identity, fact["id"], MemoryFactUpdate(
            expected_version=1, value="Synthetic version two.",
        ))["version"] == 2
        with pytest.raises(CoworkerError) as denied:
            require_current_memory_pins(
                db, identity, workspace_id,
                [{"fact_id": fact["id"], "expected_version": 1}], settings,
            )
        assert denied.value.code == "memory_pins_changed"
        assert cached.version == 2


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_postgres_memory_mutation_locks_owner_before_fact(repository, operation):
    from services.coworker.memory_repository import MemoryRepository
    from services.coworker.memory_schemas import MemoryFactCreate, MemoryFactUpdate

    settings = replace(repository.settings, agent_memory_enabled=True)
    identity = owner(repository)
    memory = MemoryRepository(repository.sessions, settings)
    fact = memory.create(identity, MemoryFactCreate(
        namespace="project", key="lock-order", value="Synthetic fact.",
    ))
    statements = []
    engine = repository.sessions.kw["bind"]

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT") and "FOR " in statement.upper():
            statements.append(statement.upper())

    event.listen(engine, "before_cursor_execute", capture)
    try:
        if operation == "update":
            assert memory.update(identity, fact["id"], MemoryFactUpdate(
                expected_version=1, value="Corrected synthetic fact.",
            ))["version"] == 2
        else:
            assert memory.delete(identity, fact["id"])["deleted"] is True
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert len(statements) >= 2
    assert "CW_ACCOUNTS" in statements[0] and "FOR NO KEY UPDATE" in statements[0]
    assert "CW_MEMORY_FACTS" in statements[1] and "FOR UPDATE" in statements[1]


def test_connector_event_sync_commit_serializes_with_reclaimed_claim(repository, monkeypatch, request):
    owner_id = owner(repository)
    settings = replace(repository.settings, connector_reads_enabled=True)
    reads = ConnectorReadRepository(
        repository.sessions, settings, PermissionGateway(repository.sessions, settings),
    )
    spec = connector_read_capability("google", "email_read")
    connection_id, grant_id, subscription_id, event_id = (str(uuid4()) for _ in range(4))
    now = utcnow()
    with repository.sessions.begin() as db:
        # CI runs this module more than once against the same disposable database.
        # claim_events is global and FIFO: an earlier expired test lease must not
        # be selected instead of the row this test deliberately holds locked.
        oldest = db.scalar(select(func.min(ConnectorEvent.received_at)))
        received_at = min(now, oldest) - timedelta(days=1) if oldest is not None else now - timedelta(days=1)
        db.add(Connection(
            id=connection_id, owner_id=owner_id, provider="google", capability="email_read",
            subject="postgres-event-subject", email="postgres-event@example.test",
            scopes=list(spec.required_scopes), token_ciphertext="sealed-test-credential",
            active=True,
        ))
        db.flush()
        db.add(ConnectorReadGrant(
            id=grant_id, owner_id=owner_id, connection_id=connection_id,
            idempotency_key="postgres-event-" + grant_id, fingerprint="a" * 64,
            provider="google", capability="email_read", operation=spec.operation,
            contract_version=spec.version, audience=spec.audience,
            required_scopes=list(spec.required_scopes), purpose="agent_context",
            destination="planner_context", state="active", expires_at=now + timedelta(hours=1),
        ))
        db.flush()
        db.add(ConnectorCursor(
            grant_id=grant_id, owner_id=owner_id, connection_id=connection_id,
            provider="google", capability="email_read", cursor="101",
            generation=1, state="active",
        ))
        db.add(ConnectorSubscription(
            id=subscription_id, owner_id=owner_id, grant_id=grant_id,
            connection_id=connection_id, provider="google", capability="email_read",
            kind="gmail_pubsub", state="active", expires_at=now + timedelta(hours=1),
        ))
        db.flush()
        db.add(ConnectorEvent(
            id=event_id, owner_id=owner_id, grant_id=grant_id,
            subscription_id=subscription_id, provider="google", capability="email_read",
            provider_event_id="postgres-event-" + event_id, payload_sha256="b" * 64,
            state="processing", attempts=1, claim_until=now - timedelta(seconds=1),
            received_at=received_at, available_at=now - timedelta(seconds=1),
        ))

    def cleanup_event():
        # Only delete the synthetic event created by this test, including on failure.
        with repository.sessions.begin() as db:
            row = db.get(ConnectorEvent, event_id)
            if row is not None:
                db.delete(row)

    request.addfinalizer(cleanup_event)

    held = Event()
    release = Event()
    reclaim_lock_attempted = Event()
    reclaim_thread = []
    original = reads._lock_event_claim
    engine = repository.sessions.kw["bind"]

    def pause_after_lock(db, current_owner, current_grant, event_claim):
        row = original(db, current_owner, current_grant, event_claim)
        held.set()
        if not release.wait(timeout=10):
            raise AssertionError("test did not release the event commit")
        return row

    def reclaim():
        reclaim_thread.append(get_ident())
        return reads.claim_events(limit=1)

    def observe(_connection, _cursor, statement, _parameters, _context, _executemany):
        if (
            reclaim_thread and get_ident() == reclaim_thread[0]
            and "cw_connector_events" in statement and "FOR UPDATE" in statement.upper()
        ):
            reclaim_lock_attempted.set()

    change = {
        "cursor": "102",
        "changes": [{
            "resource_id": "message-1", "provider_version": "102",
            "state": "active", "payload": {"subject": "synthetic event"},
        }],
    }
    monkeypatch.setattr(reads, "_lock_event_claim", pause_after_lock)
    event.listen(engine, "before_cursor_execute", observe)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            committing = pool.submit(
                reads.apply_sync, owner_id, grant_id, "101", change,
                expected_generation=1, event_claim=(event_id, 1),
            )
            try:
                assert held.wait(timeout=5)
                reclaiming = pool.submit(reclaim)
                assert reclaim_lock_attempted.wait(timeout=5)
                with pytest.raises(TimeoutError):
                    reclaiming.result(timeout=0.2)
            finally:
                release.set()
            result = committing.result(timeout=5)
            claimed = reclaiming.result(timeout=5)
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", observe)
    assert len(claimed) == 1 and claimed[0]["id"] == event_id
    assert claimed[0]["attempts"] == 2
    assert len(result["snapshot_ids"]) == 1
    assert reads.cursor(owner_id, grant_id)["cursor"] == "102"
    with repository.sessions() as db:
        row = db.get(ConnectorEvent, event_id)
        assert row.state == "processing"
        assert row.synced_snapshot_ids == result["snapshot_ids"]
    # A superseded attempt may neither advance nor reset the cursor now.
    with pytest.raises(CoworkerError) as stale:
        reads.apply_sync(
            owner_id, grant_id, "102", {"cursor": "103", "changes": []},
            expected_generation=1, event_claim=(event_id, 1),
        )
    assert stale.value.code == "connector_event_claim_lost"
    with pytest.raises(CoworkerError) as stale:
        reads.reset_cursor(
            owner_id, grant_id, expected_cursor="102", expected_generation=1,
            event_claim=(event_id, 1),
        )
    assert stale.value.code == "connector_event_claim_lost"
    assert reads.cursor(owner_id, grant_id)["cursor"] == "102"


@pytest.fixture
def sandbox_lifecycle(tmp_path, request):
    """An owned sandbox execution using the real PostgreSQL ledger."""
    import hashlib
    from test_coworker import account
    from test_sandbox_control_plane import create_session, enable_sandbox
    from services.coworker.container import Container
    from services.coworker.fly_workspace import canonical_sha256
    from services.coworker.models import Document, DocumentVersion, FlyWorkspaceManifest, ProjectResource, Workspace
    from services.coworker.sandbox_schemas import SandboxExecutionCreate

    url = os.environ["SHUDDHO_TEST_POSTGRES_URL"]
    upgrade(url)
    service = Container.create(Settings(
        database_url=url, auth_issuer="https://identity.example.test/auth/v1",
        environment="development", storage_backend="local", local_storage_path=tmp_path / "lifecycle",
    ))
    settings = replace(enable_sandbox(service), fly_repository_execution_enabled=True)
    service.settings = service.sandbox.settings = settings
    identity = account(service, "sandbox-lifecycle-" + str(uuid4()))
    project_id, document_id, version_id = (str(uuid4()) for _ in range(3))
    source = "import unittest\nclass Example(unittest.TestCase):\n def test_add(self):\n  self.assertEqual(2 + 2, 4)\n"
    raw = source.encode()
    digest = hashlib.sha256(raw).hexdigest()
    entry = {"path": "test_example.py", "document_id": document_id, "version_id": version_id,
             "sha256": digest, "byte_size": len(raw), "origin": None}
    manifest_digest = canonical_sha256({"repository": "owner/repo", "branch": "main",
                                       "commit_sha": "a" * 40, "files": [entry]})
    key = f"{identity}/inputs/{document_id}/{version_id}.txt"
    service.storage.put(key, raw, "text/plain")
    with service.repository.sessions.begin() as db:
        workspace_id = db.scalar(select(Workspace.id).where(Workspace.owner_id == identity))
        db.add(Project(id=project_id, owner_id=identity, name="Lifecycle fixture",
                       idempotency_key=str(uuid4()), fingerprint="f" * 64))
        db.add(Document(id=document_id, owner_id=identity, workspace_id=workspace_id, filename="test_example.py"))
        db.flush()
        db.add(DocumentVersion(id=version_id, document_id=document_id, owner_id=identity,
                               version=1, kind="txt", byte_size=len(raw), sha256=digest,
                               object_key=key, state="uploaded", expires_at=utcnow() + timedelta(hours=1)))
        db.add(ProjectResource(project_id=project_id, owner_id=identity,
                               resource_type="document", resource_id=document_id))
        db.add(FlyWorkspaceManifest(id=str(uuid4()), owner_id=identity, project_id=project_id,
                                    revision=1, repository="owner/repo", branch="main", commit_sha="a" * 40,
                                    files=[entry], sha256=manifest_digest))
    execution_kind = getattr(request, "param", "repository_test")
    if execution_kind == "python":
        legacy_session = create_session(service, identity)
        legacy_execution = service.sandbox.prepare_execution(
            identity, legacy_session["id"], SandboxExecutionCreate(source="print('legacy lifecycle')"),
        )
        prepared = {"session_id": legacy_session["id"], "execution": legacy_execution}
    else:
        prepared = service.sandbox.prepare_repository_execution(
            identity, project_id, 1, manifest_digest, None,
            [{"path": "test_example.py", "content": source}],
            [{"kind": "python_unittest", "files": ["test_example.py"]}], "lifecycle-" + str(uuid4()),
        )
    case = {"service": service, "owner": identity, "project_id": project_id,
            "session_id": prepared["session_id"], "execution_id": prepared["execution"]["id"],
            "worker": "lifecycle-" + str(uuid4()), "execution_kind": execution_kind}
    try:
        yield case
    finally:
        try:
            service.sandbox.cancel_for_cleanup(identity, prepared["session_id"])
        except CoworkerError as error:
            assert error.status_code == 404  # The erasure test may have removed the owner.
        service.repository.sessions.kw["bind"].dispose()


def _lifecycle_worker(case, action):
    from test_fly_repository_worker import CONTRACT, observation
    from test_sandbox_control_plane import completion_observation
    sandbox = case["service"].sandbox
    attempt_kwargs = {"attempt": 1} if case["execution_kind"] == "repository_test" else {}
    if action == "claim":
        return sandbox.claim_executions(case["worker"], 10, [case["execution_kind"]], CONTRACT)
    if action == "control":
        return sandbox.worker_control(case["worker"], case["execution_id"], **attempt_kwargs)
    if action == "fail":
        return sandbox.fail_execution(case["worker"], case["execution_id"], "sandbox_execution_failed", True, **attempt_kwargs)
    observed = observation() if case["execution_kind"] == "repository_test" else completion_observation()
    return sandbox.complete_execution(case["worker"], case["execution_id"], observed)


def _lifecycle_claim(case):
    assert any(row["id"] == case["execution_id"] for row in _lifecycle_worker(case, "claim"))


@pytest.mark.parametrize("maintenance", ["cancel", "expire"])
@pytest.mark.parametrize("action", ["control", "complete", "fail"])
@pytest.mark.parametrize("sandbox_lifecycle", ["repository_test", "python"], indirect=True)
def test_postgres_sandbox_terminalization_does_not_deadlock_worker(sandbox_lifecycle, maintenance, action):
    """Cancellation/expiry owns Session before a real worker asks for it."""
    case = sandbox_lifecycle
    service = case["service"]
    _lifecycle_claim(case)
    if maintenance == "expire":
        with service.repository.sessions.begin() as db:
            db.get(SandboxSession, case["session_id"]).expires_at = utcnow() - timedelta(seconds=1)
    roles = {}
    held, release, worker_waiting = Event(), Event(), Event()
    engine = service.repository.sessions.kw["bind"]

    def before(_connection, _cursor, statement, _parameters, _context, _many):
        if (roles.get(get_ident()) == "worker" and statement.startswith("SELECT")
                and "cw_sandbox_sessions" in statement and "FOR UPDATE" in statement.upper()):
            worker_waiting.set()

    def after(_connection, _cursor, statement, _parameters, _context, _many):
        if (roles.get(get_ident()) == "maintenance" and statement.startswith("SELECT")
                and "cw_sandbox_sessions" in statement and "FOR UPDATE" in statement.upper()
                and not held.is_set()):
            held.set()
            assert release.wait(timeout=8), "test did not release maintenance"

    def maintain():
        roles[get_ident()] = "maintenance"
        if maintenance == "cancel":
            return service.sandbox.cancel_for_cleanup(case["owner"], case["session_id"])
        return service.sandbox.get(case["owner"], case["session_id"])

    def work():
        roles[get_ident()] = "worker"
        try:
            return _lifecycle_worker(case, action)
        except CoworkerError as error:
            return error

    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            maintained = pool.submit(maintain)
            try:
                assert held.wait(timeout=5)
                working = pool.submit(work)
                assert worker_waiting.wait(timeout=5)
            finally:
                release.set()
            assert maintained.result(timeout=10)["state"] == ("cancelled" if maintenance == "cancel" else "expired")
            outcome = working.result(timeout=10)
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)
    if action == "control":
        assert outcome["action"] == "stop"
    else:
        assert isinstance(outcome, CoworkerError)
        assert outcome.code == "sandbox_worker_claim_invalid"
    with service.repository.sessions() as db:
        session = db.get(SandboxSession, case["session_id"])
        assert session.state == ("cancelled" if maintenance == "cancel" else "expired")
        assert session.cancel_requested is True and session.cleanup_state == "required"
        execution = db.get(SandboxExecution, case["execution_id"])
        assert execution.state == ("cancelled" if maintenance == "cancel" else "failed")
        assert execution.request_spec == {"source_scrubbed": True}
        assert execution.lease_until is None and execution.claimed_by is None
        assert execution.result == {}


@pytest.mark.parametrize("reclaimed", [False, True], ids=["undispatched", "reclaimed"])
def test_postgres_sandbox_expiry_after_claim_selection_is_persisted(sandbox_lifecycle, monkeypatch, reclaimed):
    """Expiry between selecting and locking a candidate closes both durable rows."""
    from sqlalchemy.orm import Session
    import services.coworker.sandbox as sandbox_module
    from services.coworker.time import aware

    case = sandbox_lifecycle
    service = case["service"]
    if reclaimed:
        _lifecycle_claim(case)
    start = utcnow()
    deadline = start + timedelta(seconds=2)
    current = [start]
    with service.repository.sessions.begin() as db:
        db.get(SandboxSession, case["session_id"]).expires_at = deadline
        if reclaimed:
            db.get(SandboxExecution, case["execution_id"]).lease_until = start - timedelta(seconds=1)
    monkeypatch.setattr(sandbox_module, "utcnow", lambda: current[0])
    original = Session.scalars
    selected = []

    def expire_after_selection(db, statement, *args, **kwargs):
        result = original(db, statement, *args, **kwargs)
        if (getattr(statement, "_for_update_arg", None) is not None
                and getattr(statement, "_limit_clause", None) is not None
                and SandboxExecution in {item.get("entity") for item in statement.column_descriptions}):
            selected.append(True)
            current[0] = deadline
        return result

    monkeypatch.setattr(Session, "scalars", expire_after_selection)
    claims = _lifecycle_worker(case, "claim")
    assert selected == [True]
    assert not any(row["id"] == case["execution_id"] for row in claims)
    # Inspect persistence directly: get/list would expire the session again
    # and conceal a claim path that only scrubbed the child execution.
    with service.repository.sessions() as db:
        session = db.get(SandboxSession, case["session_id"])
        execution = db.get(SandboxExecution, case["execution_id"])
        assert {"session_state": session.state, "cancel_requested": session.cancel_requested,
                "execution_state": execution.state, "error_code": execution.error_code} == {
            "session_state": "expired", "cancel_requested": True,
            "execution_state": "failed", "error_code": "session_expired",
        }
        # The worker stop path retains the conservative cleanup obligation,
        # including a prior attempt whose process destruction is unconfirmed.
        assert session.cleanup_state == "required"
        assert execution.attempts == int(reclaimed)
        assert execution.request_spec == {"source_scrubbed": True}
        assert execution.claimed_by is None and execution.lease_until is None
        assert aware(execution.finished_at) >= deadline
        assert aware(session.updated_at) >= deadline
        assert execution.result == {}


@pytest.mark.parametrize("action,blocked,deadline", [
    (action, blocked, deadline)
    for action in ("control", "complete")
    for blocked in ("session", "project")
    for deadline in ("session", "lease")
] + [("claim", "project", "session"), ("fail", "session", "lease")])
def test_postgres_sandbox_deadline_rechecked_after_lock_wait(sandbox_lifecycle, monkeypatch, action, blocked, deadline):
    """Authority must be current after either worker or workspace locks settle."""
    import services.coworker.sandbox as sandbox_module
    case = sandbox_lifecycle
    service = case["service"]
    if action != "claim":
        _lifecycle_claim(case)
    start = utcnow()
    current = [start]
    with service.repository.sessions.begin() as db:
        db.get(SandboxSession, case["session_id"]).expires_at = start + timedelta(seconds=2 if deadline == "session" else 60)
        if action != "claim":
            db.get(SandboxExecution, case["execution_id"]).lease_until = start + timedelta(seconds=2 if deadline == "lease" else 60)
    monkeypatch.setattr(sandbox_module, "utcnow", lambda: current[0])
    model = SandboxSession if blocked == "session" else Project
    row_id = case["session_id"] if blocked == "session" else case["project_id"]
    waiting = Event()
    worker_thread = []
    engine = service.repository.sessions.kw["bind"]

    def observe(_connection, _cursor, statement, _parameters, _context, _many):
        if (worker_thread and get_ident() == worker_thread[0] and statement.startswith("SELECT")
                and model.__tablename__ in statement and "FOR UPDATE" in statement.upper()):
            waiting.set()

    def work():
        worker_thread.append(get_ident())
        try:
            return _lifecycle_worker(case, action)
        except CoworkerError as error:
            return error

    event.listen(engine, "before_cursor_execute", observe)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with service.repository.sessions.begin() as locker:
                assert locker.scalar(select(model).where(model.id == row_id).with_for_update()) is not None
                working = pool.submit(work)
                assert waiting.wait(timeout=5)
                current[0] = start + timedelta(seconds=3)
            outcome = working.result(timeout=10)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    if action == "claim":
        assert not any(row["id"] == case["execution_id"] for row in outcome)
    elif action == "control" and deadline == "session":
        assert outcome["action"] == "stop"
    else:
        assert isinstance(outcome, CoworkerError), "Expired authority must not publish a result or renew a lease"
        assert outcome.code in {"sandbox_worker_claim_invalid", "sandbox_session_closed"}
    with service.repository.sessions() as db:
        execution = db.get(SandboxExecution, case["execution_id"])
        assert execution.state != "succeeded"
        assert execution.result == {}


@pytest.mark.parametrize("locked_model", [SandboxSession, SandboxExecution])
def test_postgres_sandbox_account_erasure_rejects_busy_worker_without_waiting(sandbox_lifecycle, locked_model):
    """Erasure holds Account and must not block on a worker holding its rows."""
    case = sandbox_lifecycle
    service = case["service"]
    _lifecycle_claim(case)
    with service.repository.sessions.begin() as db:
        db.get(SandboxSession, case["session_id"]).expires_at = utcnow() - timedelta(seconds=1)
    row_id = case["session_id"] if locked_model is SandboxSession else case["execution_id"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        with service.repository.sessions.begin() as locker:
            assert locker.scalar(select(locked_model).where(locked_model.id == row_id).with_for_update()) is not None
            erasing = pool.submit(service.retention.erase_account, case["owner"])
            with pytest.raises(CoworkerError) as busy:
                erasing.result(timeout=2)
            assert busy.value.code == "account_active"
            with service.repository.sessions() as db:
                assert db.get(Account, case["owner"]) is not None
                assert db.get(Project, case["project_id"]) is not None
                assert db.get(SandboxExecution, case["execution_id"]) is not None
    service.sandbox.cancel_for_cleanup(case["owner"], case["session_id"])
    assert service.retention.erase_account(case["owner"])["database_erased"] is True


def _wait_for_postgres_lock(engine, pid):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with engine.connect() as observer:
            waiting = observer.scalar(text(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid=:pid"
            ), {"pid": pid})
        if waiting == "Lock":
            return
        time.sleep(0.01)
    pytest.fail("The concurrent operation did not reach a PostgreSQL lock wait")


@pytest.mark.parametrize("action", ["control", "complete"])
def test_postgres_sandbox_cancellation_is_not_a_deadlock_victim(sandbox_lifecycle, action):
    """Reverse the wait order: baseline aborts cancellation and accepts work."""
    case = sandbox_lifecycle
    service = case["service"]
    _lifecycle_claim(case)
    roles = {}
    held, release, cancelling = Event(), Event(), Event()
    cancel_pid = []
    engine = service.repository.sessions.kw["bind"]

    def before(connection, _cursor, statement, _parameters, _context, _many):
        if (roles.get(get_ident()) == "cancel" and statement.startswith("SELECT")
                and "cw_sandbox_sessions" in statement and "FOR UPDATE" in statement.upper()):
            cancel_pid.append(connection.connection.driver_connection.info.backend_pid)
            cancelling.set()

    def after(_connection, _cursor, statement, _parameters, _context, _many):
        if (roles.get(get_ident()) == "worker" and statement.startswith("SELECT")
                and "cw_sandbox_executions" in statement and "FOR UPDATE" in statement.upper()
                and not held.is_set()):
            held.set()
            assert release.wait(timeout=8)

    def work():
        roles[get_ident()] = "worker"
        return _lifecycle_worker(case, action)

    def cancel():
        roles[get_ident()] = "cancel"
        return service.sandbox.cancel_for_cleanup(case["owner"], case["session_id"])

    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            working = pool.submit(work)
            try:
                assert held.wait(timeout=5)
                cancelled = pool.submit(cancel)
                assert cancelling.wait(timeout=5)
                _wait_for_postgres_lock(engine, cancel_pid[0])
            finally:
                release.set()
            result = cancelled.result(timeout=10)
            outcome = working.result(timeout=10)
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)
    # Completion owning both locks may legitimately win. Neither API may
    # abort with a database error or claim that cancelled work succeeded.
    with service.repository.sessions() as db:
        execution = db.get(SandboxExecution, case["execution_id"])
        session = db.get(SandboxSession, case["session_id"])
        if action == "control":
            assert outcome["action"] == "continue"
            assert result["state"] == session.state == "cancelled"
            assert execution.state == "cancelled" and session.cancel_requested
        else:
            assert outcome["state"] == execution.state == "succeeded"
            assert result["state"] == session.state == "completed"
        assert execution.lease_until is None
        assert execution.request_spec == {"source_scrubbed": True}


def test_postgres_sandbox_completion_and_project_deletion_share_account_order(sandbox_lifecycle):
    """The worker audit's Account FK must not invert Account -> Project."""
    case = sandbox_lifecycle
    service = case["service"]
    service.projects.settings = replace(service.settings, projects_enabled=True, conversations_enabled=True)
    _lifecycle_claim(case)
    roles = {}
    held, release, deleting = Event(), Event(), Event()
    deletion_pid = []
    engine = service.repository.sessions.kw["bind"]

    def before(connection, _cursor, statement, _parameters, _context, _many):
        if (roles.get(get_ident()) == "delete" and statement.startswith("SELECT")
                and "cw_accounts" in statement and "FOR UPDATE" in statement.upper()):
            deletion_pid.append(connection.connection.driver_connection.info.backend_pid)
            deleting.set()

    def after(_connection, _cursor, statement, _parameters, _context, _many):
        if (roles.get(get_ident()) == "worker" and statement.startswith("SELECT")
                and "cw_projects" in statement and "FOR UPDATE" in statement.upper()
                and not held.is_set()):
            held.set()
            assert release.wait(timeout=8)

    def complete():
        roles[get_ident()] = "worker"
        return _lifecycle_worker(case, "complete")

    def delete_project():
        roles[get_ident()] = "delete"
        return service.projects.delete(case["owner"], case["project_id"], 1)

    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            completed = pool.submit(complete)
            try:
                assert held.wait(timeout=5)
                deleted = pool.submit(delete_project)
                assert deleting.wait(timeout=5)
                _wait_for_postgres_lock(engine, deletion_pid[0])
            finally:
                release.set()
            assert completed.result(timeout=10)["state"] == "succeeded"
            assert deleted.result(timeout=10)["message"]
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)
    with service.repository.sessions() as db:
        assert db.get(Project, case["project_id"]).deleted is True


@pytest.mark.parametrize("boundary", ["audit_account", "artifact_account", "artifact_storage"])
def test_postgres_sandbox_legacy_completion_checks_final_authority(sandbox_lifecycle, monkeypatch, boundary):
    """Both implicit audit locks and private output I/O precede final expiry checks."""
    import services.coworker.sandbox as sandbox_module
    from services.coworker.models import Artifact
    from services.coworker.sandbox_schemas import SandboxExecutionCreate
    from test_sandbox_control_plane import create_session, create_interactive_session, completion_observation
    case = sandbox_lifecycle
    service = case["service"]
    create = create_session if boundary == "audit_account" else create_interactive_session
    session = create(service, case["owner"])
    execution = service.sandbox.prepare_execution(case["owner"], session["id"], SandboxExecutionCreate(source="print(1)"))
    worker = "legacy-lifecycle-" + str(uuid4())
    assert any(row["id"] == execution["id"] for row in service.sandbox.claim_executions(worker, 10))
    start = utcnow()
    current = [start]
    with service.repository.sessions.begin() as db:
        db.get(SandboxExecution, execution["id"]).lease_until = start + timedelta(seconds=2)
        before_bytes = db.get(Account, case["owner"]).storage_bytes
    monkeypatch.setattr(sandbox_module, "utcnow", lambda: current[0])
    html = b"<html><body><p>private</p></body></html>" if boundary != "audit_account" else None
    observed = completion_observation(html)
    engine = service.repository.sessions.kw["bind"]
    worker_pid = []
    started = Event()
    worker_thread = []
    stored = []
    original_put = service.storage.put

    def put(key, body, content_type):
        original_put(key, body, content_type)
        stored.append(key)
        current[0] = start + timedelta(seconds=3)

    def observe(connection, _cursor, _statement, _parameters, _context, _many):
        if worker_thread and get_ident() == worker_thread[0] and not started.is_set():
            worker_pid.append(connection.connection.driver_connection.info.backend_pid)
            started.set()

    def complete():
        worker_thread.append(get_ident())
        return service.sandbox.complete_execution(worker, execution["id"], observed)

    event.listen(engine, "before_cursor_execute", observe)
    try:
        if boundary == "artifact_storage":
            monkeypatch.setattr(service.storage, "put", put)
            with pytest.raises(CoworkerError) as denied:
                complete()
        else:
            with ThreadPoolExecutor(max_workers=1) as pool:
                with service.repository.sessions.begin() as locker:
                    locker.scalar(select(Account).where(Account.id == case["owner"]).with_for_update())
                    working = pool.submit(complete)
                    assert started.wait(timeout=5)
                    _wait_for_postgres_lock(engine, worker_pid[0])
                    current[0] = start + timedelta(seconds=3)
                with pytest.raises(CoworkerError) as denied:
                    working.result(timeout=10)
        assert denied.value.code == "sandbox_worker_claim_invalid"
    finally:
        event.remove(engine, "before_cursor_execute", observe)
        service.sandbox.cancel_for_cleanup(case["owner"], session["id"])
    with service.repository.sessions() as db:
        assert db.get(SandboxExecution, execution["id"]).state != "succeeded"
        assert db.scalar(select(Artifact.id).where(Artifact.sandbox_execution_id == execution["id"])) is None
        assert db.get(Account, case["owner"]).storage_bytes == before_bytes
    for key in stored:
        with pytest.raises(FileNotFoundError):
            service.storage.get(key, 65536)


@pytest.mark.parametrize("closed_state", ["expired", "failed", "completed"])
def test_postgres_sandbox_late_legacy_failure_preserves_terminal_session(sandbox_lifecycle, closed_state):
    from services.coworker.sandbox_schemas import SandboxExecutionCreate
    from test_sandbox_control_plane import create_session
    case = sandbox_lifecycle
    service = case["service"]
    session = create_session(service, case["owner"])
    execution = service.sandbox.prepare_execution(case["owner"], session["id"], SandboxExecutionCreate(source="print(1)"))
    worker = "late-failure-" + str(uuid4())
    assert any(row["id"] == execution["id"] for row in service.sandbox.claim_executions(worker, 10))
    with service.repository.sessions.begin() as db:
        db.get(SandboxSession, session["id"]).state = closed_state
    service.sandbox.fail_execution(worker, execution["id"], "sandbox_execution_failed", True)
    with service.repository.sessions() as db:
        assert db.get(SandboxSession, session["id"]).state == closed_state
        assert db.get(SandboxExecution, execution["id"]).state == "failed"


def test_postgres_sandbox_batch_rechecks_earlier_source_expiry(sandbox_lifecycle, monkeypatch):
    import services.coworker.sandbox as sandbox_module
    import services.coworker.fly_workspace as workspace_module
    from services.coworker.models import DocumentVersion
    from services.coworker.sandbox_schemas import SandboxExecutionCreate
    from test_fly_repository_worker import CONTRACT
    from test_sandbox_control_plane import create_session
    case = sandbox_lifecycle
    service = case["service"]
    later_session = create_session(service, case["owner"])
    later = service.sandbox.prepare_execution(case["owner"], later_session["id"], SandboxExecutionCreate(source="print(2)"))
    start = utcnow()
    current = [start]
    with service.repository.sessions.begin() as db:
        for version in db.scalars(select(DocumentVersion).where(DocumentVersion.owner_id == case["owner"])):
            version.expires_at = start + timedelta(seconds=2)
    monkeypatch.setattr(sandbox_module, "utcnow", lambda: current[0])
    monkeypatch.setattr(workspace_module, "utcnow", lambda: current[0])
    original = service.sandbox._reviewed_code_claim_denial

    def later_candidate(db, execution, session, now):
        if execution.id == later["id"]:
            current[0] = start + timedelta(seconds=3)
        return original(db, execution, session, now)

    monkeypatch.setattr(service.sandbox, "_reviewed_code_claim_denial", later_candidate)
    try:
        claimed = service.sandbox.claim_executions(case["worker"], 10, ["python", "repository_test"], CONTRACT)
        assert [row["id"] for row in claimed] == [later["id"]]
        with service.repository.sessions() as db:
            first = db.get(SandboxExecution, case["execution_id"])
            assert first.state == "failed" and first.error_code == "fly_workspace_source_expired"
            assert first.request_spec == {"source_scrubbed": True}
            assert first.claimed_by is None and first.lease_until is None
    finally:
        service.sandbox.cancel_for_cleanup(case["owner"], later_session["id"])


def test_postgres_sandbox_batch_expiry_keeps_reclaimed_cleanup_required(sandbox_lifecycle, monkeypatch):
    import services.coworker.sandbox as sandbox_module
    from services.coworker.sandbox_schemas import SandboxExecutionCreate
    from test_sandbox_control_plane import create_session
    case = sandbox_lifecycle
    service = case["service"]
    session = create_session(service, case["owner"])
    first = service.sandbox.prepare_execution(case["owner"], session["id"], SandboxExecutionCreate(source="print(3)"))
    assert any(row["id"] == first["id"] for row in service.sandbox.claim_executions("prior-" + str(uuid4()), 10))
    second = service.sandbox.prepare_execution(case["owner"], session["id"], SandboxExecutionCreate(source="print(4)"))
    start = utcnow()
    current = [start]
    with service.repository.sessions.begin() as db:
        db.get(SandboxSession, session["id"]).expires_at = start + timedelta(seconds=2)
        db.get(SandboxExecution, first["id"]).lease_until = start - timedelta(seconds=1)
    monkeypatch.setattr(sandbox_module, "utcnow", lambda: current[0])
    original = service.sandbox._reviewed_code_claim_denial

    def later_candidate(db, execution, current_session, now):
        if execution.id == second["id"]:
            current[0] = start + timedelta(seconds=3)
        return original(db, execution, current_session, now)

    monkeypatch.setattr(service.sandbox, "_reviewed_code_claim_denial", later_candidate)
    assert service.sandbox.claim_executions(case["worker"], 10) == []
    with service.repository.sessions() as db:
        parent = db.get(SandboxSession, session["id"])
        assert parent.state == "expired" and parent.cleanup_state == "required"
        assert [db.get(SandboxExecution, row["id"]).attempts for row in (first, second)] == [2, 1]
        assert all(db.get(SandboxExecution, row["id"]).lease_until is None for row in (first, second))


def test_postgres_sandbox_mixed_claim_defers_busy_review_without_consuming_attempt(sandbox_lifecycle):
    from test_agent_code_proposal_persistence import sample_proposal, enable_reviewed_dispatch
    from test_fly_github_repository import _enabled as enable_fly
    from test_fly_repository_worker import CONTRACT
    from services.coworker.agent_schemas import AgentRunCreate
    from services.coworker.code_proposal_schemas import CodeComputeLimits, CodeProposalHumanDecision
    case = sandbox_lifecycle
    service = case["service"]
    service.settings = replace(service.settings, fly_code_generation_enabled=True,
                               deepseek_api_key="test-only-no-provider-call", agent_sandbox_tool_enabled=True)
    enable_fly(service)
    enable_reviewed_dispatch(service)
    run, _ = service.agent.create(case["owner"], AgentRunCreate(goal="Review exactly this isolated computation."), str(uuid4()))
    policy = service.settings
    proposal = sample_proposal(case["owner"], run["id"]).model_copy(update={"limits": CodeComputeLimits(
        cpu_seconds=policy.sandbox_cpu_seconds, wall_seconds=policy.sandbox_wall_seconds,
        memory_mb=policy.sandbox_memory_mb, disk_mb=policy.sandbox_disk_mb,
        stdout_bytes=policy.sandbox_max_output_bytes,
    )})
    saved, _ = service.agent.prepare_code_proposal(case["owner"], run["id"], proposal, str(uuid4()))
    service.agent.decide_code_proposal(case["owner"], run["id"], saved["id"], CodeProposalHumanDecision(
        review_sha256=proposal.review_sha256(), decision="approve", expires_at=proposal.expires_at,
    ))
    reviewed, _ = service.sandbox.dispatch_reviewed_proposal(case["owner"], run["id"], saved["id"], proposal.review_sha256())
    roles = {}
    held, release, planning = Event(), Event(), Event()
    planner_pid = []
    engine = service.repository.sessions.kw["bind"]

    def before(connection, _cursor, statement, _parameters, _context, _many):
        if (roles.get(get_ident()) == "planner" and statement.startswith("SELECT")
                and "cw_accounts" in statement and "FOR UPDATE" in statement.upper()):
            planner_pid.append(connection.connection.driver_connection.info.backend_pid)
            planning.set()

    def after(_connection, _cursor, statement, _parameters, _context, _many):
        if (roles.get(get_ident()) == "claim" and statement.startswith("SELECT")
                and "cw_projects" in statement and "FOR UPDATE" in statement.upper() and not held.is_set()):
            held.set()
            assert release.wait(timeout=8)

    def claim():
        roles[get_ident()] = "claim"
        return service.sandbox.claim_executions(case["worker"], 10, ["python", "repository_test"], CONTRACT)

    def reserve():
        roles[get_ident()] = "planner"
        return service.agent.reserve_planner(run["id"], 1)

    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            claiming = pool.submit(claim)
            try:
                assert held.wait(timeout=5)
                planner = pool.submit(reserve)
                assert planning.wait(timeout=5)
                _wait_for_postgres_lock(engine, planner_pid[0])
            finally:
                release.set()
            assert [row["id"] for row in claiming.result(timeout=10)] == [case["execution_id"]]
            planner.result(timeout=10)
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)
    with service.repository.sessions() as db:
        execution = db.get(SandboxExecution, reviewed["execution"]["id"])
        assert execution.state == "prepared" and execution.attempts == 0
        assert execution.claimed_by is None and execution.lease_until is None
    assert [row["id"] for row in claim()] == [reviewed["execution"]["id"]]
    service.sandbox.cancel_for_cleanup(case["owner"], reviewed["session_id"])


def test_weekly_briefing_parallel_retries_commit_one_goal_and_schedule(repository):
    from threading import Barrier

    from services.coworker.automation_repository import AutomationRepository
    from services.coworker.automation_schemas import WeeklyBriefingCreate
    from services.coworker.goal_repository import GoalRepository
    from services.coworker.models import (
        Automation, AutomationScheduleOutbox, Document, DocumentVersion, PersonalGoal,
        ProjectResource, Workspace,
    )

    settings = replace(
        repository.settings, automations_enabled=True, personal_goals_enabled=True,
        agent_runtime_enabled=True, intelligent_planner_enabled=True, agent_runtime_v3_enabled=True,
        work_services_enabled=True, context_retrieval_enabled=True,
    )
    settings.validate()
    goals = GoalRepository(repository.sessions, settings)
    schedules = AutomationRepository(repository.sessions, settings, None, None)
    user = owner(repository)
    project, doc = str(uuid4()), str(uuid4())
    with repository.sessions.begin() as db:
        workspace = db.scalar(select(Workspace.id).where(Workspace.owner_id == user))
        db.add(Project(id=project, owner_id=user, name="Weekly", idempotency_key="project-weekly",
                       fingerprint="b" * 64))
        db.add(Document(id=doc, owner_id=user, workspace_id=workspace, filename="plan.txt"))
        db.flush()
        db.add(ProjectResource(project_id=project, owner_id=user, resource_type="document", resource_id=doc))
        db.add(DocumentVersion(id=str(uuid4()), document_id=doc, owner_id=user, kind="txt",
                               state="uploaded", object_key="weekly/" + doc, sha256="f" * 64,
                               byte_size=2, expires_at=utcnow() + timedelta(days=30)))

    review = WeeklyBriefingCreate(
        project_id=project, document_ids=[doc], objective="Prepare a private report.",
        first_due_at=(utcnow() + timedelta(days=1)).replace(second=0, microsecond=0), output_language="es",
    )
    start = Barrier(6)
    def approve(_):
        start.wait(timeout=15)
        return schedules.create_weekly_briefing(goals, user, review, "weekly-message")

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(approve, range(6)))
    assert sum(created for _, created in results) == 1
    assert len({(item["goal_id"], item["id"]) for item, _ in results}) == 1
    with repository.sessions() as db:
        assert db.scalar(select(func.count()).select_from(PersonalGoal).where(PersonalGoal.owner_id == user)) == 1
        assert db.scalar(select(func.count()).select_from(Automation).where(Automation.owner_id == user)) == 1
        assert db.get(AutomationScheduleOutbox, results[0][0]["id"]).desired_revision == 1

    # Close only this synthetic schedule. Other dispatcher tests share this database.
    schedule_id = results[0][0]["id"]
    cancelled = schedules.cancel(user, schedule_id, 1)
    schedules.reconciliation_applied(schedule_id, cancelled["revision"], enabled=False)
    replay, created = schedules.create_weekly_briefing(goals, user, review, "weekly-message")
    assert not created and replay["state"] == "cancelled" and replay["id"] == schedule_id
    with repository.sessions() as db:
        outbox = db.get(AutomationScheduleOutbox, schedule_id)
        assert outbox.delivered and outbox.desired_revision == cancelled["revision"]


def test_automation_admission_lock_contention_retries_without_partial_run(repository, monkeypatch):
    from services.coworker.agent_repository import AgentRepository
    from services.coworker.automation_repository import AutomationRepository
    from services.coworker.automation_schemas import AutomationCreate
    from services.coworker.goal_repository import GoalRepository
    from services.coworker.goal_schemas import GoalCreate
    from services.coworker.models import AgentOutbox, AgentRun, Automation, AutomationOccurrence
    from services.coworker.notification_repository import NotificationRepository

    settings = replace(repository.settings, automations_enabled=True,
                       personal_goals_enabled=True, agent_runtime_enabled=True)
    agent = AgentRepository(repository.sessions, settings)
    schedules = AutomationRepository(
        repository.sessions, settings, agent, NotificationRepository(repository.sessions, settings),
    )
    user = owner(repository)
    goal, _ = GoalRepository(repository.sessions, settings).create(
        user, GoalCreate(objective="Prepare a private report."), "contention-goal",
    )
    automation, _ = schedules.create(user, AutomationCreate(
        goal_id=goal["id"], goal_revision=goal["revision"],
        schedule={"kind": "daily", "hour": 8, "minute": 0, "weekdays": []},
    ), "contention-automation")
    due = utcnow().replace(microsecond=0)
    create = agent.create

    def create_while_automation_locked(*args, **kwargs):
        # Existing admission can hold Automation and need an Account FK lock;
        # the AgentRun creation transaction owns Account already. It must
        # return retryable contention, rather than wait for the Automation row.
        with ThreadPoolExecutor(max_workers=1) as pool:
            with repository.sessions.begin() as db:
                db.scalar(select(Automation).where(
                    Automation.id == automation["id"],
                ).with_for_update())
                return pool.submit(create, *args, **kwargs).result(timeout=15)

    monkeypatch.setattr(agent, "create", create_while_automation_locked)
    pending = schedules.accept_occurrence(automation["id"], automation["revision"], due)
    assert pending["state"] == "accepting"
    assert pending["reason"] == "automation_admission_busy" and pending["run_id"] is None
    with repository.sessions.begin() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.owner_id == user)) == 0
        db.get(AutomationOccurrence, pending["occurrence_id"]).updated_at = utcnow() - timedelta(seconds=31)

    monkeypatch.setattr(agent, "create", create)
    reclaimed = [item for item in schedules.claim_buffered_occurrences() if item["automation_id"] == automation["id"]]
    assert len(reclaimed) == 1
    admitted = schedules.accept_occurrence(automation["id"], automation["revision"], due)
    assert admitted["state"] == "accepted" and admitted["occurrence_id"] == pending["occurrence_id"]
    with repository.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.owner_id == user)) == 1
        assert db.get(AgentOutbox, admitted["run_id"]) is not None
    agent.delivered(admitted["run_id"])
    with repository.sessions.begin() as db:
        db.get(AgentRun, admitted["run_id"]).state = "cancelled"
    cancelled = schedules.cancel(user, automation["id"], automation["revision"])
    schedules.reconciliation_applied(automation["id"], cancelled["revision"], enabled=False)


def test_weekly_completion_serializes_with_occurrence_publication(repository, monkeypatch):
    """A worker cannot complete in the gap after admission checks the run but before it commits."""
    from services.coworker.agent_repository import AgentRepository
    from services.coworker.automation_repository import AutomationRepository
    from services.coworker.automation_schemas import WeeklyBriefingCreate
    from services.coworker.goal_repository import GoalRepository
    from services.coworker.models import (
        AgentRun, AutomationOccurrence, Document, DocumentVersion, Notification,
        NotificationOutbox, ProjectResource, Workspace,
    )
    from services.coworker.notification_repository import NotificationRepository

    settings = replace(
        repository.settings, automations_enabled=True, personal_goals_enabled=True,
        agent_runtime_enabled=True, intelligent_planner_enabled=True, agent_runtime_v3_enabled=True,
        work_services_enabled=True, context_retrieval_enabled=True,
    )
    settings.validate()
    agent = AgentRepository(repository.sessions, settings)
    notifications = NotificationRepository(repository.sessions, settings)
    schedules = AutomationRepository(repository.sessions, settings, agent, notifications)
    goals = GoalRepository(repository.sessions, settings)
    user = owner(repository)
    project, doc = str(uuid4()), str(uuid4())
    with repository.sessions.begin() as db:
        workspace = db.scalar(select(Workspace.id).where(Workspace.owner_id == user))
        db.add(Project(id=project, owner_id=user, name="Completion contention",
                       idempotency_key="completion-project", fingerprint="b" * 64))
        db.add(Document(id=doc, owner_id=user, workspace_id=workspace, filename="plan.txt"))
        db.flush()
        db.add(ProjectResource(project_id=project, owner_id=user, resource_type="document", resource_id=doc))
        db.add(DocumentVersion(id=str(uuid4()), document_id=doc, owner_id=user, kind="txt",
                               state="uploaded", object_key="completion/" + doc, sha256="f" * 64,
                               byte_size=2, expires_at=utcnow() + timedelta(days=30)))
    review = WeeklyBriefingCreate(
        project_id=project, document_ids=[doc], objective="Prepare a private report.",
        first_due_at=(utcnow() + timedelta(days=1)).replace(second=0, microsecond=0), output_language="es",
    )
    automation, _ = schedules.create_weekly_briefing(goals, user, review, "completion-message")
    due = utcnow().replace(microsecond=0)
    engine = repository.sessions.kw["bind"]
    run_created, link_locked, release_link, worker_attempted = Event(), Event(), Event(), Event()
    identity = {}
    create = agent.create

    def record_committed_run(*args, **kwargs):
        # Construct a historical exact replay, before atomic linkage existed.
        legacy_kwargs = dict(kwargs)
        legacy_kwargs.pop("automation_occurrence_id")
        legacy_kwargs.pop("finalize_automation")
        legacy, created = create(*args, **legacy_kwargs)
        assert created
        run, replay_created = create(*args, **kwargs)
        assert not replay_created and run["id"] == legacy["id"]
        identity["run_id"] = run["id"]
        run_created.set()
        return run, replay_created

    monkeypatch.setattr(agent, "create", record_committed_run)

    def publish():
        identity["admission_thread"] = get_ident()
        return schedules.accept_occurrence(automation["id"], automation["revision"], due)

    def complete():
        identity["worker_thread"] = get_ident()
        with repository.sessions.begin() as db:
            identity["worker_pid"] = db.scalar(text("SELECT pg_backend_pid()"))
            # Inject the durable completion transition under the same run lock
            # as AgentRepository.complete_run; tool execution is not part of this
            # row-lock regression (covered separately by the Runtime tests).
            run = db.scalar(select(AgentRun).where(
                AgentRun.id == identity["run_id"],
            ).with_for_update())
            run.state = "completed"
        schedules.notify_run_completed(identity["run_id"])

    def is_run_lock(statement):
        return "cw_agent_runs" in statement and "FOR UPDATE" in statement.upper()

    def before_cursor(_conn, _cursor, statement, _params, _context, _executemany):
        if get_ident() == identity.get("worker_thread") and is_run_lock(statement):
            worker_attempted.set()

    def after_cursor(_conn, _cursor, statement, _params, _context, _executemany):
        if (get_ident() == identity.get("admission_thread") and run_created.is_set()
                and is_run_lock(statement)):
            link_locked.set()
            assert release_link.wait(15), "timed out waiting to publish the occurrence"

    event.listen(engine, "before_cursor_execute", before_cursor)
    event.listen(engine, "after_cursor_execute", after_cursor)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            published = pool.submit(publish)
            try:
                assert run_created.wait(15)
                assert link_locked.wait(15), "publication did not lock the admitted run"
                completed = pool.submit(complete)
                assert worker_attempted.wait(15)
                _wait_for_postgres_lock(engine, identity["worker_pid"])
            finally:
                release_link.set()
            accepted = published.result(timeout=15)
            completed.result(timeout=15)
    finally:
        release_link.set()
        event.remove(engine, "before_cursor_execute", before_cursor)
        event.remove(engine, "after_cursor_execute", after_cursor)

    assert accepted["state"] == "accepted" and accepted["run_id"] == identity["run_id"]
    # Replay both durable messages in parallel; the same notice is authoritative.
    with ThreadPoolExecutor(max_workers=2) as pool:
        replay = pool.submit(schedules.accept_occurrence, automation["id"], automation["revision"], due)
        callback = pool.submit(schedules.notify_run_completed, identity["run_id"])
        assert replay.result(timeout=15)["run_id"] == identity["run_id"]
        callback.result(timeout=15)
    with repository.sessions() as db:
        assert db.scalar(select(func.count()).select_from(AutomationOccurrence).where(
            AutomationOccurrence.automation_id == automation["id"],
        )) == 1
        notices = db.scalars(select(Notification).where(Notification.automation_id == automation["id"])).all()
        assert len(notices) == 1 and notices[0].kind == "automation_completed"
        assert notices[0].occurrence_id == accepted["occurrence_id"]
        assert db.get(NotificationOutbox, notices[0].id) is not None

    cancelled = schedules.cancel(user, automation["id"], automation["revision"])
    schedules.reconciliation_applied(automation["id"], cancelled["revision"], enabled=False)


@pytest.mark.parametrize("operation", ["cancel", "steer", "cancel_child"])
def test_conversation_control_does_not_deadlock_worker_with_owner_fk_lock(repository, operation):
    """Actual PostgreSQL cycle: worker locks Run/Task, controller locks Account.

    Pause the real worker after the row lock and release it only once the
    control transaction reaches that same row. The control must roll back with
    a revision conflict so the worker can still take its Account reference.
    """
    from services.coworker.agent_repository import AgentRepository
    from services.coworker.conversation_dispatch import ConversationDispatchService
    from services.coworker.conversation_repository import ConversationRepository
    from services.coworker.conversation_schemas import ConversationCreate, MessageCreate
    from services.coworker.memory_repository import MemoryRepository
    from services.coworker.memory_schemas import MemoryFactCreate
    from services.coworker.task_brief_schemas import MemoryPin
    from services.coworker.models import AgentOutbox, AgentRun, AgentStep, Task
    from uuid import UUID

    settings = replace(repository.settings, conversations_enabled=True, agent_runtime_enabled=True,
                       agent_runtime_v3_enabled=True, intelligent_planner_enabled=True,
                       agent_memory_enabled=True, work_services_enabled=True)
    repo = Repository(repository.sessions, settings)
    agent = AgentRepository(repo.sessions, settings)
    conversations = ConversationRepository(repo.sessions, settings)
    dispatch = ConversationDispatchService(repo.sessions, settings, agent)
    identity = owner(repo)
    fact = MemoryRepository(repo.sessions, settings).create(
        identity, MemoryFactCreate(namespace="project", key="selected", value="Synthetic selected fact."),
    )
    conv, _ = conversations.create(identity, ConversationCreate(title="Control contention"), "control-contention")
    msg, _ = conversations.append_message(identity, conv["id"], MessageCreate(
        text="Create a detailed report about quarterly sales", client_request_key="control-message",
    ))
    admitted, _ = dispatch.dispatch(
        identity, conv["id"], msg["id"], expected_sequence=1,
        memory_pins=[MemoryPin(fact_id=UUID(fact["id"]), expected_version=fact["version"])],
    )
    run_id = admitted["run_id"]
    ordinal = agent.append_v3_step(identity, run_id, "report.create", msg["text"])
    invocation = agent.invocation_for_step(run_id, ordinal)
    child_id = None
    if operation == "cancel_child":
        agent.begin_invocation(run_id, ordinal)
        task, _ = repo.create_task(
            identity, TaskCreate(instruction=msg["text"], notes=msg["text"]),
            "control-lock-child", enqueue=False, agent_run_id=run_id, agent_step_id=invocation["step_id"],
        )
        child_id = task["id"]
        agent.link_invocation_resource(run_id, ordinal, "task", child_id)
    before = agent.get(identity, run_id)
    target = "cw_tasks" if child_id is not None else "cw_agent_runs"
    engine = repo.sessions.kw["bind"]
    worker_locked = Event()
    control_attempted = Event()
    release_worker = Event()
    worker_thread, control_thread = [], []

    def after_cursor(_conn, _cursor, statement, _params, _context, _many):
        if (worker_thread and get_ident() == worker_thread[0] and target in statement
                and "FOR UPDATE" in statement and not worker_locked.is_set()):
            worker_locked.set()
            assert release_worker.wait(15)

    def before_cursor(_conn, _cursor, statement, _params, _context, _many):
        if (control_thread and get_ident() == control_thread[0] and target in statement
                and "FOR UPDATE" in statement):
            control_attempted.set()

    def worker_call():
        worker_thread.append(get_ident())
        if child_id is not None:
            repo.fail(child_id, "synthetic_failure", "Synthetic worker failure.")
        else:
            agent.begin_invocation(run_id, ordinal)

    def control_call(event_sequence):
        if operation == "steer":
            return dispatch.steer(identity, conv["id"], msg["id"], expected_sequence=1,
                                  expected_steering_revision=0, instruction="Prioritize Bangla.")
        return dispatch.cancel(identity, conv["id"], msg["id"], expected_sequence=1,
                               expected_event_sequence=event_sequence)

    def concurrent_control():
        control_thread.append(get_ident())
        return control_call(before["event_sequence"])

    event.listen(engine, "after_cursor_execute", after_cursor)
    event.listen(engine, "before_cursor_execute", before_cursor)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending_worker = pool.submit(worker_call)
            try:
                assert worker_locked.wait(15)
                pending_control = pool.submit(concurrent_control)
                assert control_attempted.wait(15)
                release_worker.set()
                with pytest.raises(CoworkerError) as denied:
                    pending_control.result(timeout=15)
                expected = "agent_steering_revision_conflict" if operation == "steer" else "agent_revision_conflict"
                assert denied.value.code == expected and denied.value.status_code == 409
                pending_worker.result(timeout=15)
            finally:
                release_worker.set()
    finally:
        event.remove(engine, "after_cursor_execute", after_cursor)
        event.remove(engine, "before_cursor_execute", before_cursor)

    after = agent.get(identity, run_id)
    assert after["state"] == "running" and after["steering_revision"] == 0
    with repo.sessions.begin() as db:
        assert not db.get(AgentRun, run_id).cancel_requested
        assert not db.get(AgentOutbox, run_id).delivered
        assert db.get(AgentStep, invocation["step_id"]).state == "running"
        # Neither the controller's owner lock nor its child locks leaked.
        assert db.scalar(select(Account.id).where(Account.id == identity).with_for_update(nowait=True)) == identity
        if child_id is not None:
            child = db.get(Task, child_id)
            assert child.state == "failed" and not child.cancel_requested
            assert child.error_code == "synthetic_failure"
        else:
            assert agent.invocation_for_step(run_id, ordinal)["state"] == "running"
    result = control_call(after["event_sequence"])
    if operation == "steer":
        assert result["steering_revision"] == 1
    else:
        assert result["state"] == "cancelled"
        assert control_call(after["event_sequence"])["state"] == "cancelled"


def test_schedule_run_and_start_notice_commit_together_before_ack(repository, monkeypatch):
    """The dispatch, link and notice are visible together to a second PG session."""
    from services.coworker.agent_repository import AgentRepository
    from services.coworker.automation_repository import AutomationRepository
    from services.coworker.automation_schemas import AutomationCreate
    from services.coworker.goal_repository import GoalRepository
    from services.coworker.goal_schemas import GoalCreate
    from services.coworker.models import AgentOutbox, AgentRun, AutomationOccurrence, Notification, NotificationOutbox
    from services.coworker.notification_repository import NotificationRepository

    settings = replace(repository.settings, automations_enabled=True,
                       personal_goals_enabled=True, agent_runtime_enabled=True)
    agent = AgentRepository(repository.sessions, settings)
    schedules = AutomationRepository(
        repository.sessions, settings, agent, NotificationRepository(repository.sessions, settings),
    )
    user = owner(repository)
    goal, _ = GoalRepository(repository.sessions, settings).create(
        user, GoalCreate(objective="Prepare a private report."), "atomic-goal",
    )
    automation, _ = schedules.create(user, AutomationCreate(
        goal_id=goal["id"], goal_revision=goal["revision"],
        schedule={"kind": "daily", "hour": 8, "minute": 0, "weekdays": []},
    ), "atomic-automation")
    due = utcnow().replace(microsecond=0)
    create = agent.create
    identity = {}

    def committed_ack_lost(*args, **kwargs):
        run, created = create(*args, **kwargs)
        assert created
        identity["run"] = run["id"]
        with repository.sessions() as db:
            occurrence = db.scalar(select(AutomationOccurrence).where(
                AutomationOccurrence.automation_id == automation["id"],
            ))
            assert occurrence.state == "accepted" and occurrence.run_id == run["id"]
            identity["occurrence"] = occurrence.id
            assert db.get(AgentOutbox, run["id"]) is not None
            notice = db.scalar(select(Notification).where(Notification.occurrence_id == occurrence.id))
            assert notice is not None and notice.kind == "automation_started"
            assert db.get(NotificationOutbox, notice.id) is not None
        raise ConnectionError("synthetic committed acknowledgement loss")

    monkeypatch.setattr(agent, "create", committed_ack_lost)
    try:
        with pytest.raises(ConnectionError, match="acknowledgement loss"):
            schedules.accept_occurrence(automation["id"], automation["revision"], due)
        paused = schedules.pause(user, automation["id"], automation["revision"])
        monkeypatch.setattr(agent, "create", create)
        replay = schedules.accept_occurrence(automation["id"], automation["revision"], due)
        assert replay["state"] == "accepted" and replay["replayed"]
        assert replay["run_id"] == identity["run"] and replay["occurrence_id"] == identity["occurrence"]
        with repository.sessions() as db:
            assert db.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.owner_id == user)) == 1
            assert db.scalar(select(func.count()).select_from(Notification).where(Notification.automation_id == automation["id"])) == 1
    finally:
        if "run" in identity:
            agent.delivered(identity["run"])
            with repository.sessions.begin() as db:
                db.get(AgentRun, identity["run"]).state = "cancelled"
        current = schedules.get(user, automation["id"])
        cancelled = schedules.cancel(user, automation["id"], current["revision"])
        schedules.reconciliation_applied(automation["id"], cancelled["revision"], enabled=False)


@pytest.mark.parametrize("revoked", ["grant", "connection", "busy_grant", "busy_connection"])
def test_connected_read_lock_refreshes_preloaded_identity_after_revocation(repository, revoked):
    """A committed revocation must defeat an earlier ORM identity-map read."""
    owner_id = owner(repository)
    settings = replace(repository.settings, connector_reads_enabled=True)
    permissions = PermissionGateway(repository.sessions, settings)
    spec = connector_read_capability("google", "calendar_read")
    connection_id, grant_id = str(uuid4()), str(uuid4())
    with repository.sessions.begin() as db:
        db.add(Connection(
            id=connection_id, owner_id=owner_id, provider="google", capability="calendar_read",
            subject="synthetic-postgres-calendar", email="calendar@example.test",
            scopes=list(spec.required_scopes), token_ciphertext="synthetic-sealed-credential", active=True,
        ))
        db.flush()
        db.add(ConnectorReadGrant(
            id=grant_id, owner_id=owner_id, connection_id=connection_id,
            idempotency_key="reuse-test-" + grant_id, fingerprint="a" * 64,
            provider="google", capability="calendar_read", operation=spec.operation,
            contract_version=spec.version, audience=spec.audience,
            required_scopes=list(spec.required_scopes), purpose="agent_context", destination="planner_context",
            state="active", expires_at=utcnow() + timedelta(hours=1),
        ))
    if revoked.startswith("busy_"):
        from sqlalchemy.exc import OperationalError

        with repository.sessions.begin() as holder:
            model, key = (ConnectorReadGrant, grant_id) if revoked == "busy_grant" else (Connection, connection_id)
            holder.scalar(select(model).where(model.id == key).with_for_update())
            with pytest.raises(OperationalError) as busy:
                with repository.sessions.begin() as contender:
                    permissions.validate_read_grant_in_session(contender, owner_id, grant_id, nowait=True)
            assert busy.value.orig.sqlstate == "55P03"
        # Normal authorization succeeds after the competing transaction exits.
        with repository.sessions.begin() as retry:
            assert permissions.validate_read_grant_in_session(retry, owner_id, grant_id, nowait=True)["id"] == grant_id
        return
    with repository.sessions.begin() as first:
        if revoked == "grant":
            cached = first.get(ConnectorReadGrant, grant_id)
            with repository.sessions.begin() as second:
                second.get(ConnectorReadGrant, grant_id).state = "revoked"
            assert cached.state == "active"
        else:
            cached = first.get(Connection, connection_id)
            with repository.sessions.begin() as second:
                second.get(Connection, connection_id).active = False
            assert cached.active
        with pytest.raises(CoworkerError) as denied:
            permissions.validate_read_grant_in_session(first, owner_id, grant_id)
        assert denied.value.code == "connector_read_revoked"
