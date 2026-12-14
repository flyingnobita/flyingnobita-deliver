# Run purpose and authorization

The runtime's `create` command takes `repo`, resolved `base`, intended `branch`,
verified `host:{host,session,pane}`, effective `profiles`, optional positive
integer `concurrency` (default 3), and `purpose` (default `delivery`). An optional
`state_root` must be private and outside the project. It creates no workspace.
Old schema-1 records without a purpose retain delivery semantics.

Use `approve` with `run_id`, `approved` and actual user-request/approval
`evidence`. The record has one immutable purpose:

| Purpose | Required approved fields | Allowed roles |
|---|---|---|
| `delivery` | `brief`, `plan`, `seams`, with `evidence` citing the user's brief confirmation at the grilling stop plus the orchestrator's check of the plan and seams against the code | planner before approve; implementer/reviewer/qa after approve |
| `setup` | `setup`: selected profiles and no-edit smoke-test scope | smoke only |
| `review-only` | `review`: target SHA, fixed point, spec and read-only request | reviewer only |
| `review-repair` | `review`: target SHA, fixed point, spec and allowed repairs; `seams`: confirmed repair test interfaces | reviewer and implementer |
| `implement` | `tickets`: the requested ticket references | implementer only |

These fields hold the concrete scope or artifact pointers, not fabricated
booleans. Record setup, review and implement authorization from the user's request and settled
choices. They do not require approval of the original delivery, and cannot be
used to dispatch a full delivery or ship. A change from review-only to repair
needs a new purpose-specific run and the user's repair request.

The orchestrator alone mutates runtime records. Save the approval message or
request reference in evidence. Worker profiles, their success reports and
elapsed time grant no approval. A setup smoke role uses the chosen profile
but its task permits only a no-edit identity/completion report.

For Herdr use the existing `task`/`attempt` interface with the purpose's allowed
role (`smoke` for every setup profile). For Orca use `orca-intent` with that role
and native identities. Paseo uses its native workspace/agent IDs and retains
equivalent request/approval artifacts; it does not need Herdr's prompt API.

`operation-intent` supports worktree-create, agent-start, worktree-remove,
workspace-close, run-create, task-create, worker-release and
opencode-session-create. Each needs a unique `operation_id` and exact `target` object. A successful write is required
before mutation; `operation-result` records its observed result. Other native
mutations use the selected adapter's durable request identity and saved evidence.
`show` inspects state — a compact view by default, the whole record with
`show --full` — and `summary` reads that view without the writer lock.
`checkpoint` records revalidated stage/caller evidence.
None of these commands performs or authorizes a native host action itself.

New Orca records default to contract 2: see [the Orca contract](orca-contract.md)
for compiled task packets, artifact checks and explicit independent verification.
`orca-settle` never verifies; native success plus clean HEAD is not a stage gate.
Existing contract-1 records remain recoverable without rewriting their history.

## Stage gates

The runtime refuses a stage transition instead of trusting discipline. New runs
record `gate_contract: 2`; a record written by an older runtime keeps its
contract-1 gates, so it resumes without retroactive acceptance work. An Orca
record explicitly created with `orca_contract: 1` also keeps those gates: that
contract carries no typed packet and cannot seal an acceptance, and it exists
only to recover an existing run.

New runs record `qa_contract: 1`. `attempt`, `followup` and `handoff` on a `qa`
task, and `orca-intent` for a `qa` job, record `created_at` and a `qa_nonce`.
`qa-launch` reserves `latest_qa_replay_id` before the live work, binds the receipt to
that attempt or job, its dispatch, the observed commit and the nonce, appends
`{path, sha256, replay_id, recorded_at, launched}` under the attempt's or job's
`qa_cleanup_receipts`, and records an observed `qa-cleanup` artifact in the run's
`receipts` directory. `verify` on a `qa` acceptance task, and `orca-verify` on a `qa`
acceptance packet in an Orca contract-2 run, require `cleanup_receipt:{path, sha256}`:
a newer replay invalidates earlier receipts even when it fails, and another attempt's
or job's receipt, a different commit or nonce, uncleaned owned resources, a present
scratch path, an unverified signal or a recorded harness failure is refused.
A nonzero or signalled live child, a changed driver or declared payload, and a failed
preflight are harness failures: the receipt retains the observed cleanup inventory and
still refuses. Unattributed `unrelated_changes` are preserved. Historical records
without `qa_contract` verify as before.

A task's `purpose` types what its verification proves: `preparation`,
`findings`, `implementation` or `acceptance` (default `implementation`).
`verify` seals that purpose, the commit, its tree and the checks it saw. Only an
`acceptance` seal carried by the `reviewer`, or by `qa` when QA was selected,
can gate shipping; an implementer's acceptance, a QA seal for the review gate, a
preparation seal and a findings-only review are all refused. An acceptance seal
also carries its own successful independent checks, as a list of
`{command, exit_code: 0, commit}` for that commit, sealed from a clean checkout
so the reviewed commit is the committed one.

`checkpoint`, `followup` and `verify` refuse while an attempt carries a
settlement older than the run's `settled_bound_s` (1-86400 seconds, default 300,
fixed at `create`): a registered report older than the bound, or a report file
the run never registered. The refusal names each task, attempt, state and age.
Reconciling an uncertain attempt and draining an aged report are never refused,
so when several reports are stale you can process one directly without
acknowledging the others. The only override is an `acknowledgement` reason,
recorded in the run evidence: use it when the settlement waits on a real human
stop, such as an answer only the user can give. A worker still running, a long QA
run and a CI job recorded as a continuation are not settlements, so they are
never refused. An attempt with no reliable timestamp stays resumable rather than
guessed at.

A `ship` or `complete` checkpoint also refuses when:

- a task is neither verified nor abandoned by a user decision nor superseded to
  a verified later task. `supersede` takes `replacement` and
  `coverage:{task, evidence}` naming the task it covers, records the link on both
  tasks, refuses an earlier task, refuses a task with a running attempt, accepts
  an uncertain one only through that coverage, and leaves the old task
  unresolved while its replacement is unverified or abandoned. A free-text
  exception closes nothing, the old task takes no further report or verify, and
  its dependents stay blocked as they do after `abandon`;
- an Orca job is unreconciled, dispatched, or reported without independent
  verification. A recorded, observed rejection closes its job;
- an `operation-intent` has neither an observed `operation-result` nor an
  `operation-disposition`. A disposition needs `evidence` and names a cleanup
  intent (`worktree-remove`, `workspace-close`, `worker-release`) as `retained`
  or `unavailable`; it cannot close any other uncertain native mutation;
- a delivery run has no accepted `reviewer` seal whose tree equals the run's
  integration tree. A merge or squash with the same tree is accepted even though
  the commits differ. The tree is the tip of the run branch; when cleanup
  removed a `live-deploy` run's branch, it is the recorded publication tree
  while `approved.landing_ref` still resolves. Otherwise it is the
  `approved.landing_ref` tree; there is no checkout-`HEAD` fallback. A run that
  began before this gate ships by verifying
  an acceptance task now, because an older verified task cannot be resealed;
- `approved.qa` names a QA target and no accepted final-tree `qa` seal exists;
- the checkpoint is `complete` and a continuation is still pending.

`completion_scope` (`code-only` or `live-deploy`) is recorded by `create` or
`approve` and preserved by later approvals; a `live-deploy` scope cannot be
demoted to `code-only` through `approve`. A record without it behaves as
code-only. A `live-deploy` run adds:

- a pre-publication gate. `publication-check` validates the exact
  `pr_title`, `pr_body`, the outgoing commit messages (always derived from
  `baseline..head`; a supplied `commit_messages` list must match them) and
  `merge_message` for a GitHub closing reference, and requires a nonclosing
  reference to every required `issues` number. It records the head, tree and
  payload digest; `dry_run: true` only validates. This is the push
  authorization preflight, separate from the post-merge stop: re-run it after
  the head or any text changes, including a PR that rolls over to a later head.
- a post-merge stop. The `ship` checkpoint requires that record, takes the
  exact merged `merged_commit` on the destination (`approved.landing_ref`) and
  records it as `deploy.target`. While the run branch exists it must still be
  the exact published head; the landed commit's tree must equal the publication
  tree and its message must equal the checked `merge_message` exactly, a regular
  merge included. With the branch already removed, the landing ref must be
  recorded. It sets `deploy.handoff: "Waiting on you - say deploy"` until
  verification. Only after this checkpoint is the merge verified for the run. A
  later destination advance never retargets the record; a retry with the same
  target keeps an already verified deployment.
- deployment evidence tied to that target. `deploy-approve` records the user's
  deploy authorization and, when `[deploy]` is configured for the landed
  revision, pins `host`, `stack`, `checkout`, `command`, and `required_services`
  onto `deploy.approval` plus optional `batch_authorization: {actual_commit,
  evidence}` (requiring `actual_commit` to descend from `deploy.target.commit` on
  `destination_ref`, while keeping `deploy.target.commit` unchanged). For
  unconfigured repos without `[deploy]`, `deploy-verify` keeps the exact-target
  path (`checks` with `{command, exit_code: 0, commit}` matching
  `deploy.target.commit`, no `receipt.json`, `batch_authorization` refused). For
  configured stacks, `deploy-verify` acquires the `(host, stack)` lock via
  `deliver-deploy.py`, verifies the host's private `0600` non-symlink
  `receipt.json` under `$XDG_STATE_HOME/flyingnobita-deliver/deploy/<host>__<stack>/`,
  re-inspects live container IDs, image IDs, `State.Running`, Compose labels, and
  checkout `HEAD` under lock, and re-validates the receipt's recorded passing
  service probe results (written during `deliver-deploy.py deploy` rollout or
  recovery and preserved on reuse, without re-executing live probes at closure),
  rejects missing/interrupted (`intent.json`)/partial/foreign/drifted receipts
  and caller service downgrades, and for batched rollouts
  (`receipt.actual_source != deploy.target.commit`) requires matching
  `batch_authorization`, ancestry on the destination ref, proven per-service
  coverage at `actual_source` for every pinned service, and passing target
  `checks` for `deploy.target.commit`. Same-request retries are idempotent.
  `tracker-close` and `checkpoint` `stage: "complete"` re-check live evidence
  under lock through `require_deploy_verified` and refuse post-verify drift
  (advanced checkout `HEAD`, stopped or replaced containers, or receipt
  overwrite). `tracker-close` first records the authorized write, then reports
  `status: closed` only with the observed tracker `read_back`. None of these
  runtime commands deploys, publishes or writes to the tracker itself;
  `deliver-deploy.py` owns host rollout execution and `receipt.json` writes.

## Continuations

A pending worker or hosted gate is not a user stop and not a reason to end a
turn silently. `continuation-open` records `continuation_id`, `kind` (`worker` or
`hosted`), `owner`, `next_observation` and `expected_event`. A `worker` token also
names its `task` and that task's `attempt`; a `hosted` token names its `gate`.
Open one at every wait the pipeline makes on a worker or a hosted check, and
acknowledge it with the observed settlement `evidence` as either
`acknowledgement: native-wake-up` when the harness delivered the event itself,
`acknowledgement: observed-settlement` when you observed the settlement by hand
without any wake-up, or `acknowledgement: continuation-handoff` with
`handoff:{owner,next_observation}` and the `limitation` it replaces. Both closing
claims need `observed: true`; a worker token also stays pending until its bound
attempt is actually `reported` or otherwise processed, and a hosted token keeps
the gate receipt you observed.

A handoff moves responsibility; it proves no settlement, so the token stays
pending and `complete` still refuses it. Only an observed settlement
acknowledgement closes a token. The runtime has no native wake-up channel: no
adapter delivers a settlement into a caller's turn end, so record a native
wake-up only from live evidence of one and otherwise hand off. A refusal cannot
stop an external harness from terminating the turn; the persisted token is the
supported fallback.
