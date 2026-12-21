# Sandbox worker — Bubblewrap 0.12 staging-root compatibility (review-only)

- Objective and user-visible behavior: restore the worker's setup path after the Debian security update without exposing supervisor procfs to candidate code.
- Dependency tasks and current evidence: the mandatory real-image worker runs in CW-10 fail before candidate execution. Upstream [v0.12.0 bubblewrap.c lines 3065–3108](https://github.com/containers/bubblewrap/blob/v0.12.0/bubblewrap.c#L3065-L3108) verifies the staging bind uses `MS_SILENT | MS_BIND | MS_REC` before candidate setup and the temporary root is detached at the second pivot. Debian's [CVE-2026-87766 tracker](https://security-tracker.debian.org/tracker/CVE-2026-87766) identifies 0.12.0 as the security fix.
- Base branch/SHA: main at `4485d73ae9e40ec38e539f157d25b0d6ec9df662`.
- Work branch/PR: `codex/bwrap-012-compat-20261221`; review-only PR not yet published.
- Existing interfaces to reuse: the current per-container enforcing AppArmor profile and immutable candidate launcher.
- Exact files to create/modify: `infra/sandbox-worker.apparmor`, `infra/SANDBOX_WORKER_ISOLATION.md`, `tests/test_sandbox_apparmor_policy.py`, and this task note.
- New interface signatures / schema and compatibility: no API or schema change; support the bubblewrap 0.12 staging bind in addition to the existing 0.8 setup paths.
- Acceptance scenarios and assertions: permit only `mount options=(rw, silent, rbind) /oldroot/proc/ -> /proc/,` in the staging setup. Preserve all existing denies, privileges, runtime seccomp and namespace controls, source identity checking, and all real-image qualification assertions. No fresh procfs or bind into `/newroot/proc/`; candidate proc remains empty.
- Reproduction / initial failure: exact-head [#1131 CI run 50731128517](https://github.com/rumman52/Shuddho/actions/runs/50731128517), job 156545131963, and [#1132 CI run 50731459549](https://github.com/rumman52/Shuddho/actions/runs/50731459549), job 156546322267. The former's [AppArmor evidence artifact 17408044919](https://github.com/rumman52/Shuddho/actions/runs/50731128517/artifacts/17408044919), SHA-256 `07add4c8b43cd56ef6d800e3dba12289787ec9836328b41a455826f78dbec44d`, records a mount denied with `failed mntpnt match`, error -13, profile `shuddho-sandbox-worker`, process `bwrap`, target `/proc/`, source `/oldroot/proc/`, flags `rw, rbind`. The security upgrade from 0.8 to 0.12 introduced this staging path; this is not a candidate test failure or a reason to downgrade bubblewrap.
- Expected failure outcomes: setup outside the reviewed profile still fails closed; no candidate receives a success verdict if setup fails.
- Tests and required CI commands: frozen dependencies; run `uv run --frozen --extra coworker pytest -q -rs tests/test_sandbox_apparmor_policy.py` plus the unchanged mandatory real-image and enforced-policy CI.
- Secrets / owner / grant / approval / egress boundaries: no changes; no hosted execution or publication by this isolated task.
- Budget / timeout / cancellation / revocation behavior: unchanged.
- Default-off gate and rollback: retain existing activation gates and fail-closed operation if qualification fails; no rollback by dependency downgrade.
- External prerequisites: exact-head CI with a disposable enforcement-capable host and real parser/kernel; independent review.
- Out of scope: workflow, container privileges, runtime launcher, database, hosted services, production and candidate execution semantics.

## Completion evidence

| Level | Status | Exact revision / evidence |
| --- | --- | --- |
| Implemented | Narrow policy and regression | One exact mount rule |
| Repository-verified | Focused local tests pass; exact-head CI pending | Frozen dependencies; static rule and receipt tests |
| Staging-verified | No | Not attempted |
| Production-qualified | No | Real-image qualification pending |
| Activated | No | Unchanged |

- Test pass/fail/skip counts: the new `test_bubblewrap_staging_proc_bind_does_not_mount_candidate_procfs` was RED on original policy (1 failed, 54 deselected); GREEN on repaired policy (54 passed, 1 skipped in the focused module). AppArmor parser is absent locally. `git diff --check` clean.
- Exact-head CI links: pending for this repair; failure run links and artifact identity above.
- Review findings and resolution: static test asserts exact allow rule and placement between both pivots; independent source review confirms no broader mount allowance or protection reduction. Existing mandatory real-image qualification remains unchanged.
- Residual risks: static and source tests do not establish kernel enforcement or rule ordering; only the witnessed denial is addressed. A later denial would require separate bounded audit evidence.
- Next exact action: independently review the exact final diff and run the unchanged mandatory real-image qualification with actual compiled/enforced policy, including the existing eight sandbox isolation checks.
