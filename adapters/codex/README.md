# Brini Codex Native Adapter and Assisted CLI

This first native increment provides a small local CLI for one synthetic,
Assisted, Direct demand. It composes the accepted Generic Adapter, E0.4 context
resolver, and Assisted StateStore. Claude and Gemini remain deferred. The CLI
does not authenticate the operator, technically enforce permissions, or prove
provider interoperability.

## Local commands

Run from the repository root with the existing virtual environment. The Codex Native Adapter requires an explicit dedicated
`CODEX_HOME`; it never edits or copies files from the personal `~/.codex` home.
The native child process receives `HOME=CODEX_HOME`, so personal Codex
configuration and `~/.agents/skills` are not its user-level sources. The
adapter also scans project instructions/configuration, dedicated-home hooks,
rules, plugins and skills, and system skills; unknown or unapproved sources
block the invocation.

The Fish commands below use a clean process environment so inherited Codex,
OpenAI, and proxy variables cannot silently alter the authorization snapshot.
They do not persist changes to the shell's PATH:

```fish
set -l codex_home "$HOME/.local/state/brini/codex-home"
set -l pilot_root "$HOME/.local/state/brini/pilots/<new-demand>"
set -l codex_bin (command -s codex)
set -l codex_bin_dir (dirname (realpath "$codex_bin"))
set -l brini_path "$codex_bin_dir:/usr/local/bin:/usr/bin:/bin"
env -i HOME="$HOME" CODEX_HOME="$codex_home" PATH="$brini_path" LANG=C.UTF-8 .venv/bin/python -m scripts.brini --help
env -i HOME="$HOME" CODEX_HOME="$codex_home" PATH="$brini_path" LANG=C.UTF-8 .venv/bin/python -m scripts.brini executor inspect codex --json
env -i HOME="$HOME" CODEX_HOME="$codex_home" PATH="$brini_path" LANG=C.UTF-8 .venv/bin/python -m scripts.brini --state-root "$pilot_root/state" demand context <DEMAND-ID>
# Run only after a separate human approval of the exact displayed package, Codex profile/configuration digest, and OpenAI destination:
env -i HOME="$HOME" CODEX_HOME="$codex_home" PATH="$brini_path" LANG=C.UTF-8 .venv/bin/python -m scripts.brini --state-root "$pilot_root/state" demand run <DEMAND-ID> --executor codex
# After the human-operated Codex session returns:
env -i HOME="$HOME" CODEX_HOME="$codex_home" PATH="$brini_path" LANG=C.UTF-8 .venv/bin/python -m scripts.brini --state-root "$pilot_root/state" demand resume <DEMAND-ID>
env -i HOME="$HOME" CODEX_HOME="$codex_home" PATH="$brini_path" LANG=C.UTF-8 .venv/bin/python -m scripts.brini --state-root "$pilot_root/state" demand validate <DEMAND-ID>
env -i HOME="$HOME" CODEX_HOME="$codex_home" PATH="$brini_path" LANG=C.UTF-8 .venv/bin/python -m scripts.brini --state-root "$pilot_root/state" demand review <DEMAND-ID>
```

These are templates for a newly authorized demand, not instructions to recreate a completed pilot. Existing `~/.local/state/bach/codex-home` and Bach pilot state are supported in place: when the Brini path is absent, the CLI reuses the legacy path. It never copies or merges persistent state. Set `CODEX_HOME` explicitly to the actual reviewed profile path.

For a different authorized synthetic demand, `prepare` requires a new,
nonexistent workspace path outside the repository and an existing parent
directory. Pilot 001 uses the already prepared `DEM-E07-CODEX-SYN-001`; do not
run `prepare` again for it. The workspace, private metadata, and later journal
state persist across CLI invocations. The JSONL journal remains the lifecycle
authority; metadata is a locating aid, not trusted state.

`executor inspect` resolves one `codex` executable, reports its resolved path,
CLI-reported version, executable hash, help hash, and only capabilities observed
in that executable's local help output. The raw help hash is diagnostic evidence,
not an authorization input: Codex wraps help descriptions differently when its
discovery process inherits an interactive terminal. Version and help discovery
use non-interactive stdin. Authorization digest version
`codex-native-assisted-v2` binds the resolved path, CLI-reported version, binary
hash, recognized supervised capabilities, and the exact reviewed invocation
arguments instead. A missing required capability, discovery failure, or
unsupported profile still blocks execution. Package-manager metadata is not used
as binary identity. If several executables are present, normal `PATH` order
selects the first, after which the adapter uses its resolved absolute path
explicitly. Discovery runs only local `--version` and `--help` commands; it does
not invoke a model.

`context` uses the existing resolver to display the task, selected skill and
project inputs, the declared workspace artifact, content hashes, byte counts,
executor profile, native configuration/source fingerprints, exclusions,
destination, and exact ephemeral handoff text. It also runs Codex's local
`debug prompt-input` diagnostic and binds a canonical digest of that output
(excluding only volatile item IDs and passthrough metadata) into the
authorization. Raw diagnostic output is captured in memory and never printed or
persisted. This display itself makes no provider call or transfer.

`run` is the only command that can start Codex. It recomputes the complete
authorization digest after the operator confirms and immediately before the
process launch. The operator must type the exact phrase:

```text
TRANSFER TO OPENAI AND RUN CODEX <authorization-sha256>
```

This is a fresh procedural Assisted confirmation bound to the demand, task,
execution identity, selected context, policy, workspace file manifest,
resolved executable and version, relevant configuration fingerprints,
recognized capabilities, exact invocation arguments, destination, and
operation. Raw help formatting is retained only as discovery evidence. Changing
the digest scheme invalidates every earlier confirmation; any bound input change
also invalidates confirmation. This does not authenticate the human or constrain
what a provider may independently load.

The adapter starts the native interactive Codex TUI with `--strict-config`,
the fixed overrides `skills.bundled.enabled=false` and
`skills.include_instructions=false`, `workspace-write`, `on-request`, and the
synthetic workspace as its working directory. The dedicated TOML also sets
`network_access = false`, `writable_roots = []`, disables shell environment
inheritance, disables project-parent and fallback instruction discovery, and
trusts only the exact synthetic workspace path. The
operator retains the native Codex approval interface. The CLI does not use a
shell, does not add directories, does not change Codex configuration, and
never uses an approval-bypass option. Enforced Mode is unavailable; it is
rejected rather than downgraded.

The handoff is passed to the native TUI as its initial prompt argument because
the observed interactive command has no stdin-prompt interface. The prompt is
not written to a file, but may be visible to same-user process inspection while
Codex is running. This increment is therefore restricted to the reviewed
synthetic package; do not use it for confidential context.

The dedicated profile hashes its config and all detected instruction, hook,
rule, skill, plugin, project-trust, and effective prompt-input sources. It
rejects unrecognized configuration/environment entries, symlinks, newly
discovered skills without exact disabled-path rules, unapproved hooks/MCP or
plugin sources, and a workspace other than the explicitly trusted path. It
does not inspect or hash authentication contents. No `auth.json` or other
secret was copied from the personal home. The environment used for pilot
commands must set `CODEX_HOME` explicitly; other `CODEX_*`, `OPENAI_*`, and
proxy variables cause a block.

The current setup has no detected native-source blockers. The independent
human transfer authorization is still required before `demand run`; no login,
model invocation, or provider transfer is included in this setup.

After a clean Codex process exit, `resume` replays the journal, checks the
workspace inventory, accepts changes only to `Program.cs`, performs a narrow
deterministic source-level negative-quantity guard check, and collects the
declared artifact through Generic Adapter. A nonzero exit, interruption,
missing metadata, or uncertain process state blocks resume and never starts a
second Codex process. A known process-start failure or an explicitly rejected
review requires `--retry` and a new digest-bound confirmation; uncertain
external outcomes cannot be retried through this CLI.

`validate` rechecks the collected artifact digest and local source assertion.
`review` prints a baseline diff and requires a matching `ACCEPT <manifest-sha256>`
or `REJECT <manifest-sha256>` decision before recording the existing
procedural Assisted transition. Acceptance remains human-supervised and is
not authenticated authority.

## Metrics and evidence

The executor invocation metric records a count, unit, provenance, and status. Its
count increases only after the operating system successfully creates the Codex
child process; authorization invalidation and process-creation failure remain
zero. While launch is pending the metric value is unavailable rather than
reported as zero. If state metadata cannot be persisted after a child starts,
the journal remains uncertain and requires human reconciliation. Local
context/workspace byte counts and Codex process duration are measured only
when those observations exist. Input/output/cached
tokens and cost are explicitly unavailable unless a future approved executor
interface reports them. Human interventions are reported, not inferred from
one run. The CLI stores hashes, phase, bounded process metadata, and validation
results; it does not store credentials, prompts, or model output.

Local mocked tests do not establish actual Codex compatibility. No Codex model
invocation or provider transfer is part of the implementation validation.
The synthetic source check does not prove .NET build behavior or HTTP responses;
those belong to a separately authorized live pilot. Same-user workspace races,
native Codex behavior, provider-side context, and external side effects are not
technically isolated by Assisted Mode. A process exit is not proof that a task
completed successfully; artifact validation and human review remain required.
