---
name: quality-engineering
description: Design deterministic tests, investigate defects, and assess evidence. Use when validating requirements, code, contracts, security properties, or reported outcomes.
license: Apache-2.0
---
# Validation procedure

1. Convert each approved requirement into observable assertions without changing its meaning.
2. Identify preconditions, controlled inputs, expected outcomes, failure cases, and evidence limits.
3. Cover positive, negative, boundary, and regression behavior using deterministic fixtures where possible.
4. Keep structural, functional, integration, adversarial, platform, behavioral, and executor-interoperability evidence distinct.
5. Do not claim runtime enforcement, portability, durability, or compatibility from a schema or documentation check alone.
6. Preserve acceptance statuses until the complete criterion evidence has been reviewed and accepted.

# Root-cause analysis

1. Reproduce the reported defect with the smallest safe fixture.
2. Trace the failing invariant through inputs, validation, state, and outputs; distinguish the triggering case from the underlying cause.
3. Check neighboring paths and plausible bypasses, including retries, missing references, conflicting identities, malformed input, and failure handling.
4. Propose the minimum correction that preserves approved contracts and scope.
5. Add a regression assertion that fails before the correction and passes afterward; record any cases that cannot be reproduced.

# Adversarial testing

Use synthetic data to test malformed, missing, duplicated, stale, unauthorized, out-of-scope, cyclic, and boundary inputs where applicable. Verify fail-closed behavior for mandatory restrictions. Do not use real credentials or sensitive source material. A test demonstrates only the property it directly observes; report assumptions and untested attack paths.

# Authority boundary

Test plans and skill instructions do not grant access or constitute enforcement. `allowed-tools` metadata is not trusted authorization. An independent-review requirement must be satisfied by the applicable governance boundary, not by this skill or a label.
