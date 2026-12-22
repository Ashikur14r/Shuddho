# Competition staging backup and migration

- Scope: existing Supabase staging only (private shuddho_coworker schema, source 0070, checked-in target 0073_worker_runtime_identity). No paid infrastructure, production data, external API calls or Render mutations.
- Base observed: 19087b91d8337dd399d24d5df2081eb873d5ef54.
- Preserve prior backup/restore and governance gates. Dispatch from current main after exact full main CI and live release ruleset audit. Existing pa10-staging protected environment and review approval are required. Stop all staging writers before asserting writers_quiesced; keep them stopped throughout.
- Reuse existing pg_dump/isolated disposable local PostgreSQL verification, private zero-object backup, original-state attestation and canonical Alembic graph. Only encrypted archive is uploaded; compare its readback before releasing the owner credential. The original DB and object archive remain separate from later full task/PDF recovery qualification. No claim of hosted recovery PASS.
- Existing private source scope at last check: 84 tables, only migration ledger populated, private bucket empty. Recheck at run time; if changed, abort instead of deleting records or objects.

## Operator configuration

In GitHub Settings > Environments > pa10-staging, add environment secrets:
- PA10_STAGING_DATABASE_URL: exact runtime session-pooler URL from existing staging, port 5432, verify-full and repo CA.
- PA10_STAGING_MIGRATION_DATABASE_URL: exact same project session-pooler URL for reviewed schema owner postgres; separate credential, never put in Render.
- PA10_STAGING_S3_ACCESS_KEY_ID and PA10_STAGING_S3_SECRET_ACCESS_KEY: approved staging bucket SigV4 pair.
- PA10_STAGING_BACKUP_PASSPHRASE: strong random 32+ characters saved independently in password manager.
- V01_RULESET_APP_PRIVATE_KEY: existing governance App complete key; configure V01_RULESET_APP_CLIENT_ID as environment variable. Both v01-governance and pa10-staging must have reviewed App configuration; do not bypass native gates.

Run Competition staging backup and migration from main only after qualified CI, protect and approve the environment. BACKUP_ONLY is read-only; BACKUP_AND_MIGRATE additionally requires owner secret and verified persisted original archive. Confirm writers_quiesced only after independently stopping existing staging API/worker and other writers. Download encrypted archive privately within 14 days and keep a separate secure copy. Decrypt with locked coworker dependencies:
```bash
uv run --locked --extra coworker python -m scripts.competition_backup_encryption decrypt original.tar.enc original.tar
```
The CLI prompts without echo if BACKUP_PASSPHRASE is absent and the terminal is interactive. The archive format uses the existing cryptography dependency, AES-256-GCM, fresh salt and nonce with scrypt. It caps original archive size at 128 MiB and refuses overwrite/tampering. Never print passphrase or commit archive. Do not rerun original backup after upgrade; inspect DB revision on any interrupted run, retain original evidence, and use the reviewed recovery process if necessary.

## Completion evidence

| Scope | Status |
|---|---|
| Code | Implemented, offline test guards and authenticated encryption |
| Exact repository CI | Pending |
| Real hosted backup and migration | Blocked by protected credentials, exact CI, writer freeze |
| Backend/worker | Separate #1148; no live activation |
| Production qualification | Not claimed |

Local verification: four unittest cases, Python compilation and workflow YAML/bash syntax checks. Local checkout unavailable after workspace pruning, exact reviewed support files rehydrated from GitHub; full application suite and action runner exercise still require actual GitHub CI. No credential values accessed.
