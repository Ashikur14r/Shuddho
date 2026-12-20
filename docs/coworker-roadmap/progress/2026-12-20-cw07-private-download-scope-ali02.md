# CW-07 / EV-01 — cancel private downloads when their owner/view ends

- Objective: a pending private result or source download cannot begin a browser download or publish stale UI state after its owner, task, conversation, project, or view ends.
- Dependency/current evidence: preserve merged #1072 (inline conversation result), #1092, #1101 and #1111. The older TaskResult and separate Writing Assistant still invoked the same client without a signal.
- Base: `dd39343f23a457dd81e10b1b2b6130f92ff77ac6`; branch: `fix/core-agent-private-download-20261220`.
- Reuse the existing CoworkerClient download methods, same owner-authenticated content endpoints, private storage and native file names. No new API, schema, storage path or external authority.
- Files: `apps/web-editor/src/coworker/{CoworkerWorkspace.tsx,CoworkerWorkspace.test.tsx,client.ts,client.test.ts}`; `apps/editor/src/App.tsx`, `apps/editor/test/editor-roundtrip.cases.tsx`; this note.
- Reproduction: TaskResult provided no abort signal; late source body created a blob URL; Writing downloads could finish under a previous account/view and clear a new operation's busy state. Three web-editor regressions failed before the fix; three Writing regressions failed before the fix.
- Implementation: scope abort controllers to committed owner/task/view; suppress stale errors and completion; abort before creation of a source blob URL. Keep existing signed URL/owner checks and completed historical files unchanged.
- Verification: frozen npm install, shared build, web-editor tests: 435 passed, 0 failed/skipped; Writing tests: 46 passed, 0 failed/skipped. Both TypeScript and Vite builds pass; exact-head CI remains pending. Local Playwright roundtrip attempted, blocked before test execution by missing Chromium binary (installed wrapper could not exec /usr/lib/chromium/chromium). No live download or real send claimed.
- Security/rollback: no token or data is added to logs; revert this bounded patch if needed. Preserve current owner isolation, original read-only paths, and language behavior.
- External prerequisites: matched staging API, worker, editor, synthetic identities and approved provider access for operated recovery.

| Level | Status | Evidence |
| --- | --- | --- |
| Implemented | Yes | Scoped requests and seven negative/navigation regressions |
| Repository-verified | Focused local | 435 web-editor and 46 Writing tests; builds passed; PR CI pending |
| Staging-verified | Blocked | No release-bound staging evidence |
| Production-qualified | No | No operated acceptance |
| Activated | No | No deployment |

Next: exact-head CI; then exercise account A/B and mobile reconnect on the matched staging release.
