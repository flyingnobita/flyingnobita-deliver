# Native Herdr adapter

Load `herdr` and inspect the installed command groups before controlling any
pane. Use this adapter only after [host detection](../references/host-detection.md).
The initiating session remains the orchestrator with its existing settings.
Delivery needs no Herdr plugins. Initial acceptance is scoped to Claude and Codex
on Linux. Omp and OpenCode passed bounded native no-edit smokes on
2026-10-30; neither establishes a complete delivery cycle. For OpenCode,
full-TUI session-bound launch is required; headless/mini mode does not run the
native reporter. Do not claim platform or live compatibility beyond checked
evidence.

## Profiles and preflight

Setup and standalone review use the purpose-specific authorization in
[run-record.md](../references/run-record.md); normal delivery records its
`brief`, `plan` and `seams` approval from the user's brief confirmation at the
grilling stop plus the orchestrator's check of the plan and seams against the
code. Use role `smoke` for no-edit setup tasks.

Load [herdr-profiles.toml](../references/herdr-profiles.toml) as `defaults` and
read the project layer from `[hosts.herdr.roles.<role>]` tables in the project's
`docs/agents/delivery.toml`. Decode TOML with Python `tomllib` and send the
parsed document to `deliver-runtime herdr-project-roles`; it returns the
`roles` project layer, the detected `layout` and any `warning`. Show a warning
to the user. A file with only old top-level `[planner]`, `[implementer]`,
`[reviewer]` and `[qa]` tables and no `[hosts.herdr.roles.*]` still yields the
same project layer, with a warning that the layout is outdated and that
`deliver-setup` (or `flyingnobita-deliver-setup`) moves the tables. Read the shared
[configuration](../references/configuration.md) first. Extract only
planner/implementer/reviewer/qa tables for profile validation; other host and
delivery tables are not profile inputs. Each role configuration uses role tables
with `harness`, `model`, `effort`, `mode`; roles are `planner`, `implementer`,
`reviewer`, `qa`. Pass the tables as JSON `defaults`, `project`, `run` to
`deliver-runtime profiles`. It merges fields in that order and validates each
whole role. Preserve requested and effective profiles in the run. Missing
required roles block setup.

The helper emits native argv, not shell command strings. OpenCode first returns
`argv: null` pending a matching native session; follow
[OpenCode launch](../references/opencode-launch.md) before startup. Once bound,
pass each argv element separately after `agent start ... --`. Give each `agy`
role its worktree as `agy_worktrees.<role>` in the same call, next to
`opencode_sessions`; the two bindings are independent, and each key is checked
against that role's effective harness. A bound `agy` role's argv ends with
`--settings` and one JSON object
`{"trustedWorkspaces":["<resolved worktree path>"]}`; an unbound one keeps its
plain argv. It rejects provider/features without a
verified mapping, unknown fields, harnesses, modes and effort values. A parsed
model name is only requested configuration: inspect startup and effective
harness settings and establish model availability before accepting a result.
Unsupported settings go to the user; never substitute silently.

Verified CLI flag surface on 2026-10-22: Herdr 0.9.5/protocol 22, Claude Code
2.1.308 (`--model`, `--effort`, `--permission-mode`), Codex 0.163.0 (`--model`,
`-c model_reasoning_effort=...`, sandbox and approval flags); on 2026-10-28,
agy 1.4.8 (`--model`, `--effort`, `--mode`, `--dangerously-skip-permissions`;
model IDs such as `gemini-3.8-flash-high` carry the thinking tier). agy `plan`,
`auto` and `accept-edits` map to `--mode`; `dangerously-skip-permissions` maps
to its flag. agy 1.5.30 verified on 2026-12-13 also takes `--settings` with one
JSON object, `'{"trustedWorkspaces":["<absolute worktree path>"]}'`. The flag
is session-only: it writes nothing to `~/.gemini/antigravity-cli/settings.json`.
It matches that exact path, so the main repo or a parent path does not cover a
worktree, and a later `--settings` replaces an earlier one, so pass one object.
Herdr launches it with `--kind agy`. Claude `plan` and
`auto` map directly; Codex `full-access` maps to its explicit bypass flag,
`auto` to workspace-write/on-request, `read-only` to read-only/on-request.
Pi is supported for all four roles: `effort` maps to `--thinking`, `model` to
`--model` (provider-qualified, such as `opencode-go/kimi-k3.1-pro`), and
`mode = "default"` adds no permission flags. Pi uses its native tools and
approval behavior; this mode provides no sandbox or read-only guarantee, so a
planner's or reviewer's read-only behavior is a role contract. Launch with
`--kind pi`. These flags were checked against installed `pi --help` on
2026-10-29; a complete Herdr delivery cycle with Pi remains unverified. Require
the same readiness and worker-session checks below.

omp 18.13.3 on 2026-10-30 supports all four roles: `model` maps to `--model`,
`effort` to `--thinking` (`off`, `minimal`, `low`, `medium`, `high`, `xhigh`,
`max`, `auto`), and `mode` to `--approval-mode` (`always-ask`,
`always-ask-cached`, `write`, `yolo`), verified space-separated against
installed help. These modes are omp's own approval policy, not sandboxing, and
`write` and `yolo` reduce prompts. `mode = "default"` adds no flag and inherits
the host's configured approval behavior, so it is not an approval guarantee.
No sandbox or read-only enforcement exists: a planner's or reviewer's read-only
behavior is a role contract. Launch with `--kind omp`, which `agent start --help`
lists. On 2026-10-30, current integration v10 and omp 18.14.0 passed the
bounded native no-edit smoke on Linux with DeepSeek V4 Flash/high,
matching session and observed working/done. A complete delivery cycle remains
unverified; check current integration status before each new run.

OpenCode 2.2.2 uses a fresh native session to select explicit model/variant,
then full-TUI argv `--session <ID>`; the root command has no model/variant flags.
The [OpenCode launch branch](../references/opencode-launch.md) defines the
session request, journal, native receipt and profile binding. `mode = "default"`
is the only supported mode, preserving native approvals. Model variants are
provider-defined and must be available and observed at startup. No sandbox or
read-only enforcement exists: planner/reviewer behavior remains a role contract.
V2 Mini/headless reporting is unsupported upstream; neither Mini nor
`--standalone` supplies a substitute for the full TUI. On Linux the
corrected path reported the exact session, working and done, with no tools or
edits. A complete OpenCode delivery cycle remains unverified.

Check installed help again after upgrades. These mappings prove flag support,
not that an account can use a model. Preserve all existing integration hooks.
Require compatible client/server and a current integration for every planned
harness before live acceptance. Refresh through `herdr integration install
<kind>` only within authorized managed-config scope, with private preimages and
ownership review.

## Durable CLI contract

`deliver-runtime COMMAND` reads one JSON object on stdin and returns JSON or
`Error:` on stderr with nonzero exit. It is bundled with this skill (see
`SKILL.md`). Require it before starting. Common run input is `run_id` and optional
`state_root`. Default state is `$XDG_STATE_HOME/flyingnobita-deliver`, falling
back to `~/.local/state/flyingnobita-deliver`. Keep state outside checkouts.

| Command | Additional input and behavior |
| --- | --- |
| `create` | `repo`, `base`, `branch`, `host:{host,session,pane}`, `profiles`, optional `concurrency`, `purpose`, purpose-specific `approved` (omit before authorization) and `completion_scope` (`code-only` or `live-deploy`; absent behaves as code-only). An existing branch must match the approved baseline; a new intended branch is recorded without creating it. The default compact receipt names the unique run ID, canonical repo/common Git directory, branch and baseline; `create --full` returns the whole record. |
| `approve` | Purpose-specific `approved` fields from run-record.md and `evidence` of the actual request/approval. Normal delivery uses `{brief,plan,seams}` after the orchestrator checks the plan and seams against the code and confirmed brief, with evidence citing the user's brief confirmation and that check; never invent approval to start the planner. Later approvals preserve the recorded `completion_scope`, and a `live-deploy` scope cannot be demoted to `code-only`. |
| `show` | Read a compact view: stage, actionable attempts with their report and receipt paths, and unresolved gate IDs with status. It takes the writer lock and refuses while another orchestrator mutates. `summary` reads the same view from one atomic snapshot without the lock and creates no state; both report the snapshot's path, bytes, mtime and read time. Gates come from the ship predicates (tasks, Orca jobs, operations, continuations, aged settlements, reviewer/QA acceptance, and for a `live-deploy` run the missing or stale `publication-check` and the unverified deploy target), so an older record with an unknown observation is reported as it is, never as an aged or passing one. Both stay within 4096 bytes of UTF-8 stdout including the final newline and exit nonzero naming `show --full` rather than truncate a gate list; `summary --full` cannot skip that budget, and `show --full` prints the whole record. |
| `checkpoint` | `stage`, revalidated `host:{host,session,pane}`, `evidence`, optional `acknowledgement` reason. Refuses while a settled attempt is older than the run's `settled_bound_s`; `ship`/`complete` also run the gates in [run-record.md](../references/run-record.md#stage-gates). A `live-deploy` `ship` also requires the recorded `publication-check`, the exact published head while the branch exists, a landed tree equal to the publication tree and a landed message matching the checked `merge_message`, and the exact destination `merged_commit`; it records `deploy.target` and surfaces `Waiting on you - say deploy`; `complete` requires that target verified. Record a checkpoint at every stage transition: grilling, plan, build, review, ship, report, with the revalidated host and the stage evidence, so the run record shows the stage at every transition and ends on the final stage rather than `setup`. Records stage and replacement orchestrator while retaining old evidence. A host change is rejected. A session change, such as a restarted orchestrator, needs `session_change:{caller_evidence,user_confirmation}`: Herdr's caller check proving the new session and the user's confirmation. Existing attempts keep working; new attempts must use the new session. Never create a new run only because the session changed. |
| `publication-check` | `live-deploy` only: `head`, exact `pr_title`, `pr_body`, the exact `merge_message` and every affected `issues` number; optional `dry_run: true`. Outgoing commit messages are derived from `baseline..head`, and a supplied `commit_messages` list must match them. Refuses a GitHub closing reference and requires a nonclosing reference per issue, then records the head, tree and payload digest; `dry_run` returns `valid`, `head`, `tree`, `digest`, `merge_message` and `issues` as its whole answer without recording. This is the push authorization preflight, separate from the post-merge checkpoint: re-run after the head or text changes. |
| `deploy-approve` | `commit` equal to the recorded `deploy.target` and the user's deploy authorization `evidence`. For configured `[deploy]` stacks, resolves the landed revision's config and pins `host`, `stack`, `checkout`, `command`, and `required_services` onto `deploy.approval`; accepts optional `batch_authorization: {actual_commit, evidence}` while keeping `deploy.target.commit` unchanged. Keeps an already verified target verified. The compact receipt names the deploy status and target commit. |
| `deploy-verify` | `commit`, `evidence`, and for unconfigured repos `checks` (`{command: [argv], exit_code: 0, commit}` for the target). For configured `[deploy]` stacks, acquires the `(host, stack)` lock via `deliver-deploy.py`, verifies the private `0600` `receipt.json` and live container/`HEAD` state, enforces pinned `required_services` and batch per-service coverage + target checks, and keeps same-request retry idempotent. Sets `deploy.status: verified` for that exact target; mismatched, downgraded, interrupted, foreign, or drifted state refuses. The compact receipt names the deploy status and target commit. |
| `tracker-close` | `issues` and `evidence`; a live deploy needs the recorded target verified, current, and free of post-verify live drift. The first call records the authorized write; a call with the observed tracker `read_back` records closure. It never writes to the tracker. The compact receipt names the closed issues and the recorded status. |
| `task` | Unique `task`, optional `role` (default implementer), `purpose` (`preparation`, `findings`, `implementation` or `acceptance`, default `implementation`), `dependencies` naming already registered tasks. Register the final review as `purpose: acceptance` with role `reviewer`, and QA when it runs as `purpose: acceptance` with role `qa`; neither substitutes for the other. Normal delivery planners can run before `approve` records `{brief,plan,seams}`; other roles follow the purpose-specific authorization in run-record.md. |
| `operation-intent` | Unique `operation_id`, `operation` (`worktree-create`, `agent-start`, `worktree-remove`, `workspace-close`), exact `target` object. Record before the corresponding Herdr mutation. Duplicate IDs fail. |
| `operation-result` | `operation_id`, observed `result` identifiers/evidence. An uncertain operation must be inspected before recording its result or attempting a different operation. |
| `attempt` | `task`, `resource:{worktree,branch,workspace,pane,agent,session}`. `resource.session` is the run's `host.session`, never the worker's harness session, which `prompt` carries as `worker_session`. Validates Git identity, isolation, base, dependencies, resource collisions and the saved concurrency limit. Verify every dependency task first: a reported-but-unverified dependency is incomplete, and the refusal names each blocking task with its state, such as `no attempt`, `reported but unverified` or `abandoned`, naming any other attempt state as it is (`ready`, `dispatch-uncertain`, `handed-off`). Verify or abandon the previous role's task before `attempt` for the next role in the same worktree: its live attempt is a resource collision there. A later attempt on a moved HEAD passes `approved_base`, the explicitly approved integration commit as a full or abbreviated commit ID, resolved through `git rev-parse --verify <value>^{commit}` against the run repo; a different commit refuses, and a branch or tag name is refused by name, because the worktree's own branch always resolves to its HEAD and would approve any move. Returns attempt ID and `report_path`. |
| `worktree-trust` | `task`, `attempt`, the attempt's planned profile `harness`, `method` (`harness-config`, `native-flag`, `operator-accepted`, `not-required`), `trusted_path` resolving to the attempt worktree, and observed `evidence`. Append-only per checkout and harness; `prompt` and `dispatch-intent` refuse without a matching record. |
| `profile-bind` | `task`, `attempt`, observed profile, actual harness session and availability/startup evidence. Records immutable per-attempt proof; [profile-proof.md](../references/profile-proof.md) defines authorized overrides. |
| `receipt` | `task`, `attempt`, `group`, `phase` (`before` or `after`), `command` argv, optional `timeout_s` (1-3600, default 900). Runs the command in a temporary worktree at the phase's subject commit and records the receipt from the observed exit status ([receipts](../references/test-evidence.md#independent-verification-receipts)). |
| `qa-preflight` | `driver`, `preflight_args`, optional `embedded_python`, `required_env`, `env`, `timeout_s`. Checks the driver's shell or Python syntax and declared payloads, the presence of required env names, and a foreground preflight run whose argv and env keys round-trip with empty scratch; prints the driver SHA-256. |
| `qa-launch` | `driver`, distinct `preflight_args` and `live_args`, `owner_prefix`, optional `expected_owned`, `required_env`, `env`, `timeout_s`, and a `qa` task `task`/`attempt` or Orca `job`. Re-runs preflight against the current driver, reserves a fresh replay, runs the live driver through `deliver-qa-process.py`, and records the observed `qa-cleanup` receipt. A failed preflight blocks the live launch. |
| `prompt` | `task`, `attempt`, `prompt`, `worker_session`, optional `timeout_ms` (1-60000, default 30000). Requires the recorded worktree trust, then validates live pane, workspace, harness session and readiness, saves dispatch intent, then submits once through argv. Waits for `working` or `blocked` acknowledgement, not task completion. When Herdr reports `agent_prompt_stalled` (its fixed 5 s start check), the helper keeps reading the agent until `timeout_ms` and records `observed` once it is working, blocked or past a new completion; it never resends. Any uncertain result remains saved. Never repeat it. An unparseable `prompt` response is dispatch uncertainty: inspect the run record and the pane instead of re-sending, because the runtime already refuses a second `prompt` with `prompt already intended`. Build the `prompt` JSON from a file or a quoted heredoc (`<<'EOF'`), never an unquoted heredoc or a double-quoted string: the shell runs backticks and `$(...)` in the prompt text before the runtime sees it. `herdr_bin` is a test-boundary override. |
| `dispatch-intent` | Same task/attempt and exact `prompt`, plus the recorded worktree trust; for manual dispatch after equivalent live readiness checks. Records intent only; never sends input. |
| `reconcile` | `task`, `attempt`, `observation:{session,resource,agent_state,commit,dispatch}`. Capture current host/agent inventory; helper independently checks Git/cleanliness. `dispatch` is `not-submitted` only when non-delivery is established, otherwise `uncertain`. |
| `report` | `task`, `attempt`, `report:{run_id,task,attempt,commit,checks,questions,observed_profile}`, plus either a fresh native settlement observation for this attempt or an `asynchronous_contract` string recording explicit approval to register without one (a worker still running, or a pane that is no longer queryable). Only the explicit asynchronous contract skips observation: a `settlement` claim in the payload is never the evidence. Synchronous registration calls `herdr agent get PANE` (injectable `herdr_bin`, `busy_pattern` and bounded `settlement_poll_s` for tests) and requires the matching pane and workspace, the recorded worker session when the attempt has one, an unchanged checkout HEAD before and after, a `done`/`exited` status or two consecutive `idle` samples, and no matching background process in the checkout. A `working`, `blocked` or unknown status, a mismatched identity or background work refuses registration even when the report file already exists. Requires exact identity, current worktree HEAD and the canonical `observed_profile` defined below. New runs refuse a missing, partial, differently named or mismatched effective profile; saves an immutable report outside worktrees and seals a canonical snapshot and SHA-256 digest in the attempt. A refused report body is recorded on the attempt and goes back to its worker through `followup`; settlement is a registration gate, not a report refusal. Never edit a worker's report file. See [worker questions and notes](../references/pipeline.md#worker-questions-and-notes). |
| `validate-report` | `task`, `attempt`, and either `report` (the candidate object) or `report_path` (the worker's report file). Read-only dry run through the same validation as `report`: it prints the identical finding and exits nonzero for a rejected report, and writes nothing to the run record, not even a refusal. Use it before reporting. |
| `followup` | `task`, `attempt`, `evidence` recording the plan-backed answer or user decision, required for a reported attempt; a recorded refusal is the evidence for a refused one. From an unverified report, creates a new ready attempt with a new report path and preserves the original report. From an attempt whose report was refused, the recorded refusal text is the evidence and no user decision is needed; the new attempt stays on the same worker. A refused report may return this way at most twice per task: a third refusal is refused and needs `abandon` with a user decision. Use `prompt` once for this follow-up. It does not consume crash recovery. It reads the sealed report snapshot and refuses a report file mutated after registration. |
| `rebased` | `task`, `attempt`, `onto`, `commit`, `evidence`. Records the orchestrator's landing rebase of a reported, unverified attempt onto a moved target. Requires a clean worktree at `commit`, `onto` descending from the attempt base, and patch-ids from `onto..commit` equal to the reported `base..commit`; a conflict resolution or any changed patch is refused and goes back to the worker. Patch-ids include hunk context, so a rebase that moves the same lines, such as a shared `CHANGELOG.md` entry list, is refused as a patch difference and goes back to the worker: restore the worktree to the reported commit (inspect first), then `followup`. An attempt created by `followup` takes the worker's HEAD as its base, not the target: land it before the target moves again, or it needs one more worker rebase. `verify` and `followup` then accept the rebased commit. |
| `verify` | `task`, `attempt`, `commit`, revalidated host `session` as `host`, independent commands/results as `evidence`. Seals the task's typed purpose, the commit's tree and the checks it saw. An `acceptance` task needs structured `evidence`: a list of `{command, exit_code: 0, commit}` for that commit, checked on a clean checkout. Only a reviewer acceptance seal, or QA's when selected, satisfies shipping. Requires report without pending questions and matching HEAD (the rebased commit after `rebased`), read from the sealed snapshot; a report file changed after registration is refused. A `qa` acceptance task in a `qa_contract` run also needs `cleanup_receipt:{path, sha256}` from `qa-launch` for the current replay and commit ([qa.md](../references/qa.md#driver-preflight-launch-and-cleanup-receipt)). New runs also require the report's `observed_profile` to match the authorized request recorded in the immutable profile proof; historical runs stay resumable. This is the orchestrator's attestation, not a test runner. |
| `handoff` | `task`, `attempt`, `evidence` (handoff document or the observed reason, such as a quota refusal), optional `worker:{workspace,pane,agent}`, optional `requested_profile` with `profile_authorization`. For an unreported attempt whose worker cannot continue, or whose prompt arrived but never ran. Requires a `reconcile` matching the current HEAD and cleanliness. Moves the work, partial commits included, to a new ready attempt in the same worktree; the old attempt stays `handed-off`. Use `prompt` once for the new attempt. After a report, use `followup` instead. |
| `abandon` | `task`, `evidence`, `user_decision`. Closes an unverified task the user chose to drop. Releases its worktree and pane for other tasks; dependents stay blocked. Removes nothing. |
| `supersede` | `task`, `replacement` naming a later registered task, `coverage:{task, evidence}` naming the task it covers. Links the old task to its replacement on both records and refuses a running attempt, an earlier task and a missing coverage record. An uncertain attempt is superseded only with that coverage. The old task stays unresolved until that replacement is verified; an abandoned replacement covers nothing, and the old task's dependents stay blocked. |
| `operation-disposition` | `operation_id`, `disposition` (`retained` or `unavailable`) and observed `evidence`, for a cleanup intent whose result cannot be recorded: `worktree-remove`, `workspace-close` or `worker-release`. Other uncertain intents are reconciled, never disposed. |
| `continuation-open` | `continuation_id`, `kind` (`worker` or `hosted`), `owner` (the current session), `next_observation`, `expected_event`, plus the `task` and `attempt` for a worker token or the `gate` for a hosted one. Open one at every wait. A pending gate is not a user stop. |
| `continuation-ack` | `continuation_id`, observed settlement `evidence`, and one of: `acknowledgement: native-wake-up` with `observed: true` when the harness delivered the event; `acknowledgement: observed-settlement` with `observed: true` when you observed the settlement by hand without a wake-up; or `acknowledgement: continuation-handoff` with `handoff:{owner,next_observation}` and the `limitation` it replaces, which keeps it pending. A worker token closes only once its bound attempt is `reported` or otherwise processed. `complete` refuses while any token is pending. |
| `wait` | `task`, `attempt`, optional `timeout_s` (at most 600, default 300), `poll_s`, `busy_pattern`, `tail_lines` (at most 200, default 40; 0 disables). Records `waits` on the attempt and refuses a third call with the attempt budget spent, so chained polling has no path. One call holds until `reported`, `blocked`, `exited` or two consecutive idle samples with no background work (`settled-no-report`), and keeps waiting while a matching process such as a test still runs in the worktree; only the deadline returns `background-running` or `timeout`. A `reported` receipt means the report file exists: it is discovery, not settlement, and registration still takes its own fresh native observation, so the orchestrator never resubmits to obtain one. Returns `state`, `agent_status`, `busy`, `report_path` and the last `tail_lines` lines of the pane as `tail`, capped at 4000 characters and then clipped to keep the receipt within 4096 bytes of JSON with `truncated` set; `tail_truncated` marks a clipped tail (a failed read returns `tail_error` instead); the tail read stays inside the wait deadline. Never matches its own process. When a wait ends without a settlement you can observe, open a continuation token for it instead of ending the turn. `herdr_bin` is a test-boundary override. |
| `recover` | `task`. Requires exited worker, proven non-submission, unchanged clean baseline and no report. Persists at most two recoveries across restarts. Completed changes require inspection/report/verification instead; ambiguity stops. |
| `cleanup-check` | `task`, `attempt`, current `observation` equal to resource, `landed` ref. Requires verified task, clean worktree and ancestry or identical landed tree (squash case). Records evidence; removes nothing itself. |

State writes are private, atomic and locked against concurrent writers. Only
the orchestrator runs state mutations; workers write their own report file and
may run the read-only `validate-report` on it. Coordinated host deployments run
through `deliver-deploy.py` (`lookup`, `deploy`, `--reconcile-only`), which
holds the per-host/stack lock and writes private `0600` `intent.json` and
`receipt.json` state under `$XDG_STATE_HOME/flyingnobita-deliver/deploy/<host>__<stack>/`.

A mutating command returns a compact receipt, not the whole record: `run_id`,
`command`, `status` and the changed entity's IDs and paths (an attempt and its
`report_path`, the newest `receipt_path`, or a job, operation or continuation
ID). A registered report returns `status: reported` with its artifact path;
`followup` and `handoff` name the new attempt and its report path. A receipt that
would exceed the byte budget is replaced by a `truncated` receipt whose `detail`
points at `show --full`; the mutation is already committed, so never retry it on
that account. Pass `--full` to a mutating command for the previous whole-record
output.
Retain state and reports after cleanup with no automatic expiry. Never place
secrets in prompts, reports or recorded CLI responses.

New runs require implementer `test_scope`/`test_evidence` reports and independent
`test_results` at verification. Read the [test evidence contract](../references/test-evidence.md)
for the exact fields, exemptions and historical-run compatibility. Dispatch
acknowledgement, including `blocked`, grants no completion or verification.

Use `profile-bind` with `observed_profile`, `worker_session`,
`availability_verified: true` and retained startup `evidence` before verification.
Read [effective profile proof](../references/profile-proof.md) for exact fields,
authorized quota switches and historical-run compatibility.

## Compact observation and progress

Observation is a status plus a fixed tail, never a transcript. Read state with
`herdr agent get PANE`; read output only as
`herdr agent read PANE --source visible --lines N`, where `N` is 40 or less, so
one read stays near 2 KB. Always pass `--lines`: checked on 2026-11-12 with
Herdr 0.9.5, omitting it returned 92 rows for `visible` and 80 for `recent`,
which sit inside the 55 to 90 lines the 2026-11-11 retrospective counted across
60 delivery reads. When 40 lines do not answer the question, apply the same
bound to another source, the worker's report, or a file in the worktree; never
widen the window. This ceiling narrows the generic Herdr skill's larger read
example for delivery runs.

### Foreground process identity

When checking worker ownership, project the `process-info` response inside the
invoking command, before any tool wrapper can capture it. Raw responses can
contain credentials in child process arguments (observed with Herdr 0.9.5 on
2026-12-13). Use only the projected identity in tool output and receipts.

Set `pane` to the recorded pane ID, `worker_name` to the expected process
name, and `checkout` to the canonical worktree path. This probe requires the
expected worker to lead the foreground process group.

```bash
(
  set -o pipefail
  if identity=$(
    herdr pane process-info --pane "$pane" 2>/dev/null |
      jq -ces --arg pane "$pane" --arg name "$worker_name" --arg cwd "$checkout" '
        select(length == 1) | .[0].result.process_info
        | select(.pane_id == $pane)
        | .foreground_process_group_id as $group
        | select(($group | type) == "number" and $group > 0)
        | select((.shell_pid | type) == "number" and .shell_pid > 0
                 and .shell_pid != $group)
        | [.foreground_processes[]? |
           select(.pid == $group and .name == $name and .cwd == $cwd)]
        | select(length == 1) | .[0]
        | {pid, name, cwd, foreground_group_matches_worker: (.pid == $group)}
      ' 2>/dev/null
  ); then
    printf '%s\n' "$identity"
  else
    printf '%s\n' 'Herdr foreground worker ownership unresolved' >&2
    exit 1
  fi
)
```

Treat a failed probe as unresolved ownership. Pair a match with the adapter's
live session identity checks before acting on the worker.

### Observe progress

On resume, read the runtime `summary` for the stage, actionable attempts with
their report and receipt paths, and unresolved gates; use `show --full` only to
resolve a named uncertainty, then read complete reports or transcripts. Keep
full logs on disk; routine updates use bounded output deltas and the last
meaningful result. Wait on an
attempt with one runtime `wait` call, not a hand-written polling loop: it holds
through background work and returns the agent status, busy processes and a
bounded pane tail, replacing the follow-up `agent get` or `agent read` poll.
The runtime counts waits on the attempt and refuses a third, so polling has no
path through this command; the escape from an unfinished attempt is `followup`,
`handoff` or `abandon`, not another wait. Do independent work while a wait runs
and never poll a worker pane, though a `blocked` receipt still gets the one
visible-UI inspection step 5 requires. An empty pane tail is not completion and
does not justify another prompt. A single idle sample is not a settlement, so
`settled-no-report` needs two consecutive quiet samples; `settled-no-report` and
`background-running`
mean inspect the returned tail, never mark done. A `reported` receipt is only the
report file's presence: registration independently observes the native agent
and the checkout. If registration refuses because the worker is still active,
the orchestrator retries registration after the worker's next completion
signal; it never resubmits the prompt and does not need another wait call.

Send role work only through `prompt`, `followup` or `handoff`. A stuck attempt
moves through `handoff`, a dropped task through `abandon`; a bare
`herdr agent prompt` leaves the run record unable to verify the work. Never send
raw terminal input, such as keys, a typed `/status`, a slash command or shell
text, into a worker pane: raw input is neither role work nor a readiness check.
The one sanctioned pane write is agy's fixed priming prompt below.

The runtime records `created_at`, `dispatched_at`, `acknowledged_at`, `reported_at`
and `verified_at` when those observations occur. Creation is not worker startup;
submission is not acknowledgement, and acknowledgement can mean blocked.
Optional progress views project these facts promptly at each transition. Keep
execution times unknown when historical evidence is missing, with a separate
reconciliation observation time. Never substitute graph collection time for a
worker start/end time or claim an unknown duration is zero. Deliver does not
create or own a Dagr viewer; retained historical graphs remain evidence only.

## Pre-dispatch worktree trust

The first interactive start in a fresh worktree can stop at the harness's own
trust dialog. Herdr can return `agent_not_ready` (`blocked during startup`) or
report the agent as ready while the dialog is still open. The pane consumes
anything typed at it as dialog input.

Before dispatch, establish that harness's trust for the exact new checkout and
record the acknowledgement with `worktree-trust`: `task`, `attempt`, the
attempt's planned `harness`, `trusted_path` resolving to the attempt's worktree,
observed `evidence` of the acknowledgement, and one `method`:

- `harness-config`: the harness's own per-directory trust entry was written
  before startup.
- `native-flag`: a verified launch flag accepts the directory.
- `operator-accepted`: the user accepted trust for this checkout or a parent
  folder that covers it.
- `not-required`: a verified harness with no workspace-trust dialog.

Record `harness-config` and `native-flag` before `agent start`. The other two
follow an observation: `operator-accepted` after confirming the user's
acceptance applies to the checkout, and `not-required` after a verified startup
of a harness with no trust dialog. Record both before `prompt` or
`dispatch-intent`.

Records are append-only and scoped to one checkout and the attempt's planned
harness. `prompt` and `dispatch-intent` refuse an attempt until a matching record
exists, so record the planned profile first and give a profile switch to another
harness its own record. A later attempt of the same task in the same checkout
reuses its record. Records are kept per task, so a new task in that checkout,
such as a rebase or a second review, needs its own record.

Verified trust stores, checked 2026-11-12: Claude Code 2.1.322 keeps
`projects["<absolute checkout path>"].hasTrustDialogAccepted` in
`~/.claude.json`; Codex 0.167.1 keeps `[projects."<absolute checkout path>"]
trust_level = "trusted"` in `~/.codex/config.toml`. Read the file, add only that
exact path, keep every other entry and value, and write it back atomically so a
concurrent harness start never reads a partial file. Claude's `-p`/non-TTY mode
skips the dialog, but a delivery worker needs the full TUI. Do not clear a trust
stop with `--dangerously-skip-permissions`,
`--dangerously-bypass-approvals-and-sandbox` or another bypass: that broadens
permissions instead of accepting a directory.

Pi 1.6.0 under Herdr 0.9.5 showed a `Trust project folder?` dialog in a fresh
worktree on 2026-11-23. While it was open, `herdr agent start` returned
`agent_started` with `agent_status: idle` and `interactive_ready: true`, and
`agent_session` stayed null. Before `profile-bind` or `prompt`, inspect the
pane with `herdr agent read PANE --source visible --lines 40`. If the dialog is
open, have the user answer in that pane and check it again afterward. If the
user chooses `Trust parent folder`, later worktrees under that folder can start
without a dialog. For each later checkout, confirm it resolves under the
accepted parent and that the visible startup clears the trust check. Record
`operator-accepted` for the exact checkout with evidence of the accepted
parent path and the observed startup.

Pi 1.9.1 showed no dialog on 2026-12-13 in a fresh worktree whose repository
has no project `.pi` directory and no covering `~/.pi/agent/trust.json` entry;
that startup was recorded `not-required` after the same visible-pane check.

agy is trusted by flag. agy 1.5.30, verified 2026-12-13, starts in a fresh
worktree under `--settings '{"trustedWorkspaces":["<absolute worktree
path>"]}'` with no trust dialog, and that flag writes nothing to
`~/.gemini/antigravity-cli/settings.json`. It is session-only and matches the
exact path: the main repo or a parent path does not cover a worktree. A later
`--settings` replaces an earlier one, so keep one JSON object. Take the argv
from `deliver-runtime profiles` with the worktree bound, record `native-flag`
for that exact checkout with the applied flag as evidence, then dispatch.

The flag, not the mode, clears trust. agy 1.6.1 on 2026-12-20 showed `Do you
trust the contents of this project?` for `--mode plan` alone in a fresh
worktree and no dialog with `--mode plan` plus the bound `--settings`. The
default planner therefore runs `mode = "plan"`: a Claude Code orchestrator in
auto mode refuses to launch a worker with `--dangerously-skip-permissions`
(observed twice on 2026-12-20). The plan-mode planner still read files, ran
`ls` and wrote its plan and report outside the checkout without an approval
prompt.

omp and OpenCode have no verified trust mechanism in the current
evidence. Stop for the user at that exact pane, record `operator-accepted` with
the observed post-acceptance state, then dispatch. `herdr worktree create
--trust-repository` is separate: it grants per-request Git trust after the user
verified the repository and never accepts a harness dialog.

Neither a trust dialog nor a startup block is readiness. Never send raw terminal
input, such as keys, a typed `/status`, a slash command or shell text, into a
live worker pane; read it with `agent get`, `agent read PANE --source visible`
and `agent explain --json`. The only sanctioned pane write is agy's fixed
priming prompt in the startup sequence below.

## Native operations

**Fail closed:** gate delivery workspace/worker Herdr mutations on a successful `operation-intent`
write for its exact target. In a shell block, make the mutation depend on the
recording with an explicit `if` or `&&`. Do not rely on `set -euo pipefail`:
in Claude Code's Bash tool (zsh 5.9.2, observed 2026-12-13) it has no effect,
even on a plain `false`, though a fresh `bash -c` or `zsh -c` honours it. An absent
input file, rejected write or nonzero helper exit stops the mutation. After a
permission denial, rebuild and validate the intended input before continuing;
a later record is reconciliation evidence, never proof of prior intent.

1. Initialize a draft run with the known repo/base, intended branch, host binding,
   profiles and resolved `concurrency`. Record `approve` only after its required confirmation and checks (for delivery: the user's brief confirmation at the grilling stop plus the orchestrator's check of the plan and seams against the code). Inspect
   repo/base, worktree inventory, branch refs and destination path before
   creating anything. A pre-existing branch/path/name is a collision, even if
   Herdr would reuse it. Journal exact creation intent, then run
   `herdr worktree create --cwd REPO --branch BRANCH --base REF --path PATH --no-focus`.
   Capture `result.workspace`, `result.tab`, `result.root_pane` and actual
   worktree path; save the result before continuing. One worktree per concurrent
   ticket. Use the approved dependency frontier, the resolved concurrency limit (default three). Do not move panes.
2. Register the task, then record its attempt with the returned identifiers and
   the `attempt` row's resource contract before `agent start`: starting a worker
   before its attempt exists is out of order, because nothing then carries the
   resource, base and trust the later commands check. Verify its dependencies
   first: a reported-but-unverified dependency is incomplete, so `verify` it or
   wait. Resolve `approved_base` to the worktree's approved commit ID when the
   HEAD moved past the run baseline; a branch or tag name is refused, and the
   run repo's `HEAD` is not that commit.
   Journal start intent;
   inspect that the pane contains an available interactive shell. Establish
   trust for the exact checkout and planned harness as the section above
   requires: record it with `worktree-trust` before `agent start` when the
   harness has a config or flag mechanism, or from startup evidence as
   described above. An `agy` role takes its trust from its launch argv: pass the
   created worktree as `agy_worktrees.<role>` to `deliver-runtime profiles`,
   record `worktree-trust` with `method: "native-flag"` before `agent start`,
   and launch the worker with the argv that call returned. Start it with
   `herdr agent start NAME --kind KIND --pane PANE --timeout 30000 -- ARGV...`.
   Names are unique and at most 32 characters. Save actual harness session ID
   after readiness. agy reports its session only when it receives a prompt, so
   for `--kind agy` first record a `checkpoint` naming the pane and the fixed
   priming prompt `Reply with OK only. Do not run tools or touch files.`, send
   it once with `herdr agent prompt PANE TEXT --wait`, then read the bound
   session from `agent get PANE` and pass it as `prompt`'s `worker_session`
   (the attempt's `session` is the Herdr session). Priming grants no work; the
   task prompt still goes through `prompt`. If Herdr omits the session ID for
   any other harness, read the identity from the visible pane and
   [foreground process](#foreground-process-identity)
   (`agent get`, `agent read PANE --source visible --lines 40`, `agent
   explain --json`) and bind the displayed session, effective settings and
   foreground process in a checkpoint. Never type
   `/status` or another command into the pane to obtain it: that write is
   indistinguishable from dispatch, and a trust dialog consumes it as
   keystrokes. Use the manual `dispatch-intent` path after those equivalent live
   checks; keep `prompt` strict about its required Herdr session field. A
   missing or ambiguous native identity remains a blocker. Never infer identity
   from a matching cwd or a convenient transcript file. On startup error inspect
   `agent get PANE` and `agent read PANE --source visible --lines 40`, then
   `--source recent --lines 40` for earlier output; never blindly start again.
3. Give the worker approved decisions, its allowed edits, applicable skill file
   paths, exact checks and report identity/path. Bound the artifact it writes:
   one status line per check plus at most 20 lines of failing output, never a
   pasted log or transcript. Require the
   [result block](../references/pipeline.md#result-block) at the end of its
   handoff: at most five short status lines, each at most 120 characters, then
   the evidence paths. For the Claude planner, keep
   `--permission-mode plan` and use its native `~/.claude/plans` output. The
   [plansDirectory setting](https://code.claude.com/docs/en/settings-reference#plansdirectory)
   rejects paths outside the project and falls back to this default; do not
   point it at the external run directory. Require the planner to name its
   actual saved plan. Copy that plan into the private run directory and record
   both paths in the matching report; never normalize or rewrite a planner
   report body. Return a correction to its author so the registered report
   stays the worker's own. This preserves plan-mode restrictions on project
   code. Never approve ExitPlanMode to implement.
4. Inspect visible UI and readiness before `prompt` (unknown permission dialogs
   can resemble idle). Let the helper submit once. Completion observation is one
   `wait` call with the longest timeout that fits the work (up to 600 seconds):
   it holds through background work and returns the agent status, busy processes
   and a bounded pane tail. Do not chain `herdr agent wait`, `agent get`,
   `agent read` or terminal input to poll a worker pane; one second `wait`
   follows only the returned `blocked`, `background-running` or `timeout` event,
   and the runtime refuses a third.
   Settlement alone never passes a stage: require activity/completion after the
   saved baseline, matching harness session, matching report and independent
   verification. An empty pane tail is not completion, and `settled-no-report`
   means inspect, never mark done. A timeout or `agent_prompt_stalled` means
   inspect, not resend.
5. On `blocked` or an unfamiliar dialog, read the bounded visible tail, explain
   the request and name the exact worker/pane. Notify with
   `herdr notification show TITLE --body TEXT --sound request` and ask the user
   to answer in that pane. Preserve focus. Observe state again after the answer.
   Answer ordinary worker questions only when the approved plan settles them;
   otherwise escalate. Pause dependent work; continue independent work only when
   the answer cannot affect it.
6. On resume, revalidate host and canonical repo, read saved intents and compare
   live panes/agents/harness sessions, worktrees, refs and reports. Reuse an
   existing worker; do not dispatch it again. A vanished worker says nothing
   about changes. Retain ambiguous state. Two clear automatic recoveries are the
   limit; review/fix iterations use new tasks and are not crash recoveries.
7. Run the unchanged pipeline, QA and shipping gates. Before cleanup inspect
   current ownership (including reused/moved panes), stop only owned workers,
   re-check Git and landing, journal removal, then
   `herdr worktree remove --workspace WORKSPACE` without force, except for
   [worktrees with submodules](../references/ship.md#worktrees-with-submodules).
   It removes the worktree, its registration and the workspace but keeps the
   branch. Never close the workspace first: the removal then fails with
   `workspace_not_found` and orphans the worktree; recover with
   `herdr worktree open --cwd REPO --path PATH --no-focus` and remove the
   returned workspace (Herdr 0.9.5, 2026-11-14). Close only owned
   remaining resources. Save the observed result and retain reports/evidence.
   Require a new ownership check immediately before every removal.

Worker completion reports and plan artifacts are mandatory here, an explicit
exception to the generic Herdr skill's terminal-first output preference.
