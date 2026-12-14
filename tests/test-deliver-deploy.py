#!/usr/bin/env python3
"""Behavioral tests for configured live-deploy gates via deliver-runtime.py CLI."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
REPO = Path(__file__).resolve().parents[1]
RUNTIME = REPO / 'skills/deliver/scripts/deliver-runtime.py'
DEPLOY_CLI = REPO / 'skills/deliver/scripts/deliver-deploy.py'
PROFILES = {
    role: {'harness': 'codex', 'model': 'gpt-6.1-sol', 'effort': 'medium', 'mode': 'auto'}
    for role in ('planner', 'implementer', 'reviewer', 'qa')
}
HOST = {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'}

DOCKER_SHIM = '''#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

state_path = Path(os.environ['SHIM_STATE'])
args = sys.argv[1:]
state = json.loads(state_path.read_text()) if state_path.exists() else {
    'images': {}, 'containers': {}, 'counter': 0}

def save():
    state_path.write_text(json.dumps(state))

def parse_compose(argv):
    i = 1
    project = None
    compose_file = None
    while i < len(argv):
        if argv[i] == '--project-name':
            project = argv[i + 1]
            i += 2
        elif argv[i] in ('--file', '-f'):
            compose_file = argv[i + 1]
            i += 2
        else:
            break
    return project, compose_file, argv[i:]

if args and args[0] == 'compose':
    project, compose_file, rest = parse_compose(args)
    sub = rest[0] if rest else ''
    if sub == 'build':
        repo_dir = Path(compose_file).parent
        head = (repo_dir / '.git/HEAD').read_text().strip()
        if head.startswith('ref: '):
            ref_file = repo_dir / '.git' / head[5:]
            rev = ref_file.read_text().strip() if ref_file.exists() else head
        else:
            rev = head
        services = [a for a in rest[1:] if not a.startswith('-')] or ['web', 'worker']
        for svc in services:
            tag = f'{project}-{svc}:latest'
            state['counter'] += 1
            state['images'][tag] = f'sha256:{rev[:12]}_{svc}_{state["counter"]}'
        save()
        sys.exit(0)
    if sub == 'config' and '--format' in rest and 'json' in rest:
        print(json.dumps({
            'name': project,
            'services': {
                'web': {'image': f'{project}-web:latest'},
                'worker': {'image': f'{project}-worker:latest'},
            },
        }))
        sys.exit(0)
    if sub == 'run':
        sys.exit(0)
    if sub == 'up':
        services = [a for a in rest[1:] if not a.startswith('-') and a != 'never']
        for svc in services:
            tag = f'{project}-{svc}:latest'
            img = state['images'][tag]
            state['counter'] += 1
            cid = f'cid_{svc}_{state["counter"]}'
            state['containers'][f'{project}:{svc}'] = {
                'id': cid, 'image': img, 'running': True, 'project': project, 'service': svc}
        save()
        sys.exit(0)
    if sub == 'ps' and '-q' in rest:
        svc = rest[-1]
        c = state['containers'].get(f'{project}:{svc}')
        if c:
            print(c['id'])
        sys.exit(0)
elif args[:2] == ['image', 'inspect']:
    ref = args[-1]
    img = state['images'].get(ref)
    if not img:
        sys.exit(1)
    print(img)
    sys.exit(0)
elif args and args[0] == 'inspect':
    cid = args[-1]
    for c in state['containers'].values():
        if c['id'] == cid:
            print(json.dumps([{
                'Id': c['id'],
                'Image': c['image'],
                'State': {'Running': c['running']},
                'Config': {'Labels': {
                    'com.docker.compose.project': c['project'],
                    'com.docker.compose.service': c['service'],
                }},
            }]))
            sys.exit(0)
    sys.exit(1)
sys.exit(1)
'''


class DeployGateTests(unittest.TestCase):
    def git(self, cwd, *args):
        return subprocess.check_output(['git', '-C', str(cwd), *args], text=True).strip()

    def run_cli(self, script, command, payload, env=None, *extra):
        return subprocess.run(
            [sys.executable, str(script), command, *extra],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', **(env or {})},
            check=False,
        )

    def call_runtime(self, command, payload, env=None, ok=True, full=False):
        extra = ('--full',) if full else ()
        res = self.run_cli(RUNTIME, command, payload, env, *extra)
        self.assertEqual(res.returncode == 0, ok, f'{command} stderr={res.stderr} stdout={res.stdout}')
        return json.loads(res.stdout) if ok else res.stderr

    def setup_configured_repo(self, root):
        repo = root / 'repo'
        state_root = root / 'run_state'
        xdg_state = root / 'xdg_state'
        shim_state = root / 'shim-state.json'
        bin_dir = root / 'bin'
        bin_dir.mkdir(parents=True, exist_ok=True)
        docker_bin = bin_dir / 'docker'
        probe_bin = bin_dir / 'probe'
        docker_bin.write_text(DOCKER_SHIM)
        docker_bin.chmod(0o755)
        probe_bin.write_text('#!/bin/sh\nexit 0\n')
        probe_bin.chmod(0o755)

        repo.mkdir()
        self.git(repo, 'init', '-q', '-b', 'main')
        self.git(repo, 'config', 'user.name', 'Fixture')
        self.git(repo, 'config', 'user.email', 'fixture@example.invalid')
        self.git(repo, 'config', 'commit.gpgsign', 'false')
        (repo / 'compose.yaml').write_text('services:\n  web:\n    build: .\n  worker:\n    build: .\n')
        (repo / 'app.txt').write_text('v0\n')
        (repo / 'docs/agents').mkdir(parents=True)
        (repo / 'docs/agents/delivery.toml').write_text(
            f'[deploy.hosts.local.stacks.demo]\n'
            f'checkout = "{repo}"\n'
            f'compose_file = "compose.yaml"\n'
            f'project_name = "demo"\n'
            f'docker_bin = "{docker_bin}"\n'
            f'required_services = ["web", "worker"]\n\n'
            f'[deploy.hosts.local.stacks.demo.probes]\n'
            f'web = ["{probe_bin}", "web"]\n'
            f'worker = ["{probe_bin}", "worker"]\n'
        )
        self.git(repo, 'add', '.')
        self.git(repo, 'commit', '-qm', 'init')
        env = {'XDG_STATE_HOME': str(xdg_state), 'SHIM_STATE': str(shim_state)}
        return repo, state_root, xdg_state, shim_state, env

    def ship_branch_change(self, repo, state_root, branch_name, worktree_path, filename, content, issue, env):
        run_id = self.call_runtime('create', {
            'state_root': str(state_root), 'repo': str(repo), 'host': HOST,
            'profiles': PROFILES, 'base': 'main', 'branch': branch_name,
            'purpose': 'implement', 'approved': {'tickets': f'DLV-{issue}'},
            'completion_scope': 'live-deploy'}, env)['run_id']
        run = {'state_root': str(state_root), 'run_id': run_id}
        self.git(repo, 'branch', branch_name, 'main')
        self.git(repo, 'worktree', 'add', '-q', str(worktree_path), branch_name)
        (worktree_path / filename).write_text(content)
        self.git(worktree_path, 'add', filename)
        self.git(worktree_path, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                 '-c', 'commit.gpgsign=false', 'commit', '-qm', f'{filename}\n\nRefs #{issue}')
        head = self.git(worktree_path, 'rev-parse', 'HEAD')
        self.call_runtime('publication-check', {
            **run, 'head': head, 'pr_title': f'Ship {filename}',
            'pr_body': f'Refs #{issue}', 'merge_message': f'Ship {filename} (#{issue})\n\nRefs #{issue}',
            'issues': [issue]}, env)
        self.git(repo, 'checkout', '-q', 'main')
        self.git(repo, 'merge', '--squash', '-q', branch_name)
        self.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                 '-c', 'commit.gpgsign=false', 'commit', '-qm',
                 f'Ship {filename} (#{issue})\n\nRefs #{issue}')
        merged = self.git(repo, 'rev-parse', 'HEAD')
        self.call_runtime('approve', {
            **run, 'approved': {'tickets': f'DLV-{issue}', 'landing_ref': 'refs/heads/main'},
            'evidence': 'approved'}, env)
        self.call_runtime('checkpoint', {
            **run, 'stage': 'ship', 'host': HOST, 'evidence': 'shipped',
            'merged_commit': merged}, env)
        return run, merged

    def test_configured_deploy_verify_rejects_checkout_only_and_pinned_service_downgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, state_root, _, _, env = self.setup_configured_repo(root)
            run, merged = self.ship_branch_change(
                repo, state_root, 'deliver-1', root / 'w1', 'app.txt', 'v1\n', 82, env)
            approved = self.call_runtime('deploy-approve', {
                **run, 'commit': merged, 'evidence': 'deploy approved'}, env, full=True)
            # Unconfigured repo rejects batch_authorization.
            unconf_repo = root / 'unconf'
            unconf_repo.mkdir()
            self.git(unconf_repo, 'init', '-q', '-b', 'main')
            self.git(unconf_repo, 'config', 'user.name', 'Fixture')
            self.git(unconf_repo, 'config', 'user.email', 'fixture@example.invalid')
            self.git(unconf_repo, 'config', 'commit.gpgsign', 'false')
            (unconf_repo / 'f.txt').write_text('0\n')
            self.git(unconf_repo, 'add', '.')
            self.git(unconf_repo, 'commit', '-qm', 'init')
            u_run, u_merged = self.ship_branch_change(
                unconf_repo, root / 'unconf_state', 'deliver-u', root / 'wu', 'f.txt', '1\n', 99, env)
            self.assertIn('batch_authorization', self.call_runtime('deploy-approve', {
                **u_run, 'commit': u_merged, 'evidence': 'bad batch on unconfigured',
                'batch_authorization': {'actual_commit': u_merged, 'evidence': 'x'}},
                env, ok=False).lower())


            # Checkout-only check without a host receipt must fail for configured stacks.
            err = self.call_runtime('deploy-verify', {
                **run, 'commit': merged,
                'checks': [{'command': ['git', '-C', str(repo), 'rev-parse', 'HEAD'],
                            'exit_code': 0, 'commit': merged}],
                'evidence': 'checkout-only check'}, env, ok=False)
            self.assertIn('receipt', err.lower())
            # Pinned registration refuses caller service downgrades and unconfigured batch auth.
            self.assertEqual(approved['deploy']['approval']['required_services'], ['web', 'worker'])
            self.assertIn('required_services', self.call_runtime('deploy-verify', {
                **run, 'commit': merged, 'required_services': ['worker'],
                'checks': [{'command': ['true'], 'exit_code': 0, 'commit': merged}],
                'evidence': 'downgrade to worker only'}, env, ok=False))

    def test_live_freshness_and_post_verify_drift_rejected_at_tracker_close_and_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, state_root, xdg_state, shim_state, env = self.setup_configured_repo(root)
            run, merged = self.ship_branch_change(
                repo, state_root, 'deliver-2', root / 'w2', 'app.txt', 'v1\n', 82, env)
            self.call_runtime('deploy-approve', {
                **run, 'commit': merged, 'evidence': 'deploy approved'}, env)

            # Empty state: missing receipt refuses deploy-verify even with checkout-only check.
            self.assertIn('receipt', self.call_runtime('deploy-verify', {
                **run, 'commit': merged,
                'checks': [{'command': ['git', '-C', str(repo), 'rev-parse', 'HEAD'],
                            'exit_code': 0, 'commit': merged}],
                'evidence': 'no receipt yet'}, env, ok=False).lower())

            # Real deploy via deliver-deploy.py produces authoritative 0600 receipt.
            dep = self.run_cli(DEPLOY_CLI, 'deploy', {
                'checkout': str(repo), 'target_commit': merged}, env)
            self.assertEqual(dep.returncode, 0, dep.stderr)
            dep_out = json.loads(dep.stdout)

            # Foreign receipt path outside authoritative state dir is refused.
            fake = root / 'foreign-receipt.json'
            fake.write_text(Path(dep_out['receipt_path']).read_text())
            self.assertIn('authoritative', self.call_runtime('deploy-verify', {
                **run, 'commit': merged, 'evidence': 'foreign receipt',
                'receipt': {'path': str(fake), 'sha256': dep_out['receipt_sha256']}},
                env, ok=False).lower())

            # Valid deploy-verify succeeds and second pass is idempotent.
            verified = self.call_runtime('deploy-verify', {
                **run, 'commit': merged, 'evidence': 'live stack verified',
                'receipt': {'path': dep_out['receipt_path'], 'sha256': dep_out['receipt_sha256']}},
                env, full=True)
            self.assertEqual(verified['deploy']['status'], 'verified')
            self.assertEqual(self.call_runtime('deploy-verify', {
                **run, 'commit': merged, 'evidence': 'idempotent retry'}, env)['status'], 'verified')

            # Post-verify drift: replacing web container blocks tracker-close and complete.
            shim = json.loads(shim_state.read_text())
            saved_web = dict(shim['containers']['demo:web'])
            shim['containers']['demo:web']['image'] = 'sha256:drifted_web_image'
            shim_state.write_text(json.dumps(shim))
            self.assertIn('drift', self.call_runtime('tracker-close', {
                **run, 'issues': [82], 'evidence': 'close after drift'}, env, ok=False).lower())
            self.assertIn('drift', self.call_runtime('checkpoint', {
                **run, 'stage': 'complete', 'host': HOST, 'evidence': 'complete after drift'},
                env, ok=False).lower())

            # Restore live container, then test post-verify checkout HEAD advance drift.
            shim['containers']['demo:web'] = saved_web
            shim_state.write_text(json.dumps(shim))
            (repo / 'post-verify.txt').write_text('drift\n')
            self.git(repo, 'add', 'post-verify.txt')
            self.git(repo, 'commit', '-qm', 'post-verify advance')
            self.assertIn('head', self.call_runtime('tracker-close', {
                **run, 'issues': [82], 'evidence': 'close after head drift'}, env, ok=False).lower())
            self.assertIn('head', self.call_runtime('checkpoint', {
                **run, 'stage': 'complete', 'host': HOST, 'evidence': 'complete after head drift'},
                env, ok=False).lower())
            self.git(repo, 'reset', '-q', '--hard', merged)

            # Matching live state -> tracker-close and complete succeed.
            self.assertEqual(self.call_runtime('tracker-close', {
                **run, 'issues': [82], 'evidence': 'verified'}, env)['status'], 'authorized')
            self.assertEqual(self.call_runtime('tracker-close', {
                **run, 'issues': [82], 'evidence': 'read back',
                'read_back': 'DLV-67 (#82) closed'}, env)['status'], 'closed')
            self.assertEqual(self.call_runtime('checkpoint', {
                **run, 'stage': 'complete', 'host': HOST, 'evidence': 'done'},
                env, full=True)['stage'], 'complete')

    def test_batch_authorization_requires_ancestry_per_service_coverage_and_target_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, state_root, _, shim_state, env = self.setup_configured_repo(root)
            run1, c1 = self.ship_branch_change(
                repo, state_root, 'deliver-c1', root / 'w1', 'c1.txt', 'c1\n', 82, env)
            run2, c2 = self.ship_branch_change(
                repo, state_root, 'deliver-c2', root / 'w2', 'c2.txt', 'c2\n', 83, env)
            # Clean up worktree branches so target remains current on main.
            self.git(repo, 'worktree', 'remove', '--force', str(root / 'w1'))
            self.git(repo, 'branch', '-D', 'deliver-c1')
            self.git(repo, 'worktree', 'remove', '--force', str(root / 'w2'))
            self.git(repo, 'branch', '-D', 'deliver-c2')

            self.call_runtime('deploy-approve', {
                **run1, 'commit': c1, 'evidence': 'approve c1'}, env)
            # Before any receipt exists, Run 1 deploy-verify must refuse.
            self.assertIn('receipt', self.call_runtime('deploy-verify', {
                **run1, 'commit': c1,
                'checks': [{'command': ['c1-check'], 'exit_code': 0, 'commit': c1}],
                'evidence': 'no receipt'}, env, ok=False).lower())

            # Deploy C2 via deliver-deploy.py covering both web and worker at C2.
            dep = self.run_cli(DEPLOY_CLI, 'deploy', {
                'checkout': str(repo), 'target_commit': c2}, env)
            self.assertEqual(dep.returncode, 0, dep.stderr)

            # Denied (a): C1 is ancestor of C2, but Run 1 lacks batch_authorization for C2.
            self.assertIn('batch_authorization', self.call_runtime('deploy-verify', {
                **run1, 'commit': c1,
                'checks': [{'command': ['c1-check'], 'exit_code': 0, 'commit': c1}],
                'evidence': 'unapproved batch'}, env, ok=False).lower())

            # Denied (b): batch_authorization names a different commit than the receipt's actual_source.
            (repo / 'c3.txt').write_text('c3\n')
            self.git(repo, 'add', 'c3.txt')
            self.git(repo, 'commit', '-qm', 'c3')
            c3 = self.git(repo, 'rev-parse', 'HEAD')
            self.git(repo, 'reset', '-q', '--hard', c2)
            # Re-add c3 on main after testing mismatch if needed: first check unknown/mismatched actual_commit.
            self.assertIn('actual_commit', self.call_runtime('deploy-approve', {
                **run1, 'commit': c1, 'evidence': 'batch to c3',
                'batch_authorization': {'actual_commit': c3, 'evidence': 'not on main'}},
                env, ok=False).lower())

            # Authorize batching C1 -> C2 while keeping deploy.target.commit == c1.
            app1 = self.call_runtime('deploy-approve', {
                **run1, 'commit': c1, 'evidence': 'batch c1 into c2',
                'batch_authorization': {'actual_commit': c2, 'evidence': 'batch approved'}},
                env, full=True)
            self.assertEqual(app1['deploy']['target']['commit'], c1)

            # Denied (d): Run 1 fails its own C1 target check.
            self.assertIn('check', self.call_runtime('deploy-verify', {
                **run1, 'commit': c1,
                'checks': [{'command': ['c1-check'], 'exit_code': 1, 'commit': c1}],
                'evidence': 'red c1 check'}, env, ok=False).lower())

            # Denied (c): worker-only/partial live state where web is on a different image.
            shim = json.loads(shim_state.read_text())
            saved_web = dict(shim['containers']['demo:web'])
            shim['containers']['demo:web']['image'] = 'sha256:c0_stale_web'
            shim_state.write_text(json.dumps(shim))
            self.assertIn('drift', self.call_runtime('deploy-verify', {
                **run1, 'commit': c1,
                'checks': [{'command': ['c1-check'], 'exit_code': 0, 'commit': c1}],
                'evidence': 'stale web'}, env, ok=False).lower())
            shim['containers']['demo:web'] = saved_web
            shim_state.write_text(json.dumps(shim))

            # Allowed: Run 1 verifies with target=c1 preserved and actual_source=c2; Run 2 verifies at c2.
            ver1 = self.call_runtime('deploy-verify', {
                **run1, 'commit': c1,
                'checks': [{'command': ['c1-check'], 'exit_code': 0, 'commit': c1}],
                'evidence': 'c1 batched into c2'}, env, full=True)
            self.assertEqual(ver1['deploy']['target']['commit'], c1)
            self.assertEqual(ver1['deploy']['verification']['commit'], c1)
            self.assertEqual(ver1['deploy']['verification']['actual_source'], c2)

            self.call_runtime('deploy-approve', {
                **run2, 'commit': c2, 'evidence': 'approve c2'}, env)
            ver2 = self.call_runtime('deploy-verify', {
                **run2, 'commit': c2,
                'checks': [{'command': ['c2-check'], 'exit_code': 0, 'commit': c2}],
                'evidence': 'c2 verified'}, env, full=True)
            self.assertEqual(ver2['deploy']['target']['commit'], c2)
            self.assertEqual(ver2['deploy']['verification']['actual_source'], c2)

            # Second pass idempotent retry on Run 1 preserves target=c1 and actual_source=c2.
            retry1 = self.call_runtime('deploy-verify', {
                **run1, 'commit': c1,
                'checks': [{'command': ['c1-check'], 'exit_code': 0, 'commit': c1}],
                'evidence': 'retry c1'}, env, full=True)
            self.assertEqual(retry1['deploy']['target']['commit'], c1)
            self.assertEqual(retry1['deploy']['verification']['actual_source'], c2)

    def test_cross_repo_duplicate_project_blocked_in_deploy_approve_and_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_a, state_root, _, _, env = self.setup_configured_repo(root)
            run_a, merged_a = self.ship_branch_change(
                repo_a, state_root, 'deliver-a', root / 'wa', 'app.txt', 'v1\n', 82, env)
            self.call_runtime('deploy-approve', {
                **run_a, 'commit': merged_a, 'evidence': 'approve a'}, env)
            dep_a = self.run_cli(DEPLOY_CLI, 'deploy', {
                'checkout': str(repo_a), 'target_commit': merged_a}, env)
            self.assertEqual(dep_a.returncode, 0, dep_a.stderr)
            self.assertEqual(self.call_runtime('deploy-verify', {
                **run_a, 'commit': merged_a, 'evidence': 'verify a'}, env)['status'], 'verified')

            # Distinct repo_b claiming the same (host="local", project_name="demo") under stack="beta".
            repo_b = root / 'repo-b'
            repo_b.mkdir()
            self.git(repo_b, 'init', '-q', '-b', 'main')
            self.git(repo_b, 'config', 'user.name', 'Fixture')
            self.git(repo_b, 'config', 'user.email', 'fixture@example.invalid')
            self.git(repo_b, 'config', 'commit.gpgsign', 'false')
            (repo_b / 'compose.yaml').write_text('services:\n  web:\n    build: .\n')
            (repo_b / 'app.txt').write_text('b0\n')
            (repo_b / 'docs/agents').mkdir(parents=True)
            (repo_b / 'docs/agents/delivery.toml').write_text(
                f'[deploy.hosts.local.stacks.beta]\n'
                f'checkout = "{repo_b}"\n'
                f'compose_file = "compose.yaml"\n'
                f'project_name = "demo"\n'
                f'docker_bin = "{root / "bin/docker"}"\n'
                f'required_services = ["web"]\n'
                f'[deploy.hosts.local.stacks.beta.probes]\n'
                f'web = ["{root / "bin/probe"}", "web"]\n'
            )
            self.git(repo_b, 'add', '.')
            self.git(repo_b, 'commit', '-qm', 'init b')
            run_b, merged_b = self.ship_branch_change(
                repo_b, state_root, 'deliver-b', root / 'wb', 'app.txt', 'b1\n', 83, env)
            err = self.call_runtime('deploy-approve', {
                **run_b, 'commit': merged_b, 'evidence': 'approve b'}, env, ok=False)
            self.assertIn('project_name', err.lower())
            # Repeat deploy-verify on repo_a stays verified with zero self-conflict.
            self.assertEqual(self.call_runtime('deploy-verify', {
                **run_a, 'commit': merged_a, 'evidence': 'retry a'}, env)['status'], 'verified')

    def test_closure_revalidates_recorded_probes_without_reexecuting_live_probes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, state_root, _, _, env = self.setup_configured_repo(root)
            probe_log = root / 'probe-invocations.log'
            probe_bin = root / 'bin/probe'
            probe_bin.write_text(
                f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{probe_log}"\nexit 0\n'
            )
            probe_bin.chmod(0o755)
            run, merged = self.ship_branch_change(
                repo, state_root, 'deliver-probes', root / 'wp', 'app.txt', 'v1\n', 85, env)
            self.call_runtime('deploy-approve', {
                **run, 'commit': merged, 'evidence': 'approve'}, env)
            dep = self.run_cli(DEPLOY_CLI, 'deploy', {
                'checkout': str(repo), 'target_commit': merged}, env)
            self.assertEqual(dep.returncode, 0, dep.stderr)
            self.assertEqual(probe_log.read_text().splitlines(), ['web', 'worker'])

            # Denied: closure rejects failed recorded probes in receipt.json without re-running probe_bin.
            receipt_path = Path(env['XDG_STATE_HOME']) / 'flyingnobita-deliver/deploy/local__demo/receipt.json'
            saved_receipt = receipt_path.read_text()
            tampered = json.loads(saved_receipt)
            tampered['services']['web']['probes'][0]['exit_code'] = 1
            receipt_path.write_text(json.dumps(tampered))
            receipt_path.chmod(0o600)
            self.assertIn('drifted', self.call_runtime('deploy-verify', {
                **run, 'commit': merged, 'evidence': 'tampered probe'}, env, ok=False).lower())
            self.assertEqual(probe_log.read_text().splitlines(), ['web', 'worker'])
            receipt_path.write_text(saved_receipt)
            receipt_path.chmod(0o600)

            # Closure gates re-check recorded probes + live container/image IDs without re-running probe_bin.
            self.assertEqual(self.call_runtime('deploy-verify', {
                **run, 'commit': merged, 'evidence': 'verify'}, env)['status'], 'verified')
            self.call_runtime('tracker-close', {
                **run, 'issues': [85], 'evidence': 'closing'}, env)
            self.call_runtime('tracker-close', {
                **run, 'issues': [85], 'evidence': 'read back', 'read_back': '#85 closed'}, env)
            completed = self.call_runtime('checkpoint', {
                **run, 'stage': 'complete', 'host': HOST, 'evidence': 'done'}, env, full=True)
            self.assertEqual(completed['stage'], 'complete')
            self.assertEqual(probe_log.read_text().splitlines(), ['web', 'worker'])


if __name__ == '__main__':
    unittest.main()
