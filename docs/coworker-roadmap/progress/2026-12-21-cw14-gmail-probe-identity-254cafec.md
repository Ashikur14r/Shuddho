# CW-14: Bind Gmail staging evidence to its approved action

- Objective: qualify only the exact prepared negotiation commitment under test.
- Base: main `254cafec5941591aee5a68cbd2e8e25dbe9b1e12`; branch `work/rukh-04-probe-action-identity`.
- Existing interfaces: the staging PA-09 probe, ExternalAction UUID and preview hash, and the Gmail adapter's existing action-derived RFC Message-ID. No schema, runtime adapter, or manifest reader changes.
- Initial failure: three control tests initially failed. The probe accepted a completion for a different action or message and a preparation without an action ID.
- Acceptance: require a valid prepared action ID, verify the unapproved readback is that same action and preview, and check the final action and receipt message ID alongside the existing provider-assigned ID, status, preview and audit checks.
- Expected failure: reject mismatched or missing identity without recording qualification. This does not retry provider sends.
- Testing: run the PA-09 probe, Gmail probe, negotiation and transaction qualification regression suites on frozen dependencies. Record local counts and exact-head CI in the PR.
- Scope: test-only credentials and staging authorization remain prerequisites for invoking the live probe. No hosted execution, Microsoft permission change, deployment or activation is part of this patch.
- Rollback: revert this probe-only patch; no capability flags were changed.

| Level | Status | Evidence |
| --- | --- | --- |
| Implemented | Source | Staging probe and regression tests |
| Repository-verified | Track on PR | Exact-head CI, not a staging run |
| Staging-verified | Not run | Requires authorized synthetic Gmail action |
| Production-qualified | No | A Gmail acknowledgement is not delivery or agreement |
| Activated | No | No runtime or configuration changes |

Microsoft authoritative sent-message evidence, OpenTable operated qualification, and selection of shopping and travel providers remain separate.
