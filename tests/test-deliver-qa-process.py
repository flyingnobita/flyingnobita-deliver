#!/usr/bin/env python3
"""The owned foreground child and the shipped QA driver preflight/launch boundary."""
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

sys.dont_write_bytecode = True
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / 'skills/deliver/scripts/deliver-qa-process.py'
RUNTIME = ROOT / 'skills/deliver/scripts/deliver-runtime.py'
RUNTIME_TESTS = ROOT / 'tests/test-deliver-runtime.py'
DRIVER = '''#!/usr/bin/env python3
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
scratch = Path(os.environ['DELIVER_QA_SCRATCH'])
report = Path(os.environ['DELIVER_QA_REPORT'])
probe = scratch / 'probe'
probe.write_text('probe')
probe.unlink()
if '--sleep' in args:
    time.sleep(30)
if '--slow' in args:
    time.sleep(1.0)
if '--no-report' in args:
    raise SystemExit(0)
if '--bad-json' in args:
    report.write_text('not json')
    raise SystemExit(0)
keys = sorted(key for key in os.environ
              if key.startswith('DELIVER_QA_') or key.startswith('QA_'))
body = {'argv': args, 'env_keys': keys,
        'embedded_python_sources': ['def broken(:'] if '--embedded-error' in args else [],
        'owned': [], 'unrelated_changes': []}
if '--doctor-argv' in args:
    body['argv'] = args + ['extra']
if '--hide-env' in args:
    body['env_keys'] = [key for key in keys if key != 'QA_TOKEN']
if '--leak' in args:
    probe.write_text('left behind')
if '--owned' in args:
    owned = scratch / 'owned'
    owned.write_text('owned')
    if '--owned-kept' not in args:
        owned.unlink()
    body['owned'].append({'name': 'probe-file', 'path': str(owned),
                          'cleaned': not owned.exists()})
if '--attributed' in args:
    body['unrelated_changes'].append({'path': str(scratch / 'native'), 'attributed': True})
elif '--unrelated' in args:
    body['unrelated_changes'].append({'path': '/tmp/unrelated-native', 'attributed': False})
if '--no-live-report' in args:
    raise SystemExit(0)
if '--bad-live-json' in args:
    report.write_text('not json')
    raise SystemExit(0)
report.write_text(json.dumps(body))
'''


def load(path, name):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


process = load(HELPER, 'deliver_qa_process')
runtime_tests = load(RUNTIME_TESTS, 'runtime_tests')


class OwnedChildTests(unittest.TestCase):
    def child(self, root, source):
        path = root / ('child-' + uuid.uuid4().hex + '.py')
        path.write_text(source)
        return path

    def test_foreground_release_probe_exits_without_signaling(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = 'qa-' + uuid.uuid4().hex
            child = self.child(root, 'import sys\ndata = sys.stdin.read()\n'
                                     'raise SystemExit(0 if data == "" else 2)\n')
            release = root / 'release'
            timer = threading.Timer(0.15, release.touch)
            timer.start()
            try:
                result = process.run_owned_foreground([sys.executable, str(child)], marker,
                                                      timeout_s=10, release_file=str(release),
                                                      env={'PATH': os.environ['PATH']})
            finally:
                timer.cancel()
            # The wrapper holds the child until the release file appears, then closes stdin.
            self.assertGreaterEqual(result['elapsed_s'], 0.1)
            self.assertEqual(result['action'], 'released')
            self.assertEqual(result['returncode'], 0)
            self.assertFalse(result['signal_sent'])
            self.assertTrue(result['reaped'])
            self.assertIn('--qa-marker=' + marker, result['argv'])

    def test_foreground_timeout_rechecks_identity_before_signal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child = self.child(root, 'import time\ntime.sleep(30)\n')
            result = process.run_owned_foreground([sys.executable, str(child)],
                                                  'qa-' + uuid.uuid4().hex, timeout_s=0.3,
                                                  env={'PATH': os.environ['PATH']})
            self.assertEqual(result['action'], 'signaled')
            self.assertEqual(result['signal'], 'SIGTERM')
            self.assertTrue(result['signal_sent'])
            self.assertTrue(result['identity_verified'])
            self.assertTrue(all(result['identity'].values()))
            self.assertTrue(result['reaped'])
            self.assertEqual(result['returncode'], -15)
            self.assertLess(result['elapsed_s'], 5)

    def test_altered_identity_refuses_signal_without_touching_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child = self.child(root, 'import time\ntime.sleep(0.4)\n')
            real = process.read_process
            reads = []

            def altered(pid):
                live = dict(real(pid))
                reads.append(live)
                if len(reads) > 1:
                    live.update(boot_id='another-boot', uid=live['uid'] + 1,
                                ruid=live['ruid'] + 1, start_id='0',
                                args=[arg for arg in live['args']
                                      if not arg.startswith('--qa-marker=')])
                return live

            process.read_process = altered
            try:
                result = process.run_owned_foreground([sys.executable, str(child)],
                                                      'qa-' + uuid.uuid4().hex, timeout_s=0.1,
                                                      env={'PATH': os.environ['PATH']})
            finally:
                process.read_process = real
            # Every altered identity field refuses the signal and the real child exits alone.
            self.assertGreaterEqual(len(reads), 2)
            self.assertEqual(result['action'], 'refused')
            self.assertFalse(result['signal_sent'])
            self.assertFalse(result['identity_verified'])
            self.assertTrue(result['reaped'])
            self.assertEqual(result['returncode'], 0)


class QaLaunchTests(unittest.TestCase):
    call = runtime_tests.RuntimeTests.call
    git = runtime_tests.RuntimeTests.git
    setup_run = runtime_tests.RuntimeTests.setup_run
    stage_task = runtime_tests.RuntimeTests.stage_task
    attempt_task = runtime_tests.RuntimeTests.attempt_task
    trust_attempt = runtime_tests.RuntimeTests.trust_attempt
    record_worktree_trust = runtime_tests.RuntimeTests.record_worktree_trust

    def write_driver(self, root, name='driver.py', text=None):
        path = root / name
        path.write_text(DRIVER if text is None else text)
        path.chmod(0o700)
        return path

    def preflight(self, driver, args, ok=True, **extra):
        return self.call('qa-preflight', {'driver': str(driver), 'preflight_args': args,
                                          'timeout_s': 10, **extra}, ok=ok)

    def launch(self, payload, driver, preflight, live, ok=True, **extra):
        return self.call('qa-launch', {**payload, 'driver': str(driver),
                                       'preflight_args': preflight, 'live_args': live,
                                       'owner_prefix': 'qaDLV43', 'timeout_s': 20, **extra},
                         ok=ok)

    def test_qa_preflight_and_guarded_launch_block_invalid_drivers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            driver = self.write_driver(root)
            broken = self.write_driver(root, 'broken.sh',
                                       '#!/usr/bin/env bash\nif true; then\n  echo broken\n')
            valid = self.preflight(driver, ['--preflight'], required_env=['QA_TOKEN'],
                                   env={'QA_TOKEN': 'secret-value-qa'})
            self.assertEqual(valid['argv'], ['--preflight'])
            self.assertEqual(valid['required_env'], ['QA_TOKEN'])
            self.assertEqual(valid['driver'], str(driver.resolve()))
            self.assertRegex(valid['driver_sha256'], r'^[0-9a-f]{64}$')
            self.assertTrue(valid['scratch_empty'])
            self.assertNotIn('secret-value-qa', json.dumps(valid))
            cases = [
                ({'driver': str(broken), 'preflight_args': ['--preflight']}, 'shell syntax'),
                ({'driver': str(driver), 'preflight_args': ['--preflight', '--embedded-error']},
                 'embedded Python syntax'),
                ({'driver': str(driver), 'preflight_args': ['--preflight'],
                  'required_env': ['QA_TOKEN'], 'env': {}}, 'required environment missing'),
                ({'driver': str(driver), 'preflight_args': ['--preflight', '--hide-env'],
                  'required_env': ['QA_TOKEN'], 'env': {'QA_TOKEN': 'secret'}},
                 'env round trip failed'),
                ({'driver': str(driver), 'preflight_args': ['--preflight', '--doctor-argv']},
                 'argv round trip'),
                ({'driver': str(driver), 'preflight_args': ['--preflight', '--leak']},
                 'left scratch behind'),
                ({'driver': str(driver), 'preflight_args': ['--preflight', '--sleep'],
                  'timeout_s': 0.5}, 'timed out'),
                ({'driver': str(driver), 'preflight_args': ['--preflight', '--bad-json']}, 'not JSON'),
                ({'driver': str(driver), 'preflight_args': ['--preflight', '--no-report']},
                 'did not write its report'),
            ]
            for payload, message in cases:
                with self.subTest(message=message):
                    self.assertIn(message, self.call('qa-preflight', payload, ok=False))
            payload = self.stage_task(root, repo, run, 'qa-live', pane='w2:p1',
                                      purpose='acceptance', role='qa')
            self.assertIn('distinct', self.launch(payload, driver, ['--preflight'],
                                                  ['--preflight'], ok=False))
            # A cached preflight would let this through: the driver is edited after it passed.
            edited = self.write_driver(root, 'edited.py')
            self.preflight(edited, ['--preflight'])
            edited.write_text(DRIVER.replace('args = sys.argv[1:]', 'args = sys.argv[1]'))
            self.assertIn('preflight blocked launch',
                          self.launch(payload, edited, ['--preflight'], ['--live'], ok=False))
            blocked = self.call('show', payload)['tasks']['qa-live']['attempts'][-1]
            self.assertFalse(blocked['qa_cleanup_receipts'][-1]['launched'])
            self.assertEqual(blocked['latest_qa_replay_id'],
                             blocked['qa_cleanup_receipts'][-1]['replay_id'])
            self.assertIn('timed out', self.launch(payload, driver, ['--preflight', '--sleep'],
                                                   ['--live'], timeout_s=0.5, ok=False))
            self.assertIn('not JSON', self.launch(payload, driver, ['--preflight', '--bad-json'],
                                                  ['--live'], ok=False))
            self.assertIn('no live report', self.launch(
                payload, driver, ['--preflight'], ['--live', '--no-live-report'], ok=False))
            self.assertIn('not JSON', self.launch(
                payload, driver, ['--preflight'], ['--live', '--bad-live-json'], ok=False))
            receipt = self.launch(payload, driver, ['--preflight'],
                                  ['--live', '--owned', '--unrelated'],
                                  required_env=['QA_TOKEN'], env={'QA_TOKEN': 'secret-value-qa'},
                                  expected_owned=['child', 'scratch', 'probe-file'])
            attempt = self.call('show', payload)['tasks']['qa-live']['attempts'][-1]
            self.assertEqual(receipt['commit'], attempt['base'])
            self.assertEqual(receipt['harness_failures'], [])
            self.assertEqual(receipt['replay_id'], attempt['latest_qa_replay_id'])
            self.assertTrue(receipt['launch']['launched'])
            self.assertTrue(receipt['launch']['reaped'])
            self.assertFalse(receipt['launch']['signal_sent'])
            self.assertIs(receipt['owned_resources']['child']['cleaned'], True)
            self.assertIs(receipt['owned_resources']['scratch']['cleaned'], True)
            self.assertIs(receipt['owned_resources']['probe-file']['cleaned'], True)
            self.assertEqual(receipt['unrelated_changes'][0]['path'], '/tmp/unrelated-native')
            self.assertTrue(receipt['scratch_absent'])
            self.assertNotIn('secret-value-qa', (Path(run['state_root']) / run['run_id']
                                                 / 'run.json').read_text())
            self.assertNotIn('secret-value-qa', Path(receipt['path']).read_text())
            # The run stays mutable while the live launch runs: no writer lock spans it.
            request = root / 'launch.json'
            request.write_text(json.dumps({**payload, 'driver': str(driver),
                                           'preflight_args': ['--preflight'],
                                           'live_args': ['--live', '--slow'],
                                           'owner_prefix': 'qaDLV43', 'timeout_s': 20}))
            handle = request.open()
            slow = subprocess.Popen([sys.executable, str(RUNTIME), 'qa-launch'], stdin=handle,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                    env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
            try:
                time.sleep(0.5)
                self.call('show', payload)
                slow.wait(timeout=60)
                output, error = slow.stdout.read(), slow.stderr.read()
            finally:
                handle.close()
                slow.stdout.close()
                slow.stderr.close()
                if slow.poll() is None:
                    slow.kill()
            self.assertEqual(slow.returncode, 0, error)
            self.assertEqual(json.loads(output)['launch']['action'], 'released')


if __name__ == '__main__':
    unittest.main()
