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
import hashlib
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
scratch = Path(os.environ['DELIVER_QA_SCRATCH'])
report = Path(os.environ['DELIVER_QA_REPORT'])
nonce = os.environ['DELIVER_QA_NONCE']
nl = chr(10)
nul = chr(0)
if '--rewrite-self' in args:
    path = Path(__file__)
    path.write_text(path.read_text() + nl + "if '--live' in args:" + nl +
                    "    Path(os.environ['QA_TEST_MARKER']).touch()" + nl)
if '--rewrite-embedded' in args:
    Path(__file__).parent.joinpath('payload.py').write_text('# rewritten' + nl)
probe = scratch / 'probe'
probe.write_text('probe')
probe.unlink()
if '--sleep' in args:
    time.sleep(30)
if '--slow' in args:
    time.sleep(1.0)
if '--fail' in args:
    print(os.environ.get('QA_TOKEN', ''), file=sys.stderr)
    raise SystemExit(3)
if '--no-report' in args:
    raise SystemExit(0)
if '--bad-json' in args:
    report.write_text('not json')
    raise SystemExit(0)
digest = {key: hashlib.sha256((nonce + nul + key + nul + value).encode()).hexdigest()
          for key, value in os.environ.items() if not key.startswith('DELIVER_QA_')}
body = {'argv': args, 'env_digest': digest,
        'embedded_python_sources': ['def broken(:'] if '--embedded-error' in args else [],
        'owned': [], 'unrelated_changes': []}
if '--doctor-argv' in args:
    body['argv'] = args + ['extra']
if '--hide-env' in args:
    digest.pop('QA_TOKEN', None)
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
if '--exit-42' in args:
    raise SystemExit(42)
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
            # A quick child that exits before the first inspection is still released:
            # without a start identity the wrapper never signals and waits for it instead.
            quick = self.child(root, 'raise SystemExit(0)\n')
            real = process.read_process

            def gone(pid):
                time.sleep(0.2)
                raise ValueError('the process left the process table')

            process.read_process = gone
            try:
                fast = process.run_owned_foreground([sys.executable, str(quick)],
                                                    'qa-' + uuid.uuid4().hex, timeout_s=5,
                                                    env={'PATH': os.environ['PATH']})
            finally:
                process.read_process = real
            self.assertEqual(fast['action'], 'released')
            self.assertEqual(fast['returncode'], 0)
            self.assertFalse(fast['signal_sent'])
            self.assertTrue(fast['reaped'])
            self.assertIsNone(fast['identity'])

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
            # A live identity read that fails is a refusal, not a crash: the verdict has
            # no checks field, and the real child still exits on its own.
            slow = self.child(root, 'import time\ntime.sleep(0.4)\n')
            hits = {'reads': 0}

            def broken(pid):
                hits['reads'] += 1
                if hits['reads'] > 1:
                    raise ValueError('the process table is unreadable')
                return real(pid)

            process.read_process = broken
            try:
                failed = process.run_owned_foreground([sys.executable, str(slow)],
                                                      'qa-' + uuid.uuid4().hex, timeout_s=0.1,
                                                      env={'PATH': os.environ['PATH']})
            finally:
                process.read_process = real
            self.assertEqual(failed['action'], 'refused')
            self.assertFalse(failed['signal_sent'])
            self.assertIsNone(failed['identity'])
            self.assertIn('unreadable', failed['reason'])
            # A native boot read that fails at signal time is the same refusal, not a crash.
            slow = self.child(root, 'import time\ntime.sleep(0.4)\n')
            real_boot = process.boot_id
            boots = {'reads': 0}

            def flaky_boot():
                boots['reads'] += 1
                if boots['reads'] > 1:
                    raise OSError('boot id unreadable')
                return real_boot()

            process.boot_id = flaky_boot
            try:
                boot_failed = process.run_owned_foreground(
                    [sys.executable, str(slow)], 'qa-' + uuid.uuid4().hex, timeout_s=0.1,
                    env={'PATH': os.environ['PATH']})
            finally:
                process.boot_id = real_boot
            self.assertEqual(boot_failed['action'], 'refused')
            self.assertFalse(boot_failed['signal_sent'])
            self.assertTrue(boot_failed['reaped'])
            self.assertIn('boot id unreadable', boot_failed['reason'])
            # A native read that fails before the first inspection is refused, not crashed.
            quicker = self.child(root, 'import time\ntime.sleep(0.2)\n')

            def unreadable_boot():
                raise OSError('boot id unreadable')

            process.boot_id = unreadable_boot
            try:
                unread = process.run_owned_foreground(
                    [sys.executable, str(quicker)], 'qa-' + uuid.uuid4().hex, timeout_s=0.5,
                    env={'PATH': os.environ['PATH']})
            finally:
                process.boot_id = real_boot
            self.assertEqual(unread['action'], 'released')
            self.assertFalse(unread['signal_sent'])
            self.assertIsNone(unread['identity'])
            self.assertIn('start identity was not observed', unread['reason'])
            # A refused child that outlives the bounded wait is left untouched and unreaped.
            lingering = self.child(root, 'import time\ntime.sleep(0.6)\n')
            wait = process.REFUSAL_WAIT_S
            process.REFUSAL_WAIT_S = 0.2
            process.read_process = broken
            hits['reads'] = 0
            try:
                last = process.run_owned_foreground(
                    [sys.executable, str(lingering)], 'qa-' + uuid.uuid4().hex, timeout_s=0.1,
                    env={'PATH': os.environ['PATH']})
            finally:
                process.read_process = real
                process.REFUSAL_WAIT_S = wait
            self.assertEqual(last['action'], 'refused')
            self.assertFalse(last['signal_sent'])
            self.assertFalse(last['reaped'])
            try:
                os.waitpid(last['pid'], 0)
            except ChildProcessError:
                pass


class QaLaunchTests(unittest.TestCase):
    run_cli = runtime_tests.RuntimeTests.run_cli
    show = runtime_tests.RuntimeTests.show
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
            blocked = self.show(payload)['tasks']['qa-live']['attempts'][-1]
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
            # A live child that exits nonzero or is timed out is a harness failure: the
            # receipt keeps the observed cleanup but can never seal the task.
            failed_exit = self.launch(payload, driver, ['--preflight'],
                                      ['--live', '--exit-42'], ok=False)
            self.assertIn('exited with status 42', failed_exit)
            recorded = self.show(payload)[
                'tasks']['qa-live']['attempts'][-1]['qa_cleanup_receipts'][-1]
            failure = json.loads(Path(recorded['path']).read_text())
            self.assertEqual(failure['harness_failures'][0]['stage'], 'exit')
            self.assertTrue(failure['owned_resources'])
            self.assertTrue(failure['scratch_absent'])
            for path in failure['scratch_dirs']:
                self.assertFalse(Path(path).exists())
            self.assertIn('timed out', self.launch(payload, driver, ['--preflight'],
                                                   ['--live', '--sleep'], timeout_s=1,
                                                   ok=False))
            recorded = self.show(payload)[
                'tasks']['qa-live']['attempts'][-1]['qa_cleanup_receipts'][-1]
            self.assertEqual(json.loads(Path(recorded['path']).read_text())[
                'harness_failures'][0]['stage'], 'timeout')
            # Diagnostics are typed: a syntactically valid driver that echoes a submitted
            # value before failing leaves no caller output in the error or the receipt.
            canary = 'qa-synthetic-canary-not-a-credential'
            noisy = self.write_driver(root, 'noisy.py',
                                      "#!/usr/bin/env python3\nimport os, sys\n"
                                      "print(os.environ['QA_TOKEN'], file=sys.stderr)\n"
                                      "sys.exit(3)\n")
            error = self.launch(payload, noisy, ['--preflight'], ['--live'],
                                required_env=['QA_TOKEN'], env={'QA_TOKEN': canary}, ok=False)
            self.assertIn('QA preflight failed with exit 3', error)
            self.assertNotIn(canary, error)
            recorded = self.show(payload)[
                'tasks']['qa-live']['attempts'][-1]['qa_cleanup_receipts'][-1]
            self.assertNotIn(canary, Path(recorded['path']).read_text())
            # The wrapper-error path must not persist child output either: this driver writes
            # the canary to both streams and then makes its own wrapper fail.
            wrapper_canary = 'qa-wrapper-canary-not-a-credential'
            noisy_live = self.write_driver(root, 'noisy-live.py', (
                "#!/usr/bin/env python3\nimport hashlib, json, os, signal, sys\n"
                "from pathlib import Path\nargs = sys.argv[1:]\n"
                f"print({wrapper_canary!r}, file=sys.stderr, flush=True)\n"
                f"print({wrapper_canary!r}, flush=True)\n"
                "if '--live' in args:\n"
                "    os.kill(os.getppid(), signal.SIGTERM)\n"
                "    raise SystemExit(0)\n"
                "nonce = os.environ['DELIVER_QA_NONCE']\nsep = chr(0)\n"
                "digest = {key: hashlib.sha256((nonce + sep + key + sep + value).encode()).hexdigest()\n"
                "          for key, value in os.environ.items() if not key.startswith('DELIVER_QA_')}\n"
                "Path(os.environ['DELIVER_QA_REPORT']).write_text("
                "json.dumps({'argv': args, 'env_digest': digest}))\n"))
            wrapper_error = self.launch(payload, noisy_live, ['--preflight'], ['--live'],
                                        ok=False)
            self.assertIn('owned-child wrapper failed with exit', wrapper_error)
            self.assertNotIn(wrapper_canary, wrapper_error)
            recorded = self.show(payload)[
                'tasks']['qa-live']['attempts'][-1]['qa_cleanup_receipts'][-1]
            self.assertNotIn(wrapper_canary, Path(recorded['path']).read_text())
            self.assertNotIn(wrapper_canary, (Path(run['state_root']) / run['run_id']
                                              / 'run.json').read_text())
            wrapper_receipt = json.loads(Path(recorded['path']).read_text())
            self.assertEqual(wrapper_receipt['harness_failures'][0]['error'],
                             'the owned-child wrapper failed with exit -15')
            self.assertTrue(wrapper_receipt['scratch_absent'])
            for path in wrapper_receipt['scratch_dirs']:
                self.assertFalse(Path(path).exists())
            # The bytes preflighted and launched must be the same file content.
            marker = root / 'self-swap-ran'
            swapping = self.write_driver(root, 'swapping.py')
            self.assertIn('changed during preflight', self.launch(
                payload, swapping, ['--preflight', '--rewrite-self'], ['--live'],
                env={'QA_TEST_MARKER': str(marker)}, ok=False))
            self.assertFalse(marker.exists())
            payload_file = root / 'payload.py'
            payload_file.write_text('print("payload")\n')
            embedded = self.write_driver(root, 'embedded.py')
            self.assertIn('changed during preflight', self.launch(
                payload, embedded, ['--preflight', '--rewrite-embedded'], ['--live'],
                embedded_python=['payload.py'], ok=False))
            receipt = self.launch(payload, driver, ['--preflight'],
                                  ['--live', '--owned', '--unrelated'],
                                  required_env=['QA_TOKEN'], env={'QA_TOKEN': 'secret-value-qa'},
                                  expected_owned=['child', 'scratch', 'probe-file'])
            attempt = self.show(payload)['tasks']['qa-live']['attempts'][-1]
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
            self.assertTrue(receipt['env_verified'])
            self.assertTrue(receipt['preflight']['env_verified'])
            self.assertNotIn('secret-value-qa', json.dumps(receipt['preflight']))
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
                self.show(payload)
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
