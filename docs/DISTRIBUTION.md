# Versioned Git Library Distribution

Status: E0.1 distribution contract documentation. Installation, synchronization, and update automation are not implemented.

The approved distribution model uses one central versioned Git library. Framework versions are read from `VERSION`. A project pins an immutable full Git commit revision and a contract version in its project lock. Framework version, contract version, Git revision, installed library revision, and Python dependency versions are separate identifiers.

## Installation layout and integrity

The approved legacy-compatible local installation root is `~/.bach/libraries/<framework-version>`. Brini keeps this path stable so existing project locks continue to resolve; a future path migration requires a separately approved, explicit compatibility procedure. Installed library content is immutable. Installation must resolve the exact full Git commit from the project lock, verify the framework version and contract version, verify the resolved commit, and reject a dirty or mismatched installed tree before execution. A conflicting pre-existing version path must be rejected; it must not be overwritten in place.

Project lock schema and field names remain subject to the applicable contract work; this document does not create or validate a lock file. Illustrative fields only:

```yaml
framework_version: "<value from VERSION>"
contract_version: "<exact contract version>"
git_revision: "<full immutable commit SHA>"
```

No branch name, moving tag, or version label alone is an acceptable source revision pin. The initial baseline SHA recorded in E0.1 evidence identifies the repository baseline, not a package release.

## Updates and rollback

Updates are explicit and compatibility-checked. An update installs a new immutable library revision side-by-side, validates it, and changes the project lock only through an authorized project change. Never mutate an existing installed revision to upgrade it. Rollback restores the previously accepted project lock and selects its already verified immutable installation. If that installation is unavailable or its integrity check fails, stop rather than resolving a different commit silently.

This phase does not implement bootstrap, clone, synchronization, installation, verification, update, or rollback commands. It does not publish a package, create a release tag, or reserve a registry name. Those actions require later phase authorization.
