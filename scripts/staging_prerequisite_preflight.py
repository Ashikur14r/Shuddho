from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

if __package__:
    from .staging_release_evidence import StagingReleaseEvidenceError, write_private_json
else:
    # The PA-10 workflow also invokes this file directly.
    from staging_release_evidence import StagingReleaseEvidenceError, write_private_json

EXPECTED_BUCKET = "shuddho-coworker-staging"
EXPECTED_REGION = "us-west-1"
EXPECTED_TASK_QUEUE = "shuddho-documents-v1"
EXPECTED_ENVIRONMENT = "staging"
EXPECTED_AUTH_AUDIENCE = "authenticated"
# Day 2 is bound to one approved Supabase staging project, not any public HTTPS host.
EXPECTED_AUTH_ISSUER = "https://bsmbvjenpvcyfjzwtuax.supabase.co/auth/v1"
EXPECTED_S3_ENDPOINT = "https://bsmbvjenpvcyfjzwtuax.storage.supabase.co/storage/v1/s3"
POSTGRES_SCHEMES = {"postgres", "postgresql", "postgresql+psycopg"}
STAGING_DB_HOST = "aws-0-us-west-1.pooler.supabase.com"
STAGING_DB_USER = "shuddho_staging_runtime.bsmbvjenpvcyfjzwtuax"
REQUIRED_SECRETS = (
    "RENDER_API_KEY",
    "SHUDDHO_TEMPORAL_ADDRESS",
    "SHUDDHO_TEMPORAL_NAMESPACE",
    "SHUDDHO_TEMPORAL_API_KEY",
    "SHUDDHO_STAGING_S3_ACCESS_KEY_ID",
    "SHUDDHO_STAGING_S3_SECRET_ACCESS_KEY",
)


# Hosted processes consume the boto3 environment pair, not PA-10 aliases.
HOSTED_REQUIRED_SECRETS = (
    "SHUDDHO_TEMPORAL_ADDRESS",
    "SHUDDHO_TEMPORAL_NAMESPACE",
    "SHUDDHO_TEMPORAL_API_KEY",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
)


class PreflightFailure(RuntimeError):
    pass


def _require_present(env: dict[str, str], name: str) -> None:
    value = env.get(name, "")
    if not isinstance(value, str) or not value.strip():
        raise PreflightFailure(f"BLOCKED_EXTERNAL — {name} REQUIRED")


def _has_whitespace_or_control(value: str) -> bool:
    return any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)


def _validate_temporal_address(value: str) -> None:
    candidate = value.strip()
    # A staging credential must not be silently redirected by whitespace.
    if candidate != value:
        raise PreflightFailure("SHUDDHO_TEMPORAL_ADDRESS must not have surrounding whitespace.")
    if "://" in candidate:
        raise PreflightFailure(
            "SHUDDHO_TEMPORAL_ADDRESS must be host:port, not an HTTP(S) URL."
        )
    if any(char.isspace() for char in candidate):
        raise PreflightFailure("SHUDDHO_TEMPORAL_ADDRESS must not contain whitespace.")
    if any(char in candidate for char in "/@?#"):
        raise PreflightFailure(
            "SHUDDHO_TEMPORAL_ADDRESS must contain only a host and port."
        )
    if ":" not in candidate:
        raise PreflightFailure("SHUDDHO_TEMPORAL_ADDRESS must include a port.")
    host, port_text = candidate.rsplit(":", 1)
    if not host or re.fullmatch(r"[0-9]{1,5}", port_text) is None:
        raise PreflightFailure("SHUDDHO_TEMPORAL_ADDRESS must be host:port.")
    port = int(port_text)
    if port < 1 or port > 65535:
        raise PreflightFailure("SHUDDHO_TEMPORAL_ADDRESS port is outside 1..65535.")

    # Check public DNS hostname syntax before a credentialed Temporal session.
    # This is only a static shape check, not DNS or certificate verification.
    labels = host.lower().split(".")
    if (
        len(host) > 253
        or len(labels) < 2
        or host.lower().endswith((".local", ".localhost", ".internal", ".home.arpa"))
        or all(re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]+)", label) for label in labels)
        or any(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) is None
            for label in labels
        )
    ):
        raise PreflightFailure(
            "SHUDDHO_TEMPORAL_ADDRESS must use a public DNS hostname, not a local or IP destination."
        )


def _validate_https_endpoint(value: str, name: str) -> None:
    # urlparse silently removes CR, LF and TAB; inspect the raw value first.
    if value != value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise PreflightFailure(f"{name} must not contain whitespace or control characters.")
    try:
        parsed = urlparse(value)
        port = parsed.port
        host = parsed.hostname
    except ValueError:
        raise PreflightFailure(f"{name} must be a valid HTTPS endpoint.") from None
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise PreflightFailure(
            f"{name} must be an HTTPS endpoint without credentials, query or fragment."
        )

    # A shape check cannot prevent DNS rebinding; it can reject obvious local
    # destinations and IP literals before a credentialed provider is configured.
    labels = host.split(".")
    if (
        len(host) > 253
        or len(labels) < 2
        # Reject resolver-compatible decimal, octal and hexadecimal IPv4 forms.
        or all(re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]+)", label) for label in labels)
        or host.endswith((".local", ".localhost", ".internal", ".home.arpa"))
        or any(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) is None
            for label in labels
        )
    ):
        raise PreflightFailure(f"{name} must use a public DNS hostname, not a local or IP destination.")


def _validate_postgresql_url(value: str) -> None:
    message = (
        "SHUDDHO_COWORKER_DATABASE_URL must use the Shuddho staging Supabase session pooler "
        "with the runtime role, port 5432, and sslmode=verify-full."
    )
    # The runtime normalizes only the exact lowercase schemes and SQLAlchemy
    # uses a different userinfo parser. Reject ambiguous raw input before
    # urllib can normalize it into an apparently approved destination.
    if _has_whitespace_or_control(value) or not value.startswith(
        tuple(scheme + "://" for scheme in POSTGRES_SCHEMES)
    ):
        raise PreflightFailure(message)
    try:
        parsed = urlparse(value)
        port = parsed.port
    except ValueError:
        raise PreflightFailure(message) from None
    tls = parse_qs(parsed.query, keep_blank_values=True)
    if (
        parsed.scheme not in POSTGRES_SCHEMES
        or parsed.hostname != STAGING_DB_HOST
        or parsed.netloc.count("@") != 1
        or parsed.username != STAGING_DB_USER
        or not parsed.password
        or "\x00" in unquote(parsed.password)
        or port != 5432
        or parsed.path != "/postgres"
        or parsed.fragment
        or parsed.params
        or set(tls) != {"sslmode", "sslrootcert"}
        or tls["sslmode"] != ["verify-full"]
        or tls["sslrootcert"] != ["infra/supabase-root-2021.pem"]
    ):
        raise PreflightFailure(message)


def validate(env: dict[str, str], *, credential_scope: str = "actions") -> dict:
    if credential_scope == "actions":
        required = REQUIRED_SECRETS
    elif credential_scope == "hosted":
        required = HOSTED_REQUIRED_SECRETS
        # boto3 accepts both token names. The reviewed staging contract uses
        # only the server-side SigV4 pair, not temporary session credentials.
        for name in ("AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
            if env.get(name, ""):
                raise PreflightFailure(f"{name} must be unset for hosted staging SigV4 credentials.")
    else:
        raise PreflightFailure("Unknown credential scope; use actions or hosted.")
    for name in required:
        _require_present(env, name)

    # Runtime Settings consume these values verbatim (TLS only lowercases).
    # Do not certify a trimmed configuration that will not actually be used.
    environment = env.get("SHUDDHO_COWORKER_ENV", "")
    if environment != EXPECTED_ENVIRONMENT:
        raise PreflightFailure("SHUDDHO_COWORKER_ENV must be staging.")

    _validate_postgresql_url(env.get("SHUDDHO_COWORKER_DATABASE_URL", ""))
    issuer = env.get("SHUDDHO_AUTH_ISSUER", "")
    _validate_https_endpoint(issuer, "SHUDDHO_AUTH_ISSUER")
    if issuer != EXPECTED_AUTH_ISSUER:
        raise PreflightFailure(
            "SHUDDHO_AUTH_ISSUER must exactly match the approved Supabase staging issuer."
        )
    audience = env.get("SHUDDHO_AUTH_AUDIENCE", "")
    if audience != EXPECTED_AUTH_AUDIENCE:
        raise PreflightFailure("SHUDDHO_AUTH_AUDIENCE must be authenticated.")

    _validate_temporal_address(env["SHUDDHO_TEMPORAL_ADDRESS"])

    namespace = env["SHUDDHO_TEMPORAL_NAMESPACE"]
    if not namespace or _has_whitespace_or_control(namespace):
        raise PreflightFailure(
            "SHUDDHO_TEMPORAL_NAMESPACE must be a non-empty namespace without whitespace or control characters."
        )

    tls = env.get("SHUDDHO_TEMPORAL_TLS", "").lower()
    if tls != "true":
        raise PreflightFailure("SHUDDHO_TEMPORAL_TLS must be true for controlled staging.")

    task_queue = env.get("SHUDDHO_TEMPORAL_TASK_QUEUE", "")
    if task_queue != EXPECTED_TASK_QUEUE:
        raise PreflightFailure(
            f"SHUDDHO_TEMPORAL_TASK_QUEUE must be {EXPECTED_TASK_QUEUE}."
        )

    storage = env.get("SHUDDHO_COWORKER_STORAGE", "")
    if storage != "s3":
        raise PreflightFailure("SHUDDHO_COWORKER_STORAGE must be s3.")

    bucket = env.get("SHUDDHO_COWORKER_BUCKET", "")
    if bucket != EXPECTED_BUCKET:
        raise PreflightFailure(
            f"SHUDDHO_COWORKER_BUCKET must be {EXPECTED_BUCKET}."
        )

    endpoint = env.get("SHUDDHO_COWORKER_S3_ENDPOINT", "")
    _validate_https_endpoint(endpoint, "SHUDDHO_COWORKER_S3_ENDPOINT")
    if endpoint != EXPECTED_S3_ENDPOINT:
        raise PreflightFailure(
            "SHUDDHO_COWORKER_S3_ENDPOINT must exactly match the approved Supabase staging S3 endpoint."
        )

    region = env.get("AWS_DEFAULT_REGION", "")
    if region != EXPECTED_REGION:
        raise PreflightFailure(f"AWS_DEFAULT_REGION must be {EXPECTED_REGION}.")

    return {
        "status": "passed",
        "credential_scope": credential_scope,
        "checks": {
            **{name: "present" for name in required},
            "environment": EXPECTED_ENVIRONMENT,
            "database_url": "valid_postgresql_url",
            "auth_issuer": "pinned_supabase_staging_issuer",
            "auth_audience": EXPECTED_AUTH_AUDIENCE,
            "DEEPSEEK_API_KEY": (
                "present_optional"
                if env.get("DEEPSEEK_API_KEY", "").strip()
                else "not_configured_optional"
            ),
            "temporal_address": "valid_host_port",
            "temporal_namespace": "present",
            "temporal_tls": "true",
            "temporal_task_queue": EXPECTED_TASK_QUEUE,
            "storage_backend": "s3",
            "storage_bucket": EXPECTED_BUCKET,
            "storage_endpoint": "pinned_supabase_staging_s3_endpoint",
            "storage_region": "present",
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Validate PA-10 staging prerequisite presence and non-secret configuration "
            "shape without provisioning infrastructure or contacting providers."
        )
    )
    parser.add_argument(
        "--credential-scope", choices=("actions", "hosted"), default="actions",
        help="Check PA-10 operator aliases (default) or actual hosted runtime environment names.",
    )
    parser.add_argument("--output", type=Path, help="Create a new private receipt; never overwrite evidence.")
    args = parser.parse_args()

    try:
        result = validate(dict(os.environ), credential_scope=args.credential_scope)
    except PreflightFailure as error:
        result = {"status": "blocked_external", "credential_scope": args.credential_scope, "error": str(error)}

    if args.output:
        try:
            write_private_json(args.output, result)
        except StagingReleaseEvidenceError as error:
            # A failed publication must not look like a successful preflight
            # or replace any previously retained evidence.
            result = {"status": "blocked_external", "credential_scope": args.credential_scope, "error": str(error)}
    print(json.dumps(result, indent=2))
    if result["status"] != "passed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
