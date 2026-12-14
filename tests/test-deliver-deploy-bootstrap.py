#!/usr/bin/env python3
"""Bootstrap tests for skills/deliver/scripts/deliver-deploy.py (module-scope import)."""
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

sys.dont_write_bytecode = True
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
REPO = Path(__file__).resolve().parents[1]
DEPLOY_SCRIPT = REPO / 'skills/deliver/scripts/deliver-deploy.py'


def load_deploy():
    loader = importlib.machinery.SourceFileLoader('deliver_deploy', str(DEPLOY_SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


deliver_deploy = load_deploy()

DOCKER_SHIM = '''#!/usr/bin/env python3
import json
import os
import sys
import time
from pathlib import Path

state_path = Path(os.environ['SHIM_STATE'])
log_path = Path(os.environ['SHIM_LOG'])
args = sys.argv[1:]
with log_path.open('a') as f:
    f.write(json.dumps(args) + '\\n')

state = json.loads(state_path.read_text()) if state_path.exists() else {
    'images': {}, 'image_configs': {}, 'containers': {}, 'restarts': {}, 'counter': 0}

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
        delay = float(os.environ.get('SHIM_BUILD_DELAY', '0'))
        if delay > 0:
            time.sleep(delay)
        repo_dir = Path(compose_file).parent
        head = (repo_dir / '.git/HEAD').read_text().strip()
        if head.startswith('ref: '):
            ref_file = repo_dir / '.git' / head[5:]
            rev = ref_file.read_text().strip() if ref_file.exists() else head
        else:
            rev = head
        same_cfg = {s.strip() for s in os.environ.get('SHIM_SAME_CONFIG_SERVICES', '').split(',') if s.strip()}
        services = [a for a in rest[1:] if not a.startswith('-')] or ['web', 'worker']
        for svc in services:
            tag = f'{project}-{svc}:latest'
            state['counter'] += 1
            state['images'][tag] = f'sha256:{rev[:12]}_{svc}_{state["counter"]}'
            state.setdefault('image_configs', {})[tag] = (
                f'samecfg:{svc}' if svc in same_cfg else f'cfg:{rev[:12]}_{svc}'
            )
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
    if sub == 'images':
        # Deliberately reflect stale existing containers to catch compose-images-only bugs.
        for svc in ('web', 'worker'):
            c = state['containers'].get(f'{project}:{svc}')
            if c:
                print(c['image'])
        sys.exit(0)
    if sub == 'run':
        if os.environ.get('SHIM_FAIL_RUN') == '1':
            print('Error: candidate cannot read /app/secret.txt as appuser', file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
    if sub == 'up':
        if '--no-build' not in rest or '--pull' not in rest:
            print('missing --no-build --pull never', file=sys.stderr)
            sys.exit(2)
        force_recreate = '--force-recreate' in rest
        services = [a for a in rest[1:] if not a.startswith('-') and a != 'never']
        for svc in services:
            tag = f'{project}-{svc}:latest'
            img = state['images'][tag]
            cfg_hash = state.get('image_configs', {}).get(tag, img)
            existing = state['containers'].get(f'{project}:{svc}')
            if existing and existing.get('config_hash') == cfg_hash and not force_recreate:
                # Match Docker Compose 5.8.1: skip recreation when image config digest matches.
                continue
            state['counter'] += 1
            cid = f'cid_{svc}_{state["counter"]}'
            state['containers'][f'{project}:{svc}'] = {
                'id': cid, 'image': img, 'config_hash': cfg_hash,
                'running': True, 'project': project, 'service': svc}
            state['restarts'][svc] = state['restarts'].get(svc, 0) + 1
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

PROBE_SCRIPT = '''#!/usr/bin/env python3
import os, sys
from pathlib import Path
flag = Path(os.environ['PROBE_FAIL_FLAG'])
if flag.exists():
    sys.exit(1)
sys.exit(0)
'''


class DeliverDeployBootstrapTests(unittest.TestCase):
    def git(self, cwd, *args):
        return subprocess.check_output(['git', '-C', str(cwd), *args], text=True).strip()

    def run_deploy(self, cmd, payload, env, *extra_args, ok=True):
        res = subprocess.run(
            [sys.executable, str(DEPLOY_SCRIPT), cmd, *extra_args],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', **env},
            check=False,
        )
        self.assertEqual(res.returncode == 0, ok, f'cmd={cmd} stdout={res.stdout} stderr={res.stderr}')
        return json.loads(res.stdout) if ok else res.stderr

    def setup_stack(self, root):
        repo = root / 'repo'
        origin = root / 'origin.git'
        state_home = root / 'xdg_state'
        docker_bin = root / 'bin/docker'
        probe_bin = root / 'bin/probe'
        shim_state = root / 'shim-state.json'
        shim_log = root / 'shim.log'
        probe_fail = root / 'probe.fail'
        (root / 'bin').mkdir(parents=True, exist_ok=True)
        docker_bin.write_text(DOCKER_SHIM)
        docker_bin.chmod(0o755)
        probe_bin.write_text(PROBE_SCRIPT)
        probe_bin.chmod(0o755)

        subprocess.run(['git', 'init', '--bare', '-b', 'main', '-q', str(origin)], check=True)
        repo.mkdir()
        self.git(repo, 'init', '-q', '-b', 'main')
        self.git(repo, 'config', 'user.name', 'Fixture')
        self.git(repo, 'config', 'user.email', 'fixture@example.invalid')
        self.git(repo, 'config', 'commit.gpgsign', 'false')
        (repo / 'compose.yaml').write_text('services:\n  web:\n    build: .\n  worker:\n    build: .\n')
        (repo / 'web').mkdir()
        (repo / 'web/app.py').write_text('v1\n')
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
            f'worker = ["{probe_bin}", "worker"]\n\n'
            f'[deploy.hosts.local.stacks.demo.pre_restart_check.web]\n'
            f'build_paths = ["web"]\n'
            f'path_map = {{ "web" = "/app" }}\n'
        )
        self.git(repo, 'add', '.')
        self.git(repo, 'commit', '-qm', 'init')
        self.git(repo, 'remote', 'add', 'origin', str(origin))
        self.git(repo, 'push', '-q', '-u', 'origin', 'main')
        c1 = self.git(repo, 'rev-parse', 'HEAD')

        env = {
            'XDG_STATE_HOME': str(state_home),
            'SHIM_STATE': str(shim_state),
            'SHIM_LOG': str(shim_log),
            'PROBE_FAIL_FLAG': str(probe_fail),
        }
        return repo, origin, state_home, shim_state, shim_log, probe_fail, c1, env

    def test_empty_state_lookup_aliases_and_override_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unreg = root / 'unreg'
            unreg.mkdir()
            self.git(unreg, 'init', '-q', '-b', 'main')
            env = {'XDG_STATE_HOME': str(root / 'xdg')}
            res = self.run_deploy('lookup', {'checkout': str(unreg)}, env)
            self.assertFalse(res['registered'])
            self.assertFalse((root / 'xdg').exists())

            repo, _, _, _, _, _, _, env2 = self.setup_stack(root)
            alias = root / 'repo-alias'
            alias.symlink_to(repo)
            looked = self.run_deploy('lookup', {'checkout': str(alias)}, env2)
            self.assertTrue(looked['registered'])
            self.assertEqual(Path(looked['checkout']), repo.resolve())

            # Alternate state_root and per-call overrides are refused.
            self.assertIn('state_root', self.run_deploy(
                'deploy', {'checkout': str(repo), 'state_root': str(root / 'alt')}, env2, ok=False))
            self.assertIn('override', self.run_deploy(
                'deploy', {'checkout': str(repo), 'required_services': ['worker']}, env2, ok=False))

            # Duplicate checkout alias or duplicate (host, project_name) in config fails closed.
            bad_cfg = root / 'bad-alias.toml'
            bad_cfg.write_text(
                (repo / 'docs/agents/delivery.toml').read_text()
                + '\n[deploy.hosts.local.stacks.other]\n'
                + f'checkout = "{alias}"\n'
                + 'compose_file = "compose.yaml"\n'
                + 'project_name = "other"\n'
                + 'required_services = ["web"]\n'
            )
            self.assertIn('alias', self.run_deploy(
                'lookup', {'checkout': str(repo), 'config_path': str(bad_cfg)}, env2, ok=False).lower())

            bad_proj = root / 'bad-proj.toml'
            other_dir = root / 'other-dir'
            other_dir.mkdir()
            bad_proj.write_text(
                (repo / 'docs/agents/delivery.toml').read_text()
                + '\n[deploy.hosts.local.stacks.other]\n'
                + f'checkout = "{other_dir}"\n'
                + 'compose_file = "compose.yaml"\n'
                + 'project_name = "demo"\n'
                + 'required_services = ["web"]\n'
            )
            self.assertIn('project_name', self.run_deploy(
                'lookup', {'checkout': str(repo), 'config_path': str(bad_proj)}, env2, ok=False).lower())

            # Conflicting config_path against repo delivery.toml fails closed.
            conflict_cfg = root / 'conflict.toml'
            conflict_cfg.write_text(
                f'[deploy.hosts.local.stacks.demo]\n'
                f'checkout = "{repo}"\n'
                f'compose_file = "compose.yaml"\n'
                f'project_name = "demo"\n'
                f'docker_bin = "{root / "bin/docker"}"\n'
                f'required_services = ["web"]\n'
            )
            self.assertIn('conflicts', self.run_deploy(
                'lookup', {'checkout': str(repo), 'config_path': str(conflict_cfg)}, env2, ok=False).lower())

            # Missing command or probe binary fails closed (external checkout config).
            ext_repo = root / 'ext-repo'
            ext_repo.mkdir()
            missing_probe = root / 'missing-probe.toml'
            missing_probe.write_text(
                f'[deploy.hosts.local.stacks.ext]\n'
                f'checkout = "{ext_repo}"\n'
                f'compose_file = "compose.yaml"\n'
                f'project_name = "ext"\n'
                f'docker_bin = "{root / "bin/docker"}"\n'
                f'required_services = ["web"]\n'
                f'[deploy.hosts.local.stacks.ext.probes]\n'
                f'web = ["{root / "bin/no-such-probe"}"]\n'
            )
            self.assertIn('executable', self.run_deploy(
                'lookup', {'checkout': str(ext_repo), 'config_path': str(missing_probe)}, env2, ok=False).lower())

    def test_concurrent_callers_reuse_with_one_restart_and_second_rewrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, state_home, shim_state, shim_log, _, c1, env = self.setup_stack(root)
            slow_env = {**env, 'SHIM_BUILD_DELAY': '0.35'}
            results = []
            errors = []

            def worker():
                res = subprocess.run(
                    [sys.executable, str(DEPLOY_SCRIPT), 'deploy'],
                    input=json.dumps({'checkout': str(repo), 'target_commit': c1, 'lock_timeout_s': 10}),
                    text=True, capture_output=True,
                    env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', **slow_env},
                    check=False,
                )
                if res.returncode != 0:
                    errors.append(res.stderr)
                else:
                    results.append(json.loads(res.stdout))

            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)
            self.assertEqual(errors, [])
            self.assertEqual(len(results), 2)
            reused_flags = sorted(r['reused'] for r in results)
            self.assertEqual(reused_flags, [False, True])
            self.assertEqual([r['restarted_services'] for r in results if r['reused']], [[]])

            shim = json.loads(shim_state.read_text())
            self.assertEqual(shim['restarts'], {'web': 1, 'worker': 1})

            receipt_path = state_home / 'flyingnobita-deliver/deploy/local__demo/receipt.json'
            self.assertEqual(stat.S_IMODE(receipt_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(receipt_path.parent.stat().st_mode), 0o700)
            receipt1 = json.loads(receipt_path.read_text())
            self.assertEqual(receipt1['actual_source'], c1)
            self.assertEqual(set(receipt1['services']), {'web', 'worker'})
            self.assertFalse((receipt_path.parent / 'intent.json').exists())

            # Busy lock with lock_timeout_s = 0 refuses immediately.
            lock_path = receipt_path.parent / 'lock'
            with lock_path.open('a+') as lf:
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    err = self.run_deploy(
                        'deploy', {'checkout': str(repo), 'target_commit': c1, 'lock_timeout_s': 0},
                        env, ok=False)
                    self.assertIn('lock', err.lower())
                finally:
                    fcntl.flock(lf, fcntl.LOCK_UN)

            # Second pass: pre-restart check failure aborts before touching running containers.
            (repo / 'web/app.py').write_text('v2\n')
            self.git(repo, 'add', 'web/app.py')
            self.git(repo, 'commit', '-qm', 'v2')
            c2 = self.git(repo, 'rev-parse', 'HEAD')
            self.assertIn('stopping before restart', self.run_deploy(
                'deploy', {'checkout': str(repo), 'target_commit': c2},
                {**env, 'SHIM_FAIL_RUN': '1'}, ok=False).lower())
            self.assertEqual(json.loads(shim_state.read_text())['restarts'], {'web': 1, 'worker': 1})
            self.assertEqual(json.loads(receipt_path.read_text())['actual_source'], c1)

            # Second successful deploy updates receipt.json cleanly (current state only).
            res2 = self.run_deploy('deploy', {'checkout': str(repo), 'target_commit': c2}, env)
            self.assertFalse(res2['reused'])
            receipt2 = json.loads(receipt_path.read_text())
            self.assertEqual(receipt2['actual_source'], c2)
            self.assertNotIn('history', receipt2)
            self.assertEqual(json.loads(shim_state.read_text())['restarts'], {'web': 2, 'worker': 2})

    def test_crash_recovery_and_worker_only_or_drifted_denials(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, state_home, shim_state, _, probe_fail, c1, env = self.setup_stack(root)
            probe_fail.write_text('fail\n')
            err = self.run_deploy('deploy', {'checkout': str(repo), 'target_commit': c1}, env, ok=False)
            self.assertIn('probe', err.lower())

            state_dir = state_home / 'flyingnobita-deliver/deploy/local__demo'
            intent_path = state_dir / 'intent.json'
            receipt_path = state_dir / 'receipt.json'
            self.assertTrue(intent_path.exists())
            self.assertFalse(receipt_path.exists())
            intent = json.loads(intent_path.read_text())
            self.assertEqual(intent['actual_source'], c1)
            self.assertEqual(set(intent['built_images']), {'web', 'worker'})

            # Recovery denial (c): failing probe keeps intent and writes no receipt.
            self.assertIn('probe', self.run_deploy(
                'deploy', {'checkout': str(repo)}, env, '--reconcile-only', ok=False).lower())
            self.assertFalse(receipt_path.exists())

            # Recovery denial (b): stopped/replaced container with mismatched image_id refuses.
            probe_fail.unlink()
            shim = json.loads(shim_state.read_text())
            saved_web = dict(shim['containers']['demo:web'])
            shim['containers']['demo:web']['image'] = 'sha256:foreign_image'
            shim_state.write_text(json.dumps(shim))
            self.assertIn('mismatch', self.run_deploy(
                'deploy', {'checkout': str(repo)}, env, '--reconcile-only', ok=False).lower())
            self.assertFalse(receipt_path.exists())

            # Restore matching container, then test denial (a): worker-only advanced HEAD refuses.
            shim['containers']['demo:web'] = saved_web
            shim_state.write_text(json.dumps(shim))
            (repo / 'worker.txt').write_text('c2\n')
            self.git(repo, 'add', 'worker.txt')
            self.git(repo, 'commit', '-qm', 'worker advance')
            self.assertIn('head', self.run_deploy(
                'deploy', {'checkout': str(repo)}, env, '--reconcile-only', ok=False).lower())
            self.assertFalse(receipt_path.exists())

            # Reset HEAD back to c1 -> reconcile succeeds and clears intent.json.
            self.git(repo, 'reset', '-q', '--hard', c1)
            rec = self.run_deploy('deploy', {'checkout': str(repo)}, env, '--reconcile-only')
            self.assertEqual(rec['status'], 'recovered')
            self.assertEqual(rec['restarted_services'], [])
            self.assertFalse(intent_path.exists())
            self.assertTrue(receipt_path.exists())
            self.assertEqual(json.loads(receipt_path.read_text())['actual_source'], c1)

    def test_publish_sync_pull_routes_through_lock_and_rejects_foreign_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, origin, state_home, _, _, _, c1, env = self.setup_stack(root)
            # Push a new commit c2 from a publisher clone while deploy checkout stays at c1.
            pub = root / 'pub'
            self.git(root, 'clone', '-q', str(origin), str(pub))
            self.git(pub, 'config', 'user.name', 'Pub')
            self.git(pub, 'config', 'user.email', 'pub@example.invalid')
            self.git(pub, 'config', 'commit.gpgsign', 'false')
            (pub / 'web/app.py').write_text('v2-published\n')
            self.git(pub, 'add', 'web/app.py')
            self.git(pub, 'commit', '-qm', 'publish v2')
            self.git(pub, 'push', '-q', 'origin', 'main')
            c2 = self.git(pub, 'rev-parse', 'HEAD')

            # Foreign commit from another repo is refused.
            other = root / 'other-repo'
            other.mkdir()
            self.git(other, 'init', '-q', '-b', 'main')
            self.git(other, 'config', 'user.name', 'Other')
            self.git(other, 'config', 'user.email', 'other@example.invalid')
            self.git(other, 'config', 'commit.gpgsign', 'false')
            (other / 'x.txt').write_text('x\n')
            self.git(other, 'add', 'x.txt')
            self.git(other, 'commit', '-qm', 'other')
            foreign_head = self.git(other, 'rev-parse', 'HEAD')
            self.assertIn('foreign', self.run_deploy(
                'deploy', {'checkout': str(repo), 'sync_pull': True, 'target_commit': foreign_head},
                env, ok=False).lower())
            self.assertEqual(self.git(repo, 'rev-parse', 'HEAD'), c1)

            # Registered publish route pulls c2 under lock and writes receipt for c2.
            res = self.run_deploy(
                'deploy', {'checkout': str(repo), 'sync_pull': True, 'target_commit': c2}, env)
            self.assertEqual(res['actual_source'], c2)
            self.assertEqual(self.git(repo, 'rev-parse', 'HEAD'), c2)
            receipt = json.loads((state_home / 'flyingnobita-deliver/deploy/local__demo/receipt.json').read_text())
            self.assertEqual(receipt['actual_source'], c2)

    def test_cross_repo_duplicate_project_and_alias_blocked_under_registry_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_a, _, state_home, shim_state, _, probe_fail, c1_a, env = self.setup_stack(root)
            # Second distinct checkout registering the same (host, project_name) under a different stack key.
            repo_b = root / 'arbitrary-checkout-b'
            repo_b.mkdir()
            self.git(repo_b, 'init', '-q', '-b', 'main')
            self.git(repo_b, 'config', 'user.name', 'Fixture')
            self.git(repo_b, 'config', 'user.email', 'fixture@example.invalid')
            self.git(repo_b, 'config', 'commit.gpgsign', 'false')
            (repo_b / 'compose.yaml').write_text('services:\n  web:\n    build: .\n')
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
            c1_b = self.git(repo_b, 'rev-parse', 'HEAD')

            # Concurrent race from empty state: at most one checkout registers (local, demo);
            # the conflicting checkout fails closed without acquiring a separate lock or restarting twice.
            slow_env = {**env, 'SHIM_BUILD_DELAY': '0.25'}
            outcomes = {}

            def run_one(name, checkout, rev):
                res = subprocess.run(
                    [sys.executable, str(DEPLOY_SCRIPT), 'deploy'],
                    input=json.dumps({'checkout': str(checkout), 'target_commit': rev, 'lock_timeout_s': 10}),
                    text=True, capture_output=True,
                    env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', **slow_env},
                    check=False,
                )
                outcomes[name] = (res.returncode, res.stdout, res.stderr)

            t_a = threading.Thread(target=run_one, args=('a', repo_a, c1_a))
            t_b = threading.Thread(target=run_one, args=('b', repo_b, c1_b))
            t_a.start()
            t_b.start()
            t_a.join(timeout=15)
            t_b.join(timeout=15)

            passed = [k for k, (rc, _, _) in outcomes.items() if rc == 0]
            failed = [k for k, (rc, _, _) in outcomes.items() if rc != 0]
            self.assertEqual(len(passed), 1, outcomes)
            self.assertEqual(len(failed), 1, outcomes)
            self.assertIn('project_name', outcomes[failed[0]][2].lower())

            # Sequential lookup/deploy from the losing repo is also refused; winner retry is idempotent.
            winner_repo, winner_rev = (repo_a, c1_a) if passed[0] == 'a' else (repo_b, c1_b)
            loser_repo, loser_rev = (repo_b, c1_b) if passed[0] == 'a' else (repo_a, c1_a)
            self.assertIn('project_name', self.run_deploy(
                'lookup', {'checkout': str(loser_repo)}, env, ok=False).lower())
            self.assertIn('project_name', self.run_deploy(
                'deploy', {'checkout': str(loser_repo), 'target_commit': loser_rev}, env, ok=False).lower())
            repeat = self.run_deploy(
                'deploy', {'checkout': str(winner_repo), 'target_commit': winner_rev}, env)
            self.assertTrue(repeat['reused'])
            self.assertEqual(json.loads(shim_state.read_text())['restarts']['web'], 1)

            # Interrupted rollout on winner preserves registration.json and prior receipt.json on failed recovery.
            (winner_repo / 'next.txt').write_text('v2\n')
            self.git(winner_repo, 'add', 'next.txt')
            self.git(winner_repo, 'commit', '-qm', 'v2')
            c2 = self.git(winner_repo, 'rev-parse', 'HEAD')
            probe_fail.write_text('fail\n')
            self.assertIn('probe', self.run_deploy(
                'deploy', {'checkout': str(winner_repo), 'target_commit': c2}, env, ok=False).lower())
            winner_stack = 'demo' if passed[0] == 'a' else 'beta'
            w_dir = state_home / f'flyingnobita-deliver/deploy/local__{winner_stack}'
            self.assertTrue((w_dir / 'registration.json').exists())
            self.assertEqual(stat.S_IMODE((w_dir / 'registration.json').stat().st_mode), 0o600)
            self.assertEqual(json.loads((w_dir / 'receipt.json').read_text())['actual_source'], winner_rev)
            probe_fail.unlink()
            self.assertEqual(self.run_deploy(
                'deploy', {'checkout': str(winner_repo)}, env, '--reconcile-only')['status'], 'recovered')

    def test_config_path_field_swap_refused_and_noncompose_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, _, _, _, _, c1, env = self.setup_stack(root)
            docker_bin = root / 'bin/docker'
            probe_bin = root / 'bin/probe'

            # Write repo config with explicit command + project_name + compose_file, then swap project_name in config_path.
            explicit_cmd = f'["{docker_bin}", "compose", "--file", "{repo / "compose.yaml"}", "--project-name", "demo"]'
            (repo / 'docs/agents/delivery.toml').write_text(
                f'[deploy.hosts.local.stacks.demo]\n'
                f'checkout = "{repo}"\n'
                f'compose_file = "compose.yaml"\n'
                f'project_name = "demo"\n'
                f'docker_bin = "{docker_bin}"\n'
                f'command = {explicit_cmd}\n'
                f'required_services = ["web", "worker"]\n'
                f'[deploy.hosts.local.stacks.demo.probes]\n'
                f'web = ["{probe_bin}", "web"]\n'
                f'worker = ["{probe_bin}", "worker"]\n'
            )
            swap_proj = root / 'swap-project.toml'
            swap_proj.write_text(
                f'[deploy.hosts.local.stacks.demo]\n'
                f'checkout = "{repo}"\n'
                f'compose_file = "compose.yaml"\n'
                f'project_name = "other"\n'
                f'docker_bin = "{docker_bin}"\n'
                f'command = {explicit_cmd}\n'
                f'required_services = ["web", "worker"]\n'
                f'[deploy.hosts.local.stacks.demo.probes]\n'
                f'web = ["{probe_bin}", "web"]\n'
                f'worker = ["{probe_bin}", "worker"]\n'
            )
            self.assertIn('conflicts', self.run_deploy(
                'lookup', {'checkout': str(repo), 'config_path': str(swap_proj)}, env, ok=False).lower())

            swap_probe = root / 'swap-probe.toml'
            swap_probe.write_text(
                f'[deploy.hosts.local.stacks.demo]\n'
                f'checkout = "{repo}"\n'
                f'compose_file = "compose.yaml"\n'
                f'project_name = "demo"\n'
                f'docker_bin = "{docker_bin}"\n'
                f'command = {explicit_cmd}\n'
                f'required_services = ["web", "worker"]\n'
                f'[deploy.hosts.local.stacks.demo.probes]\n'
                f'web = ["{probe_bin}", "alt"]\n'
                f'worker = ["{probe_bin}", "worker"]\n'
            )
            self.assertIn('conflicts', self.run_deploy(
                'lookup', {'checkout': str(repo), 'config_path': str(swap_probe)}, env, ok=False).lower())

            # Registered non-Compose checkout: lookup returns kind="non-compose", deploy refuses without creating state.
            non_compose = root / 'non-compose'
            non_compose.mkdir()
            self.git(non_compose, 'init', '-q', '-b', 'main')
            (non_compose / 'docs/agents').mkdir(parents=True)
            (non_compose / 'docs/agents/delivery.toml').write_text(
                f'[deploy.hosts.local.stacks.svc]\n'
                f'command = ["{probe_bin}"]\n'
                f'services = ["web"]\n'
            )
            nc_env = {'XDG_STATE_HOME': str(root / 'nc_xdg')}
            looked = self.run_deploy('lookup', {'checkout': str(non_compose)}, nc_env)
            self.assertTrue(looked['registered'])
            self.assertEqual(looked['kind'], 'non-compose')
            self.assertIn('compose', self.run_deploy(
                'deploy', {'checkout': str(non_compose)}, nc_env, ok=False).lower())
            self.assertFalse((root / 'nc_xdg').exists())

    def test_rollout_passes_force_recreate_when_oci_image_id_changes_with_same_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, state_home, shim_state, shim_log, _, c1, env = self.setup_stack(root)
            same_cfg_env = {**env, 'SHIM_SAME_CONFIG_SERVICES': 'worker'}

            first = self.run_deploy('deploy', {'checkout': str(repo), 'target_commit': c1}, same_cfg_env)
            self.assertFalse(first['reused'])
            worker_img_1 = first['services']['worker']['running_image_id']

            # Advance commit: web changes and worker rebuilds to a new OCI image ID with identical config digest.
            (repo / 'web/app.py').write_text('v2\n')
            self.git(repo, 'add', 'web/app.py')
            self.git(repo, 'commit', '-qm', 'web v2')
            c2 = self.git(repo, 'rev-parse', 'HEAD')

            second = self.run_deploy('deploy', {'checkout': str(repo), 'target_commit': c2}, same_cfg_env)
            self.assertFalse(second['reused'])
            worker_img_2 = second['services']['worker']['running_image_id']
            self.assertNotEqual(worker_img_2, worker_img_1)
            self.assertEqual(second['services']['worker']['built_image_id'], worker_img_2)
            self.assertEqual(json.loads(shim_state.read_text())['restarts'], {'web': 2, 'worker': 2})

            up_calls = [json.loads(line) for line in shim_log.read_text().splitlines()
                        if line and json.loads(line)[:2] == ['compose', '--file'] and 'up' in json.loads(line)]
            self.assertTrue(up_calls and all('--force-recreate' in call for call in up_calls), up_calls)

            # Second-rewrite / repeat call at c2 reuses live services with zero extra restarts.
            repeat = self.run_deploy('deploy', {'checkout': str(repo), 'target_commit': c2}, same_cfg_env)
            self.assertTrue(repeat['reused'])
            self.assertEqual(repeat['restarted_services'], [])
            self.assertEqual(json.loads(shim_state.read_text())['restarts'], {'web': 2, 'worker': 2})
            receipt = json.loads((state_home / 'flyingnobita-deliver/deploy/local__demo/receipt.json').read_text())
            self.assertEqual(receipt['actual_source'], c2)
            self.assertEqual(receipt['services']['worker']['running_image_id'], worker_img_2)

    def test_persisted_registry_isolates_unrelated_malformed_state_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, state_home, _, _, _, c1, env = self.setup_stack(root)
            self.run_deploy('deploy', {'checkout': str(repo), 'target_commit': c1}, env)

            deploy_dir = state_home / 'flyingnobita-deliver/deploy'
            # Unrelated subdir with malformed JSON, non-object JSON, wrong permissions, plus a valid unrelated entry.
            broken = deploy_dir / 'local__broken'
            broken.mkdir(mode=0o700)
            (broken / 'registration.json').write_text('{not-json')
            (broken / 'registration.json').chmod(0o600)

            non_obj = deploy_dir / 'local__nonobj'
            non_obj.mkdir(mode=0o700)
            (non_obj / 'registration.json').write_text('[]')
            (non_obj / 'registration.json').chmod(0o600)

            wrong_mode = deploy_dir / 'local__wrongmode'
            wrong_mode.mkdir(mode=0o755)
            wrong_mode.chmod(0o755)
            (wrong_mode / 'receipt.json').write_text('{}')
            (wrong_mode / 'receipt.json').chmod(0o644)

            valid_other = deploy_dir / 'local__validother'
            valid_other.mkdir(mode=0o700)
            valid_reg = {
                'schema': 1,
                'host': 'local',
                'stack': 'validother',
                'checkout': str(root / 'other-checkout'),
                'project_name': 'other-project',
            }
            (valid_other / 'registration.json').write_text(json.dumps(valid_reg))
            (valid_other / 'registration.json').chmod(0o600)

            # Independent stack local/demo still succeeds for lookup, reuse deploy, and verify_locked_state.
            self.assertTrue(self.run_deploy('lookup', {'checkout': str(repo)}, env)['registered'])
            self.assertTrue(self.run_deploy('deploy', {'checkout': str(repo), 'target_commit': c1}, env)['reused'])
            with mock.patch.dict(os.environ, env):
                entry = deliver_deploy.resolve_stack(str(repo))
                verified = deliver_deploy.verify_locked_state(entry)
            self.assertEqual(verified['receipt']['actual_source'], c1)

            # Corrupting local/demo's own state dir (permissions or non-object JSON) fails closed.
            own_reg = deploy_dir / 'local__demo/registration.json'
            own_reg.chmod(0o644)
            self.assertIn('0600', self.run_deploy('lookup', {'checkout': str(repo)}, env, ok=False).lower())
            own_reg.chmod(0o600)
            own_reg.write_text('[]')
            self.assertIn('json object', self.run_deploy('lookup', {'checkout': str(repo)}, env, ok=False).lower())

    def test_deploy_resolves_stack_once_before_registry_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _, _, _, _, _, c1, env = self.setup_stack(root)
            with mock.patch.dict(os.environ, env), \
                 mock.patch.object(deliver_deploy, 'resolve_stack', wraps=deliver_deploy.resolve_stack) as spy:
                res = deliver_deploy.deploy({'checkout': str(repo), 'target_commit': c1})
            self.assertEqual(res['actual_source'], c1)
            self.assertEqual(spy.call_count, 1, f'expected single resolve_stack call, got {spy.call_count}')


if __name__ == '__main__':
    unittest.main()
