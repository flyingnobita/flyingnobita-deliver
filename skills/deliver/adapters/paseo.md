# Paseo adapter

Use the Paseo MCP tools for every operation. The `paseo` CLI on desktop installs is the Electron app binary and can open extra app windows, so leave it alone.

Read [configuration](../references/configuration.md) for shared concurrency,
human scheduling and landing settings. Keep the existing live profiles below.

## Roles

| Role | Profile id |
|---|---|
| planner | `planner` |
| implementer | `implementer` |
| reviewer | `reviewer` |
| qa | `qa` |

Read the profiles with `list_profiles` at setup. A missing profile is a blocker: tell the user which one and stop. Materialize a profile into `create_agent`:

- `provider`: `<provider>/<model>`;
- `settings.modeId`: `modeId`;
- `settings.thinkingOptionId`: `thinkingOptionId`;
- `settings.features`: `featureValues`.

Omit absent values.

## Run record

Paseo keeps native IDs and receipts; it does not call `deliver-runtime`. Before
dispatch, create a private run directory outside the workspaces,
`~/.local/state/flyingnobita-deliver/<run-id>/`, and write:

- `run.md`: host, repo, target branch and starting SHA, effective implementer
  profile, `max_workers`, claimed tickets and the user's request; append each
  landing, block, abandonment and the final state;
- `<ticket>-report.md`: the worker's commit, target SHA, one status line per
  check, and the [result block](../references/pipeline.md#result-block): at most
  five short status lines, each at most 120 characters, then the evidence paths;
- `<ticket>-rebase.md`: `onto`, before/after SHAs and the patch-id comparison;
- `<ticket>-verify.md`: the orchestrator's commands, output paths and result.

These replace `create`/`approve`, `report`, `rebased`, `verify` and
`checkpoint`. Retain the directory after cleanup. `<ticket>-report.md`
separates genuine blocking questions from informational notes
([contract](../references/pipeline.md#worker-questions-and-notes)). For a
`live-deploy` run, record the publication payload, exact merged commit, user
deploy authorization, target checks and tracker read-back in `run.md`, matching
the runtime's [stage gates](../references/run-record.md#stage-gates).

Paseo has no runtime gate, so the run note carries the equivalent record. Append
`continuation` entries with a unique id, `owner`, `next_observation`,
`expected_event` and, for a worker wait, the ticket and agent, or, for a hosted
gate, the gate itself. A handoff keeps that entry open with the new owner and the
limitation; only an observed settlement closes it. Never claim a native wake-up
without having observed one. A partial or `leave` run stays a legitimate end
state; a completed delivery needs the review sealed on the final tree and QA's
seal when QA ran.

## QA driver

Paseo has no runtime record, so run the shipped QA checks yourself and keep their
evidence in `<ticket>-verify.md`:

- Run `python3 <deliver skill>/scripts/deliver-runtime.py qa-preflight` with the driver
  and its preflight argv before any live run; a failed preflight blocks the live one.
- Run the live driver yourself with the same declared environment and its own
  `qa<work-id>-` scratch; `deliver-qa-process.py` runs one foreground owned child when
  the driver needs the identity-checked fallback.
- Record the replay id, the expected owned resources and their observed cleanup, any
  unrelated inventory change left unattributed, and the driver hash in the verify file.


## Operations

| Operation | Paseo |
|---|---|
| Create a workspace | `create_workspace` with `isolation: worktree`, `mode: branch-off`, `path` = repo root, `branchName`, and an explicit `baseBranch` (`origin/<default>` for a direct repo, `upstream/<default>` for an upstream repo; `deliver-implement` passes the target tip's SHA). A local branch name or SHA resolves locally, even when unpushed (Paseo 0.15.4, 2026-11-14). It registers the project; keep the returned `workspaceId` and `cwd`. Leave `background` unset; set it only when the user asked for a workspace hidden from the sidebar. |
| Start a role | `create_agent` with the materialized profile, `workspaceId`, a title `<Role>: <work>`, and the role brief as `initialPrompt`. Leave `notifyOnFinish` at its default. |
| Send a follow-up | `send_agent_prompt` to the same role agent, so it keeps its context. |
| Wait for an event | Do nothing: finish, error and permission notifications arrive on their own. When a notification's response is truncated, read the rest with `get_agent_activity`. |
| Answer a permission | `respond_to_permission` (rule below). |
| Notify the user | End your turn; Paseo marks the workspace as needing attention. |
| Remove a workspace | `archive_workspace`; it archives the role agents and removes the Paseo-owned worktree and its Git registration, but keeps the branch: delete it with `git branch -d`. |

## Planner output

The planner profile runs in plan mode and finishes with an `ExitPlanMode` permission request whose payload holds the plan (`planText`, `planFilePath`). Read the plan from it, then answer `deny` with the message "Plan received; the orchestrator runs implementation". Approving it would turn the planner into an implementer.

## Permission rule

The orchestrator's own `create_workspace` and `create_agent` calls are also gated by its harness. When the harness prompts, ask the user to approve them: a harness's auto mode may deny agent creation without a prompt, which leaves the profile unvalidated and stops setup.

Approve a role's request when both hold:

- its working directory is the work's workspace;
- it only reads or checks: test runs, linters and format checks, reading files, and the dependency or tool caches those commands use outside the workspace.

Leave every other request pending (pushes, deletions, network writes, other hosts, paths outside the workspace) and tell the user which role asked for what. The user answers it in the Paseo app.
