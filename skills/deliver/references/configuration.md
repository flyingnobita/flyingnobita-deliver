# Delivery configuration

Read at setup and resume. Project configuration is optional:
`docs/agents/delivery.toml`. Resolve each setting as explicit run override,
project value, then adapter default. Record the effective settings in the brief
and run. Configuration never grants publishing, merging or permission authority.

```toml
[delivery]
max_workers = 3
human_schedule = "normal" # normal | front-load | back-load
landing = "standard"      # standard | leave | pr
commit_skill = ""         # optional custom commit skill (defaults to repository commit rules)

[hosts.orca]
worktree_setup = "run"    # run | skip | inherit

[hosts.orca.roles.planner]
harness = "codex"
# model and effort optional: inherit Orca's configured defaults when omitted

[hosts.orca.roles.implementer]
harness = "codex"

[hosts.orca.roles.reviewer]
harness = "claude"

[hosts.orca.roles.qa]
harness = "codex"
```

The example shows the file's shape; its harnesses are not defaults. Herdr role
tables use the same shape under `[hosts.herdr.roles.<role>]` and take
`harness`, `model`, `effort` and `mode`. Orca's installed defaults are in
[orca-profiles.toml](orca-profiles.toml) and Herdr's in
[herdr-profiles.toml](herdr-profiles.toml).

## Keys

- `[delivery]`
  - `max_workers`: positive integer, excluding booleans.
  - `human_schedule`: order of user-only steps, such as adding a CI secret. See
    [scheduling.md](scheduling.md).
    - `normal`: start ready agent work; notify whenever human work is ready.
    - `front-load`: put human work first while independent agent work proceeds.
    - `back-load`: finish independent agent work first, then notify once.
  - `landing`: how the run ends.
    - `standard`: use the existing direct/upstream ship rules and approval
      gates.
    - `leave`: finish verification and report the committed branch; preserve
      its workspace and artifacts. No push, PR or merge.
    - `pr`: prepare/open a PR using the same publication approval rules as
      `standard`, but never merge it. Retain the workspace for review
      follow-ups.
  - `commit_skill`: optional custom commit skill name. When omitted or empty,
    workers follow repository commit rules with safe built-in defaults.

### Host settings

- **Orca:** `[hosts.orca.roles.<role>]` uses `harness`, optional `model` and
  `effort`. Roles are planner, implementer, reviewer and qa. No orchestrator
  replacement. The adapter uses the implementer for repairs.
  Runtime-owned launch permissions are inspected, never silently changed.
  `[hosts.orca]` `worktree_setup` is `run`, `skip` or `inherit`, passed as
  `--setup` to `worktree create`.
- **Herdr:** `[hosts.herdr.roles.<role>]` uses required `harness` plus optional
  `model`, `effort` and `mode`. Roles are planner, implementer, reviewer and qa;
  `[delivery]` and `[hosts]` are not role names. Fields merge over the matching
  [Herdr default](herdr-profiles.toml) field by field. A file that has only
  legacy top-level `[planner]`, `[implementer]`, `[reviewer]` and `[qa]` tables
  and no `[hosts.herdr.roles.*]` still reads them the same way, but warns that
  the layout is outdated and points to `deliver-setup` (or
  `flyingnobita-deliver-setup`) to move them. Harnesses are `claude`, `codex`, `agy`, `pi`,
  `omp` and `opencode`; the adapter holds each one's supported roles, mode values
  and verified flags. Herdr's defaults and native validation remain in its
  adapter. Pass resolved `max_workers` as `concurrency` to `create`.
- **Paseo:** existing live profile IDs remain authoritative. `[delivery]`
  controls scheduling and landing; do not rewrite live profiles or reinterpret
  Orca/Herdr settings as Paseo permissions.

### Coordinated host deployments

Projects with host-coordinated Compose stacks declare them under
`[deploy.hosts.<host>.stacks.<stack>]` in `docs/agents/delivery.toml` (distinct
from `[hosts.herdr.roles.*]` and `[hosts.orca.roles.*]`), or in the host-side
registry (`$XDG_CONFIG_HOME/flyingnobita-deliver/deploy.toml` /
`DELIVER_DEPLOY_CONFIG`):

- `checkout`: canonical checkout path on the host (defaults to the repo root when
  declared inside `docs/agents/delivery.toml`; required in an external host
  registry).
- `compose_file` and `project_name`: Compose file path and `--project-name`.
  Coordinated `deliver-deploy.py deploy` currently supports Compose stacks
  only (`compose_file` and `project_name` are required for `deploy`); `lookup`
  returns `kind: "compose"` when `compose_file` is present and
  `kind: "non-compose"` when omitted, while `non-compose` and unconfigured
  checkouts keep existing behavior.
- `required_services` (or `services`): non-empty list of unique service names
  that must all be built, running, and probed for the revision.
- `command`: optional explicit command argv (defaults to `docker compose --file
  ... --project-name ...`); optional `docker_bin` overrides the `docker` binary.
- `probes.<service>`: per-service live probe argv (`command = [...]` or inline
  list). Every required service needs a probe for `deliver-deploy.py deploy`.
- `pre_restart_check.<service>`: optional effective-user candidate input check
  (`build_paths`, `path_map`, `read_paths`, `entrypoint`) run against the last
  verified deployed revision via `docker compose run --rm --no-deps --entrypoint
  sh <service>` before touching running containers.

`deliver-deploy.py` and `deliver-runtime.py` resolve this config and the common
state root (`$XDG_STATE_HOME/flyingnobita-deliver/deploy/<host>__<stack>`,
fallback `~/.local/state/...`) identically, reject checkout aliases and
duplicate `(host, project_name)` entries across both in-memory configs and
current-state host registrations under `registry.lock`, enforce full-field
consistency across `config_path` / host config / repo config collisions, refuse
alternate state-root or per-call overrides, and fail closed if a registered
command or probe binary is missing or unexecutable. Repos without `[deploy]`
remain unconfigured and keep exact-target `deploy-verify`.

### Changing a Herdr harness

When changing a role's `harness`, set a compatible `model`, `effort` and `mode`
together in that role's table. Omitted fields inherit their previous layers,
even when they belong to a different harness. For example, changing only
`harness = "codex"` over a Pi default retains Pi's model and `mode = "default"`,
which Codex profile validation rejects. Use `deliver-setup` to select and
validate the complete profile before a delivery.

Orca replaces the whole role table instead; Paseo uses its saved profiles.

## Validation

- A shared policy value must have the type and enum above.
- An `effort` requires a supported explicit `model`.
- Report unknown settings before launch, never drop them silently. Preserve
  them when editing an existing file.
- Validate launches and keep requested and effective values.

## Base branch

The default base is the remote default branch. A different base needs explicit
run approval and is recorded with its resolved SHA; legacy `base_branch` is not
automatically a new delivery's base or merge target.

## Resume

At resume use the saved concurrency and policy, reconciling any requested
change before dispatch. Do not silently change an in-flight run from edited
project defaults. When a legacy `orchestration.toml` exists, read
[migration.md](migration.md) before launching new work.
