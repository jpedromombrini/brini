# Reference workflows

These files are sequential, provider-independent examples validated against the existing workflow contract. They are not an execution engine or a runtime routing policy.

- `direct-engineering.yaml` illustrates one primary Engineering profile using its relevant required skill. It does not require an extra model call to classify a straightforward task.
- `focused-review.yaml` adds an Independent Reviewer after Engineering when risk, ambiguity, or a mandatory review requirement justifies that additional responsibility. The workflow remains sequential and ends at human approval.

Use the simplest sufficient strategy. A Focused example requires an explicit task-level justification and bounded authorized inputs in the task package; the workflow contract itself does not define package selection or delegation authorization. D31 allowlist-first classification and provider-transfer authorization remain prerequisites; a task package does not authorize its own contents. Actual allowlist resolution belongs to E0.4 and package-boundary validation to E0.6. No workflow step implies permission, approval integrity, process isolation, or technical enforcement. A reviewer profile alone cannot establish independent execution. Those properties remain governed by D23/D27/D30 and their responsible implementation phases.

## Focused handoff illustration

For a task whose risk or review requirement justifies Focused execution, the primary Engineering task may receive the authorized requirements and relevant source artifacts. The Reviewer task receives only the requirement/acceptance subset and the specific proposed artifacts plus their digests needed to assess that work; unrelated repository context is excluded. Its result is a concise finding list with artifact and evidence references. The parent execution records the bounded scope digest, delegation justification, parent execution/delegation lineage, and any required authorization reference using the existing execution contract. The example does not create valid IDs, hashes, approvals, or execution records, and does not claim runtime package enforcement. If no such review or complexity need exists, use Direct.

The local Skill Catalog is descriptive library metadata. Mandatory dependencies determine validation order; optional related-knowledge references do not trigger disclosure, grant context access, or require acyclicity. Capability labels describe expertise and are not tool grants.
