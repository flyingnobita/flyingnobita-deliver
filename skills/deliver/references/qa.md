# QA

QA proves the change in a real environment: a host, a container, a device. The user named the target at the grilling stop.

## Brief for the QA role

The QA role runs with full access, so its brief carries these guardrails verbatim:

- Record the starting state first: for Docker, `docker ps -a` and `docker images`; otherwise the equivalent inventory.
- Prefix every resource it creates (containers, temp dirs, images it pulls) with `qa<work-id>-`, and touch nothing it did not create. Read-only inspection of existing resources is fine.
- Use its own ports and networks so it never shares them with running services.
- Write only inside its own prefixed temp directories.
- Remove everything it created, also on failure, and prove those owned resources are gone. Leave unrelated host inventory alone and record such a change as unattributed: a QA run never claims it.

## Method

1. **Before**: run the unchanged code and reproduce the problem. If it does not reproduce, stop and report: that is a scope change for the orchestrator.
2. **After**: run the changed code the same way, observe long enough to see repeated behaviour (at least one minute for anything periodic), and capture the evidence that the problem is gone.
3. Collect evidence a reviewer can check: commands, exit codes, API responses trimmed to what matters, log counts and excerpts.
   Retain the exact reproducible driver, executable version, mode and fixtures.
   For enforcement claims, require the allowed operation to succeed and the
   denied operation to fail in the same qualified run. Name unqualified variants.
   Keep failed shipped-driver receipts distinct from a successful focused probe.
4. Clean up and prove the owned resources are gone. Record any unrelated inventory change without attributing it to this run.

## Driver preflight, launch and cleanup receipt

On Herdr and Orca a live QA driver is launched only through the runtime; Paseo runs the
standalone checks and records the same evidence (see [its adapter](../adapters/paseo.md)).
`deliver-runtime qa-preflight`
checks the driver before anything runs: Bash `bash -n` for a shell driver, `ast.parse`
for a Python driver and every declared Python payload, presence of `required_env`, and
a foreground preflight run with `preflight_args` in isolated scratch. The driver must
report the argv it saw, a per-key digest of each required value, and leave its scratch
empty; a syntax, env, round-trip, leftover, timeout or parse failure is a harness failure
that blocks launch. Diagnostics stay typed: the runtime never keeps driver stdout,
stderr or environment values in an error or a receipt.
`qa-launch` re-runs that preflight at launch time (there is no cached verdict), reserves
a fresh `replay_id`, runs `live_args` through `deliver-qa-process.py`, and records an
observed `qa-cleanup` receipt under the private run directory. Distinct
`preflight_args` and `live_args` are required. The driver and every declared `.py`
payload are hashed when preflight starts and re-checked after the preflight run and
immediately before the live launch; any change is refused before the live command
starts, so the bytes checked are the bytes used.

A driver is an absolute executable and must follow this protocol:

- The runtime passes `DELIVER_QA_REPLAY_ID`, `DELIVER_QA_NONCE`,
  `DELIVER_QA_OWNER_PREFIX`, `DELIVER_QA_SCRATCH` and `DELIVER_QA_REPORT`, plus the
  declared `env`. Never rely on any other inherited variable.
- Write a JSON report to `$DELIVER_QA_REPORT`: `argv` (the arguments after the program
  name), `env_digest`, and optional `embedded_python_sources` (inline Python it will run).
  `env_digest` maps each key it received to
  `sha256(nonce + "\0" + key + "\0" + value)` using `DELIVER_QA_NONCE`; the runtime
  compares the required keys' digests and keeps only the key names and a match, never a
  value or a digest. The live phase adds `owned` (`{name, path, cleaned}` for each
  resource it created) and optional `unrelated_changes` (`{path, attributed}`; leave
  `attributed` false or absent).
- `embedded_python` names `.py` payload files; inline payloads must be emitted as
  `embedded_python_sources`. There is no heredoc or quote parser, so an undeclared
  payload is simply not checked.
- `deliver-qa-process.py` appends `--qa-marker=<nonce>` to the live command line; accept
  and ignore it, and do not re-exec without preserving the arguments.
- In live mode write nothing to stdout: the driver inherits the wrapper's stdout, which
  carries its JSON result, so one printed line fails the launch with `the owned-child
  wrapper output is not JSON`. Send output to stderr, for example with `exec 1>&2` at the
  start of live mode. Preflight does not catch this.
- Write working files only inside `$DELIVER_QA_SCRATCH` (plus the report at
  `$DELIVER_QA_REPORT`), prefix every created resource with the owner prefix, and remove it
  before exiting. Do not rewrite the driver or a declared payload while preflighting.

`deliver-qa-process.py` runs one foreground owned child. It releases the child by
closing stdin (`--release-file` holds the release until that file appears) and reaps it.
A child that exits before the first inspection is released, never signalled and never
an error; a failed identity read at signal time is a refusal, not a crash.
Only a child still unreaped after the timeout is signalled: immediately before `SIGTERM`
and again before `SIGKILL` it re-reads the boot ID, UID/RUID, start identity, live
non-zombie state and the marker on the command line, and it refuses the signal on any
mismatch. There is no process-group kill and no claim over detached descendants.
macOS `ps` start time has one-second resolution, so a same-second restart is inside that
limit, and macOS exposes no child environment: the marker must stay in the arguments.
Only the driver's report can describe a remote host's resources; the runtime checks the
local scratch paths and the receipt's own claims.

Verification requires a fresh receipt for QA acceptance: `verify` on a `qa` acceptance
task, and `orca-verify` on a `qa` acceptance packet in an Orca contract-2 run, take
`cleanup_receipt:{path, sha256}`. A newer replay invalidates every earlier receipt even
when the newer replay fails; a receipt from another attempt or job, a different commit or
nonce, an owned resource recorded as not cleaned, a scratch path still present, a
signalled child without verified identity, or a recorded harness failure is refused. An
owned child that exits nonzero or is signalled at its timeout records a harness failure:
the receipt keeps the cleanup inventory the runtime observed, but it never seals.
`unrelated_changes` are preserved and pass only while unattributed. Records written
before this contract verify without the receipt.

Send follow-up runs to the same QA role so it keeps what it learned about the environment.

If independent reproduction fails, QA owns diagnosis and returns a corrected,
retained reproduction. Repository harness fixes go to the implementer through
the orchestrator; installed application files stay untouched. Before native
startup, isolate configuration, cache, trust and daemon paths that the CLI may
write. Investigate unexpected persistent-state changes without assigning an
actor from hashes alone; preserve the original failed preservation interval.
