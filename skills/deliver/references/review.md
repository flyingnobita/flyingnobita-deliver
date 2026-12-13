# Review and repair

Shared by the delivery pipeline and standalone `deliver-review` (or
`flyingnobita-deliver-review`).
Keep the fixed-point SHA immutable through every iteration. The review result
is findings plus evidence; worker completion is not a clean-review verdict.

1. Start a read-only reviewer with `code-review` (or `mattpocock-code-review`), the fixed point,
   approved brief/plan and source spec. Preserve its Standards and Spec axes.
   Ask it to save the findings outside disposable worktrees and identify the
   reviewed HEAD. The reviewer never edits code, commits or starts repairs.
   On Orca, include this reference and the selected adapter in the reviewer
   brief. Before spawning Standards/Spec workers, the reviewer loads the full
   version-matched Orca orchestration guide (via `ORCA skills get orchestration --full`
   or `orca-orchestration`). Each axis receives a
   complete Task contract and the selected profile before its first launch.
   Compile each structured axis packet with `deliver-runtime orca-task` from
   [the Orca contract](orca-contract.md); preserve packet/spec and durable report
   evidence in the review artifact before releasing any child worker.
   Correct a live brief with a Dispatch follow-up; changing the brief or a
   timeout is not proof the worker exited. Apply the guide's lifecycle and
   output-preservation rules to nested workers too, and record every attempt
   and cleanup result, including failures, in the review artifact.
   A claim that something renders, compiles, parses or starts names the
   command the reviewer ran to observe it, run on the unmodified source; a
   claim with no such command is unverified and stays out of the verdict.
   When the change adds or alters a browser/Web/DOM/JS/CSS API, resolve the
   project's actual browser and build targets from repository config
   (`build.target`, browserslist, `tsconfig.json`, the bundler target or the
   framework default), then compare each new API with its minimum supported
   version. Record the resolved target range, the API's minimum version and
   whether the call sits on a normal or a guarded path. MDN
   browser-compat-data is the minimum-version source; for example
   `URL.canParse` needs Safari 17.0, so Safari 16.4 in the target range makes
   an unguarded normal-path call must-fix.
2. Read its evidence and classify findings:
   - **Must-fix:** a documented standard violation or missing, unrequested or
     wrong spec behavior; also an unsupported browser API on a normal
     execution path with no verified runtime guard, fallback or polyfill for
     the resolved target range, even when modern local browsers, Node, jsdom
     or TypeScript pass.
   - **Mention:** judgement-call smells, unless a small repair is inside the plan.
   A finding changing scope returns to the user before edits.
   Each role report's [result block](pipeline.md#result-block) carries at most
   five status lines of 120 characters, then its evidence paths; a block pasted
   with logs, longer than that, or a status line whose evidence path does not
   open is a must-fix finding.
3. Dispatch all must-fix findings to the implementer as a follow-up. When the
   concurrency limit is reached, close the finished gate task first: verify it,
   or abandon it with `evidence` and the user's recorded decision, because an
   unverified task still holds its worker slot and this attempt is refused with
   `concurrency limit reached`. Use TDD at
   the confirmed seams following repository commit rules (or a configured custom commit skill). Reuse the agent when the
   adapter can prove its identity and settings; otherwise start a new one with
   the saved context. The orchestrator owns this dispatch, not the reviewer.
   Give the implementer an adjacent-case checklist for the repaired public
   contract: managed/unmanaged paths, arbitrary directory names, repeat calls,
   concurrency and interruption. Assign each applicable case an owner and
   command; mark irrelevant cases with a reason. Test the user-visible result,
   such as executing prepared task shims, rather than only checking their files.
   A repair to rollback, cleanup, pruning or recovery also gets an invariant
   test that live state (the active and previous versions, their pins and
   integrity records) survives every failure window. The reviewer re-checks
   every deletion path on each round, not only the repaired one.
4. Independently rerun the full suite, linters and red check after repairs.
   Return to the reviewer for focused verification and a whole-diff Spec check
   from the original fixed point, catching regressions introduced by repairs.
   Include the applicable adjacent-case results, especially any branch widened
   by the repair. A narrower successful fixture does not close a broader finding.
   Repeat until no must-fix finding remains. Repeated inability to resolve the
   same finding is a blocker to report, not grounds to mark it clean.
5. Save the review file, iteration results, final HEAD, remaining Mention
   findings and independent commands/results in the run before cleanup.

Done when the last committed result has a green independent run, every
must-fix finding is verified resolved, and the reviewer examined that result.
For standalone review, red checks apply to new/changed repair tests against the
pre-repair commit; existing tests are not retroactively required to fail there.
