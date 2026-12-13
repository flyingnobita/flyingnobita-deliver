# Pipeline

This follows Matt Pocock's implement workflow (`mattpocock-implement`, `mattpocock-implement-spec`) with the user's profiles: one implementer drives `mattpocock-tdd` at the seams confirmed in the approved plan, commits, and `mattpocock-code-review` reviews. Your own checks sit on top of it.

Roles and their profiles come from the adapter. Every role brief:

- points to the brief, the approved plan, and its seams rather than restating them;
- asks for a numbered report: what changed, each command run and its result;
- ends that report with the [result block](#result-block): at most five short
  status lines, each at most 120 characters, then the evidence paths a reader
  opens to check them; detailed checks, logs and transcripts stay in the
  retained artifact;
- names owned and frozen shared files, their current and deferred owners, and the
  extension hooks the ticket can use;
- distinguishes plan-settled limitations from outstanding acceptance checks;
- names fixture/source-mutating commands. Worker and independent checks use
  separate disposable copies, or an explicit serial handoff in one worktree;
- names the checks to run: the plan's required test list by name ([plan](../SKILL.md#4-plan)), plus every test that references a changed file. Your independent run uses the same set, never a narrower hand-picked one;
- carries the pinned test environment recorded at the baseline (variables and
  tool paths, nothing inherited from your shell) and the known host hazards,
  such as tools that hang under a fake home. After each test command the worker
  checks for processes it left behind.

Done when the worker can identify its shared interfaces, escalation boundary
and verification commands from the packet's focused pointers without exploring
the entire plan again. Answer plan-settled ownership questions in the packet.

### Approval and verification gates

For each added or changed approval or verification gate, check that the plan
names an allowed operation and a nearby denied operation at the same public
seam. State the expected permission or refusal, the reason for it, and the
product behavior the new test's red must exercise. Before review, verify both
outcomes and require each behavioral test to fail at its own assertion on the
base and pass at the tip. Use the existing red-check and test receipt rules;
an allowed case that already passes on the base can be a plan-backed guard.

For example, at the live-deploy gates, verify the allowed publication,
landing, and completion paths. In separate cases, use an actual Git commit
with a closing issue reference, supply a different landed revision, and try
to change a live-deploy run to code-only before completing it. Confirm that
each operation is refused for its stated reason.

## Result block

Every role's submission, and every handoff that renders one, ends with a result
block:

- at most five short status lines, each at most 120 characters;
- the evidence paths that verify those lines.

No pasted logs, transcripts or full check tables: keep those in the retained
artifact and quote them as bounded excerpts. The block is a submission and
rendering contract for the worker and the orchestrator, not a runtime field:
existing report files keep their format and stay readable. Each adapter's worker
brief requires it, and [review](review.md) treats a block that breaks it, or a
status line whose evidence path does not open, as a must-fix finding.

## Questions and notes

A report's `questions` list holds only genuine blockers: a non-empty legacy
string, or an object with `question`/`text`. `validate-report`, `report` and
`orca-report` refuse the one structured nonblocking marker (`blocking: false`)
and an entry whose string `decision` names an approved decision (`approved`
keys, `approved.decisions` or `completion_scope`), including `qa: false` for an
explicit QA skip. Unrecognized legacy shapes, such as alias markers or a
non-string `decision`, stay pending questions. Informational observations go
in optional `notes` (non-empty strings or `{text|note}` objects); notes never
block `verify`/`orca-verify`, and Orca carries them into the persisted report.
Legacy string questions and reports without `notes` keep working.

For Herdr's native `report`/`verify` tasks, include the structured
[test evidence contract](test-evidence.md) in an implementer's brief. Record
exact test snapshots and independent before/after receipts; classify guards,
bootstrap checks and no-test changes explicitly. Every native report in a new
run also carries `observed_profile` in the canonical keys from
[profile proof](profile-proof.md); a missing, differently named or mismatched
effective profile is refused. Orca keeps its `orca-report`/`orca-verify`
workflow and Paseo keeps its run-directory receipts; neither takes this
preflight.

After the final rebase and checks, the worker writes its report file at the
attempt's `report_path` and runs `validate-report` on it. Fix every finding
there first: registration returns the same findings, and a refused report costs
a followup round trip. Registration additionally takes a fresh native
settlement observation for the same pane, workspace, worker session and checkout
HEAD, or an explicit `asynchronous_contract`; a payload claim never overrides a
working agent or background work. It then seals a canonical report snapshot and
digest. `verify` and `followup` read that snapshot and refuse a report file whose
contents changed after registration.

Verify each gate yourself in the work's workspace. A role's report tells you where to look; your own run is the evidence.

## Single unit

### Build

Start the implementer role. Its brief:

- load `tdd` (or `mattpocock-tdd`) and work in vertical red-green slices, testing only at the seams listed in the approved plan; those seams are already confirmed against the brief and code, so it starts without asking;
- run single test files as it goes, then the full suite, linters and the repo's pre-commit hooks at the end;
- name every test group's kind from the [test evidence contract](test-evidence.md), exactly `behavioral`, `guard` or `bootstrap`. A group that tests a new public surface is `bootstrap`, its test imports that surface at module scope, and the plan gives its plan-backed reason: its missing-surface red is bootstrap absence, not a behavioural import error;
- write its final report file at the attempt's `report_path` and run `validate-report` on it after the final rebase and checks, before reporting; fix every finding, including a missing checks array, non-string ids and an incoherent test snapshot, instead of spending a round trip on a refused report;
- produce each behavioural group's red on the base subject commit by running only that named test there, with a filtered command whose shape targets one test, such as `python3 -m unittest path.to.TestCase.test_name`, `pytest path::test_name` or `node --test --test-name-pattern '<name>'`; a run of the whole test file counts only when it executed exactly that one test. Record that command with the group and report the group through the [test evidence contract](test-evidence.md);
- when the default branch moved before landing, use the [two-parent landing route](ship.md#landing-after-the-default-branch-moved) and carry untouched test provenance unchanged;
- give every stateful command at least one test that starts from empty state (a fresh home, no planted config), and list each file the fixtures plant beside the production code that creates it. A planted file with no producer is missing behaviour, not test setup;
- give every stateful seam group's test a **second-rewrite variant**: a second pass through the same seam with an adjacent state (the same write repeated, a newer and an older record, or a replayed input), and assert after both passes what the first left and the order or retention limit the seam has. One write proves neither ordering nor retention, and a single-rewrite test can pass on the base while the defect stays;
- make every runbook or rebuild step it documents runnable from an empty state: no step may depend on state an earlier run left (an existing map key, item or file), and a command it documents is one it has checked would succeed there;
- after any rebase, recheck generated and ordered files it touched, such as a newest-first changelog entry, so its entry stays where the repository's order puts it;
- commit its work on the branch following repository commit rules (or a configured custom commit skill), and push nothing.

A **destructive** slice runs on the stronger implementer profile the approved
plan names for it. On Herdr the default is the planner's harness, model and
effort with mode `auto`, or mode `default` when the planner runs Pi, whose only
supported mode is `default`. Pass it as the attempt's `requested_profile`, with
the run's recorded `approve` evidence as `profile_authorization` ([profile proof](profile-proof.md)).
Its repairs keep that profile.

Gates, each run by you:

1. **Green**: the full suite and linters pass, with the baseline's skips and no new ones.
2. **Red check**: run each group's named test with its filtered command through the runtime's `receipt` command, which makes the throwaway checkout of the group's base subject commit itself ([receipts](test-evidence.md#independent-verification-receipts)). Each must fail for the intended reason: the behaviour under change, not an import error or missing fixture. A `bootstrap` group is the exception: its before receipt is classified `bootstrap-absence`, so its missing-surface import error is not a behavioural import error. A file-level failure is not red evidence: reject a run that executed more than the one named test, and reject a red produced by another test in the same file or by an intermediate commit. A group whose own test passes on the base is not behavioural; it is a **guard** only when the approved plan names it as protecting behaviour the change must keep, and such a guard passes on the base by design. Any other test that passes on the base proves nothing; send it back to the implementer with the evidence. Reject a behavioural stateful seam group whose test performs a single write: it cannot fail on an ordering or retention defect, so send it back for its second-rewrite variant before accepting the group. Remove the throwaway checkout afterwards.
3. **Real-artifact smoke**: when the plan's end-to-end command prepares and validates the shipped artifact (a payload, package, installer or image), run it on the real artifact after the first slice that produces one and after each later slice that changes it, not only after the final review. A failure is that slice's gate failure.

### Review

Read [review.md](review.md) and run its shared review-and-repair loop with
this delivery's immutable base SHA and approved brief/plan. Keep Mention
findings for the PR. Gate: no must-fix findings remain, the reviewer examined
the final result, and your green run follows the last commit.

Register that final review as an `acceptance` task with the `reviewer` role
(`purpose:"acceptance"` on its Orca packet) and seal it with `verify` against the
integration tree, passing structured checks for that commit. Findings produced by
an earlier review are `purpose:"findings"`: they inform the repair, they never
seal shipping.

### Local preview

Run this section only when the approved plan names a preview step. You run it,
not a role: roles work in the worktree, while the preview changes the user's own
installation, which no role brief owns.

1. Record the state the preview replaces, by path or command, before touching it.
2. Run the plan's activation command and capture its exit code and the state after it.
3. When the plan waits for the user, end your turn with the activation receipt and
   what to try: that turn end is the preview stop. Never leave the preview active
   past the user's report.
4. Restore the recorded state, and capture the state after the restore.

Gate: the state after the restore matches what the plan said it would, the
records name the exact commands and paths, and the ship stage starts only after
the restore.

### QA

Run when the user did not skip it. Read [qa.md](qa.md).

Record the chosen target as `approved.qa` when you `approve`, or with a later
`approve` before shipping. Register the QA role's work as an `acceptance` task
with role `qa` (`purpose:"acceptance"` on its Orca packet) and seal it against
the same integration tree; the reviewer's seal does not stand in for it.

Gate: QA's before-and-after evidence shows the change works in the real environment, the resources it created are gone, and any unrelated inventory change is recorded without attribution. A QA acceptance seal through `verify` or `orca-verify` also carries the fresh `qa-launch` cleanup receipt for that attempt, job and commit.

A QA result that contradicts the brief (the bug does not reproduce, the fix exposes a new problem) is a scope change: stop, present the evidence and options with a recommendation, and resume with the user's decision through build and review.

## Ticket graph

Read [scheduling.md](scheduling.md) for ticket ownership, human schedules,
conflicts, failures and partial runs. Its frontier requires verified integration,
not merely a native worker completion.

1. Use the integration workspace from setup; do not create a second integration
   branch. Create each ticket workspace from the current integration tip at dispatch.
2. The **frontier** is every ticket whose blockers are merged into the integration branch. Start one implementer role per frontier ticket, at most the brief's limit at once (default 3), each with the build brief above scoped to its ticket.
3. When a ticket's build gates pass, merge its branch into the integration branch and run the full suite there. A failure goes back to that ticket's implementer before the next merge.
4. Refill the frontier as tickets land.
5. After the last ticket: one review of the whole integration branch against the spec, with all must-fix findings fixed by a single implementer role, then the plan's preview step when it names one, then QA on the integration branch.

Gate: every ticket landed, the integration branch is green, the review has no must-fix finding, the preview's activation and restore receipts are recorded when the plan named one, and QA passed or was skipped. Record it with the stage's `checkpoint`, and close the run with the gated `complete` checkpoint once every task, native intent and continuation is resolved.
