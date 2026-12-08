# Security Policy

Brini is a Technical Preview. Its current Assisted Mode is human-supervised procedural governance, not a technical isolation or authorization boundary. Enforced Mode is unavailable.

## Reporting a vulnerability

Do not publish exploit details or sensitive data in a public issue. A dedicated private reporting address is not established in this snapshot. Use a repository-private vulnerability reporting channel only if the maintainers have enabled and documented one; otherwise report only a non-sensitive summary publicly and wait for a private contact before sending exploit details. Do not include credentials, customer data, or private provider transcripts.

## Scope and limitations

The framework validates local contracts, resolves approved local context, maintains an authoritative journal, and offers a supervised Codex CLI adapter. These mechanisms do not authenticate human identity, constrain a same-user executor, prove the complete context observed by a provider, or provide Enforced Mode. Provider transfer requires explicit human authorization. Executor interoperability beyond the reviewed Codex increment is unverified.

Do not use this Technical Preview as a security boundary for confidential or production workloads. See the architecture overview and trust-model documentation for current limitations.
