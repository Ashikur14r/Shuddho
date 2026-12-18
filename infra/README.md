# Local deployment

Run the full MVP stack with:

```bash
docker compose -f infra/docker-compose.yml up --build
```

Services:
- Web app: http://localhost:3000
- API gateway: http://localhost:4000
- PostgreSQL: localhost:5432
- Redis: localhost:6379

For local development without containers, copy `.env.example`, run `npm install`, then run `npm run dev`.

## Coworker staging on Supabase

The Render staging API and worker use the PostgreSQL session pooler for the
`shuddho-staging` Supabase project.

The controlled Day 2 `scripts/staging_prerequisite_preflight.py` accepts
**only** this project's managed Auth issuer
`https://bsmbvjenpvcyfjzwtuax.supabase.co/auth/v1` and private S3 endpoint
`https://bsmbvjenpvcyfjzwtuax.storage.supabase.co/storage/v1/s3`.
Both must match exactly (including path, without an extra trailing slash);
a different public HTTPS host is **not** an acceptable credential destination.
This is a static fail-closed preflight, not proof of DNS, TLS, connected
provider identity, correct storage ownership or live owner isolation. The
operator must still inspect the actual hosted credentials and API/worker
bindings privately before sending tokens or provisioning resources.

#### Distinguish operator and hosted credential readiness

Run the existing preflight in the approved private environment; do not retrieve
hosted secret values into chat, a CI log or a repository artifact. The default
`--credential-scope actions` checks the GitHub Actions PA-10 operator credential
aliases (including `RENDER_API_KEY`). Its success does not certify hosted
process credentials.

After fresh operator approval and authorized access to the candidate, run
the same preflight independently **inside each staging service's actual
runtime environment**, from the repository root:

```bash
python -m scripts.staging_prerequisite_preflight --credential-scope hosted
```

The hosted scope requires `SHUDDHO_COWORKER_DATABASE_URL` (the pinned runtime
role/session pooler with verified TLS), `SHUDDHO_TEMPORAL_ADDRESS`,
`SHUDDHO_TEMPORAL_NAMESPACE`, `SHUDDHO_TEMPORAL_API_KEY`, and the actual
boto3 `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` pair. It does not require
or accept the Actions-only S3 aliases as substitutes, and rejects nonempty
`AWS_SESSION_TOKEN` or legacy `AWS_SECURITY_TOKEN`. Do not copy Render
operator credentials into application services. Preserve the exact issuer,
audience, bucket, endpoint, `AWS_DEFAULT_REGION=us-west-1`, TLS and task queue.
Use only the separately approved Supabase server-side S3 SigV4 pair; the
presence check cannot establish credential provenance or validity.

Record each service's scope-tagged presence/shape result and exit status
without secret values or hashes. The optional `--output` writes only the
same non-secret receipt; store it in the protected evidence directory.
Exit 1 means a prerequisite is missing or invalid, not permission to change
settings. Even two successful hosted-scope checks are static evidence only.
After separate billing, deployment and migration approvals, independently
verify the persistent worker, exact API/worker candidate, build digest, schema
revision, model and queue with the existing v3 runtime freeze/readback and
the authorized storage and Temporal exercises. Never substitute a cron job,
a sleeping web service, a public endpoint or a static receipt for real worker
qualification. Until the required operator approvals and hosted evidence are
available, Task C remains `BLOCKED_OPERATOR`.

The Day 2 private-PDF operator (`scripts/staging_day2_execution.py`) independently
requires the reviewed `https://shuddho-api-staging.onrender.com` API origin,
those exact approved Auth/S3 destinations, and locally validates **both**
managed synthetic owner JWT claim sets *before its first API request or database
connection*. It then binds both JWT subjects to the authenticated `/api/v1/me`
responses before reading the frozen runtime manifest. Local JWT claim decoding
is **not** signature validation: the hosted API must verify both signatures,
issuer, audience and expiry, and operator D must check the real identity and
private artifact evidence. Neither this code nor CI proves live staging PASS.

The Day 2 Temporal recovery (`scripts/staging_temporal_recovery.py`) and
backup/restore (`scripts/staging_backup_restore.py`) operators use the shared
`verified_staging_owner` preflight before admitting a synthetic owner. The
preflight pins the actual Render staging origin, checks locally that the bearer
claims belong to the approved managed Supabase issuer/audience and remain
unexpired, and verifies that the API's authenticated `/api/v1/me` owner hash and
workspace match that token. **No bearer is sent on failed local validation.**
This is not a self-issued JWT signature verifier or a substitute for reviewer D
confirming hosted provider histories, isolated recovery, and two-owner denial.

Use the connection settings from that
project's Connect panel with the `shuddho_staging_runtime` login, project
reference in the username and port 5432. Set `sslmode=verify-full` and
`sslrootcert=infra/supabase-root-2021.pem` from the repository root. The
public CA is published through Supabase Database Settings and its SHA-256
certificate fingerprint is
`80:70:25:AD:50:D4:ED:21:9D:2C:9C:7D:29:9C:00:4F:82:4E:B0:0C:F7:F6:5A:FE:F6:07:D0:7B:72:E6:CA:FA`.
Refresh it from Supabase when the provider rotates its CA.

Store the runtime URL as `SHUDDHO_COWORKER_DATABASE_URL` on the Render staging
services, `PA10_STAGING_DATABASE_URL` in GitHub's `pa10-staging` environment, and
`SHUDDHO_STAGING_DATABASE_URL` in GitHub's `staging` environment for CW-11.
Keep the schema owner credential in the operator's secret store.

Before deploying a release with a new Alembic revision, run
`uv run --extra coworker python -m services.coworker.migrate` once using the
schema-owner URL. The API startup and worker pre-deploy checks use
`python -m services.coworker.migrate --check` with the runtime URL and reject an
out-of-date database. The runtime role can read and write Coworker data but
cannot change the schema or migration history. The `shuddho_coworker` schema is
private and should stay outside the Supabase Data API.

### Authorize the GitHub ruleset audit

Install a dedicated GitHub App on `rumman52/Shuddho` only. Give it repository
**Contents: Read** and **Administration: Read and write**. Contents read is
required by the `GET /branches/main` guard; Administration write is required
for GitHub to return the ruleset's `bypass_actors` field to an identity with
write access to that ruleset. Keep the app itself off the ruleset's bypass list.

The app is used in two GitHub Actions environments, both restricted to the
`main` branch:

- `v01-governance`: main-push governance audit and the PA-10 preflight's
  pre-credential ruleset audit. Do not add a manual reviewer gate here; the
  audit must run automatically on each protected-main push.
- `pa10-staging`: repeat the same audit after environment approval and
  immediately before staging database access or Render/provider mutations.
  This environment must require reviewer approval before releasing staging
  credentials.

Configure the same app identity in **both** environments:

- Environment variable `V01_RULESET_APP_CLIENT_ID`: the app's client ID.
- Environment secret `V01_RULESET_APP_PRIVATE_KEY`: the app's private key.

The composite audit action mints a temporary installation token scoped to the
single `Shuddho` repository. It uses that token for the protected-branch
revalidation and the sensitive ruleset detail (including bypass-actor) read,
then revokes it after the job. The ordinary workflow token lists active
rulesets and reads CI runs and jobs. The unprivileged source gate checks the
exact `main` SHA and successful CI. The privileged audit verifies native
protection. The post-approval audit rechecks that protection before the worker
workflow uses staging credentials to access the database or mutate Render.

Confirm `governance-audit` passes on the current `main` push using the
`main-ci` policy. Only `test-and-build` needs to be a required native check
for that audit. Before **PA-10 staging prerequisite preflight**, verify both
environments and the [full V-01 release policy](../docs/V01_GOVERNANCE_RULESET_AUDIT.md#main-ci-and-release-qualification),
which also requires native `coworker` and `ci-merge-gate` checks. Do not
run the worker-provision workflow without separate explicit approval for its
paid Render plan.

### Back up and verify the staging database

Run from the repository root as a non-root operator with PostgreSQL 17 or
newer client and server tools. Load the staging runtime DSN from your secret
store into `SHUDDHO_COWORKER_DATABASE_URL`.

```bash
uv run --extra coworker python -m scripts.staging_postgres_backup \
  --pg-bin /usr/lib/postgresql/17/bin \
  --directory /secure/private-backups/shuddho-staging-2026-11-15
```

The command takes a read-only, consistent snapshot of `shuddho_coworker`,
writes `coworker.dump`, and restores it into a disposable local cluster with
no TCP listener. It writes `verification.json` after checking the migration
revision, row counts and row hashes against that same snapshot. The archive
and receipt stay in the new private directory. If the restore fails, the
completed archive is retained for diagnosis.

This verifies the database archive only. Use the
[controlled staging recovery drill](../docs/CONTROLLED_STAGING_BACKUP_RESTORE.md)
to verify private object bytes and release-bound recovery. A new hosted
restore also requires provisioning its staging runtime role and grants.
The free Supabase plan does not include daily managed backups.
