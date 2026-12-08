# Contributing to Brini

Brini is a Technical Preview. Contributions should preserve its provider-independent contracts and explicit governance boundaries.

## Before a change

- Open an issue or describe the problem, scope, and observable behavior.
- Check the current roadmap and acceptance criteria. A planned feature is not automatically authorized or implemented.
- Avoid changing canonical schema identities, historical acceptance records, or assurance requirements without an approved versioned decision.
- Do not include real credentials, private project context, raw provider transcripts, personal state, or unreviewed qualification artifacts.

## Development and validation

Use the pinned environment described in [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md). Make focused changes and add deterministic positive and negative tests. Before submitting, run:

```sh
.venv/bin/python scripts/validation/validate.py
.venv/bin/python -m pytest -p no:cacheprovider -q
git diff --check
```

Report commands, outcomes, environment, and limitations. Do not claim provider compatibility, technical enforcement, or runtime behavior from schema representation or mocks alone.

## Pull requests

Explain the motivation, changes, compatibility impact, tests, and deferred work. Keep Apache-2.0 notices intact and identify third-party content with its original license. Maintainers may ask for changes that preserve compatibility or security boundaries.
