"""One-time, guarded 0070 -> 0073 staging Alembic upgrade after a verified backup."""
import argparse
from hashlib import sha256
import os
from pathlib import Path
import re
from scripts.staging_prerequisite_preflight import PreflightFailure, STAGING_DB_USER, _validate_postgresql_url

OWNER = "postgres." + STAGING_DB_USER.split(".",1)[1]
SOURCE = "0070"
TARGET = "0073_worker_runtime_identity"


class GuardError(RuntimeError):
    pass


def validate_urls(runtime, owner):
    scheme, sep, remaining = owner.partition("://")
    if not sep or not remaining.startswith(OWNER + ":"):
        raise GuardError("The migration URL must authenticate the reviewed staging schema owner.")
    try:
        _validate_postgresql_url(runtime)
        _validate_postgresql_url(scheme + sep + STAGING_DB_USER + remaining[len(OWNER):])
    except PreflightFailure:
        raise GuardError("Both URLs must use the pinned staging session pooler and verified TLS.") from None


def validate_dispatch(env):
    for field, value in (
        ("GITHUB_REPOSITORY","rumman52/Shuddho"),("GITHUB_REF","refs/heads/main"),
        ("SHUDDHO_COWORKER_ENV","staging"),("COMPETITION_CONFIRM","BACKUP_AND_MIGRATE"),
        ("COMPETITION_WRITERS_QUIESCED","true"),
    ):
        if env.get(field)!=value:
            raise GuardError(f"Required migration guard: {field}.")
    if not re.fullmatch(r"[a-f0-9]{40}",env.get("GITHUB_SHA","")):
        raise GuardError("A pinned main revision is required.")
    if not re.fullmatch(r"[1-9][0-9]*",env.get("COMPETITION_BACKUP_ARTIFACT_ID","")):
        raise GuardError("Successful encrypted backup artifact upload is required.")


def verify_owner(baseline, expected, actual, fingerprint, user, owner):
    if user!="postgres" or owner!="postgres":
        raise GuardError("Credential is not the reviewed staging schema owner.")
    if baseline.get("source_database_fingerprint")!=fingerprint:
        raise GuardError("Owner connection is not the backed-up database.")
    if expected.get("revision")!=SOURCE or actual!=expected:
        raise GuardError("Live staging inventory differs from the verified 0070 backup.")


def apply(root: Path, env):
    validate_dispatch(env)
    runtime=env.get("SHUDDHO_COWORKER_DATABASE_URL","")
    owner=env.get("PA10_STAGING_MIGRATION_DATABASE_URL","")
    validate_urls(runtime,owner)
    from services.coworker.config import Settings, _normalize_database_url
    from services.coworker.database import session_factory
    from services.coworker.migrate import check, upgrade
    from scripts.staging_backup_restore import attest_original
    from scripts.staging_postgres_backup import inventory
    from scripts.staging_preseed_baseline import attest_preseed_baseline, read_original_attestation
    from scripts.staging_migration_alignment import migration_graph

    _, head=migration_graph()
    if head!=TARGET:
        raise GuardError("Code migration head is not the reviewed 0073 revision.")
    receipt=root/"original-db"/"verification.json"
    archive=root/"original-db"/"coworker.dump"
    objects=root/"original-empty-objects"
    baseline,expected=attest_preseed_baseline(receipt,archive,objects)
    read_original_attestation(root/"original-attestation.json",baseline)
    # Re-read source DB and complete private bucket after archive publication.
    attest_original(Settings.from_env(), root/"fresh-pre-migration-attestation.json",
                    original_postgres_verification=receipt,original_postgres_archive=archive,
                    original_object_archive=objects)
    owner_url=_normalize_database_url(owner,"staging")
    engine=session_factory(owner_url).kw["bind"]
    try:
        conn=engine.raw_connection()
        try:
            dbapi=conn.driver_connection
            dbapi.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            user, schema_owner, address, port, database=dbapi.execute(
                "SELECT current_user, pg_get_userbyid(nspowner), "
                "coalesce(inet_server_addr()::text, 'local'), coalesce(inet_server_port(), 0), current_database() "
                "FROM pg_namespace WHERE nspname = 'shuddho_coworker'"
            ).fetchone()
            verify_owner(baseline,expected,inventory(dbapi),
                         sha256(f"{address}|{port}|{database}".encode()).hexdigest(),user,schema_owner)
            dbapi.rollback()
        finally:
            conn.close()
    finally:
        engine.dispose()
    # Operator must keep all staging writers quiesced throughout. The existing
    # Alembic upgrade serializes and applies the exact checked-in migrations.
    upgrade(owner_url)
    runtime_url=_normalize_database_url(runtime,"staging")
    check(runtime_url)
    engine=session_factory(runtime_url).kw["bind"]
    try:
        conn=engine.raw_connection()
        try:
            dbapi=conn.driver_connection
            dbapi.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            if inventory(dbapi).get("revision")!=TARGET:
                raise GuardError("Runtime cannot read the expected upgraded inventory.")
            dbapi.rollback()
        finally:
            conn.close()
    finally:
        engine.dispose()
    print("Verified 0070 -> 0073 using the staging runtime role.")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup-root",type=Path,required=True)
    args=parser.parse_args()
    try:
        apply(args.backup_root,dict(os.environ))
    except GuardError as e:
        raise SystemExit(str(e)) from None
    except Exception as e:
        raise SystemExit(f"Migration/verification failed ({type(e).__name__}); inspect the actual schema before retry.") from None


if __name__=="__main__":
    main()
