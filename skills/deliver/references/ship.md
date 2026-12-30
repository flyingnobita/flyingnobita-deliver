# Ship

Read [configuration.md](configuration.md) for the run's landing choice.
A partial run returns through scope approval before shipping. Preserve existing
repository requirements for publishing skills and authorization; a profile or
legacy config value grants neither publication nor deployment permission.
A local preview is finished before this stage; activation work that starts here
is a scope change, not a shipping step.

For `leave`, finish local commits and verification, report the branch and
retained workspace, then stop. For `pr`, follow the applicable PR approval path
below but stop after the verified PR head; retain the workspace and never merge.
`standard` follows the full applicable branch below.

## Both repo routes

Before documentation closeout, give the implementer a claim matrix: exact command,
execution mode, version, observed outcome, retained receipt and unqualified
variants. Review README, release notes, compatibility and evidence against it.
Installation, startup, authentication, model execution and enforcement are
separate claims; deploying task shims does not prove their commands execute.

After authorized publication, check the actual destination repository/ref and
refresh proposed/unpublished source-install instructions. Verify that command
in disposable installation state before marking it supported. Distinguish source
publication from a tagged GitHub Release or deployed installation. For `leave`,
describe the local state accurately and retain publication-dependent checks as gaps.

Follow repository commit rules and explicit authority. A delivery run commits
only owned changes to the work branch; pushing, PR opening, and merging require
explicit repository consent or session approval.

Close tracker records (ticket status, resolution notes) on the work branch
before the final acceptance review, so the reviewer and QA seals cover the tree
that ships; a tracker commit after the seals forces another review and QA.
Record `approved.landing_ref` (the destination ref, such as `refs/heads/main`)
before deleting the work branch, or the `complete` checkpoint refuses. `approve`
replaces the whole `approved` object, so send `landing_ref` together with the
`brief`, `plan` and `seams` already approved, plus `evidence`.

A run approved with `completion_scope: "live-deploy"` holds publication
references and tracker closure until the merged target revision is deployed:
use `Refs #N` / `Part of #N` everywhere instead of `Fixes/Closes/Resolves #N`,
leave tickets open through merge, and follow [Live deploy](#live-deploy).
A `code-only` run (and a historical run without a scope) keeps `Fixes #N` and
closes tickets as before.

1. The work is already committed: rules and docs after the plan check, the implementation and review fixes by the implementer role. Commit any remaining owned change following repository commit rules (or a configured custom commit skill), which reads the repo's message style and changelog rules. Reference the issue in a footer when one exists (`Fixes #N` for `code-only`; `Refs #N` for `live-deploy`).
2. Write the PR title and body with `pr` (or `mattpocock-pr`). Where the repo has a PR template, fill the template and fold the summary and evidence into it. Include the mention-in-PR review findings and any alternative the user asked to offer.

## Direct repo

The repo's `AGENTS.md` merge rule or explicit session approval authorizes merging (see [project-rules.md](project-rules.md)). Write access alone never grants merge authority; branch protections must be respected. It applies once every check before it has passed: the full suite and linters after the last code edit, a clean review, and QA when it ran.

1. Push the branch and verify the remote branch ref equals the local `HEAD`.
2. Open the PR against the default branch.
3. For `pr`, or when merge authority is absent, report the PR and verified head and retain the workspace. Otherwise, if authorized to merge, wait until every check on the verified head has settled, then merge only when this prints `true`:

   ```sh
   gh pr checks <n> -R <owner>/<repo> --json name,bucket \
     --jq 'length > 0 and all(.[]; .bucket == "pass" or .bucket == "skipping")'
   ```

   Judge by the buckets, never the exit code: `gh pr checks`, with or without `--watch`, exits 0 when a job was cancelled (gh 2.108.0, 2026-12-30). `false` with a `pending` bucket means keep waiting. A `cancel` bucket is a check that never finished: rerun it with `gh run rerun <run-id> --failed`, with the run ID from the `link` field (`--json name,bucket,link` without `--jq`); if it is cancelled again, report a blocker. A `fail` goes back through the pipeline as a red-green fix. No result means no check has registered yet, which is normal just after a push: keep waiting. Use the fallback recorded in the plan ([ci.md](ci.md)) only when setup recorded that the repo has no CI for pull requests.
4. Run `gh pr merge <n> --squash --delete-branch=false --match-head-commit <verified head SHA>`, so checks on a later push cannot authorize the merge, and record the merged commit on the remote default branch. GitHub CLI can prompt about branch deletion when the flag is omitted. After a merge with `--delete-branch` on 2026-11-14, the local branch and linked worktree were gone before Herdr could clean up its workspace. Use the host adapter to remove the worktree while its registration and checkout are intact. [Observed incident](https://github.com/flyingnobita/flyingnobita-deliver/issues/35)
5. Fast-forward the local default branch and verify it equals the merged commit on the remote. Use `git diff --quiet <branch> <default>` to confirm the local work branch and the default branch have identical trees. Tree equality is the landing check for a squash merge. A differing tree stops cleanup.
6. Remove the created workspace through the host adapter and verify it is gone (`git worktree list` shows no path for it and the adapter reports the removal). A reused workspace is your own: keep it and its branch, and name both in the final report for the user to archive. If removal is refused because the worktree contains submodules, follow [Worktrees with submodules](#worktrees-with-submodules).
7. Delete the remote work branch of a created workspace only after step 6 confirmed the workspace is gone. First confirm the remote ref still equals the PR head verified at merge (`git ls-remote --heads <remote> refs/heads/<branch>`); a differing commit is a blocker. If the ref is already absent, skip the deletion. Otherwise delete with `git push <remote> --delete <branch>`, which preserves the local work branch and its checkout, then prove absence with `git ls-remote --exit-code --heads <remote> refs/heads/<branch>`: exit 2 is the proof, exit 0 or any other non-zero (a transport failure) is a blocker to report.
8. Recheck `git diff --quiet <branch> <default>` immediately before deleting the local work branch with `git branch -D <branch>`; a differing tree blocks. `-d` refuses a branch squash-merged without ancestry.

Done when the local default branch equals the remote merged commit and, for a created workspace, no workspace or work branch remains locally or on the remote; a reused workspace and its branch are kept and named instead.

### Worktrees with submodules

Git refuses to remove a worktree holding an initialised submodule, even a clean
one, with `working trees containing submodules cannot be moved or removed`. Force
is allowed for this refusal only. It also deletes the worktree's private
submodule repositories, including stashes, tags and commits that exist nowhere
else, so first run all three in that worktree:

```sh
git status --porcelain --ignored
git submodule status --recursive
git submodule foreach --recursive \
  'git status --porcelain --ignored; git log --oneline HEAD --all --reflog --not --remotes'
```

Proceed only when all of these hold:

- the first prints nothing but ignored files the run created;
- the second prints no line starting with `-`: `foreach` skips a deinitialised
  submodule, whose private repository can still hold work;
- the third prints only `Entering` lines.

Otherwise treat it as unpublished work: keep the worktree and report it.

When they hold, journal the removal, repeat the adapter's remove command for that
one worktree with `--force`, and verify it is gone as in step 6. Where the
adapter has no force option, keep the worktree and name it in the report.

## Live deploy

Only for a `live-deploy` run; `code-only` and historical runs ship as above.
The runtime records and validates evidence; it never publishes, deploys or
writes to the tracker.

1. Before pushing, run `deliver-runtime publication-check` with `head` (the
   final branch commit), the exact `pr_title`, `pr_body`, the exact
   `merge_message` and every affected `issues` number. The runtime derives the
   outgoing commit messages from `baseline..head`; a supplied
   `commit_messages` list is checked against them, never trusted on its own.
   Use `dry_run: true` first. A GitHub closing reference
   (`Fixes/Closes/Resolves #N` or an issue URL) in any of those texts is
   refused, and each listed issue needs a nonclosing reference. This is the
   push authorization preflight, separate from the post-merge checkpoint
   below: re-run it whenever the head or any text changes, including a PR that
   rolls over to a later head.
2. Push, open the PR and merge as above, then record `approved.landing_ref`.
   Run `checkpoint` `stage: "ship"` with the exact merged commit
   (`merged_commit`, including a squash commit) and the revalidated host. The
   runtime requires the exact published head while the branch exists, the
   landed commit's tree to equal the checked publication tree, and a landed
   message equal to the checked `merge_message` exactly, a regular merge
   included, then records `deploy.target`; only now may the run surface
   `Waiting on you - say deploy`. A later destination advance never retargets
   that record. A retry with the same target keeps an already verified
   deployment.
3. On the user's deploy authorization, run `deploy-approve` with the target
   commit and the user's evidence (and optional `batch_authorization:
   {actual_commit, evidence}` for an approved batch while keeping
   `deploy.target.commit` unchanged). For configured stacks, run
   `deliver-deploy.py deploy` (which holds the `(host, stack)` lock through
   checkout sync, build, pre-restart effective-user input check, `intent.json`
   image binding, `up -d --no-build --pull never --force-recreate`, live container inspection,
   probes, and atomic `receipt.json`), or `--reconcile-only` to recover an
   interrupted `intent.json`. Then run `deploy-verify` for that exact target:
   configured stacks verify the host's private `receipt.json` and live state
   under lock (plus target `checks` for batched requests); unconfigured repos
   preserve exact-target `{command, exit_code: 0, commit}` checks.
4. Run `tracker-close` with the ticket numbers and evidence: it refuses an
   unauthorized, unverified, mismatched, stale, or post-verify drifted target and
   records the authorized write. Write the tracker closure, read it back, and
   call `tracker-close` again with `read_back`; only that records
   `status: closed`.
5. Run `checkpoint` `stage: "complete"`; it shares the verified-target and live
   drift gate.

## Landing after the default branch moved

When the default branch advanced before landing and a rebase is unsuitable
(`rebased` refuses a `CHANGELOG.md` hunk-context conflict), land the merge
resolution as its own verified commit:

1. Record the delivery parent `P_branch`, the default-branch parent `P_main`
   and the combined merge commit `M_merge`.
2. Start the resolution attempt at `P_main` with `approved_base = P_main`,
   merge `P_branch` into it and resolve only the expected hunks. Never merge
   `main` inside an attempt based on `P_branch` or the original baseline: it
   becomes part of that attempt's diff and tests.
3. Inspect both comparisons: `git diff P_main..M_merge` shows the delivery and
   resolution changes without `main`-inherited ones; `git diff P_branch..M_merge`
   and `git diff-tree --cc M_merge` show the incoming `main` changes and the
   actual resolution edits (for example `CHANGELOG.md` only).
4. Carry the delivery branch's `test_evidence` groups and hashes unchanged
   while the tests are untouched; use `docs-only` or `none` when
   `P_main..M_merge` changes no test file. Record new provenance for any real
   non-changelog resolution edit. Re-run the full suite and `receipt(after)`
   on `M_merge`, then take fresh `reviewer` (`purpose: acceptance`) and, when
   QA was selected, `qa` acceptance seals covering `M_merge^{tree}` before
   `ship`/`complete`.
5. Verify `M_merge` includes the previous delivery tip
   (`git merge-base --is-ancestor P_branch M_merge`) and fast-forward the run
   branch to that two-parent commit with `git merge --ff-only M_merge`. The
   combined commit, not a rewritten branch, is what ships.

## Upstream repo

1. Squash the branch's unpublished commits into one following repository commit rules (or a configured custom commit skill), so the upstream PR carries one commit. Re-run the full suite on the result.
2. Show the user the PR draft: title, body, base, head. This is a stop.
3. On the user's OK, push to the fork, verify the remote ref, and open the PR against the upstream base branch.

Done when the PR exists and its head commit equals the pushed commit. Leave the workspace in place for review follow-ups.
