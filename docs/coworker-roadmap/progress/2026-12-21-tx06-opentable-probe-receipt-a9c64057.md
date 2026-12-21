# TX-06: Bind OpenTable sandbox evidence to the approved reservation

- Objective: certify only the locally reviewed, no-payment reservation operation under test.
- Base `a9c64057f1f5d8d519f5081b862b6a109d4bfcc6`; branch `work/rukh-04-opentable-evidence`.
- Existing interfaces: the guarded OpenTable staging probe, ExternalAction preview, and the adapter's reservation receipt comparison. No changes to the adapter, registry, schema, release flags, or historical evidence readers.
- Initial failure: the probe independently checked success and a truthy confirmation number, but did not compare the booking fields. Five synthetic mismatch checks failed before the change.
- Acceptance: a successful result must match the prepared action ID, preview and preview hash, include a positive integer confirmation reference, retain no-payment terms and match the reviewed venue, local time, time zone, party size and other adapter-bound booking fields.
- Failure: reject inconsistent evidence without producing a receipt digest or retrying the operation.
- Local tests: staging probe, OpenTable receipt and provider contracts, availability, reservation service, Gmail probe and transaction qualification; counts and exact-head CI are recorded on the PR.
- Rollback: revert the probe change; no configuration or credentials are changed.

| Level | Status | Evidence |
| --- | --- | --- |
| Implemented | Source | Existing staging probe and new local tests |
| Repository-verified | Track on PR | Exact-head GitHub checks |
| Staging-verified | Not run | Requires separate authorization for the specified OpenTable sandbox reservation |
| Production-qualified | No | A synthetic source test is not an operated receipt |
| Activated | No | No deployed change |

The probe does not authorize a booking or payment. Microsoft confirmation,
Gmail/OpenTable staging runs and named shopping/travel providers remain open.
