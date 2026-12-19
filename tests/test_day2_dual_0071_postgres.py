"""Offline Day 2: exercise both 0071 parents on separate disposable PostgreSQL databases.

These are *not* restored Supabase staging copies and do not authorize live DDL.
"""
from __future__ import annotations

import os
import uuid
from contextlib import contextmanager

import pytest

pytest.importorskip("sqlalchemy", reason="Install coworker extra for PostgreSQL migration rehearsal")
pytest.importorskip("alembic", reason="Install coworker extra for PostgreSQL migration rehearsal")
pytest.importorskip("psycopg", reason="Install coworker extra for PostgreSQL migration rehearsal")

import psycopg
from psycopg import sql
from alembic import command
from sqlalchemy.engine import make_url

from scripts.staging_postgres_backup import inventory
from services.coworker.migrate import (
    DatabaseReadinessError,
    check as check_current_revision,
    migration_config,
)

pytestmark = [
    pytest.mark.coworker_integration,
    pytest.mark.skipif(
        not os.getenv("SHUDDHO_TEST_POSTGRES_URL"),
        reason="Requires a disposable PostgreSQL 17 or 18 CI service",
    ),
]

MERGE = "0072_merge_0071_heads"
HEAD = "0073_worker_runtime_identity"
IDENTITY_COLUMNS = {("cw_worker_instances", key) for key in (
    "build_digest", "schema_revision", "model_provider", "model_id", "runtime_identity_sha256",
)}
PARENTS = ("0071", "0071_project_scoped_goals")
NEW_COLUMNS = {
    ("cw_agent_runs", "planner_input_tokens"),
    ("cw_agent_runs", "planner_output_tokens"),
    ("cw_model_attempts", "input_tokens"),
    ("cw_model_attempts", "output_tokens"),
    ("cw_personal_goals", "project_id"),
}
INDEX = "cw_personal_goals_owner_project_state"
FK = "fk_cw_personal_goals_project_owner"


def _psycopg_url(sqlalchemy_url: str) -> str:
    return sqlalchemy_url.replace("postgresql+psycopg://", "postgresql://", 1)


@contextmanager
def _disposable_database():
    """Each branch gets its own database, never an existing schema in place."""
    root_url = make_url(os.environ["SHUDDHO_TEST_POSTGRES_URL"])
    if (
        root_url.drivername != "postgresql+psycopg"
        or root_url.host not in {"localhost", "127.0.0.1", "::1"}
        or not root_url.database
        or not root_url.database.endswith("_test")
        or root_url.query
        or any(os.getenv(name) for name in ("PGHOSTADDR", "PGSERVICE"))
    ):
        raise RuntimeError(
            "Day 2 migration rehearsal requires a disposable loopback PostgreSQL _test "
            "database; remote, maintenance and managed staging URLs are forbidden."
        )
    expected_major = os.getenv("SHUDDHO_TEST_POSTGRES_MAJOR")
    if expected_major is not None and expected_major not in {"17", "18"}:
        raise RuntimeError("Day 2 rehearsal expected server major must be 17 or 18.")
    db_name = "day2_dual_0071_" + uuid.uuid4().hex[:20]
    admin_dsn = _psycopg_url(root_url.render_as_string(hide_password=False))
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        # Confirm the server actually reached, not just the container tag or URL.
        if expected_major is not None and admin.info.server_version // 10000 != int(expected_major):
            raise RuntimeError("Day 2 rehearsal connected to the wrong server major.")
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    try:
        yield root_url.set(database=db_name).render_as_string(hide_password=False)
    finally:
        # CI's disposable PostgreSQL user is the docker service's administrator.
        # FORCE releases any accidentally retained pooled test connections.
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(db_name))
            )


def _assert_worker_identity_guards(db, *, installed: bool) -> None:
    """Check real catalog effects of 0073, including downgrade cleanup."""
    checks = db.execute(
        "SELECT contype::text, convalidated FROM pg_constraint "
        "WHERE conrelid = 'shuddho_coworker.cw_worker_instances'::regclass "
        "AND conname = 'ck_cw_worker_runtime_identity_complete'"
    ).fetchall()
    triggers = db.execute(
        "SELECT t.tgenabled::text, t.tgtype, t.tgisinternal, n.nspname, p.proname "
        "FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid "
        "JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE t.tgrelid = 'shuddho_coworker.cw_worker_instances'::regclass "
        "AND t.tgname = 'cw_worker_runtime_identity_guard'"
    ).fetchall()
    functions = db.execute(
        "SELECT pronargs, prorettype::regtype::text FROM pg_proc "
        "WHERE pronamespace = 'shuddho_coworker'::regnamespace "
        "AND proname = 'cw_enforce_worker_runtime_identity'"
    ).fetchall()
    if installed:
        assert checks == [("c", True)], "0073 worker identity CHECK must be validated"
        # pg_trigger.tgtype bits: ROW (1), BEFORE (2), INSERT (4), UPDATE (16).
        assert triggers == [
            ("O", 23, False, "shuddho_coworker", "cw_enforce_worker_runtime_identity")
        ], "0073 worker identity trigger must enforce INSERT and UPDATE"
        assert functions == [(0, "trigger")]
    else:
        assert checks == [] and triggers == [] and functions == [], (
            "0073 worker identity guards must not exist before upgrade or after rollback"
        )


def _readback(
    url: str, *, expect_worker_identity: bool
) -> tuple[dict, set[tuple[str, str]], set[str], set[str]]:
    with psycopg.connect(_psycopg_url(url)) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        manifest = inventory(db)
        _assert_worker_identity_guards(db, installed=expect_worker_identity)
        cols = {
            (table, column)
            for table, column in db.execute(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = 'shuddho_coworker'"
            ).fetchall()
        }
        indexes = {
            name for (name,) in db.execute(
                "SELECT indexname FROM pg_indexes "
                "WHERE schemaname = 'shuddho_coworker'"
            ).fetchall()
        }
        constraints = {
            name for (name,) in db.execute(
                "SELECT conname FROM pg_constraint "
                "WHERE connamespace = 'shuddho_coworker'::regnamespace"
            ).fetchall()
        }
        return manifest, cols, indexes, constraints


def _data_only(snapshot: dict) -> dict:
    """Only the Alembic revision row is expected to change across DDL."""
    return {
        name: summary for name, summary in snapshot["tables"].items()
        if name != "cw_alembic_version"
    }


def _seed_synthetic_account(url: str) -> tuple[str, str, str]:
    sample = (
        "day2-test-" + uuid.uuid4().hex,
        "https://synthetic.identity.example.test/auth/v1",
        "day2-local-only",
    )
    with psycopg.connect(_psycopg_url(url)) as db:
        db.execute(
            "INSERT INTO shuddho_coworker.cw_accounts "
            "(id, issuer, subject, storage_bytes, preferences, created_at) "
            "VALUES (%s, %s, %s, 0, '{}'::json, now())",
            sample,
        )
    return sample


def _old_reader(url: str, expected_account: tuple[str, str, str]) -> None:
    with psycopg.connect(_psycopg_url(url)) as db:
        rows = db.execute(
            "SELECT id, issuer, subject FROM shuddho_coworker.cw_accounts"
        ).fetchall()
        assert rows == [expected_account], "Legacy account reader changed across migration"


@pytest.mark.parametrize("first_parent", PARENTS)
def test_dual_0071_first_parent_upgrade_merge_rollback_and_replay(first_parent):
    with _disposable_database() as url:
        config = migration_config(url)
        command.upgrade(config, "0070")
        sample = _seed_synthetic_account(url)
        baseline, initial_columns, initial_indexes, initial_constraints = _readback(
            url, expect_worker_identity=False
        )
        assert baseline["revision"] == "0070"
        assert baseline["tables"]["cw_accounts"]["rows"] == 1
        assert not (NEW_COLUMNS & initial_columns)
        assert INDEX not in initial_indexes and FK not in initial_constraints

        # Both migrations really execute, starting from *different* parents.
        command.upgrade(config, first_parent)
        single, columns, indexes, constraints = _readback(url, expect_worker_identity=False)
        assert single["revision"] == first_parent
        assert _data_only(single) == _data_only(baseline)
        if first_parent == "0071":
            assert NEW_COLUMNS - {("cw_personal_goals", "project_id")} <= columns
            assert ("cw_personal_goals", "project_id") not in columns
            assert INDEX not in indexes and FK not in constraints
        else:
            assert ("cw_personal_goals", "project_id") in columns
            assert INDEX in indexes and FK in constraints
            assert ("cw_agent_runs", "planner_input_tokens") not in columns
        _old_reader(url, sample)

        command.upgrade(config, MERGE)
        intermediate, columns, indexes, constraints = _readback(url, expect_worker_identity=False)
        assert intermediate["revision"] == MERGE
        assert NEW_COLUMNS <= columns and not (IDENTITY_COLUMNS & columns)
        assert _data_only(intermediate) == _data_only(baseline)
        command.upgrade(config, "head")
        merged, columns, indexes, constraints = _readback(url, expect_worker_identity=True)
        assert merged["revision"] == HEAD
        assert IDENTITY_COLUMNS <= columns
        assert NEW_COLUMNS <= columns
        assert INDEX in indexes and FK in constraints
        assert _data_only(merged) == _data_only(baseline)
        check_current_revision(url)
        _old_reader(url, sample)

        # Idempotent replay must not duplicate data or change the ledger.
        command.upgrade(config, "head")
        assert _readback(url, expect_worker_identity=True)[0] == merged

        command.downgrade(config, "0070")
        rolled_back, columns, indexes, constraints = _readback(url, expect_worker_identity=False)
        assert rolled_back["revision"] == "0070"
        assert _data_only(rolled_back) == _data_only(baseline)
        assert not ((NEW_COLUMNS | IDENTITY_COLUMNS) & columns)
        assert INDEX not in indexes and FK not in constraints
        with pytest.raises(DatabaseReadinessError, match="migration revision"):
            check_current_revision(url)
        _old_reader(url, sample)

        command.upgrade(config, "head")
        replayed, columns, indexes, constraints = _readback(url, expect_worker_identity=True)
        assert replayed == merged
        assert (NEW_COLUMNS | IDENTITY_COLUMNS) <= columns
        assert INDEX in indexes and FK in constraints
        check_current_revision(url)
        _old_reader(url, sample)


@contextmanager
def _disposable_database_roles():
    """Provision separate non-privileged logins in the disposable cluster only."""
    created_roles: list[str] = []
    root_url = None
    try:
        with _disposable_database() as admin_url:
            # _disposable_database has already validated the local destination
            # and expected server major before any database or role is created.
            root_url = _psycopg_url(make_url(
                os.environ["SHUDDHO_TEST_POSTGRES_URL"]
            ).render_as_string(hide_password=False))
            database_url = make_url(admin_url)
            role_urls = []
            with psycopg.connect(_psycopg_url(admin_url), autocommit=True) as admin:
                for purpose in ("migration", "runtime"):
                    role = f"day2_{purpose}_{uuid.uuid4().hex}"
                    password = uuid.uuid4().hex
                    admin.execute(
                        sql.SQL(
                            "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                            "NOREPLICATION NOBYPASSRLS PASSWORD {}"
                        ).format(sql.Identifier(role), sql.Literal(password))
                    )
                    created_roles.append(role)
                    role_urls.append(database_url.set(username=role, password=password))
                # The migration login owns its schema, not the cluster or DB.
                admin.execute(
                    sql.SQL("GRANT CREATE ON DATABASE {} TO {}").format(
                        sql.Identifier(database_url.database), sql.Identifier(created_roles[0])
                    )
                )
            yield tuple(url.render_as_string(hide_password=False) for url in role_urls)
        # Drop the disposable database first, releasing all role dependencies.
    finally:
        if created_roles:
            assert root_url is not None
            with psycopg.connect(root_url, autocommit=True) as admin:
                for role in reversed(created_roles):
                    admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


@pytest.mark.skipif(
    not os.getenv("SHUDDHO_TEST_POSTGRES_URL"),
    reason="Requires a disposable PostgreSQL 17 or 18 CI service",
)
def test_clean_setup_with_separate_migration_and_runtime_roles():
    """A fresh install must work without superuser/runtime DDL privileges."""
    with _disposable_database_roles() as (migration_url, runtime_url):
        migration_role = make_url(migration_url).username
        runtime_role = make_url(runtime_url).username

        # A brand-new database is not ready; checking it must not create a schema.
        with pytest.raises(DatabaseReadinessError, match="private Coworker schema"):
            check_current_revision(runtime_url)
        with psycopg.connect(_psycopg_url(migration_url)) as owner:
            assert owner.execute(
                "SELECT to_regnamespace('shuddho_coworker')"
            ).fetchone() == (None,)

        # Exercise a direct base-to-head migration as a separate, restricted
        # schema owner rather than the CI cluster's administrator.
        command.upgrade(migration_config(migration_url), "head")
        with psycopg.connect(_psycopg_url(migration_url)) as owner:
            assert owner.execute(
                "SELECT current_user, pg_get_userbyid(nspowner) FROM pg_namespace "
                "WHERE nspname = 'shuddho_coworker'"
            ).fetchone() == (migration_role, migration_role)
            application_tables = [
                sql.Identifier("shuddho_coworker", table)
                for (table,) in owner.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'shuddho_coworker' AND table_type = 'BASE TABLE' "
                    "AND table_name <> 'cw_alembic_version'"
                ).fetchall()
            ]
            assert application_tables
            recipient = sql.Identifier(runtime_role)
            owner.execute(sql.SQL("GRANT USAGE ON SCHEMA shuddho_coworker TO {}").format(recipient))
            owner.execute(
                sql.SQL("GRANT SELECT ON shuddho_coworker.cw_alembic_version TO {}").format(recipient)
            )
            owner.execute(
                sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON {} TO {}").format(
                    sql.SQL(", ").join(application_tables), recipient
                )
            )

        baseline, columns, indexes, constraints = _readback(
            migration_url, expect_worker_identity=True
        )
        assert baseline["revision"] == HEAD
        assert (NEW_COLUMNS | IDENTITY_COLUMNS) <= columns
        assert INDEX in indexes and FK in constraints
        check_current_revision(runtime_url)

        # Read/write application data with the actual runtime login.
        sample = _seed_synthetic_account(runtime_url)
        _old_reader(runtime_url, sample)
        with psycopg.connect(_psycopg_url(runtime_url), autocommit=True) as runtime:
            assert runtime.execute("SELECT current_user").fetchone() == (runtime_role,)
            assert runtime.execute(
                "UPDATE shuddho_coworker.cw_accounts SET storage_bytes = 1 WHERE id = %s "
                "RETURNING storage_bytes", (sample[0],)
            ).fetchone() == (1,)
            assert runtime.execute(
                "DELETE FROM shuddho_coworker.cw_accounts WHERE id = %s", (sample[0],)
            ).rowcount == 1

            # Runtime cannot create or alter private tables or mutate the
            # migration ledger. Use real database error codes, not mocks.
            for statement in (
                "CREATE SCHEMA unexpected_schema",
                "CREATE TABLE shuddho_coworker.unexpected_table (id int)",
                "ALTER TABLE shuddho_coworker.cw_accounts ADD COLUMN unexpected int",
                "INSERT INTO shuddho_coworker.cw_alembic_version (version_num) SELECT 'unexpected' WHERE false",
                "UPDATE shuddho_coworker.cw_alembic_version SET version_num = 'unexpected' WHERE false",
                "DELETE FROM shuddho_coworker.cw_alembic_version WHERE false",
                "TRUNCATE shuddho_coworker.cw_alembic_version",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    runtime.execute(statement)
        check_current_revision(runtime_url)
        assert _readback(migration_url, expect_worker_identity=True)[0] == baseline


@pytest.mark.parametrize("unsafe_url", [
    "postgresql+psycopg://example:pw@aws-0-us-west-1.pooler.supabase.com:5432/shuddho_coworker_test",
    "postgresql+psycopg://example:pw@localhost:5432/postgres",
    "postgresql+psycopg://example:pw@127.0.0.2:5432/shuddho_coworker_test",
    "postgresql+psycopg://example:pw@localhost:5432/shuddho_coworker_prod",
    "sqlite:////tmp/shuddho_coworker_test",
])
def test_rehearsal_rejects_nonlocal_or_non_test_urls_before_opening_database(monkeypatch, unsafe_url):
    monkeypatch.setenv("SHUDDHO_TEST_POSTGRES_URL", unsafe_url)
    monkeypatch.setattr(
        psycopg, "connect",
        lambda *_args, **_kwargs: pytest.fail("A database connection was attempted"),
    )
    with pytest.raises(RuntimeError, match="disposable loopback"):
        with _disposable_database():
            pytest.fail("Unsafe database URL was accepted")


@pytest.mark.parametrize("option", ["host", "hostaddr", "dbname", "service", "options"])
def test_rehearsal_rejects_query_overrides_before_connecting(monkeypatch, option):
    monkeypatch.setenv(
        "SHUDDHO_TEST_POSTGRES_URL",
        f"postgresql+psycopg://test:pw@localhost:5432/shuddho_coworker_test?{option}=unsafe",
    )
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: pytest.fail("Unexpected database connection"))
    with pytest.raises(RuntimeError, match="disposable loopback"):
        with _disposable_database():
            pytest.fail("Unsafe query override accepted")


@pytest.mark.parametrize("name", ["PGHOSTADDR", "PGSERVICE"])
def test_rehearsal_rejects_libpq_destination_overrides(monkeypatch, name):
    monkeypatch.setenv("SHUDDHO_TEST_POSTGRES_URL", "postgresql+psycopg://test:pw@localhost:5432/shuddho_coworker_test")
    monkeypatch.setenv(name, "unsafe")
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: pytest.fail("Unexpected database connection"))
    with pytest.raises(RuntimeError, match="disposable loopback"):
        with _disposable_database():
            pytest.fail("Unsafe libpq override accepted")


@pytest.mark.parametrize("expected,actual", [("17", 180001), ("18", 170011)])
def test_rehearsal_rejects_wrong_server_major_before_ddl(monkeypatch, expected, actual):
    from types import SimpleNamespace

    monkeypatch.setenv("SHUDDHO_TEST_POSTGRES_URL", "postgresql+psycopg://test:pw@localhost:5432/shuddho_coworker_test")
    monkeypatch.setenv("SHUDDHO_TEST_POSTGRES_MAJOR", expected)

    @contextmanager
    def fake_connect(*_args, **_kwargs):
        yield SimpleNamespace(
            info=SimpleNamespace(server_version=actual),
            execute=lambda *_a, **_k: pytest.fail("DDL attempted on the wrong server major"),
        )

    monkeypatch.setattr(psycopg, "connect", fake_connect)
    with pytest.raises(RuntimeError, match="server major"):
        with _disposable_database():
            pytest.fail("Wrong server version accepted")


@pytest.mark.parametrize("expected", ["", "017", "16", "19", "17.11"])
def test_rehearsal_rejects_invalid_expected_server_major_before_connecting(monkeypatch, expected):
    monkeypatch.setenv("SHUDDHO_TEST_POSTGRES_URL", "postgresql+psycopg://test:pw@localhost:5432/shuddho_coworker_test")
    monkeypatch.setenv("SHUDDHO_TEST_POSTGRES_MAJOR", expected)
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: pytest.fail("Unexpected database connection"))
    with pytest.raises(RuntimeError, match="server major"):
        with _disposable_database():
            pytest.fail("Invalid server major accepted")
