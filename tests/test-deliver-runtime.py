#!/usr/bin/env python3
"""Behavior tests through deliver-runtime's JSON CLI, plus delivery doc guards."""
import fcntl
import json
import hashlib
import importlib.machinery
import importlib.util
import os
import subprocess
import tempfile
import time
import tomllib
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parents[1] / 'skills/deliver/scripts'
          / 'deliver-runtime.py')
FIXTURE_PROFILE = {'harness': 'pi', 'model': 'deepseek/deepseek-flash',
                   'effort': 'high', 'mode': 'default'}
FIXTURE_PROFILES = {role: {'harness': 'codex', 'model': 'gpt-6.1-sol', 'effort': 'medium', 'mode': 'auto'}
                    for role in ('planner', 'implementer', 'reviewer', 'qa')}
# One portable QA driver: it reports the argv and env it saw, then its owned resources.
QA_DRIVER = '''#!/usr/bin/env python3
import hashlib
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
scratch = Path(os.environ['DELIVER_QA_SCRATCH'])
report = Path(os.environ['DELIVER_QA_REPORT'])
nonce = os.environ['DELIVER_QA_NONCE']
nul = chr(0)
probe = scratch / 'probe'
probe.write_text('probe')
probe.unlink()
if '--no-report' in args:
    raise SystemExit(0)
if '--bad-json' in args:
    report.write_text('not json')
    raise SystemExit(0)
digest = {key: hashlib.sha256((nonce + nul + key + nul + value).encode()).hexdigest()
          for key, value in os.environ.items() if not key.startswith('DELIVER_QA_')}
body = {'argv': args, 'env_digest': digest,
        'embedded_python_sources': [], 'owned': [], 'unrelated_changes': []}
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
report.write_text(json.dumps(body))
if '--exit-42' in args:
    raise SystemExit(42)
'''

class RuntimeTests(unittest.TestCase):
    def run_cli(self, command, payload, *argv):
        """The exact stdout bytes, so a byte budget is measured as a caller sees it."""
        return subprocess.run(['python3', str(SCRIPT), command, *argv], input=json.dumps(payload),
                              text=True, capture_output=True, check=False,
                              env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})

    def call(self, command, payload, ok=True, full=False):
        result = self.run_cli(command, payload, *(['--full'] if full else []))
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return json.loads(result.stdout) if ok else result.stderr

    def show(self, payload, ok=True):
        """The explicit whole-record opt-in these older assertions read."""
        return self.call('show', payload, ok=ok, full=True)

    def test_host_selection_never_falls_back_from_broken_context(self):
        for herdr, paseo, expected in [('confirmed', 'absent', 'herdr'),
                                        ('absent', 'confirmed', 'paseo')]:
            self.assertEqual(self.call('select', {'herdr': herdr, 'paseo': paseo})['host'], expected)
        for pair in [('broken', 'confirmed'), ('confirmed', 'broken'),
                     ('absent', 'absent'), ('confirmed', 'confirmed')]:
            self.call('select', {**dict(zip(('herdr', 'paseo'), pair)), 'orca': 'absent'}, ok=False)
        self.assertEqual(self.call('select', {'herdr': 'confirmed', 'paseo': 'confirmed',
                                             'choice': 'herdr', 'orca': 'absent'})['host'], 'herdr')

    def test_three_host_selection_requires_all_evidence_and_present_choice(self):
        import itertools
        for states in itertools.product(('absent', 'confirmed'), repeat=3):
            data = dict(zip(('herdr', 'paseo', 'orca'), states))
            present = [h for h, state in data.items() if state == 'confirmed']
            self.call('select-host', data, ok=len(present) == 1)
            for host in ('herdr', 'paseo', 'orca'):
                result = self.call('select-host', {**data, 'choice': host}, ok=host in present)
                if host in present:
                    self.assertEqual(result['host'], host)
        self.call('select-host', {'herdr': 'absent', 'paseo': 'absent'}, ok=False)
        self.call('select-host', {'herdr': 'absent', 'paseo': 'confirmed', 'orca': 'broken'}, ok=False)

    def test_migration_is_a_preview_and_never_increases_authority(self):
        legacy = {'max_workers': 4, 'land_policy': 'merge', 'base_branch': 'release',
                  'question_policy': 'assume-and-record', 'future': {'keep': True},
                  'roles': {'implementer': {'agent': 'codex', 'model': 'chosen'},
                            'reviewer': {'agent': 'claude'}, 'orchestrator': {'model': 'old'},
                            'fixer': {'agent': 'codex', 'effort': 'high'}}}
        result = self.call('migrate-orca', {'legacy': legacy})
        self.assertEqual(result['legacy'], legacy)
        self.assertEqual(result['config']['delivery']['landing'], 'leave')
        self.assertEqual(result['config']['delivery']['max_workers'], 4)
        roles = result['config']['hosts']['orca']['roles']
        self.assertEqual(roles['implementer'], {'harness': 'codex', 'model': 'chosen'})
        self.assertNotIn('orchestrator', roles)
        self.assertNotIn('fixer', roles)
        self.assertEqual(result['missing_roles'], ['planner', 'qa'])
        self.assertTrue(result['decisions'])
        self.assertEqual(result, self.call('migrate-orca', {'legacy': legacy}))
        for value in (0, -1, True, '4'):
            self.call('migrate-orca', {'legacy': {'max_workers': value}}, ok=False)
        self.assertEqual(self.call('migrate-orca', {'legacy': {}})['missing_roles'],
                         ['planner', 'implementer', 'reviewer', 'qa'])
        for invalid in ({'roles': 'wrong'}, {'roles': {'implementer': 'wrong'}}):
            self.assertNotIn('Traceback', self.call('migrate-orca', {'legacy': invalid}, ok=False))

    def test_orca_journal_rejects_duplicate_dispatch_and_stale_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, old = self.setup_run(root)
            original = self.show(old)
            record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                'host': {'host': 'orca', 'session': 'runtime', 'pane': 'caller'}, 'orca_contract': 1,
                'approved': original['approved'], 'profiles': {}, 'base': 'main',
                'branch': 'integration', 'concurrency': 1})
            run = {**old, 'run_id': record['run_id']}
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'build', str(worktree), 'main')
            intent = {**run, 'job': 'build', 'request_id': 'request1', 'native_run': 'run1',
                      'native_task': 'task1', 'role': 'implementer', 'worktree': str(worktree),
                      'branch': 'build', 'base': record['baseline']}
            self.call('orca-intent', intent)
            self.call('orca-intent', intent, ok=False)
            self.call('orca-intent', {**intent, 'job': 'another', 'request_id': 'request2'}, ok=False)
            receipt = {**run, 'job': 'build', 'native_run': 'run1', 'native_task': 'task1',
                       'dispatch': 'dispatch1', 'request_id': 'request1', 'evidence': 'native receipt'}
            self.call('orca-receipt', {**receipt, 'native_task': 'wrong'}, ok=False)
            self.call('orca-receipt', receipt)
            report = {**run, 'job': 'build', 'dispatch': 'dispatch1', 'native_run': 'run1',
                      'native_task': 'task1', 'outcome': 'succeeded', 'commit': record['baseline'],
                      'checks': ['tests passed'], 'questions': [], 'evidence': 'accepted worker_done'}
            self.call('orca-report', {**report, 'dispatch': 'stale'}, ok=False)
            self.call('orca-report', report)
            self.call('orca-report', {**report, 'outcome': 'failed'}, ok=False)
            verify = {**run, 'job': 'build', 'dispatch': 'dispatch1', 'commit': record['baseline'],
                      'host': 'runtime', 'evidence': 'independent suite and red check'}
            self.call('orca-verify', {**verify, 'host': 'other'}, ok=False)
            self.git(worktree, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-q', '--allow-empty', '-m', 'changed')
            self.call('orca-verify', verify, ok=False)
            self.assertFalse(self.show(run)['orca_jobs']['build']['verified'])

    def test_orca_gate_requires_success_and_no_open_questions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, prior = self.setup_run(root)
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'work', str(worktree), 'main')
            record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                'host': {'host': 'orca', 'session': 'runtime', 'pane': 'caller'}, 'orca_contract': 1,
                'profiles': {}, 'base': 'main', 'branch': 'new'})
            run = {**prior, 'run_id': record['run_id']}
            for index, (outcome, questions, passes) in enumerate((
                ('failed', [], False), ('succeeded', ['unanswered'], False), ('succeeded', [], True)
            )):
                job, request, task, dispatch = (f'{prefix}{index}' for prefix in ('job', 'req', 'task', 'dispatch'))
                identity = {**run, 'job': job, 'request_id': request, 'native_run': 'native', 'native_task': task}
                self.call('orca-intent', {**identity, 'role': 'planner', 'worktree': str(worktree),
                                        'branch': 'work', 'base': record['baseline']})
                self.call('orca-receipt', {**identity, 'dispatch': dispatch, 'evidence': 'native receipt'})
                self.call('orca-report', {**identity, 'dispatch': dispatch, 'outcome': outcome,
                          'commit': record['baseline'], 'checks': ['saved plan'], 'questions': questions,
                          'evidence': 'native settlement'})
                verification = {**run, 'job': job, 'dispatch': dispatch, 'commit': record['baseline'],
                                'host': 'runtime', 'evidence': 'independently read plan and inspected code'}
                self.call('orca-verify', verification, ok=passes)
                self.assertEqual(self.show(run)['orca_jobs'][job]['verified'], passes)

    def test_run_purposes_authorize_only_their_roles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, prior = self.setup_run(root)
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'work', str(worktree), 'main')
            for purpose, approved, allowed in (
                ('setup', {'setup': 'user requested no-edit profile validation'}, ['smoke']),
                ('review-only', {'review': 'review target against fixed point'}, ['reviewer']),
                ('review-repair', {'review': 'repair standards/spec findings', 'seams': ['CLI']},
                 ['reviewer', 'implementer']),
                ('implement', {'tickets': ['DLV-26 (#26)']}, ['implementer']),
            ):
                for role in ('smoke', 'planner', 'implementer', 'reviewer', 'qa'):
                    record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                        'host': {'host': 'orca', 'session': 'runtime', 'pane': 'caller'}, 'orca_contract': 1,
                        'purpose': purpose, 'profiles': {}, 'base': 'main', 'branch': 'new'})
                    run = {**prior, 'run_id': record['run_id']}
                    intent = {**run, 'job': 'job', 'request_id': 'req', 'native_run': 'native',
                              'native_task': 'task', 'role': role, 'worktree': str(worktree),
                              'branch': 'work', 'base': record['baseline']}
                    self.call('orca-intent', intent, ok=False)
                    self.call('approve', {**run, 'approved': approved, 'evidence': 'user request'})
                    self.call('orca-intent', intent, ok=role in allowed)

    def test_proven_pre_dispatch_rejection_releases_capacity_without_fabricated_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, prior = self.setup_run(root)
            record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                'host': {'host': 'orca', 'session': 'runtime', 'pane': 'caller'}, 'orca_contract': 1,
                'profiles': {}, 'base': 'main', 'branch': 'new', 'concurrency': 1})
            run = {**prior, 'run_id': record['run_id']}
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'work', str(worktree), 'main')
            intent = {**run, 'job': 'plan', 'request_id': 'req', 'native_run': 'native',
                      'native_task': 'task', 'role': 'planner', 'worktree': str(worktree),
                      'branch': 'work', 'base': record['baseline']}
            self.call('orca-intent', intent)
            reject = {**run, 'job': 'plan', 'request_id': 'req', 'native_run': 'native',
                      'native_task': 'task', 'request_state': 'completed', 'task_state': 'ready',
                      'dispatch_absent': True, 'evidence': 'completed native rejection; no dispatch/resources'}
            for bad in ({'request_state': 'absent'}, {'dispatch_absent': False}, {'request_id': 'wrong'}):
                self.call('orca-rejected', {**reject, **bad}, ok=False)
            self.call('orca-rejected', reject)
            next_intent = {**intent, 'job': 'plan2', 'request_id': 'req2'}
            self.call('orca-intent', {**next_intent, 'native_run': 'other'}, ok=False)
            self.call('orca-intent', next_intent)
            self.call('orca-verify', {**run, 'job': 'plan'}, ok=False)

    def test_strict_orca_packets_artifacts_and_independent_gates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, prior = self.setup_run(root)
            record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                'host': {'host': 'orca', 'session': 'runtime', 'pane': 'caller'},
                'profiles': {'planner': {'harness': 'antigravity', 'model': 'chosen', 'effort': 'medium'}},
                'base': 'main', 'branch': 'new'}, full=True)
            run = {**prior, 'run_id': record['run_id']}
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'work', str(worktree), 'main')
            artifact = root / 'state' / record['run_id'] / 'plan.md'
            output = artifact.with_name('check.txt')
            packet = {'target': 'fixture CLI', 'change': 'plan its behavior',
                      'constraints': 'read-only; no publishing', 'ownership': 'report only',
                      'acceptance': 'name slices and subprocess seam', 'purpose': 'preparation',
                      'profile': record['profiles']['planner'], 'report_path': str(artifact),
                      'verification_commands': [['git', 'diff', '--check']]}
            compiled = self.call('orca-task', {'packet': packet})
            self.assertIn('Ownership:', compiled['spec'])
            for field in ('target', 'change', 'constraints', 'ownership', 'acceptance',
                          'profile', 'report_path', 'verification_commands'):
                bad = dict(packet)
                bad.pop(field)
                self.call('orca-task', {'packet': bad}, ok=False)
            intent = {**run, 'job': 'plan', 'request_id': 'req', 'native_run': 'native',
                      'native_task': 'task', 'role': 'planner', 'worktree': str(worktree),
                      'branch': 'work', 'base': record['baseline']}
            self.call('orca-intent', intent, ok=False)
            self.call('orca-intent', {**intent, 'packet': {**packet,
                      'profile': {'harness': 'other'}}}, ok=False)
            self.call('orca-intent', {**intent, 'packet': packet})
            self.call('orca-receipt', {**intent, 'dispatch': 'dispatch', 'evidence': 'native receipt'})
            report = {**intent, 'dispatch': 'dispatch', 'outcome': 'succeeded',
                      'commit': record['baseline'], 'checks': ['plan written'], 'questions': [],
                      'artifact_path': str(artifact), 'evidence': 'matching native worker_done'}
            self.call('orca-settle', report, ok=False)
            artifact.write_text('A durable plan at the approved seam.')
            self.call('orca-settle', report)
            self.assertFalse(self.show(run)['orca_jobs']['plan']['verified'])
            gate = {**run, 'job': 'plan', 'dispatch': 'dispatch', 'commit': record['baseline'],
                    'host': 'runtime', 'evidence': 'clean HEAD and native success alone'}
            self.call('orca-verify', gate, ok=False)
            output.write_text('Independent git diff --check passed')
            verification = {'stage': 'planner', 'checks': [{'argv': ['git', 'diff', '--check'],
                'exit_code': 0, 'commit': record['baseline'], 'output_path': str(output)}]}
            for bad in ({'stage': 'reviewer'}, {'checks': []}):
                self.call('orca-verify', {**gate, 'verification': {**verification, **bad}}, ok=False)
            for change in ({'exit_code': 1}, {'exit_code': False}, {'commit': 'other'},
                           {'argv': ['git', 'status']}, {'output_path': str(artifact)}):
                bad = {**verification, 'checks': [{**verification['checks'][0], **change}]}
                self.call('orca-verify', {**gate, 'verification': bad}, ok=False)
            artifact.write_text('Changed after settlement')
            self.call('orca-verify', {**gate, 'verification': verification}, ok=False)
            artifact.write_text('A durable plan at the approved seam.')
            self.call('orca-verify', {**gate, 'verification': verification})
            self.assertTrue(self.show(run)['orca_jobs']['plan']['verified'])

    def test_strict_review_success_with_findings_is_not_a_clean_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, prior = self.setup_run(root)
            profile = {'harness': 'antigravity', 'model': 'chosen', 'effort': 'medium'}
            record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                'host': {'host': 'orca', 'session': 'runtime', 'pane': 'caller'},
                'purpose': 'review-only', 'profiles': {'reviewer': profile}, 'base': 'main', 'branch': 'new'})
            run = {**prior, 'run_id': record['run_id']}
            self.call('approve', {**run, 'approved': {'review': 'user requested this fixed-point review'},
                                 'evidence': 'user request'})
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'review', str(worktree), 'main')
            artifact = root / 'state' / record['run_id'] / 'review.md'
            artifact.write_text('Spec: one Must-fix. Standards: clean.')
            output = artifact.with_name('independent.txt')
            output.write_text('Independent checks passed; review finding still open.')
            packet = {'target': 'fixed point and current branch', 'change': 'review both axes',
                      'constraints': 'read-only', 'ownership': 'report only', 'acceptance': 'all findings cited',
                      'purpose': 'findings', 'profile': profile, 'report_path': str(artifact),
                      'verification_commands': [['git', 'diff', '--check']]}
            intent = {**run, 'job': 'review', 'request_id': 'req', 'native_run': 'native',
                      'native_task': 'task', 'role': 'reviewer', 'worktree': str(worktree),
                      'branch': 'review', 'base': record['baseline'], 'packet': packet}
            self.call('orca-intent', intent)
            self.call('orca-receipt', {**intent, 'dispatch': 'dispatch', 'evidence': 'native receipt'})
            self.call('orca-settle', {**intent, 'dispatch': 'dispatch', 'outcome': 'succeeded',
                      'commit': record['baseline'], 'checks': ['findings delivered'], 'questions': [],
                      'artifact_path': str(artifact), 'evidence': 'native success'})
            gate = {**run, 'job': 'review', 'dispatch': 'dispatch', 'commit': record['baseline'],
                    'host': 'runtime', 'evidence': 'independent report inspection'}
            proof = {'stage': 'reviewer', 'verdict': 'findings', 'must_fix': 1, 'checks': [{
                'argv': ['git', 'diff', '--check'], 'exit_code': 0, 'commit': record['baseline'],
                'output_path': str(output)}]}
            self.call('orca-verify', {**gate, 'verification': proof}, ok=False)
            self.assertFalse(self.show(run)['orca_jobs']['review']['verified'])

    def test_orca_resource_mutations_can_be_journaled(self):
        with tempfile.TemporaryDirectory() as directory:
            _, run = self.setup_run(Path(directory))
            for operation in ('run-create', 'task-create', 'worker-release'):
                payload = {**run, 'operation_id': operation, 'operation': operation,
                           'target': {'request_id': operation + '-request'}}
                self.call('operation-intent', payload)
                self.call('operation-intent', payload, ok=False)
                self.call('operation-result', {**payload, 'result': {'native_receipt': 'observed'}})

    def test_direct_preflight_rejection_can_resolve_an_unrecorded_request(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, prior = self.setup_run(root)
            record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                'host': {'host': 'orca', 'session': 'runtime', 'pane': 'caller'}, 'orca_contract': 1,
                'profiles': {}, 'base': 'main', 'branch': 'new', 'concurrency': 1})
            run = {**prior, 'run_id': record['run_id']}
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'work', str(worktree), 'main')
            intent = {**run, 'job': 'plan', 'request_id': 'req', 'native_run': 'native',
                      'native_task': 'task', 'role': 'planner', 'worktree': str(worktree),
                      'branch': 'work', 'base': record['baseline']}
            self.call('orca-intent', intent)
            rejection = {'ok': False, 'error': {'code': 'task_not_startable', 'data': {
                'taskId': 'task', 'status': 'pending', 'orchestrationRequestId': 'req'}}}
            payload = {**intent, 'request_state': 'absent', 'task_state': 'pending',
                       'dispatch_absent': True, 'preflight_rejection': rejection,
                       'evidence': 'direct refusal plus native task and resource inspection'}
            for change in ({'preflight_rejection': None}, {'request_state': 'pending'},
                           {'dispatch_absent': False}, {'task_state': 'ready'}):
                self.call('orca-rejected', {**payload, **change}, ok=False)
            for change in ({'taskId': 'other'}, {'orchestrationRequestId': 'other'}):
                bad = json.loads(json.dumps(rejection))
                bad['error']['data'].update(change)
                self.call('orca-rejected', {**payload, 'preflight_rejection': bad}, ok=False)
            bad = json.loads(json.dumps(rejection))
            bad['error']['code'] = 'runtime_error'
            self.call('orca-rejected', {**payload, 'preflight_rejection': bad}, ok=False)
            self.call('orca-rejected', payload)
            saved = self.show(run)['orca_jobs']['plan']
            self.assertEqual(saved['rejection']['preflight_rejection'], rejection)
            self.assertNotIn('report', saved)
            self.call('orca-intent', {**intent, 'job': 'next', 'request_id': 'next'})

    def test_concurrency_is_validated_and_persisted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            original = self.show(run)
            payload = {'state_root': str(root / 'state'), 'repo': str(repo),
                       'host': original['host'], 'profiles': {}, 'base': 'main', 'branch': 'new'}
            for value in (0, -2, True, '4'):
                self.call('create', {**payload, 'concurrency': value}, ok=False)
            created = self.call('create', {**payload, 'concurrency': 4})
            self.assertEqual(self.show({**run, 'run_id': created['run_id']})['concurrency'], 4)

    def test_profiles_merge_whole_role_and_compile_native_flags(self):
        profile = {'harness': 'codex', 'model': 'gpt-6.1-sol', 'effort': 'medium',
                   'mode': 'full-access'}
        data = {'defaults': {'implementer': profile},
                'project': {'implementer': {'effort': 'high'}},
                'run': {'implementer': {'effort': 'low'}}}
        result = self.call('profiles', data)['implementer']
        self.assertEqual(result['profile']['effort'], 'low')
        self.assertIn('--dangerously-bypass-approvals-and-sandbox', result['argv'])
        self.assertFalse(result['availability_verified'])
        for override in [{'effort': 'magic'}, {'mode': 'plan'}, {'features': {'unknown': True}},
                         {'provider': 'unsupported'}, {'extra': 'ignored?'}]:
            self.call('profiles', {**data, 'run': {'implementer': override}}, ok=False)
        result = self.call('profiles', {'defaults': {'planner': {
            'harness': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high', 'mode': 'plan'}}})
        self.assertIn('plan', result['planner']['argv'])
        agy = {'harness': 'agy', 'model': 'gemini-3.8-flash-high', 'effort': 'high',
               'mode': 'dangerously-skip-permissions'}
        result = self.call('profiles', {'defaults': {'implementer': agy}})['implementer']
        self.assertEqual(result['argv'], ['--model', 'gemini-3.8-flash-high', '--effort', 'high',
                                          '--dangerously-skip-permissions'])
        for override in [{'mode': 'full-access'}, {'effort': 'magic'}]:
            self.call('profiles', {'defaults': {'implementer': {**agy, **override}}}, ok=False)

    def test_agy_worktree_binding_adds_trusted_workspaces_settings_and_coexists_with_opencode(self):
        def agy(mode='dangerously-skip-permissions'):
            return {'harness': 'agy', 'model': 'gemini-3.8-flash-high', 'effort': 'high', 'mode': mode}
        opencode = {'harness': 'opencode', 'model': 'deepseek/deepseek-flash', 'effort': 'high',
                    'mode': 'default'}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worktree, other = root / 'worktree with spaces', root / 'other'
            worktree.mkdir()
            other.mkdir()
            (root / 'file').write_text('not a directory')
            settings = ['--settings', '{"trustedWorkspaces":["' + str(worktree.resolve()) + '"]}']
            for mode, flags in [('dangerously-skip-permissions', ['--dangerously-skip-permissions']),
                                ('plan', ['--mode', 'plan']),
                                ('auto', ['--mode', 'auto']),
                                ('accept-edits', ['--mode', 'accept-edits'])]:
                base = ['--model', 'gemini-3.8-flash-high', '--effort', 'high', *flags]
                bound = self.call('profiles', {'defaults': {'implementer': agy(mode)},
                                               'agy_worktrees': {'implementer': str(worktree)}})['implementer']
                self.assertEqual(bound['argv'], [*base, *settings])
                self.assertEqual(bound['profile'], agy(mode))
                self.assertFalse(bound['availability_verified'])
                self.assertEqual(self.call('profiles', {'defaults': {'implementer': agy(mode)},
                                                        'agy_worktrees': {}})['implementer']['argv'], base)
                self.assertEqual(self.call('profiles', {'defaults': {'implementer': agy(mode)}})
                                 ['implementer']['argv'], base)
            dotted = self.call('profiles', {'defaults': {'qa': agy('plan')}, 'agy_worktrees': {
                'qa': str(root / 'other' / '..' / 'worktree with spaces')}})['qa']
            self.assertEqual(dotted['argv'], ['--model', 'gemini-3.8-flash-high', '--effort', 'high',
                                              '--mode', 'plan', *settings])
            for binding in (None, [], 'worktree', 3, True):
                error = self.call('profiles', {'defaults': {'planner': agy()},
                                               'agy_worktrees': binding}, ok=False)
                self.assertIn('agy worktree bindings must be an object', error)
            for path in (None, 3, True, [], {}, '', 'worktree', './worktree',
                         str(root / 'missing'), str(root / 'file')):
                error = self.call('profiles', {'defaults': {'planner': agy()},
                                               'agy_worktrees': {'planner': path}}, ok=False)
                self.assertNotIn('Traceback', error)
                self.assertIn('agy worktree directory must exist and be absolute', error)
            for role, other_profile in [
                    ('planner', None), ('planner', FIXTURE_PROFILE),
                    ('implementer', {'harness': 'codex', 'model': 'gpt-6.1-sol',
                                     'effort': 'medium', 'mode': 'auto'}),
                    ('reviewer', {'harness': 'claude', 'model': 'claude-opus-5-5',
                                  'effort': 'high', 'mode': 'plan'}),
                    ('qa', opencode)]:
                payload = {'agy_worktrees': {role: str(worktree)}}
                if other_profile:
                    payload['defaults'] = {role: other_profile}
                error = self.call('profiles', payload, ok=False)
                self.assertNotIn('Traceback', error)
                self.assertIn('agy worktree binding has no matching agy role', error)
            session = {'id': 'ses_owned', 'model': {'providerID': 'deepseek', 'id': 'deepseek-flash',
                                                    'variant': 'high'},
                       'location': {'directory': str(other)}}
            binding = {'directory': str(other), 'session': session}
            roles = {'planner': agy('plan'), 'implementer': opencode}
            both = self.call('profiles', {'defaults': roles, 'agy_worktrees': {'planner': str(worktree)},
                                          'opencode_sessions': {'implementer': binding}})
            self.assertEqual(both['planner']['argv'], ['--model', 'gemini-3.8-flash-high', '--effort',
                                                       'high', '--mode', 'plan', *settings])
            self.assertEqual(both['implementer']['argv'], ['--session', 'ses_owned'])
            unbound = self.call('profiles', {'defaults': roles,
                                             'opencode_sessions': {'implementer': binding}})
            self.assertEqual(unbound['planner']['argv'], ['--model', 'gemini-3.8-flash-high',
                                                          '--effort', 'high', '--mode', 'plan'])
            self.assertEqual(unbound['implementer']['argv'], ['--session', 'ses_owned'])
            error = self.call('profiles', {'defaults': {'planner': agy()},
                                           'opencode_sessions': {'planner': binding}}, ok=False)
            self.assertIn('OpenCode session binding has no matching OpenCode role', error)

    def test_herdr_default_planner_is_read_only_and_trusted_by_flag(self):
        # Claude Code auto mode refuses to launch a worker with --dangerously-skip-permissions.
        defaults = tomllib.loads((SCRIPT.parents[1] / 'references/herdr-profiles.toml').read_text())
        with tempfile.TemporaryDirectory() as worktree:
            worktree = str(Path(worktree).resolve())
            planner = self.call('profiles', {'defaults': defaults,
                                             'agy_worktrees': {'planner': worktree}})['planner']
        self.assertEqual(planner['profile']['mode'], 'plan')
        self.assertNotIn('--dangerously-skip-permissions', planner['argv'])
        self.assertEqual(planner['argv'][-2:],
                         ['--settings', json.dumps({'trustedWorkspaces': [worktree]}, separators=(',', ':'))])

    def test_herdr_project_roles_read_host_tables_and_warn_on_legacy_layout(self):
        defaults = tomllib.loads((SCRIPT.parents[1] / 'references/herdr-profiles.toml').read_text())
        overrides = {'planner': {'effort': 'xhigh'},
                     'qa': {'harness': 'claude', 'model': 'claude-opus-5-5',
                            'effort': 'high', 'mode': 'plan'}}
        host_config = {'delivery': {'max_workers': 2}, 'hosts': {'herdr': {'roles': overrides}}}
        legacy_config = {'delivery': {'max_workers': 2}, 'hosts': {'herdr': {}}, **overrides}
        current = self.call('herdr-project-roles', {'config': host_config})
        self.assertEqual((current['layout'], current['warning'], current['roles']),
                         ('hosts', None, overrides))
        legacy = self.call('herdr-project-roles', {'config': legacy_config})
        self.assertEqual((legacy['layout'], legacy['roles']), ('legacy', overrides))
        self.assertIn('[hosts.herdr.roles.<role>]', legacy['warning'])
        self.assertIn('deliver-setup', legacy['warning'])
        def effective(project):
            return self.call('profiles', {'defaults': defaults, 'project': project})
        self.assertEqual(effective(current['roles']), effective(legacy['roles']))
        merged = effective(current['roles'])
        self.assertEqual(merged['planner']['profile'], {**defaults['planner'], 'effort': 'xhigh'})
        self.assertEqual(merged['qa']['profile']['harness'], 'claude')
        self.assertEqual(merged['reviewer']['profile'], defaults['reviewer'])
        self.assertEqual(self.call('herdr-project-roles', {'config': {}}),
                         {'layout': 'defaults', 'roles': {}, 'warning': None})
        for invalid in ({'hosts': {'herdr': {'roles': {'smoke': {}}}}},
                        {'hosts': {'herdr': {'roles': {'qa': 'wrong'}}}},
                        {'hosts': {'herdr': {'roles': []}}},
                        {'hosts': 'wrong'}, {'planner': 'wrong'}):
            self.assertNotIn('Traceback',
                             self.call('herdr-project-roles', {'config': invalid}, ok=False))

    def test_omp_profiles_map_native_flags_and_keep_settings(self):
        omp = {'harness': 'omp', 'model': 'openai/gpt-5.2', 'effort': 'high', 'mode': 'write'}
        result = self.call('profiles', {'defaults': {'implementer': omp},
                                        'run': {'implementer': {'effort': 'xhigh'}}})['implementer']
        self.assertEqual(result['profile'], {**omp, 'effort': 'xhigh'})
        self.assertEqual(result['argv'], ['--model', 'openai/gpt-5.2', '--thinking', 'xhigh',
                                         '--approval-mode', 'write'])
        self.assertFalse(result['availability_verified'])
        for role in ('planner', 'reviewer', 'qa'):
            result = self.call('profiles', {'defaults': {role: {**omp, 'mode': 'default'}}})[role]
            self.assertEqual(result['argv'], ['--model', 'openai/gpt-5.2', '--thinking', 'high'])
        result = self.call('profiles', {'defaults': {'qa': {
            'harness': 'omp', 'model': 'openai/gpt-5.2', 'effort': 'auto', 'mode': 'yolo'}}})['qa']
        self.assertEqual(result['argv'], ['--model', 'openai/gpt-5.2', '--thinking', 'auto',
                                          '--approval-mode', 'yolo'])
        for override in [{'effort': 'magic'}, {'effort': 'plan'}, {'mode': 'read-only'},
                         {'mode': 'plan'}, {'mode': 'full-access'}, {'model': '-gpt'}]:
            self.call('profiles', {'defaults': {'implementer': {**omp, **override}}}, ok=False)

    def test_opencode_requires_native_session_before_full_tui_launch(self):
        profile = {'harness': 'opencode', 'model': 'openrouter/anthropic/claude-sonnet-4-5',
                   'effort': 'high', 'mode': 'default'}
        requested = self.call('profiles', {'defaults': {'planner': profile},
                                           'project': {'planner': {'effort': 'medium'}}})['planner']
        self.assertIsNone(requested['argv'])
        self.assertEqual(requested['session_request'], {'model': {
            'providerID': 'openrouter', 'id': 'anthropic/claude-sonnet-4-5', 'variant': 'medium'}})
        with tempfile.TemporaryDirectory() as directory:
            session = {'id': 'ses_owned', 'model': {'providerID': 'openrouter',
                'id': 'anthropic/claude-sonnet-4-5', 'variant': 'high'},
                'location': {'directory': directory}}
            for role in ('planner', 'implementer', 'reviewer', 'qa'):
                launch = self.call('profiles', {'defaults': {role: profile},
                    'opencode_sessions': {role: {'directory': directory, 'session': session}}})[role]
                self.assertEqual(launch['argv'], ['--session', 'ses_owned'])
                self.assertEqual(launch['profile'], profile)
                self.assertFalse(launch['availability_verified'])
        for override in [{'mode': 'auto'}, {'mode': 'plan'}, {'mode': 'read-only'},
                         {'effort': 'magic'}, {'effort': 'auto'}, {'model': 'unqualified'},
                         {'model': 'openrouter/x#high'}, {'model': 'openrouter/two words'}]:
            self.call('profiles', {'defaults': {'implementer': {**profile, **override}}}, ok=False)

    def test_opencode_refuses_mismatched_or_malformed_native_session(self):
        profile = {'harness': 'opencode', 'model': 'deepseek/deepseek-flash',
                   'effort': 'high', 'mode': 'default'}
        with tempfile.TemporaryDirectory() as directory:
            session = {'id': 'ses_owned', 'model': {'providerID': 'deepseek',
                'id': 'deepseek-flash', 'variant': 'high'}, 'location': {'directory': directory}}
            for changed in [
                {'model': {**session['model'], 'variant': 'low'}},
                {'model': {**session['model'], 'id': 'different'}},
                {'model': {**session['model'], 'providerID': 'other'}},
                {'model': None}, {'location': {'directory': '/other-worktree'}},
                {'location': None}, {'location': 'invalid'},
                {'id': '--auto'}, {'id': 'ses_two words'}, {'id': None},
            ]:
                error = self.call('profiles', {'defaults': {'qa': profile}, 'opencode_sessions': {
                    'qa': {'directory': directory, 'session': {**session, **changed}}}}, ok=False)
                self.assertNotIn('Traceback', error)
            for binding in [None, {}, {'directory': 'relative', 'session': session},
                            {'directory': directory, 'session': []}]:
                self.call('profiles', {'defaults': {'qa': profile},
                          'opencode_sessions': {'qa': binding}}, ok=False)
            self.call('profiles', {'defaults': {'qa': profile},
                      'opencode_sessions': {'planner': {'directory': directory, 'session': session}}},
                      ok=False)
        self.call('profiles', {'opencode_sessions': []}, ok=False)

    def test_pi_profiles_map_thinking_flag_for_every_role(self):
        pi = {'harness': 'pi', 'model': 'opencode-go/deepseek-v4.1-flash', 'effort': 'high',
              'mode': 'default'}
        for role in ('planner', 'implementer', 'reviewer', 'qa'):
            self.assertEqual(self.call('profiles', {'defaults': {role: pi}})[role]['argv'],
                             ['--model', 'opencode-go/deepseek-v4.1-flash', '--thinking', 'high'])
        for override in [{'mode': 'auto'}, {'mode': 'plan'}, {'mode': 'read-only'},
                         {'effort': 'magic'}, {'model': '-kimi'}]:
            self.call('profiles', {'defaults': {'implementer': {**pi, **override}}}, ok=False)

    def git(self, repo, *args):
        return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()

    def setup_run(self, root, **overrides):
        repo = root / 'repo'
        repo.mkdir()
        self.git(repo, 'init', '-q', '-b', 'main')
        self.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                 '-c', 'commit.gpgsign=false', 'commit', '-q', '--allow-empty', '-m', 'base')
        payload = {'state_root': str(root / 'state'), 'repo': str(repo),
                   'host': {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'},
                   'approved': {'brief': 'fixture', 'plan': 'fixture', 'seams': ['CLI']},
                   'profiles': FIXTURE_PROFILES,
                   'base': 'main', 'branch': 'main'}
        run = self.call('create', {**payload, **overrides})
        return repo, {'state_root': str(root / 'state'), 'run_id': run['run_id']}

    def bind_fixture_profile(self, payload, profile=None, session='fixture-worker'):
        profile = profile or FIXTURE_PROFILE
        return self.call('profile-bind', {**payload, 'requested_profile': profile,
                         'observed_profile': profile, 'worker_session': session,
                         'profile_authorization': 'Explicit synthetic fixture selection',
                         'evidence': 'Synthetic startup inspection', 'availability_verified': True})

    def test_run_records_are_private_and_survive_a_second_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            record = self.show(run)
            self.assertEqual(record['repo'], str(repo.resolve()))
            self.assertEqual(record['schema'], 1)
            self.assertEqual(record['baseline'], self.git(repo, 'rev-parse', 'HEAD'))
            self.assertEqual((root / 'state' / run['run_id']).stat().st_mode & 0o777, 0o700)
            self.call('task', {**run, 'task': 'build', 'dependencies': []})
            self.call('task', {**run, 'task': 'build', 'dependencies': []}, ok=False)
            self.assertEqual(self.show(run)['tasks']['build']['recoveries'], 0)
            self.show({**run, 'run_id': '../escape'}, ok=False)

    def test_summary_is_readonly_lock_free_and_show_requires_full_opt_in(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, run = self.setup_run(root)
            state = Path(run['state_root']) / run['run_id']
            self.assertFalse((state / 'writer.lock').exists())
            record_path = state / 'run.json'
            before = (record_path.read_bytes(), record_path.stat().st_mtime_ns, sorted(os.listdir(state)))
            first = self.run_cli('summary', run)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertLessEqual(len(first.stdout.encode()), 4096)
            summary = json.loads(first.stdout)
            self.assertEqual((summary['run_id'], summary['stage']), (run['run_id'], 'setup'))
            self.assertEqual((summary['attempts'], summary['gates']),
                             ([], [{'id': 'acceptance:reviewer', 'status': 'missing'}]))
            self.assertEqual(Path(summary['snapshot']['path']), record_path.resolve())
            self.assertEqual(summary['snapshot']['bytes'], record_path.stat().st_size)
            self.assertEqual(set(summary['snapshot']), {'path', 'bytes', 'mtime', 'read_at'})
            # A lock-free read writes nothing: same bytes, same mtime, no writer lock created.
            self.assertEqual((record_path.read_bytes(), record_path.stat().st_mtime_ns,
                              sorted(os.listdir(state))), before)
            self.assertFalse((state / 'writer.lock').exists())
            # Second pass over the same seam: a newer record, not a replayed one.
            self.call('task', {**run, 'task': 'build'})
            self.assertEqual(json.loads(self.run_cli('summary', run).stdout)['gates'],
                             [{'id': 'task:build', 'status': 'no attempt'},
                              {'id': 'acceptance:reviewer', 'status': 'missing'}])
            self.call('task', {**run, 'task': 'repair'})
            current = json.loads(self.run_cli('summary', run).stdout)
            self.assertEqual(current['gates'], [{'id': 'task:build', 'status': 'no attempt'},
                                                {'id': 'task:repair', 'status': 'no attempt'},
                                                {'id': 'acceptance:reviewer', 'status': 'missing'}])
            # The writer lock is for mutations: summary ignores it, show keeps refusing.
            with (state / 'writer.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.assertEqual(json.loads(self.run_cli('summary', run).stdout)['gates'],
                                 current['gates'])
                self.assertIn('another orchestrator is mutating this run', self.show(run, ok=False))
                self.assertIn('another orchestrator is mutating this run',
                              self.show(run, ok=False))
            compact = self.call('show', run)
            self.assertNotIn('tasks', compact)
            self.assertEqual((compact['stage'], compact['gates'], compact['attempts']),
                             (current['stage'], current['gates'], current['attempts']))
            full = self.show(run)
            self.assertEqual(list(full['tasks']), ['build', 'repair'])
            self.assertEqual(sorted(full), sorted(json.loads(record_path.read_text())))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, run = self.setup_run(root)
            state = Path(run['state_root']) / run['run_id']
            old = json.loads((state / 'run.json').read_text())
            for key in ('gate_contract', 'test_contract', 'profile_contract', 'receipt_contract'):
                old.pop(key, None)
            old['tasks'] = {'build': {'dependencies': [], 'recoveries': 0, 'verified': False,
                                      'purpose': 'implementation', 'role': 'implementer',
                                      'attempts': [{'id': 'a' * 32, 'status': 'reported',
                                                    'report_path': str(state / 'reports' / 'old.json')}]}}
            (state / 'run.json').write_text(json.dumps(old))
            result = self.run_cli('summary', run)
            self.assertEqual(result.returncode, 0, result.stderr)
            historical = json.loads(result.stdout)
            # An old schema-1 record has no newer contracts and no trustworthy attempt time:
            # its gate is reported, and silence is never turned into an aged settlement.
            self.assertEqual(historical['gates'], [{'id': 'task:build', 'status': 'reported but unverified'}])
            self.assertEqual(historical['attempts'], [{'task': 'build', 'attempt': 'a' * 32,
                                                       'report_path': str(state / 'reports' / 'old.json')}])

    def test_compact_receipts_and_summary_stay_within_4kib_on_42_attempts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, run = self.setup_run(root)
            state = Path(run['state_root']) / run['run_id']
            self.call('task', {**run, 'task': 'build'})
            record = json.loads((state / 'run.json').read_text())
            attempts = [{'id': f'{index:032x}', 'status': 'continued',
                         'created_at': '2026-01-01T00:00:00+00:00', 'base': record['baseline'],
                         'resource': {'worktree': str(root / 'worker'), 'branch': 'build',
                                      'workspace': 'w2', 'pane': 'w2:p1', 'agent': 'build',
                                      'session': 'fixture'},
                         'report_path': str(state / 'reports' / f'build-{index}.json')}
                        for index in range(42)]
            attempts[-1]['status'] = 'reported'
            receipts = []
            for group in ('greeting', 'retention'):
                for phase in ('before', 'after'):
                    path = state / 'receipts' / f'{group}-{phase}.json'
                    path.parent.mkdir(mode=0o700, exist_ok=True)
                    path.write_text('{}')
                    receipts.append({'group': group, 'phase': phase, 'path': str(path),
                                     'returncode': 1 if phase == 'before' else 0,
                                     'classification': 'assertion-failure' if phase == 'before' else 'passed'})
            attempts[-1]['runtime_receipts'] = receipts
            record['tasks']['build']['attempts'] = attempts
            (state / 'run.json').write_text(json.dumps(record))
            # The mutation red comes first: the base runtime dumps all 42 attempts to stdout.
            checkpoint = self.run_cli('checkpoint', {**run, 'stage': 'build',
                                                     'evidence': 'fixture checkpoint',
                                                     'host': {'host': 'herdr', 'session': 'fixture',
                                                              'pane': 'w1:p1'}})
            self.assertEqual(checkpoint.returncode, 0, checkpoint.stderr)
            self.assertLessEqual(len(checkpoint.stdout.encode()), 4096)
            self.assertEqual(json.loads(checkpoint.stdout),
                             {'run_id': run['run_id'], 'command': 'checkpoint', 'status': 'build'})
            result = self.run_cli('summary', run)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertLessEqual(len(result.stdout.encode()), 4096)
            summary = json.loads(result.stdout)
            # 42 retained attempts, one actionable row: the summary is not a transcript.
            self.assertEqual([row['attempt'] for row in summary['attempts']], [attempts[-1]['id']])
            self.assertEqual(summary['attempts'][0]['report_path'], attempts[-1]['report_path'])
            self.assertEqual(summary['attempts'][0]['receipts'], [entry['path'] for entry in receipts])
            self.assertEqual(summary['gates'], [{'id': 'task:build', 'status': 'reported but unverified'},
                                                {'id': 'acceptance:reviewer', 'status': 'missing'}])
            self.assertEqual([row['id'] for row in self.show(run)['tasks']['build']['attempts']],
                             [row['id'] for row in attempts])
            # Mutations project only the changed entity, and keep the history on disk.
            created = self.run_cli('task', {**run, 'task': 'second'})
            self.assertEqual(created.returncode, 0, created.stderr)
            self.assertLessEqual(len(created.stdout.encode()), 4096)
            receipt = json.loads(created.stdout)
            self.assertEqual((receipt['run_id'], receipt['command'], receipt['status'], receipt['task']),
                             (run['run_id'], 'task', 'created', 'second'))
            self.assertNotIn('tasks', receipt)
            third = json.loads(self.run_cli('task', {**run, 'task': 'third'}).stdout)
            self.assertEqual((third['status'], third['task']), ('created', 'third'))
            self.assertEqual([row['id'] for row in json.loads(self.run_cli('summary', run).stdout)['gates']],
                             ['task:build', 'task:second', 'task:third', 'acceptance:reviewer'])
            self.assertEqual(len(self.show(run)['tasks']['build']['attempts']), 42)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload, report = self.provenance_fixture(root)
            registered = self.run_cli('report', {**payload, 'report': report})
            self.assertEqual(registered.returncode, 0, registered.stderr)
            self.assertLessEqual(len(registered.stdout.encode()), 4096)
            attempt = self.show(payload)['tasks']['build']['attempts'][0]
            receipt = json.loads(registered.stdout)
            # Registration is the artifact path plus its status, not the whole record.
            self.assertEqual((receipt['command'], receipt['status'], receipt['attempt'], receipt['report_path']),
                             ('report', 'reported', payload['attempt'], attempt['report_path']))
            followed = self.run_cli('followup', {**payload, 'evidence': 'fixture follow-up'})
            self.assertEqual(followed.returncode, 0, followed.stderr)
            self.assertLessEqual(len(followed.stdout.encode()), 4096)
            receipt = json.loads(followed.stdout)
            new = self.show(payload)['tasks']['build']['attempts'][-1]
            self.assertNotEqual(receipt['attempt'], payload['attempt'])
            self.assertEqual((receipt['command'], receipt['status'], receipt['attempt'], receipt['report_path']),
                             ('followup', 'ready', new['id'], new['report_path']))
            self.call('reconcile', {**payload, 'attempt': new['id'], 'observation': {
                'session': 'fixture', 'resource': new['resource'], 'agent_state': 'idle',
                'commit': new['base'], 'dispatch': 'uncertain'}})
            handed = self.run_cli('handoff', {**payload, 'attempt': new['id'],
                                              'evidence': 'fixture quota refusal before dispatch'})
            self.assertEqual(handed.returncode, 0, handed.stderr)
            self.assertLessEqual(len(handed.stdout.encode()), 4096)
            receipt = json.loads(handed.stdout)
            last = self.show(payload)['tasks']['build']['attempts'][-1]
            self.assertEqual((receipt['command'], receipt['status'], receipt['attempt'], receipt['report_path']),
                             ('handoff', 'ready', last['id'], last['report_path']))
        # A path that alone eats the budget still reports the applied command, never a retry.
        with tempfile.TemporaryDirectory() as directory:
            deep = Path(directory)
            for _ in range(19):
                deep = deep / ('x' * 200)
            deep.mkdir(parents=True)
            repo, run = self.setup_run(deep)
            self.call('task', {**run, 'task': 'build'})
            worktree = deep / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'build', str(worktree), 'main')
            attempted = self.run_cli('attempt', {**run, 'task': 'build', 'resource': {
                'worktree': str(worktree), 'branch': 'build', 'workspace': 'w2',
                'pane': 'w2:p1', 'agent': 'build', 'session': 'fixture'}})
            self.assertEqual(attempted.returncode, 0, attempted.stderr)
            self.assertLessEqual(len(attempted.stdout.encode()), 4096)
            receipt = json.loads(attempted.stdout)
            self.assertEqual((receipt['command'], receipt['status'], receipt['truncated']),
                             ('attempt', 'ready', True))
            self.assertIn('the command was applied', receipt['detail'])
            self.assertIn('show --full', receipt['detail'])
            self.assertNotIn('tasks', receipt)
            self.assertEqual(len(self.show(run)['tasks']['build']['attempts']), 1)
            self.assertIn('existing attempt requires reconciliation',
                          self.call('attempt', {**run, 'task': 'build', 'resource': {
                              'worktree': str(worktree), 'branch': 'build', 'workspace': 'w2',
                              'pane': 'w2:p1', 'agent': 'build', 'session': 'fixture'}}, ok=False))

    def test_summary_overflow_rejects_without_dropping_gates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, run = self.setup_run(root)
            names = [f'gate-{index:02d}-' + 'x' * 68 for index in range(55)]
            for name in names:
                self.call('task', {**run, 'task': name})
            refused = self.run_cli('summary', run)
            self.assertNotEqual(refused.returncode, 0)
            self.assertEqual(refused.stdout, '')
            self.assertEqual(refused.stderr,
                             'Error: summary exceeds 4096 bytes; inspect with show --full\n')
            # The diagnostic is stable and names the full inspection; no partial gate list.
            self.assertEqual(self.run_cli('summary', run).stderr, refused.stderr)
            # `summary` has no full view: the flag cannot skip its budget, and show --full is the way in.
            full_summary = self.run_cli('summary', run, '--full')
            self.assertNotEqual(full_summary.returncode, 0)
            self.assertEqual(full_summary.stdout, '')
            self.assertEqual(full_summary.stderr, refused.stderr)
            compact = self.run_cli('show', run)
            self.assertNotEqual(compact.returncode, 0)
            self.assertEqual(compact.stdout, '')
            self.assertIn('inspect with show --full', compact.stderr)
            full = self.show(run)
            self.assertEqual(list(full['tasks']), names)
            # The overflow is presentation only: a later mutation still applies exactly once.
            after = self.run_cli('task', {**run, 'task': 'after-overflow'})
            self.assertEqual(after.returncode, 0, after.stderr)
            self.assertLessEqual(len(after.stdout.encode()), 4096)
            receipt = json.loads(after.stdout)
            self.assertEqual((receipt['command'], receipt['status'], receipt['task']),
                             ('task', 'created', 'after-overflow'))
            self.assertIn('task already exists',
                          self.call('task', {**run, 'task': 'after-overflow'}, ok=False))
            second = json.loads(self.run_cli('task', {**run, 'task': 'after-overflow-2'}).stdout)
            self.assertEqual((second['command'], second['status'], second['task']),
                             ('task', 'created', 'after-overflow-2'))
            record = self.show(run)
            self.assertEqual(len(record['tasks']), len(names) + 2)
            self.assertEqual([name for name in record['tasks'] if name.startswith('after-overflow')],
                             ['after-overflow', 'after-overflow-2'])

    def test_summary_gates_cover_aged_settlements_and_selected_qa_without_a_branch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root, settled_bound_s=1)
            payload = self.stage_task(root, repo, run, 'build', pane='w2:p1')
            self.seal_task(payload, verify=False)
            state = Path(run['state_root']) / run['run_id'] / 'run.json'
            record = json.loads(state.read_text())
            attempt = record['tasks']['build']['attempts'][0]
            attempt['reported_at'] = (datetime.now(timezone.utc)
                                      - timedelta(seconds=99999)).isoformat()
            record['tasks']['build']['verified'] = True
            state.write_text(json.dumps(record))
            summary = json.loads(self.run_cli('summary', run).stdout)
            settled = [gate for gate in summary['gates'] if gate['id'].startswith('settled:build/')]
            # A verified task's aged attempt still blocks checkpoint, so summary names it.
            self.assertEqual([gate['id'] for gate in settled], ['settled:build/' + attempt['id']])
            self.assertTrue(settled[0]['status'].startswith('reported '))
            self.assertGreaterEqual(int(settled[0]['status'].split()[1].rstrip('s')), 99900)
            refusal = self.call('checkpoint', {**run, 'stage': 'build',
                                               'evidence': 'fixture checkpoint',
                                               'host': {'host': 'herdr', 'session': 'fixture',
                                                        'pane': 'w1:p1'}}, ok=False)
            self.assertIn('settled attempt needs processing', refusal)
            self.assertIn(attempt['id'], refusal)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, existing = self.setup_run(root)
            run = {'state_root': str(root / 'state'), 'run_id': self.call('create', {
                'state_root': str(root / 'state'), 'repo': str(repo), 'base': 'main',
                'branch': 'branch-not-created', 'host': self.show(existing)['host'],
                'approved': {'brief': 'fixture', 'plan': 'fixture', 'seams': ['CLI'],
                             'qa': 'QA selected'},
                'profiles': FIXTURE_PROFILES})['run_id']}
            gates = json.loads(self.run_cli('summary', run).stdout)['gates']
            # A missing integration ref opens both selected acceptance gates, not only the reviewer.
            self.assertEqual(gates, [
                {'id': 'acceptance:reviewer', 'status': 'integration branch missing'},
                {'id': 'acceptance:qa', 'status': 'integration branch missing'}])

    def record_worktree_trust(self, payload, worktree, harness='codex', method='harness-config',
                              evidence=None):
        return self.call('worktree-trust', {**payload, 'harness': harness, 'method': method,
                         'trusted_path': str(worktree),
                         'evidence': evidence or f'trust entry observed for {worktree}'})

    def trust_attempt(self, payload, harness=None, method='harness-config'):
        attempt = self.show(payload)['tasks'][payload['task']]['attempts'][-1]
        self.assertEqual(attempt['id'], payload['attempt'])
        planned = (attempt.get('requested_profile') or {}).get('harness')
        return self.record_worktree_trust(payload, attempt['resource']['worktree'],
                                          harness=harness or planned or 'codex', method=method)

    def test_worktree_trust_is_recorded_before_dispatch_and_scoped_to_its_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            self.call('task', {**run, 'task': 'build'})
            self.call('task', {**run, 'task': 'repair'})
            worktree, other = root / 'worker', root / 'other'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'deliver-build', str(worktree), 'main')
            self.git(repo, 'worktree', 'add', '-q', '-b', 'deliver-repair', str(other), 'main')
            resource = {'worktree': str(worktree), 'branch': 'deliver-build', 'workspace': 'w2',
                        'pane': 'w2:p1', 'agent': 'delivery-build', 'session': 'fixture'}
            attempt = self.call('attempt', {**run, 'task': 'build', 'resource': resource}, full=True)['tasks']['build']['attempts'][0]
            payload = {**run, 'task': 'build', 'attempt': attempt['id']}
            self.bind_fixture_profile(payload)
            dispatch = {**payload, 'prompt': 'implement'}
            self.assertIn('worktree trust', self.call('dispatch-intent', dispatch, ok=False))
            self.assertIn('worktree trust', self.call('prompt', {**dispatch, 'worker_session': 'worker',
                                                                'herdr_bin': str(root / 'absent-herdr')}, ok=False))
            self.call('worktree-trust', {**payload, 'harness': 'pi', 'method': 'harness-config',
                                         'trusted_path': str(root / 'elsewhere'), 'evidence': 'other path'}, ok=False)
            self.call('worktree-trust', {**payload, 'harness': 'pi', 'method': 'send-keys',
                                         'trusted_path': str(worktree), 'evidence': 'keystrokes'}, ok=False)
            self.call('worktree-trust', {**payload, 'harness': 'pi', 'method': 'harness-config',
                                         'trusted_path': str(worktree), 'evidence': ''}, ok=False)
            self.call('worktree-trust', {**payload, 'harness': 'codex', 'method': 'harness-config',
                                         'trusted_path': str(worktree), 'evidence': 'wrong harness'}, ok=False)
            self.assertNotIn('worktree_trust', self.show(run)['tasks']['build'])
            self.record_worktree_trust(payload, worktree, harness='pi')
            self.call('worktree-trust', {**payload, 'harness': 'pi', 'method': 'harness-config',
                                         'trusted_path': str(worktree), 'evidence': 'again'}, ok=False)
            trust = self.show(run)['tasks']['build']['worktree_trust']
            self.assertEqual([(row['method'], row['harness'], row['attempt'], row['trusted_path'])
                              for row in trust],
                             [('harness-config', 'pi', attempt['id'], str(worktree.resolve()))])
            repair = self.call('attempt', {**run, 'task': 'repair', 'resource': {
                'worktree': str(other), 'branch': 'deliver-repair', 'workspace': 'w3',
                'pane': 'w3:p1', 'agent': 'delivery-repair', 'session': 'fixture'}},
                full=True)['tasks']['repair']['attempts'][0]
            repair_payload = {**run, 'task': 'repair', 'attempt': repair['id']}
            self.assertIn('worktree trust', self.call('dispatch-intent', {
                **repair_payload, 'prompt': 'repair'}, ok=False))
            self.call('worktree-trust', {**repair_payload, 'harness': 'pi', 'method': 'harness-config',
                                         'trusted_path': str(other), 'evidence': 'wrong harness'}, ok=False)
            self.record_worktree_trust(repair_payload, other)
            self.call('dispatch-intent', dispatch)
            self.call('dispatch-intent', {**repair_payload, 'prompt': 'repair'})
            self.assertEqual(self.show(run)['tasks']['build']['attempts'][0]['status'],
                             'dispatch-uncertain')

    def test_dispatch_needs_a_planned_profile_before_trust_can_be_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, existing = self.setup_run(root)
            original = self.show(existing)
            run = {**existing, 'run_id': self.call('create', {
                'state_root': str(root / 'state'), 'repo': str(repo), 'base': 'main',
                'branch': 'draft', 'host': original['host'], 'profiles': {}})['run_id']}
            self.call('task', {**run, 'task': 'plan', 'role': 'planner'})
            worktree = root / 'planner'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'plan', str(worktree), 'main')
            attempt = self.call('attempt', {**run, 'task': 'plan', 'resource': {
                'worktree': str(worktree), 'branch': 'plan', 'workspace': 'w2',
                'pane': 'w2:p1', 'agent': 'planner', 'session': 'fixture'}},
                full=True)['tasks']['plan']['attempts'][0]
            payload = {**run, 'task': 'plan', 'attempt': attempt['id']}
            self.assertIn('planned profile', self.call('worktree-trust', {
                **payload, 'harness': 'codex', 'method': 'harness-config',
                'trusted_path': str(worktree), 'evidence': 'x'}, ok=False))
            self.assertIn('planned profile', self.call('dispatch-intent', {
                **payload, 'prompt': 'plan'}, ok=False))

    def test_dispatch_intent_blocks_duplicate_and_uncertain_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            self.call('task', {**run, 'task': 'build'})
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'deliver-build', str(worktree), 'main')
            binding = {'worktree': str(worktree), 'branch': 'deliver-build',
                       'workspace': 'w2', 'pane': 'w2:p1', 'agent': 'delivery-build',
                       'session': 'fixture'}
            payload = {**run, 'task': 'build', 'resource': binding}
            attempt = self.call('attempt', payload, full=True)['tasks']['build']['attempts'][0]
            dispatch = {**run, 'task': 'build', 'attempt': attempt['id'], 'prompt': 'implement'}
            self.trust_attempt(dispatch)
            self.call('dispatch-intent', dispatch)
            self.call('dispatch-intent', dispatch, ok=False)
            self.call('recover', {**run, 'task': 'build'}, ok=False)
            self.assertEqual(self.show(run)['tasks']['build']['recoveries'], 0)

    def test_reports_need_matching_attempt_commit_and_independent_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            self.call('task', {**run, 'task': 'build'})
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'deliver-build', str(worktree), 'main')
            resource = {'worktree': str(worktree), 'branch': 'deliver-build', 'workspace': 'w2',
                        'pane': 'w2:p1', 'agent': 'delivery-build', 'session': 'fixture'}
            attempt = self.call('attempt', {**run, 'task': 'build', 'resource': resource}, full=True)['tasks']['build']['attempts'][0]
            payload = {**run, 'task': 'build', 'attempt': attempt['id'],
                       'herdr_bin': str(self.settled_herdr(root))}
            self.trust_attempt(payload)
            self.call('dispatch-intent', {**payload, 'prompt': 'implement'})
            self.bind_fixture_profile(payload)
            report = {'run_id': run['run_id'], 'task': 'build', 'attempt': attempt['id'],
                      'commit': self.git(worktree, 'rev-parse', 'HEAD'),
                      'checks': [{'command': 'fixture', 'result': 'passed'}], 'questions': [],
                      'test_scope': 'none', 'test_evidence': [], 'test_reason': 'No source or test changes',
                      'observed_profile': FIXTURE_PROFILE}
            self.call('report', {**payload, 'report': {**report, 'attempt': 'stale'}}, ok=False)
            self.call('report', {**payload, 'report': report})
            self.assertFalse(self.show(run)['tasks']['build']['verified'])
            self.call('verify', {**payload, 'commit': report['commit'],
                                 'evidence': 'independent fixture check', 'host': resource['session']})
            self.assertTrue(self.show(run)['tasks']['build']['verified'])
            self.assertTrue(Path(attempt['report_path']).is_file())
            self.call('task', {**run, 'task': 'review', 'dependencies': ['build']})
            self.call('attempt', {**run, 'task': 'review', 'resource': {**resource, 'agent': 'review'}})

    def test_recovery_requires_reconciliation_and_persists_two_attempt_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            self.call('task', {**run, 'task': 'build'})
            for index in range(3):
                worktree = root / f'worker{index}'
                branch = f'deliver-build-{index}'
                self.git(repo, 'worktree', 'add', '-q', '-b', branch, str(worktree), 'main')
                resource = {'worktree': str(worktree), 'branch': branch, 'workspace': f'w{index+2}',
                            'pane': f'w{index+2}:p1', 'agent': f'build-{index}', 'session': 'fixture'}
                attempt = self.call('attempt', {**run, 'task': 'build', 'resource': resource}, full=True)['tasks']['build']['attempts'][-1]
                payload = {**run, 'task': 'build', 'attempt': attempt['id']}
                self.trust_attempt(payload)
                self.call('dispatch-intent', {**payload, 'prompt': 'build'})
                evidence = {'session': 'fixture', 'resource': resource, 'agent_state': 'exited',
                            'commit': attempt['base'], 'dispatch': 'not-submitted'}
                self.call('reconcile', {**payload, 'observation': evidence})
                self.call('recover', {**run, 'task': 'build'}, ok=index < 2)
            self.assertEqual(self.show(run)['tasks']['build']['recoveries'], 2)

    def test_existing_work_and_uncertain_dispatch_cannot_be_recovered(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            self.call('task', {**run, 'task': 'build'})
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'deliver-build', str(worktree), 'main')
            resource = {'worktree': str(worktree), 'branch': 'deliver-build', 'workspace': 'w2',
                        'pane': 'w2:p1', 'agent': 'build', 'session': 'fixture'}
            attempt = self.call('attempt', {**run, 'task': 'build', 'resource': resource}, full=True)['tasks']['build']['attempts'][0]
            payload = {**run, 'task': 'build', 'attempt': attempt['id']}
            self.trust_attempt(payload)
            self.call('dispatch-intent', {**payload, 'prompt': 'build'})
            observation = {'session': 'fixture', 'resource': resource, 'agent_state': 'exited',
                           'commit': attempt['base'], 'dispatch': 'uncertain'}
            self.call('reconcile', {**payload, 'observation': observation})
            self.call('recover', {**run, 'task': 'build'}, ok=False)
            (worktree / 'work.txt').write_text('preserve me')
            self.call('reconcile', {**payload, 'observation': {**observation, 'dispatch': 'not-submitted'}})
            self.call('recover', {**run, 'task': 'build'}, ok=False)

    def test_native_prompt_acknowledges_work_without_waiting_for_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            self.call('task', {**run, 'task': 'build'})
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'build', str(worktree), 'main')
            resource = {'worktree': str(worktree), 'branch': 'build', 'workspace': 'w2',
                        'pane': 'w2:p1', 'agent': 'build', 'session': 'fixture'}
            attempt = self.call('attempt', {**run, 'task': 'build', 'resource': resource}, full=True)['tasks']['build']['attempts'][0]
            fake = root / 'herdr'
            fake.write_text('#!/usr/bin/env python3\nimport json,sys\n'
                            'if sys.argv[1:3] == ["agent", "get"]:\n'
                            ' print(json.dumps({"result":{"agent":{"pane_id":"w2:p1",'
                            '"workspace_id":"w2","agent_status":"done","completion_seq":7,'
                            '"agent_session":{"value":"worker"}}}}))\n'
                            'else:\n'
                            ' args=sys.argv[1:]\n'
                            ' # A long task cannot reach the default done/idle wait in time.\n'
                            ' sys.exit(0 if args.count("--until")==2 and '
                            '"working" in args and "blocked" in args else 1)\n')
            fake.chmod(0o700)
            payload = {**run, 'task': 'build', 'attempt': attempt['id'], 'prompt': 'build',
                       'herdr_bin': str(fake), 'worker_session': 'worker', 'timeout_ms': 100}
            self.trust_attempt(payload)
            record = self.call('prompt', payload, full=True)
            actual = record['tasks']['build']['attempts'][0]
            self.assertEqual(actual['status'], 'observed')
            self.assertEqual(actual['completion_baseline'], 7)
            self.assertFalse(record['tasks']['build']['verified'])
            self.call('prompt', payload, ok=False)

    def test_a_stalled_prompt_is_observed_when_the_worker_starts_late(self):
        for later, expected in (('working', 'observed'), ('idle', 'dispatch-uncertain')):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repo, run = self.setup_run(root)
                self.call('task', {**run, 'task': 'build'})
                worktree = root / 'worker'
                self.git(repo, 'worktree', 'add', '-q', '-b', 'build', str(worktree), 'main')
                resource = {'worktree': str(worktree), 'branch': 'build', 'workspace': 'w2',
                            'pane': 'w2:p1', 'agent': 'build', 'session': 'fixture'}
                attempt = self.call('attempt', {**run, 'task': 'build', 'resource': resource}, full=True)['tasks']['build']['attempts'][0]
                fake, prompts = root / 'herdr', root / 'prompts'
                # Herdr gives up after 5 s; a slow harness starts working only afterwards.
                fake.write_text('#!/usr/bin/env python3\nimport json,sys,pathlib\n'
                                f'p=pathlib.Path({str(prompts)!r})\n'
                                'if sys.argv[1:3] == ["agent", "get"]:\n'
                                f' status="{later}" if p.exists() else "idle"\n'
                                ' print(json.dumps({"result":{"agent":{"pane_id":"w2:p1",'
                                '"workspace_id":"w2","agent_status":status,"completion_seq":7,'
                                '"agent_session":{"value":"worker"}}}}))\n'
                                'else:\n'
                                ' p.write_text(p.read_text()+"x" if p.exists() else "x")\n'
                                ' print(json.dumps({"error":{"code":"agent_prompt_stalled"}}),file=sys.stderr)\n'
                                ' sys.exit(1)\n')
                fake.chmod(0o700)
                payload = {**run, 'task': 'build', 'attempt': attempt['id'], 'prompt': 'build',
                           'herdr_bin': str(fake), 'worker_session': 'worker', 'timeout_ms': 1500}
                self.trust_attempt(payload)
                actual = self.call('prompt', payload, full=True)['tasks']['build']['attempts'][0]
                self.assertEqual(actual['status'], expected)
                self.assertEqual(prompts.read_text(), 'x')

    def test_native_prompt_refuses_a_blocked_worker_without_writing_input(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            self.call('task', {**run, 'task': 'build'})
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'build', str(worktree), 'main')
            resource = {'worktree': str(worktree), 'branch': 'build', 'workspace': 'w2',
                        'pane': 'w2:p1', 'agent': 'build', 'session': 'fixture'}
            attempt = self.call('attempt', {**run, 'task': 'build', 'resource': resource}, full=True)['tasks']['build']['attempts'][0]
            fake, log = root / 'herdr', root / 'calls.jsonl'
            fake.write_text('#!/usr/bin/env python3\nimport json,sys\nfrom pathlib import Path\n'
                            f'Path({str(log)!r}).open("a").write(json.dumps(sys.argv[1:])+"\\n")\n'
                            'if sys.argv[1:3] == ["agent", "get"]:\n'
                            ' print(json.dumps({"result":{"agent":{"pane_id":"w2:p1",'
                            '"workspace_id":"w2","agent_status":"blocked",'
                            '"agent_session":{"value":"worker"}}}}))\n'
                            'else: sys.exit(0)\n')
            fake.chmod(0o700)
            payload = {**run, 'task': 'build', 'attempt': attempt['id'], 'prompt': 'build',
                       'herdr_bin': str(fake), 'worker_session': 'worker', 'timeout_ms': 100}
            self.trust_attempt(payload)
            self.assertIn('not ready', self.call('prompt', payload, ok=False))
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual([args for args in calls if args[:2] == ['agent', 'prompt']], [])
            self.assertEqual(self.show(run)['tasks']['build']['attempts'][0]['status'], 'ready')

    def settled_herdr(self, root, status='done', pane='w2:p1', workspace='w2',
                      session='fixture-worker'):
        fake = root / f'settled-herdr-{status}'
        reply = {'result': {'agent': {'pane_id': pane, 'workspace_id': workspace,
                                      'agent_status': status,
                                      'agent_session': {'value': session}}}}
        fake.write_text('#!/usr/bin/env python3\nimport json,sys\n'
                        'if sys.argv[1:3] == ["agent", "get"]:\n'
                        f' print(json.dumps({reply!r}))\n'
                        'else:\n sys.exit(1)\n')
        fake.chmod(0o700)
        return fake

    def provenance_fixture(self, root, kind='behavioral', docs_only=False, bind_profile=True):
        repo, run = self.setup_run(root)
        self.call('task', {**run, 'task': 'build'})
        worker = root / 'worker'
        self.git(repo, 'worktree', 'add', '-q', '-b', 'build', str(worker), 'main')
        resource = {'worktree': str(worker), 'branch': 'build', 'workspace': 'w2',
                    'pane': 'w2:p1', 'agent': 'build', 'session': 'fixture'}
        attempt = self.call('attempt', {**run, 'task': 'build', 'resource': resource}, full=True)['tasks']['build']['attempts'][0]
        payload = {**run, 'task': 'build', 'attempt': attempt['id']}
        self.trust_attempt(payload)
        self.call('dispatch-intent', {**payload, 'prompt': 'build'})
        if bind_profile:
            self.bind_fixture_profile(payload)
        test_path = 'README.md' if docs_only else 'test_feature.py'
        (worker / test_path).write_text('assert actual == expected\n')
        self.git(worker, 'add', test_path)
        self.git(worker, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                 '-c', 'commit.gpgsign=false', 'commit', '-qm', 'test')
        test_commit = self.git(worker, 'rev-parse', 'HEAD')
        feature_path = 'details.md' if docs_only else 'feature.py'
        (worker / feature_path).write_text('actual = expected\n')
        self.git(worker, 'add', feature_path)
        self.git(worker, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                 '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fix')
        tests = [{'path': test_path,
                  'sha256': hashlib.sha256((worker / test_path).read_bytes()).hexdigest()}]
        group = {'id': 'feature', 'kind': kind, 'subject_commit': attempt['base'],
                 'test_commit': test_commit, 'tests': tests, 'reason': 'Approved public CLI seam'}
        report = {'run_id': run['run_id'], 'task': 'build', 'attempt': attempt['id'],
                  'commit': self.git(worker, 'rev-parse', 'HEAD'), 'checks': ['green'], 'questions': [],
                  'test_scope': 'changed', 'test_evidence': [group],
                  'observed_profile': FIXTURE_PROFILE}
        return {**payload, 'herdr_bin': str(self.settled_herdr(root))}, report

    def test_profile_proof_is_required_and_must_match_the_authorized_request(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory), docs_only=True, bind_profile=False)
            planned = FIXTURE_PROFILES['implementer']
            report.update(test_scope='docs-only', test_evidence=[], test_reason='Only Markdown changed',
                          observed_profile=planned)
            self.call('report', {**payload, 'report': report})
            verify = {**payload, 'commit': report['commit'], 'host': 'fixture', 'evidence': 'checked'}
            self.call('verify', verify, ok=False)
            requested = {'harness': 'pi', 'model': 'deepseek/deepseek-flash', 'effort': 'high', 'mode': 'default'}
            proof = {**payload, 'requested_profile': requested, 'observed_profile': requested,
                     'worker_session': 'worker', 'evidence': 'startup', 'availability_verified': True}
            self.call('profile-bind', proof, ok=False)
            self.call('profile-bind', {**proof, 'profile_authorization': 'User selected Pi',
                                      'observed_profile': {**requested, 'effort': 'low'}}, ok=False)
            planned_proof = {**payload, 'observed_profile': planned, 'worker_session': 'worker',
                             'evidence': 'startup', 'availability_verified': True}
            self.call('profile-bind', planned_proof)
            self.call('profile-bind', planned_proof, ok=False)
            record = self.call('verify', verify, full=True)
            attempt = record['tasks']['build']['attempts'][0]
            self.assertEqual(attempt['profile_proof']['observed_profile'], planned)
            self.assertLessEqual(attempt['created_at'], attempt['dispatched_at'])
            self.assertLessEqual(attempt['dispatched_at'], attempt['reported_at'])
            self.assertLessEqual(attempt['reported_at'], attempt['verified_at'])

    def test_report_effective_profile_must_use_the_requested_canonical_vocabulary(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory), docs_only=True)
            report.update(test_scope='docs-only', test_evidence=[], test_reason='Only Markdown changed')
            without = {k: v for k, v in report.items() if k != 'observed_profile'}
            self.assertIn('observed_profile', self.call('report', {**payload, 'report': without}, ok=False))
            for wrong in ({**FIXTURE_PROFILE, 'effort': 'not exposed'},
                          {**FIXTURE_PROFILE, 'mode': 'auto'},
                          {**FIXTURE_PROFILE, 'model': 'gpt-6.1-sol'},
                          {k: v for k, v in FIXTURE_PROFILE.items() if k != 'mode'},
                          {**FIXTURE_PROFILE, 'collaboration_mode': 'default'}):
                self.call('report', {**payload, 'report': {**report, 'observed_profile': wrong}}, ok=False)
            renamed = {k: v for k, v in without.items() if k not in ('model', 'effort', 'mode')}
            renamed.update(model_name=FIXTURE_PROFILE['model'], reasoning_effort='high',
                           collaboration_mode='default')
            self.assertIn('observed_profile', self.call('report', {**payload, 'report': renamed}, ok=False))
            self.assertEqual(self.show(payload)['tasks']['build']['attempts'][0]['status'],
                             'dispatch-uncertain')
            self.call('report', {**payload, 'report': report})

    def test_verification_refuses_a_report_profile_that_differs_from_the_authorized_request(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory), docs_only=True, bind_profile=False)
            report.update(test_scope='docs-only', test_evidence=[], test_reason='Only Markdown changed',
                          observed_profile=FIXTURE_PROFILES['implementer'])
            self.call('report', {**payload, 'report': report})
            changed = {**FIXTURE_PROFILE, 'effort': 'low'}
            self.call('profile-bind', {**payload, 'requested_profile': changed, 'observed_profile': changed,
                       'profile_authorization': 'User selected low effort', 'worker_session': 'worker',
                       'evidence': 'startup', 'availability_verified': True})
            verify = {**payload, 'commit': report['commit'], 'host': 'fixture', 'evidence': 'checked'}
            self.assertIn('report effective profile differs', self.call('verify', verify, ok=False))
            self.assertFalse(self.show(payload)['tasks']['build']['verified'])

    def test_quota_switch_creates_a_new_profile_history_entry_with_authority(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory), docs_only=True)
            report.update(test_scope='docs-only', test_evidence=[], test_reason='Only Markdown changed')
            self.call('report', {**payload, 'report': report})
            replacement = {'harness': 'claude', 'model': 'claude-opus-5-5', 'effort': 'medium', 'mode': 'auto'}
            followup = {**payload, 'evidence': 'Quota blocked; user chose replacement',
                        'requested_profile': replacement}
            self.call('followup', followup, ok=False)
            record = self.call('followup', {**followup, 'profile_authorization': 'User approved quota switch'},
                               full=True)
            old, new = record['tasks']['build']['attempts']
            self.assertEqual(old['profile_proof']['observed_profile']['harness'], 'pi')
            self.assertEqual(new['requested_profile'], replacement)
            self.assertNotIn('profile_proof', new)
            new_payload = {**payload, 'attempt': new['id']}
            self.trust_attempt(new_payload, harness='claude')
            self.call('dispatch-intent', {**new_payload, 'prompt': 'continue'})
            self.bind_fixture_profile(new_payload, replacement, 'replacement-worker')
            actual = self.show(payload)['tasks']['build']['attempts']
            self.assertEqual(actual[0]['profile_proof'], old['profile_proof'])
            self.assertEqual(actual[1]['profile_proof']['worker_session'], 'replacement-worker')

    def runtime_receipt(self, payload, phase, command, ok=True):
        record = self.call('receipt', {**payload, 'group': 'feature', 'phase': phase,
                                       'command': command}, ok=ok, full=ok)
        if not ok:
            return record
        entry = record['tasks']['build']['attempts'][-1]['runtime_receipts'][-1]
        return {'path': entry['path'], 'sha256': entry['sha256']}

    def provenance_receipt(self, root, payload, report, phase, classification, returncode):
        group = report['test_evidence'][0]
        receipt = {key: payload[key] for key in ('run_id', 'task', 'attempt')}
        receipt.update(phase=phase, subject_commit=group['subject_commit'] if phase == 'before' else report['commit'],
                       test_commit=group['test_commit'], tests=group['tests'], command=['fixture-test'],
                       classification=classification, returncode=returncode)
        path = root / (phase + '.json')
        path.write_text(json.dumps(receipt))
        return {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}

    def test_report_requires_test_scope_and_checks_cited_test_objects(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory))
            missing = {k: v for k, v in report.items() if k not in ('test_scope', 'test_evidence')}
            self.call('report', {**payload, 'report': missing}, ok=False)
            for field, value in [('path', 'missing.py'), ('path', '../escape.py'), ('sha256', '0' * 64)]:
                invalid = json.loads(json.dumps(report))
                invalid['test_evidence'][0]['tests'][0][field] = value
                self.call('report', {**payload, 'report': invalid}, ok=False)
            invalid = json.loads(json.dumps(report))
            invalid['test_evidence'][0]['subject_commit'] = report['commit']
            self.call('report', {**payload, 'report': invalid}, ok=False)
            self.call('report', {**payload, 'report': report})

    def test_validate_report_matches_registration_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload, report = self.provenance_fixture(root)
            state = Path(payload['state_root']) / payload['run_id'] / 'run.json'
            before = state.read_bytes()
            result = self.call('validate-report', {**payload, 'report': report})
            self.assertEqual(result, {'valid': True, 'sha256': hashlib.sha256(
                json.dumps(report, sort_keys=True, separators=(',', ':')).encode()).hexdigest()})
            self.assertEqual(state.read_bytes(), before, 'a dry run must not write the run record')
            attempt = self.show(payload)['tasks']['build']['attempts'][0]
            self.assertFalse(Path(attempt['report_path']).exists())
            self.assertNotIn('report_refusal', attempt)
            self.assertEqual(attempt['status'], 'dispatch-uncertain')
            Path(attempt['report_path']).write_text(json.dumps(report))
            self.assertEqual(self.call('validate-report', {
                **payload, 'report_path': attempt['report_path']})['valid'], True)
            self.assertEqual(state.read_bytes(), before)

    def test_validate_report_returns_the_same_findings_registration_would(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory))
            missing_checks = {k: v for k, v in report.items() if k != 'checks'}
            missing_evidence = {k: v for k, v in report.items() if k not in ('test_scope', 'test_evidence')}
            missing_group = {**report, 'test_evidence': []}
            non_string = json.loads(json.dumps(report))
            non_string['test_evidence'][0]['id'] = 7
            incoherent = json.loads(json.dumps(report))
            incoherent['test_evidence'][0]['tests'][0]['sha256'] = '0' * 64
            for invalid in (missing_checks, missing_evidence, missing_group, non_string, incoherent):
                dry = self.call('validate-report', {**payload, 'report': invalid}, ok=False)
                registered = self.call('report', {**payload, 'report': invalid}, ok=False)
                self.assertEqual(dry, registered, 'dry run must return the registration finding')
            self.assertEqual(self.call('validate-report', {**payload, 'report': report})['valid'], True)
            self.assertEqual(self.call('report', {**payload, 'report': report}, full=True)['tasks']['build']
                             ['attempts'][0]['status'], 'reported')

    def test_a_registered_report_is_sealed_and_mutation_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory), docs_only=True)
            report.update(test_scope='docs-only', test_evidence=[], test_reason='Only Markdown changed')
            attempt = self.call('report', {**payload, 'report': report}, full=True)['tasks']['build']['attempts'][0]
            self.assertIn('report_seal', attempt, 'registration must seal the canonical report snapshot')
            seal = attempt['report_seal']
            self.assertEqual(seal['snapshot'], report)
            self.assertEqual(seal['sha256'], hashlib.sha256(json.dumps(
                report, sort_keys=True, separators=(',', ':')).encode()).hexdigest())
            path = Path(attempt['report_path'])
            mutated = json.loads(path.read_text())
            mutated.update(checks=['tampered'], questions=['added after registration'])
            path.write_text(json.dumps(mutated))
            verify = {**payload, 'commit': report['commit'], 'host': 'fixture', 'evidence': 'independent'}
            self.assertIn('report changed after registration', self.call('verify', verify, ok=False))
            self.assertIn('report changed after registration', self.call(
                'followup', {**payload, 'evidence': 'correction'}, ok=False))
            self.assertFalse(self.show(payload)['tasks']['build']['verified'])
            path.write_text(json.dumps(report))
            self.call('verify', verify)

    def test_report_registration_requires_fresh_native_settlement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload, report = self.provenance_fixture(root)
            attempt = self.show(payload)['tasks']['build']['attempts'][0]
            Path(attempt['report_path']).write_text(json.dumps(report))
            claimed = {**payload, 'herdr_bin': str(self.settled_herdr(root, status='working')),
                       'settlement': {'state': 'idle'}}
            message = self.call('report', {**claimed, 'report': report}, ok=False)
            self.assertIn('worker is working', message)
            self.assertNotIn('report_refusal', self.show(payload)['tasks']['build']['attempts'][0])
            self.assertNotIn('report_seal', self.show(payload)['tasks']['build']['attempts'][0])
            asynchronous = self.call('report', {
                **claimed, 'report': report,
                'asynchronous_contract': 'worker still running; asynchronous report approved in the plan'}, full=True)
            settlement = asynchronous['tasks']['build']['attempts'][0]['report_settlement']
            self.assertEqual(settlement['asynchronous_contract'],
                             'worker still running; asynchronous report approved in the plan')
            self.assertIn('at', settlement)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload, report = self.provenance_fixture(root)
            settled = self.call('report', {**payload, 'report': report}, full=True)
            observation = settled['tasks']['build']['attempts'][0]['report_settlement']
            self.assertEqual(observation['agent_status'], 'done')
            self.assertEqual(observation['commit'], report['commit'])
            self.assertEqual(observation['pane'], 'w2:p1')

    def test_report_settlement_requires_two_idle_samples_and_the_bound_session(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload, report = self.provenance_fixture(root)
            other = self.settled_herdr(root, session='other-worker')
            self.assertIn('another worker session', self.call(
                'report', {**payload, 'herdr_bin': str(other), 'report': report}, ok=False))
            idle = self.settled_herdr(root, status='idle')
            settled = self.call('report', {**payload, 'herdr_bin': str(idle),
                                           'settlement_poll_s': 0.01, 'report': report}, full=True)
            self.assertEqual(settled['tasks']['build']['attempts'][0]['report_settlement']
                             ['agent_status'], 'idle')

    def test_report_will_not_settle_over_background_work_in_the_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory))
            worktree = Path(self.show(payload)['tasks']['build']['attempts'][0]
                            ['resource']['worktree'])
            process = subprocess.Popen(['bash', '-c', 'exec -a pytest-sleeper sleep 5'], cwd=worktree)
            try:
                time.sleep(0.2)
                message = self.call('report', {**payload, 'report': report}, ok=False)
                self.assertIn('background work', message)
            finally:
                process.terminate()
                process.wait()

    def test_report_validation_rejects_nonobjects_and_empty_checks_with_same_findings(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory))
            for candidate in ([], 'report', 7):
                dry = self.call('validate-report', {**payload, 'report': candidate}, ok=False)
                registered = self.call('report', {**payload, 'report': candidate}, ok=False)
                self.assertEqual(dry, registered, 'nonobject findings must match')
                self.assertIn('report must be a JSON object', dry)
                self.assertNotIn('Traceback', dry)
            attempt = self.show(payload)['tasks']['build']['attempts'][0]
            self.assertNotIn('report_refusal', attempt, 'nonobjects must not be journaled')
            for checks in ([], None, 'passed'):
                dry = self.call('validate-report', {**payload, 'report': {**report, 'checks': checks}}, ok=False)
                registered = self.call('report', {**payload, 'report': {**report, 'checks': checks}}, ok=False)
                self.assertEqual(dry, registered, 'empty/non-list checks findings must match')
                self.assertIn('checks must be a nonempty list', dry)
            refused = self.show(payload)['tasks']['build']['attempts'][0]
            self.assertEqual(refused['report_refusal']['message'], 'checks must be a nonempty list')
            self.assertEqual(refused['report_refusal']['commit'], report['commit'])
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory))
            missing_commit = {k: v for k, v in report.items() if k != 'commit'}
            dry = self.call('validate-report', {**payload, 'report': missing_commit}, ok=False)
            registered = self.call('report', {**payload, 'report': missing_commit}, ok=False)
            self.assertEqual(dry, registered, 'missing commit findings must match')
            self.assertIn('report commit mismatch', dry)
            stale = {**report, 'attempt': 'stale'}
            self.assertEqual(self.call('validate-report', {**payload, 'report': stale}, ok=False),
                             self.call('report', {**payload, 'report': stale}, ok=False))
            attempt = self.show(payload)['tasks']['build']['attempts'][0]
            self.assertNotIn('report_refusal', attempt, 'invalid identity or commit must not be journaled')
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory))
            zero = {**report, 'test_evidence': [{'id': 7}]}
            self.call('report', {**payload, 'report': zero}, ok=False)
            attempt = self.show(payload)['tasks']['build']['attempts'][0]
            self.assertEqual(attempt['report_refusal']['message'], 'test provenance needs unique group ids')
            self.assertEqual(attempt['report_refusal']['commit'], report['commit'])

    def test_report_cannot_register_a_body_that_differs_only_by_canonical_encoding(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory))
            path = Path(self.show(payload)['tasks']['build']['attempts'][0]['report_path'])
            path.write_text(json.dumps({**report, 'checks': [True]}))
            self.assertIn('report is immutable', self.call(
                'validate-report', {**payload, 'report': {**report, 'checks': [1]}}, ok=False))
            message = self.call('report', {**payload, 'settlement': {'state': 'done'},
                                           'report': {**report, 'checks': [1]}}, ok=False)
            self.assertIn('report is immutable', message)
            self.assertEqual(self.show(payload)['tasks']['build']['attempts'][0]['status'],
                             'dispatch-uncertain')

    def test_validate_report_does_not_create_a_missing_state_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload, report = self.provenance_fixture(root)
            missing = root / 'absent-state'
            message = self.call('validate-report', {
                **payload, 'state_root': str(missing), 'report': report}, ok=False)
            self.assertIn('state root missing', message)
            self.assertFalse(missing.exists())

    def test_verification_requires_matching_independent_assertion_receipts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload, report = self.provenance_fixture(root)
            self.call('report', {**payload, 'report': report})
            verify = {**payload, 'commit': report['commit'], 'host': 'fixture', 'evidence': 'independent run'}
            self.call('verify', verify, ok=False)
            after = self.provenance_receipt(root, payload, report, 'after', 'passed', 0)
            for classification, rc in [('fixture-error', 127), ('tool-error', 1), ('passed', 0),
                                       ('assertion-failure', True)]:
                before = self.provenance_receipt(root, payload, report, 'before', classification, rc)
                self.call('verify', {**verify, 'test_results': [{'id': 'feature', 'before': before, 'after': after}]}, ok=False)
            before = self.provenance_receipt(root, payload, report, 'before', 'assertion-failure', 1)
            results = [{'id': 'feature', 'before': before, 'after': after}]
            before_path = Path(before['path'])
            original = before_path.read_bytes()
            before_path.write_bytes(original + b' ')
            self.call('verify', {**verify, 'test_results': results}, ok=False)
            before_path.write_bytes(original)
            wrong_context = json.loads(original)
            wrong_context['subject_commit'] = report['commit']
            before_path.write_text(json.dumps(wrong_context))
            bad = {**before, 'sha256': hashlib.sha256(before_path.read_bytes()).hexdigest()}
            self.call('verify', {**verify, 'test_results': [{'id': 'feature', 'before': bad, 'after': after}]}, ok=False)
            before_path.write_bytes(original)
            # A well-formed receipt the runtime did not produce claims an exit status nobody observed.
            self.assertIn('runtime receipt command', self.call('verify', {**verify, 'test_results': results}, ok=False))
            self.assertFalse(self.show(payload)['tasks']['build']['verified'])
            exists = ['sh', '-c', 'test -f feature.py']
            results = [{'id': 'feature', 'before': self.runtime_receipt(payload, 'before', exists),
                        'after': self.runtime_receipt(payload, 'after', exists)}]
            self.call('verify', {**verify, 'test_results': results})
            self.assertTrue(self.show(payload)['tasks']['build']['verified'])

    def test_receipt_command_records_the_exit_status_it_observed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload, report = self.provenance_fixture(root)
            self.call('report', {**payload, 'report': report})
            # The cited test file is copied in for the before phase, so the base run sees it.
            self.runtime_receipt(payload, 'before', ['sh', '-c', 'test -f test_feature.py || exit 7; test -f feature.py'])
            entry = self.show(payload)['tasks']['build']['attempts'][-1]['runtime_receipts'][-1]
            self.assertEqual((entry['returncode'], entry['classification']), (1, 'assertion-failure'))
            receipt = json.loads(Path(entry['path']).read_text())
            self.assertEqual(receipt['subject_commit'], report['test_evidence'][0]['subject_commit'])
            self.assertEqual(receipt['producer'], 'deliver-runtime receipt')
            self.assertEqual(receipt['failure_excerpt'], [])
            # A behavioral group that passes on the base, or fails at the tip, gets no receipt.
            self.assertIn('must pass', self.runtime_receipt(payload, 'after', ['false'], ok=False))
            self.runtime_receipt(payload, 'before', ['true'], ok=False)
            self.runtime_receipt(payload, 'after', ['true'])
            self.assertNotIn('failure_excerpt', json.loads(Path(self.show(payload)['tasks']['build']['attempts'][-1]
                                                                ['runtime_receipts'][-1]['path']).read_text()))
            self.call('receipt', {**payload, 'group': 'missing', 'phase': 'after', 'command': ['true']}, ok=False)
            self.call('receipt', {**payload, 'group': 'feature', 'phase': 'after', 'command': 'true'}, ok=False)
            self.assertEqual(self.git(root / 'repo', 'worktree', 'list').count('\n'), 1)

    def test_failing_receipt_keeps_a_bounded_excerpt_of_its_error_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory))
            self.call('report', {**payload, 'report': report})
            script = ('printf "noise\\n\\033[31mTestingLibraryElementError: Unable to find region\\033[0m\\n"; '
                      'for i in $(seq 40); do echo "AssertionError: line $i $(printf x%.0s $(seq 300))"; done; exit 1')
            self.runtime_receipt(payload, 'before', ['sh', '-c', script])
            entry = self.show(payload)['tasks']['build']['attempts'][-1]['runtime_receipts'][-1]
            excerpt = json.loads(Path(entry['path']).read_text())['failure_excerpt']
            self.assertEqual(excerpt[0], 'TestingLibraryElementError: Unable to find region')
            self.assertEqual(len(excerpt), 12)
            self.assertTrue(all(len(line) <= 200 for line in excerpt))
            self.assertNotIn('failure_excerpt', entry)

    def test_guards_and_bootstrap_absence_are_explicit_exceptions(self):
        for kind, classification, rc in [('guard', 'passed', 0), ('bootstrap', 'bootstrap-absence', 1)]:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                payload, report = self.provenance_fixture(root, kind)
                self.call('report', {**payload, 'report': report})
                before = self.runtime_receipt(payload, 'before', ['true'] if kind == 'guard'
                                              else ['sh', '-c', 'test -f feature.py'])
                after = self.runtime_receipt(payload, 'after', ['true'])
                self.call('verify', {**payload, 'commit': report['commit'], 'host': 'fixture', 'evidence': 'checked',
                                     'test_results': [{'id': 'feature', 'before': before, 'after': after}]})

    def test_no_test_exemptions_require_a_reason_and_docs_only_rejects_code(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory))
            report.update(test_scope='none', test_evidence=[])
            self.call('report', {**payload, 'report': report}, ok=False)
            report.update(test_scope='docs-only', test_reason='Documentation only')
            self.call('report', {**payload, 'report': report}, ok=False)
            report.update(test_scope='none', test_reason='No new tests')
            self.call('report', {**payload, 'report': report}, ok=False)

    def test_docs_only_report_needs_no_behavioral_red(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory), docs_only=True)
            report.update(test_scope='docs-only', test_evidence=[], test_reason='Only Markdown changed')
            self.call('report', {**payload, 'report': report})
            self.call('verify', {**payload, 'commit': report['commit'], 'host': 'fixture', 'evidence': 'links checked'})

    def test_orchestrator_rebase_keeps_the_reported_patches_verifiable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload, report = self.provenance_fixture(root, docs_only=True)
            report.update(test_scope='docs-only', test_evidence=[], test_reason='Only Markdown changed')
            self.call('report', {**payload, 'report': report})
            repo, worker = root / 'repo', root / 'worker'
            commit = ['-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                      '-c', 'commit.gpgsign=false', 'commit', '-qm']
            (repo / 'other.md').write_text('landed meanwhile\n')
            self.git(repo, 'add', 'other.md')
            self.git(repo, *commit, 'other ticket')
            onto = self.git(repo, 'rev-parse', 'main')
            self.git(worker, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'rebase', '-q', onto)
            rebased = self.git(worker, 'rev-parse', 'HEAD')
            verify = {**payload, 'commit': rebased, 'host': 'fixture', 'evidence': 'checked on rebased tip'}
            self.call('verify', verify, ok=False)
            claim = {**payload, 'onto': onto, 'commit': rebased, 'evidence': 'git rebase onto main'}
            self.call('rebased', {**claim, 'onto': report['commit']}, ok=False)
            self.call('rebased', claim)
            # A rebase that changes what a patch does is the worker's repair, not a landing step.
            (worker / 'details.md').write_text('different content\n')
            self.git(worker, 'add', 'details.md')
            self.git(worker, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-q', '--amend', '--no-edit')
            changed = self.git(worker, 'rev-parse', 'HEAD')
            self.assertIn('patches differ',
                          self.call('rebased', {**claim, 'commit': changed}, ok=False))
            self.git(worker, 'reset', '-q', '--hard', rebased)
            self.call('verify', {**verify, 'commit': report['commit']}, ok=False)
            self.call('verify', verify)
            self.assertTrue(self.show(payload)['tasks']['build']['verified'])

    def test_a_failing_rebased_tip_can_go_back_to_the_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload, report = self.provenance_fixture(root, docs_only=True)
            report.update(test_scope='docs-only', test_evidence=[], test_reason='Only Markdown changed')
            self.call('report', {**payload, 'report': report})
            repo, worker = root / 'repo', root / 'worker'
            (repo / 'other.md').write_text('landed meanwhile\n')
            self.git(repo, 'add', 'other.md')
            self.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-qm', 'other ticket')
            onto = self.git(repo, 'rev-parse', 'main')
            self.git(worker, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'rebase', '-q', onto)
            rebased = self.git(worker, 'rev-parse', 'HEAD')
            self.call('rebased', {**payload, 'onto': onto, 'commit': rebased, 'evidence': 'rebase'})
            record = self.call('followup', {**payload, 'evidence': 'suite fails on the rebased tip'},
                               full=True)
            self.assertEqual(record['tasks']['build']['attempts'][-1]['base'], rebased)

    def orca_rebase_fixture(self, root, contract=1):
        repo, prior = self.setup_run(root)
        profile = {'harness': 'codex', 'model': 'gpt-6.1-sol', 'effort': 'medium'}
        record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
            'host': {'host': 'orca', 'session': 'runtime', 'pane': 'caller'},
            'orca_contract': contract, 'profiles': {'implementer': profile},
            'purpose': 'implement', 'base': 'main', 'branch': 'new'})
        run = {**prior, 'run_id': record['run_id']}
        self.call('approve', {**run, 'approved': {'tickets': ['T-1']}, 'evidence': 'fixture tickets'})
        worktree = root / 'worker'
        self.git(repo, 'worktree', 'add', '-q', '-b', 'build', str(worktree), 'main')
        intent = {**run, 'job': 'build', 'request_id': 'req', 'native_run': 'native',
                  'native_task': 'task', 'role': 'implementer', 'worktree': str(worktree),
                  'branch': 'build', 'base': record['baseline']}
        output = None
        if contract >= 2:
            artifact = root / 'state' / record['run_id'] / 'build.md'
            artifact.write_text('worker report\n')
            output = artifact.with_name('check.txt')
            output.write_text('independent check passed\n')
            intent['packet'] = {
                'target': 'the ticket worktree at its reported commit',
                'change': 'add details.md', 'constraints': 'local only; no publishing',
                'ownership': 'report only', 'acceptance': 'details.md holds the reported text',
                'purpose': 'implementation', 'profile': dict(profile),
                'report_path': str(artifact),
                'verification_commands': [['git', 'diff', '--check']]}
        self.call('orca-intent', intent)
        self.call('orca-receipt', {**intent, 'dispatch': 'dispatch', 'evidence': 'native receipt'})
        (worktree / 'details.md').write_text('reported work\n')
        self.git(worktree, 'add', 'details.md')
        self.git(worktree, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                 '-c', 'commit.gpgsign=false', 'commit', '-qm', 'details')
        report = {**intent, 'dispatch': 'dispatch', 'outcome': 'succeeded',
                  'commit': self.git(worktree, 'rev-parse', 'HEAD'),
                  'checks': ['tests green'], 'questions': [], 'evidence': 'matching worker_done'}
        if contract >= 2:
            report['artifact_path'] = str(artifact)
        self.call('orca-report', report)
        return repo, run, record, worktree, report, output

    def test_orca_orchestrator_rebase_keeps_the_reported_patches_verifiable(self):
        for contract in (1, 2):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repo, run, _, worker, report, output = self.orca_rebase_fixture(root, contract)
                (repo / 'other.md').write_text('landed meanwhile\n')
                self.git(repo, 'add', 'other.md')
                self.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                         '-c', 'commit.gpgsign=false', 'commit', '-qm', 'other ticket')
                onto = self.git(repo, 'rev-parse', 'main')
                self.git(worker, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                         '-c', 'commit.gpgsign=false', 'rebase', '-q', onto)
                rebased = self.git(worker, 'rev-parse', 'HEAD')
                verify = {**run, 'job': 'build', 'dispatch': 'dispatch', 'commit': rebased,
                          'host': 'runtime', 'evidence': 'checked on the rebased tip'}
                if contract >= 2:
                    verify['verification'] = {'stage': 'implementer', 'checks': [{
                        'argv': ['git', 'diff', '--check'], 'exit_code': 0,
                        'commit': rebased, 'output_path': str(output)}]}
                self.call('orca-verify', verify, ok=False)
                claim = {**run, 'job': 'build', 'onto': onto, 'commit': rebased,
                         'evidence': 'git rebase onto main'}
                self.call('orca-rebased', {**claim, 'onto': report['commit']}, ok=False)
                self.call('orca-rebased', claim)
                # A rebase that changes what a patch does is the worker's repair, not a landing step.
                (worker / 'details.md').write_text('different content\n')
                self.git(worker, 'add', 'details.md')
                self.git(worker, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                         '-c', 'commit.gpgsign=false', 'commit', '-q', '--amend', '--no-edit')
                changed = self.git(worker, 'rev-parse', 'HEAD')
                self.assertIn('patches differ',
                              self.call('orca-rebased', {**claim, 'commit': changed}, ok=False))
                self.git(worker, 'reset', '-q', '--hard', rebased)
                self.call('orca-verify', {**verify, 'commit': report['commit']}, ok=False)
                self.call('orca-verify', verify)
                self.assertTrue(self.show(run)['orca_jobs']['build']['verified'])

    def test_orca_rebase_refuses_a_conflicted_tip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run, _, worker, report, _ = self.orca_rebase_fixture(root)
            (repo / 'details.md').write_text('landed meanwhile\n')
            self.git(repo, 'add', 'details.md')
            self.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-qm', 'other ticket')
            onto = self.git(repo, 'rev-parse', 'main')
            conflict = subprocess.run(['git', '-C', str(worker), 'rebase', onto],
                                      text=True, capture_output=True, check=False)
            self.assertNotEqual(conflict.returncode, 0)
            self.call('orca-rebased', {**run, 'job': 'build', 'onto': onto,
                                       'commit': report['commit'], 'evidence': 'rebase'}, ok=False)
            self.git(worker, 'rebase', '--abort')
            self.assertNotIn('rebased', self.show(run)['orca_jobs']['build'])

    def test_legacy_records_do_not_require_new_fields_but_validate_opted_in_proof(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory), bind_profile=False)
            path = Path(payload['state_root']) / payload['run_id'] / 'run.json'
            record = json.loads(path.read_text())
            record.pop('test_contract', None)
            record.pop('profile_contract', None)
            path.write_text(json.dumps(record))
            invalid = json.loads(json.dumps(report))
            invalid['test_evidence'][0]['tests'][0]['path'] = 'missing.py'
            self.call('report', {**payload, 'report': invalid}, ok=False)
            legacy = {k: v for k, v in report.items() if k not in ('test_scope', 'test_evidence')}
            self.call('report', {**payload, 'report': legacy})
            stored = json.loads(path.read_text())
            stored['tasks']['build']['attempts'][0].pop('report_seal')
            path.write_text(json.dumps(stored))
            self.call('verify', {**payload, 'commit': legacy['commit'], 'host': 'fixture', 'evidence': 'legacy independent check'})

    def test_native_prompt_timeout_is_durable_and_never_resubmitted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            self.call('task', {**run, 'task': 'build'})
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'deliver-build', str(worktree), 'main')
            resource = {'worktree': str(worktree), 'branch': 'deliver-build', 'workspace': 'w2',
                        'pane': 'w2:p1', 'agent': 'build', 'session': 'fixture'}
            attempt = self.call('attempt', {**run, 'task': 'build', 'resource': resource}, full=True)['tasks']['build']['attempts'][0]
            fake = root / 'herdr'
            log = root / 'calls.jsonl'
            fake.write_text('#!/usr/bin/env python3\nimport json,sys\nfrom pathlib import Path\n'
                            f'log=Path({str(log)!r})\n'
                            'with log.open("a") as f: f.write(json.dumps(sys.argv[1:])+"\\n")\n'
                            'if sys.argv[1:3] == ["agent", "get"]:\n'
                            ' print(json.dumps({"result":{"agent":{"pane_id":"w2:p1",'
                            '"workspace_id":"w2","agent_status":"idle",'
                            '"agent_session":{"value":"worker-session"}}}}))\n'
                            'else: sys.exit(1)\n')
            fake.chmod(0o700)
            payload = {**run, 'task': 'build', 'attempt': attempt['id'], 'prompt': 'literal; $(no shell)',
                       'herdr_bin': str(fake), 'worker_session': 'worker-session', 'timeout_ms': 100}
            self.trust_attempt(payload)
            record = self.call('prompt', payload, full=True)
            self.assertEqual(record['tasks']['build']['attempts'][0]['status'], 'dispatch-uncertain')
            self.call('prompt', payload, ok=False)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            prompts = [args for args in calls if args[:2] == ['agent', 'prompt']]
            self.assertEqual(len(prompts), 1)
            self.assertEqual(prompts[0][2:4], ['w2:p1', 'literal; $(no shell)'])

    def test_cleanup_checks_tree_landing_and_preserves_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            self.call('task', {**run, 'task': 'build'})
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'deliver-build', str(worktree), 'main')
            resource = {'worktree': str(worktree), 'branch': 'deliver-build', 'workspace': 'w2',
                        'pane': 'w2:p1', 'agent': 'build', 'session': 'fixture'}
            attempt = self.call('attempt', {**run, 'task': 'build', 'resource': resource}, full=True)['tasks']['build']['attempts'][0]
            payload = {**run, 'task': 'build', 'attempt': attempt['id'],
                       'herdr_bin': str(self.settled_herdr(root))}
            self.trust_attempt(payload)
            self.call('dispatch-intent', {**payload, 'prompt': 'build'})
            self.bind_fixture_profile(payload)
            self.call('cleanup-check', {**payload, 'observation': resource, 'landed': 'main'}, ok=False)
            report = {'run_id': run['run_id'], 'task': 'build', 'attempt': attempt['id'],
                      'commit': attempt['base'], 'checks': ['passed'], 'questions': [],
                      'test_scope': 'none', 'test_evidence': [], 'test_reason': 'No source or test changes',
                      'observed_profile': FIXTURE_PROFILE}
            self.call('report', {**payload, 'report': report})
            self.call('verify', {**payload, 'commit': report['commit'], 'host': 'fixture', 'evidence': 'checked'})
            self.call('cleanup-check', {**payload, 'observation': {**resource, 'pane': 'another'}, 'landed': 'main'}, ok=False)
            self.call('cleanup-check', {**payload, 'observation': resource, 'landed': 'main'})
            (worktree / 'preserve').write_text('dirty')
            self.call('cleanup-check', {**payload, 'observation': resource, 'landed': 'main'}, ok=False)
            self.assertTrue(Path(attempt['report_path']).exists())

    def test_single_writer_lock_rejects_another_process(self):
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            self.call('task', {**run, 'task': 'build'})
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'build', str(worktree), 'main')
            resource = {'worktree': str(worktree), 'branch': 'build', 'workspace': 'w2',
                        'pane': 'w2:p1', 'agent': 'build', 'session': 'fixture'}
            attempt = self.call('attempt', {**run, 'task': 'build', 'resource': resource}, full=True)['tasks']['build']['attempts'][0]
            fake, submitted, release = root / 'herdr', root / 'submitted', root / 'release'
            fake.write_text('#!/usr/bin/env python3\nimport json,sys,time\nfrom pathlib import Path\n'
                            'if sys.argv[1:3] == ["agent", "get"]:\n'
                            ' print(json.dumps({"result":{"agent":{"pane_id":"w2:p1",'
                            '"workspace_id":"w2","agent_status":"idle",'
                            '"agent_session":{"value":"worker"}}}}))\n'
                            'else:\n'
                            f' Path({str(submitted)!r}).touch()\n'
                            f' while not Path({str(release)!r}).exists(): time.sleep(0.01)\n'
                            ' sys.exit(1)\n')
            fake.chmod(0o700)
            payload = {**run, 'task': 'build', 'attempt': attempt['id'], 'prompt': 'build',
                       'worker_session': 'worker', 'herdr_bin': str(fake), 'timeout_ms': 5000}
            self.trust_attempt(payload)
            process = subprocess.Popen(['python3', str(SCRIPT), 'prompt'], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                process.stdin.write(json.dumps(payload))
                process.stdin.close()
                deadline = time.monotonic() + 5
                while not submitted.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(submitted.exists(), 'recording Herdr did not receive prompt')
                self.assertIn('another orchestrator', self.call('task', {**run, 'task': 'other'}, ok=False))
            finally:
                release.touch()
                process.wait(timeout=10)
                process.stdout.close()
                process.stderr.close()
            self.assertNotIn('other', self.show(run)['tasks'])

    def test_dependency_frontier_and_parallel_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            for index in range(4):
                self.call('task', {**run, 'task': f'task{index}'})
                worktree = root / f'worker{index}'
                branch = f'deliver-{index}'
                self.git(repo, 'worktree', 'add', '-q', '-b', branch, str(worktree), 'main')
                resource = {'worktree': str(worktree), 'branch': branch, 'workspace': f'w{index}',
                            'pane': f'w{index}:p1', 'agent': f'worker{index}', 'session': 'fixture'}
                self.call('attempt', {**run, 'task': f'task{index}', 'resource': resource}, ok=index < 3)
            self.call('task', {**run, 'task': 'dependent', 'dependencies': ['task0']})
            self.call('attempt', {**run, 'task': 'dependent', 'resource': resource}, ok=False)

    def test_attempt_accepts_only_commit_ids_as_approved_base(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            baseline = self.show(run)['baseline']
            build = self.stage_task(root, repo, run, 'build', pane='w2:p1')
            self.assertEqual(self.show(build)['tasks']['build']['attempts'][0]['base'], baseline)
            self.seal_task(build)
            self.call('task', {**run, 'task': 'review'})
            worktree, branch = root / 'wt-review', 'b-review'
            self.git(repo, 'worktree', 'add', '-q', '-b', branch, str(worktree), 'main')
            first = self.commit_work(worktree)
            self.git(repo, '-c', 'tag.gpgSign=false', 'tag', 'review-base', first)
            # A hex-looking ref name passes the spelling check, so it must fail the identity check.
            hexname = 'c0ffee01' if first.startswith('c0ffee00') else 'c0ffee00'
            hextag = 'deadbeee' if first.startswith('deadbeef') else 'deadbeef'
            self.git(repo, 'branch', hexname, first)
            self.git(repo, '-c', 'tag.gpgSign=false', 'tag', hextag, first)
            self.assertFalse(first.startswith(hexname))
            self.assertFalse(first.startswith(hextag))
            resource = {'worktree': str(worktree), 'branch': branch, 'workspace': 'w3',
                        'pane': 'w3:p1', 'agent': 'agent-review', 'session': 'fixture'}
            review = {**run, 'task': 'review', 'resource': resource}
            self.assertIn('worker base differs from approved baseline',
                          self.call('attempt', review, ok=False))
            # A branch or tag naming the worktree HEAD would pass every time; only a commit ID opens it.
            for value in (hexname, hextag, branch, 'review-base', 'main', 12345, 'missing-ref'):
                refusal = self.call('attempt', {**review, 'approved_base': value}, ok=False)
                self.assertIn('approved_base', refusal)
                self.assertNotIn('Traceback', refusal)
            self.assertIn('commit ID', self.call('attempt', {**review, 'approved_base': branch}, ok=False))
            self.assertIn('does not resolve to a commit',
                          self.call('attempt', {**review, 'approved_base': 'abcdef0'}, ok=False))
            short = self.git(worktree, 'rev-parse', '--short', 'HEAD')
            self.assertLess(len(short), 40)
            attempt = self.call('attempt', {**review, 'approved_base': short}, full=True)
            review_attempt = attempt['tasks']['review']['attempts'][-1]
            self.assertEqual(review_attempt['base'], first)
            payload = {**run, 'task': 'review', 'attempt': review_attempt['id']}
            self.trust_attempt(payload)
            self.call('dispatch-intent', {**payload, 'prompt': 'review the build'})
            self.seal_task(payload)
            second = self.commit_work(worktree, 'second.txt')
            self.call('task', {**run, 'task': 'qa', 'dependencies': ['review']})
            qa = {**run, 'task': 'qa', 'resource': {**resource, 'workspace': 'w4',
                                                    'pane': 'w4:p1', 'agent': 'agent-qa'}}
            self.assertIn('worker base differs from approved baseline',
                          self.call('attempt', {**qa, 'approved_base': short}, ok=False))
            attempt = self.call('attempt', {**qa, 'approved_base': second}, full=True)
            qa_base = attempt['tasks']['qa']['attempts'][-1]['base']
            self.assertEqual(qa_base, second)
            self.assertEqual(len(qa_base), 40)

    def test_attempt_dependency_refusal_names_blocking_tasks_and_states(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            self.registering_task(run, 'dep_none')
            reported = self.stage_task(root, repo, run, 'dep_reported', pane='w2:p1')
            report = self.seal_task(reported, verify=False)
            abandoned = self.stage_task(root, repo, run, 'dep_abandoned', pane='w3:p1')
            self.call('abandon', {**abandoned, 'evidence': 'the worker produced nothing usable',
                                  'user_decision': 'the user dropped this dependency'})
            self.call('task', {**run, 'task': 'dependent',
                               'dependencies': ['dep_none', 'dep_reported', 'dep_abandoned']})
            worktree, branch = root / 'wt-dependent', 'b-dependent'
            self.git(repo, 'worktree', 'add', '-q', '-b', branch, str(worktree), 'main')
            resource = {'worktree': str(worktree), 'branch': branch, 'workspace': 'w4',
                        'pane': 'w4:p1', 'agent': 'agent-dependent', 'session': 'fixture'}
            refusal = self.call('attempt', {**run, 'task': 'dependent', 'resource': resource},
                               ok=False)
            self.assertIn('dependencies incomplete', refusal)
            for named in ('dep_none (no attempt)', 'dep_reported (reported but unverified)',
                          'dep_abandoned (abandoned)'):
                self.assertIn(named, refusal)
            self.call('verify', {**reported, 'commit': report['commit'], 'host': 'fixture',
                                 'evidence': 'independent fixture check'})
            ready = self.attempt_task(root, repo, run, 'dep_none', pane='w5:p1', dispatch=False)
            self.call('task', {**run, 'task': 'dependent_two',
                               'dependencies': ['dep_reported', 'dep_none']})
            dependent_two = {**run, 'task': 'dependent_two', 'resource': resource}
            refusal = self.call('attempt', dependent_two, ok=False)
            self.assertIn('dependencies incomplete', refusal)
            self.assertIn('dep_none (ready)', refusal)
            self.assertNotIn('dep_reported', refusal)
            self.call('dispatch-intent', {**ready, 'prompt': 'work on dep_none'})
            self.seal_task(ready)
            attempt = self.call('attempt', dependent_two, full=True)
            self.assertEqual(attempt['tasks']['dependent_two']['attempts'][-1]['base'],
                             self.show(run)['baseline'])

    def test_resource_mutation_intents_require_reconciliation(self):
        with tempfile.TemporaryDirectory() as directory:
            _, run = self.setup_run(Path(directory))
            intent = {**run, 'operation_id': 'create-build', 'operation': 'worktree-create',
                      'target': {'branch': 'deliver-build', 'path': '/fixture/build'}}
            self.call('operation-intent', intent)
            self.call('operation-intent', intent, ok=False)
            self.call('operation-result', {**run, 'operation_id': 'create-build',
                                           'result': {'workspace': 'w2', 'pane': 'w2:p1'}})
            self.assertEqual(self.show(run)['operations']['create-build']['status'], 'observed')

    def test_resume_checkpoint_records_replacement_without_switching_host(self):
        with tempfile.TemporaryDirectory() as directory:
            _, run = self.setup_run(Path(directory))
            data = {**run, 'stage': 'review', 'evidence': 'revalidated actual caller and repo',
                    'host': {'host': 'herdr', 'session': 'fixture', 'pane': 'w3:p1'}}
            record = self.call('checkpoint', data, full=True)
            self.assertEqual(record['host']['pane'], 'w3:p1')
            self.assertEqual(record['stage'], 'review')
            self.call('checkpoint', {**data, 'host': {**data['host'], 'session': 'another'}}, ok=False)
            # A bare host name is a malformed request: a named refusal, not a traceback.
            refusal = self.call('checkpoint', {**data, 'host': 'herdr'}, ok=False)
            self.assertIn('checkpoint host must be an object', refusal)
            self.assertNotIn('Traceback', refusal)

    def stage_task(self, root, repo, run, task, pane, purpose=None, role='implementer'):
        """Register and dispatch one task in its own worktree; returns the task/attempt payload."""
        data = {**run, 'task': task, 'role': role}
        if purpose:
            data['purpose'] = purpose
        self.call('task', data)
        return self.attempt_task(root, repo, run, task, pane)

    def registering_task(self, run, task, purpose=None, role='implementer'):
        """Register one task and return its data payload, without an attempt."""
        data = {**run, 'task': task, 'role': role}
        if purpose:
            data['purpose'] = purpose
        self.call('task', data)
        return data

    def attempt_task(self, root, repo, run, task, pane, dispatch=True):
        """Bind a worktree and attempt for a registered task; dispatch unless told otherwise."""
        worktree, branch = root / ('wt-' + task), 'b-' + task
        self.git(repo, 'worktree', 'add', '-q', '-b', branch, str(worktree), 'main')
        resource = {'worktree': str(worktree), 'branch': branch, 'workspace': pane.split(':')[0],
                    'pane': pane, 'agent': 'agent-' + task, 'session': 'fixture'}
        attempt = self.call('attempt', {**run, 'task': task,
                                        'resource': resource}, full=True)['tasks'][task]['attempts'][-1]
        payload = {**run, 'task': task, 'attempt': attempt['id']}
        self.trust_attempt(payload)
        if dispatch:
            self.call('dispatch-intent', {**payload, 'prompt': 'work on ' + task})
        return payload

    def implement_run(self, root):
        """An implement-purpose run, whose completion needs no delivery acceptance seal."""
        repo, existing = self.setup_run(root)
        record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                                      'host': self.show(existing)['host'],
                                      'profiles': FIXTURE_PROFILES, 'base': 'main', 'branch': 'main',
                                      'purpose': 'implement', 'approved': {'tickets': 'DLV-33'}})
        return repo, {'state_root': str(root / 'state'), 'run_id': record['run_id']}

    def seal_task(self, payload, verify=True, checks=None, cleanup_receipt=None):
        """Bind the profile, report, and independently verify one dispatched attempt."""
        self.bind_fixture_profile(payload)
        attempt = self.show(payload)['tasks'][payload['task']]['attempts'][-1]
        report = {'run_id': payload['run_id'], 'task': payload['task'], 'attempt': payload['attempt'],
                  'commit': attempt['base'], 'checks': ['fixture'], 'questions': [],
                  'test_scope': 'none', 'test_evidence': [], 'test_reason': 'No source or test changes',
                  'observed_profile': FIXTURE_PROFILE}
        # Synthetic worker: the explicit asynchronous contract replaces a live settlement probe.
        self.call('report', {**payload, 'report': report,
                             'asynchronous_contract': 'fixture: the synthetic worker settled'})
        if not verify:
            return report
        evidence = checks if checks is not None else 'independent fixture check'
        return self.call('verify', {**payload, 'commit': report['commit'], 'host': 'fixture',
                                    'evidence': evidence,
                                    **({'cleanup_receipt': cleanup_receipt}
                                       if cleanup_receipt else {})}, full=True)

    def qa_driver(self, root, name='qa-driver.py', text=None):
        path = root / name
        path.write_text(QA_DRIVER if text is None else text)
        path.chmod(0o700)
        return path

    def qa_launch(self, payload, driver, live, ok=True, **extra):
        return self.call('qa-launch', {**payload, 'driver': str(driver),
                                       'preflight_args': ['--preflight'], 'live_args': live,
                                       'owner_prefix': 'qaDLV43', 'timeout_s': 20, **extra},
                         ok=ok)

    def seal_acceptance(self, payload):
        """Seal an acceptance task; only the qa role carries a QA cleanup receipt."""
        task = self.show(payload)['tasks'][payload['task']]
        attempt = task['attempts'][-1]
        receipt = None
        if task['role'] == 'qa':
            receipt = self.qa_launch(payload, self.qa_driver(Path(payload['state_root']).parent),
                                     ['--live'])
        return self.seal_task(payload, checks=[{'command': ['python3', 'tests/test-deliver-runtime.py'],
                                               'exit_code': 0, 'commit': attempt['base']}],
                              cleanup_receipt=receipt)

    def test_a_settled_report_refuses_a_stage_transition_until_it_is_processed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root, settled_bound_s=1)
            payload = self.stage_task(root, repo, run, 'build', pane='w2:p1')
            report = self.seal_task(payload, verify=False)
            checkpoint = {**run, 'stage': 'build', 'evidence': 'build checkpoint',
                          'host': {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'}}
            self.call('checkpoint', checkpoint)  # a settlement younger than the bound is not a stall
            time.sleep(2.1)
            error = self.call('checkpoint', checkpoint, ok=False)
            self.assertIn('settled attempt needs processing', error)
            self.assertIn(f'build/{payload["attempt"]} reported', error)
            self.assertIn('s)', error)
            self.call('checkpoint', {**checkpoint, 'acknowledgement': '   '}, ok=False)
            record = self.call('checkpoint', {**checkpoint,
                                              'acknowledgement': 'the user is answering the review question'},
                               full=True)
            acknowledgement = record['evidence'][-1]['settled_acknowledgement']
            self.assertEqual(acknowledgement['reason'], 'the user is answering the review question')
            self.assertEqual((acknowledgement['settled'][0]['task'],
                              acknowledgement['settled'][0]['attempt'],
                              acknowledgement['settled'][0]['status']),
                             ('build', payload['attempt'], 'reported'))
            self.assertGreaterEqual(acknowledgement['settled'][0]['age_s'], 2)
            # The attempt a command works on is excluded: verifying the settled report stays allowed.
            self.call('verify', {**payload, 'commit': report['commit'], 'host': 'fixture',
                                 'evidence': 'independent fixture check'})
            self.call('checkpoint', checkpoint)

    def test_the_settled_bound_is_a_durable_run_policy_and_unsettled_work_is_legitimate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, settled_default = self.setup_run(root)
            self.assertEqual(self.show(settled_default)['settled_bound_s'], 300)
            base = {'state_root': str(root / 'state'), 'repo': str(repo), 'base': 'main',
                    'branch': 'main', 'profiles': {},
                    'host': {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'},
                    'approved': {'brief': 'f', 'plan': 'p', 'seams': ['CLI']}}
            for invalid in (0, 86401, 1.5, '30', True):
                self.call('create', {**base, 'settled_bound_s': invalid}, ok=False)
            run = {'state_root': str(root / 'state'),
                   'run_id': self.call('create', {**base, 'settled_bound_s': 1,
                                                  'profiles': FIXTURE_PROFILES})['run_id']}
            payload = self.stage_task(root, repo, run, 'build', pane='w2:p1')
            checkpoint = {**run, 'stage': 'build', 'evidence': 'dispatch checkpoint',
                          'host': {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'}}
            self.call('checkpoint', checkpoint)  # a fresh dispatch intent is not a settled attempt
            time.sleep(2.1)
            error = self.call('checkpoint', checkpoint, ok=False)
            self.assertIn(f'build/{payload["attempt"]} dispatch-uncertain', error)
            self.call('abandon', {**payload, 'evidence': 'worker never started',
                                  'user_decision': 'user dropped this slice'})
            self.call('checkpoint', checkpoint)

    def test_shipping_needs_a_reviewer_seal_with_green_checks_for_the_final_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            self.seal_task(self.stage_task(root, repo, run, 'build', pane='w2:p1'))
            self.seal_task(self.stage_task(root, repo, run, 'qa-final', pane='w3:p1',
                                           purpose='preparation', role='qa'))
            findings = self.seal_task(self.stage_task(root, repo, run, 'review-findings', pane='w4:p1',
                                                      purpose='findings', role='reviewer'))
            self.assertEqual(findings['tasks']['review-findings']['seal']['purpose'], 'findings')
            ship = {**run, 'stage': 'ship', 'evidence': 'ship checkpoint',
                    'host': {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'}}
            # A preparation seal, a findings seal and a QA seal are not a clean final review.
            self.assertIn('no accepted reviewer seal covers this tree',
                          self.call('checkpoint', ship, ok=False))
            review = self.stage_task(root, repo, run, 'review-final', pane='w5:p1',
                                     purpose='acceptance', role='reviewer')
            self.assertIn('reviewer or qa', self.call('task', {**run, 'task': 'bad-acceptance',
                                                               'purpose': 'acceptance'}, ok=False))
            self.seal_task(review, verify=False)
            commit = self.show(review)['tasks']['review-final']['attempts'][-1]['base']
            verify = {**review, 'commit': commit, 'host': 'fixture'}
            self.assertIn('successful independent checks',
                          self.call('verify', {**verify, 'evidence': 'not structured'}, ok=False))
            for checks in ([{'command': ['fixture'], 'exit_code': 1, 'commit': commit}],
                           [{'command': ['fixture'], 'exit_code': 0, 'commit': 'other'}],
                           []):
                self.call('verify', {**verify, 'evidence': checks}, ok=False)
            # A shell string looks like a check but is no argv; it must fail here, not later at ship.
            for command in ('python3 -B tests/test-deliver-runtime.py', [], ['python3', ''], [3]):
                self.assertIn('argv strings', self.call(
                    'verify', {**verify, 'evidence': [{'command': command, 'exit_code': 0,
                                                       'commit': commit}]}, ok=False))
            checks = [{'command': ['python3', 'tests/test-deliver-runtime.py'], 'exit_code': 0,
                       'commit': commit}]
            # The sealed commit is what the reviewer checked, so a dirty checkout cannot seal it.
            (root / 'wt-review-final' / 'dirty.txt').write_text('uncommitted review edit')
            self.assertIn('uncommitted work',
                          self.call('verify', {**verify, 'evidence': checks}, ok=False))
            (root / 'wt-review-final' / 'dirty.txt').unlink()
            self.call('verify', {**verify, 'evidence': checks})
            self.call('checkpoint', ship)
            self.call('approve', {**run, 'approved': {'brief': 'fixture', 'plan': 'fixture',
                                                      'seams': ['CLI'], 'qa': 'fixture host'},
                                  'evidence': 'user selected the QA target at the grilling stop'})
            # The selected QA gate needs its own acceptance seal; the review does not stand in for it.
            self.assertIn('QA was selected', self.call('checkpoint', {**ship, 'stage': 'complete'}, ok=False))
            self.seal_acceptance(self.stage_task(root, repo, run, 'qa-accept', pane='w6:p1',
                                                 purpose='acceptance', role='qa'))
            self.call('checkpoint', {**ship, 'stage': 'complete'})
            # An accepted tree stops covering the run once source commits move it.
            (repo / 'later.txt').write_text('later commit')
            self.git(repo, 'add', 'later.txt')
            self.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-q', '-m', 'later work')
            self.assertIn('no accepted reviewer seal covers this tree',
                          self.call('checkpoint', {**ship, 'stage': 'complete'}, ok=False))

    def test_live_deploy_nonclosing_refs_and_deploy_gates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, prior = self.setup_run(root)
            host = {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'}
            run = {'state_root': str(root / 'state'), 'run_id': self.call('create', {
                'state_root': str(root / 'state'), 'repo': str(repo), 'host': host,
                'profiles': FIXTURE_PROFILES, 'base': 'main', 'branch': 'deliver',
                'purpose': 'implement', 'approved': {'tickets': 'DLV-54'},
                'completion_scope': 'live-deploy'})['run_id']}
            baseline = self.show(run)['baseline']
            self.git(repo, 'branch', 'deliver', 'main')
            worker = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', str(worker), 'deliver')
            (worker / 'feature.txt').write_text('work\n')
            self.git(worker, 'add', 'feature.txt')
            self.git(worker, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-qm', 'feature work\n\nRefs #101')
            head = self.git(worker, 'rev-parse', 'HEAD')

            def checkpoint(stage, ok=True, **extra):
                return self.call('checkpoint', {**run, 'stage': stage,
                                                'evidence': stage + ' checkpoint',
                                                'host': host, **extra}, ok=ok, full=True)

            def tracker(ok=True, **extra):
                return self.call('tracker-close', {**run, 'issues': [101],
                                                   'evidence': 'publication merged and deployed',
                                                   **extra}, ok=ok, full=True)

            # A live scope may not complete before its deployment is authorized and verified.
            self.assertIn('deployment', checkpoint('complete', ok=False))
            self.assertEqual(self.show(run)['deploy'],
                             {'status': 'pending-approval', 'history': []})
            publication = {'pr_title': 'Deliver DLV-54 follow-ups',
                           'pr_body': 'Refs #101\n\nSee the delivery plan.',
                           'commit_messages': ['feature work\n\nRefs #101'],
                           'merge_message': 'Deliver DLV-54 follow-ups (#101)\n\nRefs #101',
                           'issues': [101], 'head': head}
            preview = self.call('publication-check', {**run, **publication, 'dry_run': True})
            self.assertTrue(preview['valid'])
            self.assertNotIn('publication', self.show(run))
            self.call('publication-check', {**run, **publication})
            for field, value in (('pr_body', 'Fixes #101'),
                                 ('merge_message', 'Closes #101'),
                                 ('commit_messages', ['feature work\n\nFixes #101'])):
                self.assertIn('closing reference', self.call(
                    'publication-check', {**run, **publication, field: value}, ok=False))
            self.assertIn('approved branch head', self.call('publication-check', {
                **run, **publication, 'head': self.git(repo, 'rev-parse', 'main')}, ok=False))
            self.assertIn('nonclosing reference', self.call('publication-check', {
                **run, **publication, 'issues': [102]}, ok=False))
            # The affected issues are required, and malformed numbers fail before deduplication.
            self.assertIn('affected issue numbers', self.call('publication-check', {
                key: value for key, value in {**run, **publication}.items() if key != 'issues'}, ok=False))
            malformed = self.call('publication-check', {
                **run, **publication, 'issues': [{'id': 101}]}, ok=False)
            self.assertIn('affected issue numbers', malformed)
            self.assertNotIn('Traceback', malformed)
            # Outgoing messages are read from Git; caller text cannot replace them.
            self.assertIn('outgoing Git commit messages', self.call('publication-check', {
                **run, **publication, 'commit_messages': ['feature work']}, ok=False))
            rechecked = self.call('publication-check', {
                **run, **publication, 'pr_body': 'Refs #101\n\nExpanded publication notes.'},
                full=True)
            self.assertNotEqual(rechecked['publication']['digest'], preview['digest'])
            self.assertEqual(rechecked['publication']['head'], head)
            self.assertEqual(rechecked['publication']['history'][0]['digest'], preview['digest'])
            # Simulate the squash landing; the exact merged commit becomes the deployment target.
            self.git(repo, 'checkout', '-q', 'main')
            self.git(repo, 'merge', '--squash', '-q', 'deliver')
            self.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-qm',
                     'Deliver DLV-54 follow-ups (#101)\n\nSee the delivery plan.')
            merged = self.git(repo, 'rev-parse', 'HEAD')
            self.call('approve', {**run, 'approved': {'tickets': 'DLV-54',
                                                      'landing_ref': 'refs/heads/main'},
                                  'evidence': 'user approved the delivery plan'})
            self.assertEqual(self.show(run)['completion_scope'], 'live-deploy')
            self.assertIn('cannot be demoted', self.call('approve', {
                **run, 'approved': {'tickets': 'DLV-54', 'landing_ref': 'refs/heads/main',
                                    'completion_scope': 'code-only'},
                'evidence': 'a later routine approval'}, ok=False))
            self.assertEqual(self.show(run)['completion_scope'], 'live-deploy')
            self.assertIn('merged commit', checkpoint('ship', ok=False))
            # An older ancestor with a different tree never becomes the deployment target.
            self.assertIn('publication tree', checkpoint('ship', ok=False, merged_commit=baseline))
            # The landed message must match the checked merge message.
            self.assertIn('checked merge message', checkpoint('ship', ok=False, merged_commit=merged))
            # A wrong message that merely starts with Git's merge prefix is refused too.
            self.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-q', '--amend', '-m',
                     'Merge deliver into main\n\nAn unchecked landing summary.')
            merged = self.git(repo, 'rev-parse', 'HEAD')
            self.assertIn('checked merge message', checkpoint('ship', ok=False, merged_commit=merged))
            self.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-q', '--amend', '-m',
                     'Deliver DLV-54 follow-ups (#101)\n\nRefs #101')
            merged = self.git(repo, 'rev-parse', 'HEAD')
            # The exact published head is required, not only its tree.
            self.git(worker, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-q', '--allow-empty',
                     '-m', 'retitled publication\n\nRefs #101')
            self.assertIn('run branch moved', checkpoint('ship', ok=False, merged_commit=merged))
            self.git(worker, 'reset', '-q', '--hard', head)
            shipped = checkpoint('ship', merged_commit=merged)
            self.assertEqual(shipped['deploy']['status'], 'pending-approval')
            self.assertEqual(shipped['deploy']['target']['commit'], merged)
            self.assertEqual(shipped['deploy']['target']['tree'], preview['tree'])
            self.assertEqual(shipped['deploy']['handoff'], 'Waiting on you - say deploy')
            self.assertIn('Waiting on you - say deploy', checkpoint('complete', ok=False))
            self.assertIn('Waiting on you - say deploy', tracker(ok=False))
            approved = self.call('deploy-approve', {**run, 'commit': merged,
                                                     'evidence': 'user said deploy'}, full=True)
            self.assertEqual(approved['deploy']['status'], 'approved')
            self.assertNotIn('handoff', approved['deploy'])
            self.assertIn('approved but not verified', checkpoint('complete', ok=False))
            self.assertIn('approved but not verified', tracker(ok=False))
            checks = [{'command': ['deploy-check'], 'exit_code': 0, 'commit': merged}]
            self.assertIn('deployment target', self.call('deploy-verify', {
                **run, 'commit': head, 'checks': checks,
                'evidence': 'verification for the wrong revision'}, ok=False))
            self.assertIn('successful checks', self.call('deploy-verify', {
                **run, 'commit': merged,
                'checks': [{'command': ['deploy-check'], 'exit_code': 1, 'commit': merged}],
                'evidence': 'red deployment check'}, ok=False))
            self.assertEqual(self.show(run)['deploy']['status'], 'approved')
            verified = self.call('deploy-verify', {**run, 'commit': merged, 'checks': checks,
                                                   'evidence': 'deployed and checked'}, full=True)
            self.assertEqual(verified['deploy']['status'], 'verified')
            self.assertEqual(verified['deploy']['verification']['commit'], merged)
            # Retries keep the verified state tied to the same target.
            self.call('deploy-approve', {**run, 'commit': merged, 'evidence': 'retry'})
            self.call('deploy-verify', {**run, 'commit': merged, 'checks': checks, 'evidence': 'retry'})
            self.assertEqual(self.show(run)['deploy']['status'], 'verified')
            self.call('checkpoint', {**run, 'stage': 'complete',
                                     'evidence': 'deployment verified', 'host': host})
            self.assertEqual(tracker()['tracker_close']['status'], 'authorized')
            self.assertEqual(tracker(read_back='DLV-54 (#101) read back as closed')
                             ['tracker_close']['status'], 'closed')
            # New work after the recorded target makes the deployment evidence stale.
            (worker / 'later.txt').write_text('later\n')
            self.git(worker, 'add', 'later.txt')
            self.git(worker, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-qm', 'later work\n\nRefs #101')
            self.assertIn('stale', checkpoint('complete', ok=False))
            self.assertIn('stale', tracker(ok=False))
            # Code-only and historical runs keep shipping without deployment evidence.
            for extra, present in (({'completion_scope': 'code-only'}, True), ({}, False)):
                created = self.call('create', {
                    'state_root': str(root / 'state'), 'repo': str(repo), 'host': host,
                    'profiles': FIXTURE_PROFILES, 'base': 'main', 'branch': 'main',
                    'purpose': 'implement', 'approved': {'tickets': 'DLV-54'}, **extra},
                    full=True)
                self.assertEqual('completion_scope' in created, present)
                plain = {'state_root': str(root / 'state'), 'run_id': created['run_id']}
                self.call('checkpoint', {**plain, 'stage': 'complete',
                                         'evidence': 'code-only delivery closes', 'host': host})
                self.assertNotIn('deploy', self.show(plain))
            # After cleanup, completion keeps the reviewed publication tree even
            # though the destination advanced, and needs the explicit landing ref.
            cleanup = {'state_root': str(root / 'state'), 'run_id': self.call('create', {
                'state_root': str(root / 'state'), 'repo': str(repo), 'host': host,
                'profiles': FIXTURE_PROFILES, 'base': 'main', 'branch': 'cleanup',
                'purpose': 'delivery', 'completion_scope': 'live-deploy',
                'approved': {'brief': 'fixture', 'plan': 'fixture', 'seams': ['CLI']}})['run_id']}
            self.git(repo, 'branch', 'cleanup', 'main')
            branch, review = root / 'cleanup-branch', root / 'cleanup-review'
            self.git(repo, 'worktree', 'add', '-q', str(branch), 'cleanup')
            (branch / 'cleanup.txt').write_text('cleanup\n')
            self.git(branch, 'add', 'cleanup.txt')
            self.git(branch, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-qm', 'cleanup work\n\nRefs #101')
            published = self.git(branch, 'rev-parse', 'HEAD')
            self.call('task', {**cleanup, 'task': 'cleanup-review', 'purpose': 'acceptance',
                               'role': 'reviewer'})
            self.git(repo, 'worktree', 'add', '-q', '-b', 'cleanup-review', str(review), published)
            attempt = self.call('attempt', {
                **cleanup, 'task': 'cleanup-review', 'approved_base': published,
                'resource': {'worktree': str(review), 'branch': 'cleanup-review',
                             'workspace': 'w6', 'pane': 'w6:p1',
                             'agent': 'cleanup-review', 'session': 'fixture'}}, full=True)
            payload = {**cleanup, 'task': 'cleanup-review',
                       'attempt': attempt['tasks']['cleanup-review']['attempts'][-1]['id']}
            self.trust_attempt(payload)
            self.call('dispatch-intent', {**payload, 'prompt': 'review the cleanup tree'})
            self.seal_acceptance(payload)
            self.call('publication-check', {
                **cleanup, 'head': published, 'pr_title': 'Cleanup delivery',
                'pr_body': 'Refs #101', 'commit_messages': ['cleanup work\n\nRefs #101'],
                'merge_message': 'Cleanup delivery (#101)\n\nRefs #101', 'issues': [101]})
            self.git(repo, 'checkout', '-q', 'main')
            self.git(repo, 'merge', '--squash', '-q', 'cleanup')
            self.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-qm',
                     'Cleanup delivery (#101)\n\nRefs #101')
            landed = self.git(repo, 'rev-parse', 'HEAD')
            self.git(repo, 'worktree', 'remove', '--force', str(branch))
            self.git(repo, 'branch', '-D', 'cleanup')
            self.assertIn('landing ref', self.call('checkpoint', {
                **cleanup, 'stage': 'ship', 'evidence': 'cleanup merged', 'host': host,
                'merged_commit': landed}, ok=False))
            self.call('approve', {**cleanup, 'approved': {
                'brief': 'fixture', 'plan': 'fixture', 'seams': ['CLI'],
                'landing_ref': 'refs/heads/main'}, 'evidence': 'user approved the cleanup landing'})
            self.assertEqual(self.call('checkpoint', {
                **cleanup, 'stage': 'ship', 'evidence': 'cleanup merged', 'host': host,
                'merged_commit': landed}, full=True)['deploy']['target']['commit'], landed)
            self.call('deploy-approve', {**cleanup, 'commit': landed, 'evidence': 'deploy cleanup'})
            self.call('deploy-verify', {**cleanup, 'commit': landed, 'evidence': 'cleanup deployed',
                                        'checks': [{'command': ['deploy-check'], 'exit_code': 0,
                                                    'commit': landed}]})
            (repo / 'advance.txt').write_text('advance\n')
            self.git(repo, 'add', 'advance.txt')
            self.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-qm', 'unrelated advance')
            self.assertEqual(self.call('checkpoint', {
                **cleanup, 'stage': 'complete', 'evidence': 'cleanup complete',
                'host': host}, full=True)['stage'], 'complete')

    def test_summary_and_receipts_cover_live_deploy_gates_and_the_new_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root, completion_scope='live-deploy')
            state = Path(run['state_root']) / run['run_id']

            def gates(payload):
                result = self.run_cli('summary', payload)
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)['gates']

            # The publication preflight is a true ship gate; no deploy target is due yet.
            self.assertEqual(gates(run), [{'id': 'acceptance:reviewer', 'status': 'missing'},
                                          {'id': 'deploy:publication', 'status': 'missing'}])
            (repo / 'feature.txt').write_text('work\n')
            self.git(repo, 'add', 'feature.txt')
            self.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-qm', 'feature work\n\nRefs #43')
            head = self.git(repo, 'rev-parse', 'HEAD')
            tree = self.git(repo, 'rev-parse', 'HEAD^{tree}')
            publication = {'pr_title': 'Deliver DLV-39 receipts', 'pr_body': 'Refs #43',
                           'commit_messages': ['feature work\n\nRefs #43'],
                           'merge_message': 'Deliver DLV-39 receipts (#43)\n\nRefs #43',
                           'issues': [43], 'head': head}
            # A dry run is the preflight's own answer, not a mutation receipt.
            preview = self.call('publication-check', {**run, **publication, 'dry_run': True})
            self.assertTrue(preview['valid'])
            self.assertEqual((preview['head'], preview['tree'], preview['issues']),
                             (head, tree, [43]))
            self.assertNotIn('run_id', preview)
            # The recorded check and the live-deploy commands answer compactly unless --full.
            self.assertEqual(self.call('publication-check', {**run, **publication}),
                             {'run_id': run['run_id'], 'command': 'publication-check',
                              'status': 'checked', 'head': head})
            self.assertEqual(self.call('publication-check', {**run, **publication, 'dry_run': True},
                                       full=True)['valid'], True)
            self.assertEqual(self.call('publication-check', {**run, **publication},
                                       full=True)['publication']['head'], head)
            self.assertEqual(gates(run), [{'id': 'acceptance:reviewer', 'status': 'missing'}])
            # A checked publication whose branch moved is stale, never silently passing.
            (repo / 'later.txt').write_text('later\n')
            self.git(repo, 'add', 'later.txt')
            self.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-qm', 'later work\n\nRefs #43')
            self.assertEqual(gates(run), [{'id': 'acceptance:reviewer', 'status': 'missing'},
                                          {'id': 'deploy:publication', 'status': 'stale'}])
            self.git(repo, 'reset', '-q', '--hard', head)
            # The merged commit's deploy target is a true complete gate while it is unverified.
            record_path = state / 'run.json'
            record = json.loads(record_path.read_text())
            record['deploy'] = {'status': 'pending-approval', 'history': [],
                                'target': {'commit': head, 'tree': tree, 'head': head,
                                           'head_tree': tree, 'ref': 'refs/heads/main'}}
            record_path.write_text(json.dumps(record))
            self.assertEqual(gates(run), [{'id': 'acceptance:reviewer', 'status': 'missing'},
                                          {'id': 'deploy:target', 'status': 'pending-approval'}])
            self.assertEqual(self.call('deploy-approve', {**run, 'commit': head,
                                                          'evidence': 'user said deploy'}),
                             {'run_id': run['run_id'], 'command': 'deploy-approve',
                              'status': 'approved', 'commit': head})
            self.assertEqual(self.call('deploy-verify', {
                **run, 'commit': head, 'evidence': 'deployed',
                'checks': [{'command': ['deploy-check'], 'exit_code': 0, 'commit': head}]}),
                {'run_id': run['run_id'], 'command': 'deploy-verify',
                 'status': 'verified', 'commit': head})
            self.assertEqual(self.call('deploy-verify', {
                **run, 'commit': head, 'evidence': 'deployed',
                'checks': [{'command': ['deploy-check'], 'exit_code': 0, 'commit': head}]},
                full=True)['deploy']['status'], 'verified')
            self.assertEqual(gates(run), [{'id': 'acceptance:reviewer', 'status': 'missing'}])
            # Tracker closure answers with the issues and the observed closure state.
            self.assertEqual(self.call('tracker-close', {
                **run, 'issues': [43], 'evidence': 'merged and deployed'}),
                {'run_id': run['run_id'], 'command': 'tracker-close',
                 'status': 'authorized', 'issues': [43]})
            self.assertEqual(self.call('tracker-close', {
                **run, 'issues': [43], 'evidence': 'read back',
                'read_back': 'DLV-39 (#43) closed'})['status'], 'closed')
            # A code-only run carries none of those gates.
            (Path(directory) / 'plain').mkdir()
            _, plain = self.setup_run(Path(directory) / 'plain')
            self.assertNotIn('deploy:', [gate['id'] for gate in gates(plain)])

    def test_supersession_needs_a_later_verified_replacement_covering_the_old_task(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            self.stage_task(root, repo, run, 'old', pane='w2:p1')
            self.registering_task(run, 'running')
            self.call('task', {**run, 'task': 'replacement'})
            self.call('task', {**run, 'task': 'unrelated'})
            self.assertIn('coverage of this task', self.call('supersede', {
                **run, 'task': 'old', 'replacement': 'replacement'}, ok=False))
            self.assertIn('coverage of this task', self.call('supersede', {
                **run, 'task': 'old', 'replacement': 'replacement',
                'coverage': {'task': 'unrelated', 'evidence': 'the other task covers it'}}, ok=False))
            self.assertIn('later task', self.call('supersede', {
                **run, 'task': 'replacement', 'replacement': 'old',
                'coverage': {'task': 'replacement', 'evidence': 'earlier work'}}, ok=False))
            record = self.call('supersede', {
                **run, 'task': 'old', 'replacement': 'replacement',
                'coverage': {'task': 'old', 'evidence': 'the replacement rebuilds the same seam'}}, full=True)
            self.assertEqual(record['tasks']['old']['superseded']['by'], 'replacement')
            self.assertEqual(record['tasks']['replacement']['supersedes'], ['old'])
            ship = {**run, 'stage': 'ship', 'evidence': 'ship checkpoint',
                    'host': {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'}}
            error = self.call('checkpoint', ship, ok=False)
            self.assertIn('old (superseded)', error)
            self.assertIn('replacement (no attempt)', error)
            self.seal_task(self.attempt_task(root, repo, run, 'replacement', pane='w3:p1'))
            # A replacement that is abandoned, not verified, leaves the old task unresolved.
            self.call('task', {**run, 'task': 'ghost'})
            self.call('task', {**run, 'task': 'gone'})
            self.call('supersede', {**run, 'task': 'ghost', 'replacement': 'gone',
                                    'coverage': {'task': 'ghost', 'evidence': 'gone replaces it'}})
            self.call('abandon', {**run, 'task': 'gone', 'evidence': 'dropped with the slice',
                                  'user_decision': 'user dropped the slice'})
            self.assertIn('ghost (no attempt)', self.call('checkpoint', ship, ok=False))
            # A running attempt is reconciled or handed off, never waived by supersession.
            running = self.attempt_task(root, repo, run, 'running', pane='w2:p1', dispatch=False)
            self.call('prompt', {**running, 'prompt': 'work', 'worker_session': 'worker',
                                 'herdr_bin': str(self.fake_herdr(root)), 'timeout_ms': 100})
            self.assertIn('running attempt', self.call('supersede', {
                **run, 'task': 'running', 'replacement': 'replacement',
                'coverage': {'task': 'running', 'evidence': 'replacement covers it'}}, ok=False))

    def test_continuations_bind_a_task_attempt_or_gate_and_a_handoff_stays_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.implement_run(root)
            complete = {**run, 'stage': 'complete', 'evidence': 'run complete',
                        'host': {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'}}
            self.call('checkpoint', complete)  # nothing outstanding: an implement run may complete
            payload = self.stage_task(root, repo, run, 'build', pane='w2:p1')
            worker = {**run, 'continuation_id': 'worker-1', 'kind': 'worker', 'owner': 'fixture',
                      'task': 'build', 'attempt': payload['attempt'],
                      'next_observation': 'the build worker report',
                      'expected_event': 'report registered'}
            self.assertIn('names its registered task', self.call('continuation-open', {
                **worker, 'task': 'absent'}, ok=False))
            self.assertIn("names that task's attempt", self.call('continuation-open', {
                **worker, 'attempt': 'absent'}, ok=False))
            self.assertIn('names its gate', self.call('continuation-open', {
                **worker, 'continuation_id': 'hosted-0', 'kind': 'hosted'}, ok=False))
            self.call('continuation-open', worker)
            self.call('continuation-open', {**worker, 'continuation_id': 'hosted-1', 'kind': 'hosted',
                                            'gate': 'ci:workflow_run'})
            self.seal_task(payload)  # the worker settles while its continuation stays open
            self.assertIn('pending continuations block the complete checkpoint: worker-1, hosted-1',
                          self.call('checkpoint', complete, ok=False))
            handoff = {**run, 'continuation_id': 'worker-1', 'evidence': 'worker still running',
                       'acknowledgement': 'continuation-handoff',
                       'limitation': 'the runtime has no native wake-up channel',
                       'handoff': {'owner': 'next session',
                                   'next_observation': 'read the build worker report'}}
            self.assertIn('handoff', self.call('continuation-ack', {
                **handoff, 'handoff': {'owner': 'next session', 'next_observation': ''}}, ok=False))
            tokens = self.call('continuation-ack', handoff, full=True)['continuations']
            self.assertEqual((tokens['worker-1']['status'], tokens['worker-1']['handoff']['owner']),
                             ('pending', 'next session'))
            # A handoff proves no settlement: complete still refuses until the event is observed.
            self.assertIn('pending continuations', self.call('checkpoint', complete, ok=False))
            self.call('continuation-ack', {**run, 'continuation_id': 'worker-1',
                                           'acknowledgement': 'native-wake-up',
                                           'evidence': 'the report was registered', 'observed': True})
            self.call('continuation-ack', {**run, 'continuation_id': 'hosted-1',
                                           'acknowledgement': 'native-wake-up',
                                           'evidence': 'workflow_run completed', 'observed': True})
            self.call('continuation-ack', {**run, 'continuation_id': 'hosted-1',
                                           'acknowledgement': 'native-wake-up',
                                           'evidence': 'again', 'observed': True}, ok=False)
            tokens = self.call('checkpoint', complete, full=True)['continuations']
            self.assertEqual({key: token['status'] for key, token in tokens.items()},
                             {'worker-1': 'acknowledged', 'hosted-1': 'acknowledged'})

    def test_unresolved_orca_jobs_block_complete_and_an_observed_rejection_closes_them(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, prior = self.setup_run(root)
            record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                                          'host': {'host': 'orca', 'session': 'runtime', 'pane': 'caller'},
                                          'orca_contract': 1, 'profiles': {}, 'base': 'main',
                                          'branch': 'main', 'purpose': 'implement',
                                          'approved': {'tickets': 'DLV-33'}})
            run = {**prior, 'run_id': record['run_id']}
            complete = {**run, 'stage': 'complete', 'evidence': 'run complete',
                        'host': {'host': 'orca', 'session': 'runtime', 'pane': 'caller'}}
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'build', str(worktree), 'main')

            def intent(job):
                return {**run, 'job': job, 'request_id': job + '-req', 'native_run': 'native',
                        'native_task': job + '-task', 'role': 'implementer',
                        'worktree': str(worktree), 'branch': 'build', 'base': record['baseline']}
            self.call('orca-intent', intent('first'))
            self.assertIn('first (intent)', self.call('checkpoint', complete, ok=False))
            # A recorded, observed rejection is a resolution; it does not leave the job open.
            self.call('orca-rejected', {**intent('first'), 'request_state': 'completed',
                                        'task_state': 'ready', 'dispatch_absent': True,
                                        'evidence': 'task refused before dispatch'})
            self.call('orca-intent', intent('second'))
            self.call('orca-receipt', {**intent('second'), 'dispatch': 'dispatch-2',
                                       'evidence': 'native receipt'})
            error = self.call('checkpoint', complete, ok=False)
            self.assertIn('second (dispatched)', error)
            self.assertNotIn('first', error)
            self.call('orca-report', {**intent('second'), 'dispatch': 'dispatch-2',
                                      'outcome': 'succeeded', 'commit': record['baseline'],
                                      'checks': ['fixture'], 'questions': [], 'evidence': 'native done'})
            self.assertIn('second (unverified report)', self.call('checkpoint', complete, ok=False))
            self.call('orca-verify', {**run, 'job': 'second', 'dispatch': 'dispatch-2',
                                      'commit': record['baseline'], 'host': 'runtime',
                                      'evidence': 'independent suite on the reported commit'})
            self.call('checkpoint', complete)

    def test_an_aged_unregistered_report_file_is_a_stall(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root, settled_bound_s=1)
            checkpoint = {**run, 'stage': 'build', 'evidence': 'build checkpoint',
                          'host': {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'}}
            # The original failure: a report file written but never registered or verified.
            payload = self.stage_task(root, repo, run, 'build', pane='w2:p1')
            attempt = self.show(run)['tasks']['build']['attempts'][-1]
            Path(attempt['report_path']).write_text(json.dumps({'unregistered': True}))
            old = time.time() - 30
            os.utime(attempt['report_path'], (old, old))
            error = self.call('checkpoint', checkpoint, ok=False)
            self.assertIn('build/' + attempt['id'], error)
            self.assertIn('dispatch-uncertain', error)
            self.assertIn('30s', error)
            Path(attempt['report_path']).unlink()
            self.call('checkpoint', checkpoint)  # no report file: the attempt is not settled
            # Two aged registered reports: drain one directly instead of acknowledging the other.
            self.seal_task(payload, verify=False)
            other = self.stage_task(root, repo, run, 'second', pane='w3:p1')
            self.seal_task(other, verify=False)
            time.sleep(2.1)
            error = self.call('checkpoint', checkpoint, ok=False)
            self.assertIn('build/' + attempt['id'], error)
            self.assertIn('second/' + other['attempt'], error)
            commit = self.show(payload)['tasks']['build']['attempts'][-1]['base']
            self.call('verify', {**payload, 'commit': commit, 'host': 'fixture',
                                 'evidence': 'independent fixture check'})
            self.call('followup', {**other, 'evidence': 'the plan answers the second report'})
            self.call('checkpoint', checkpoint)

    def test_a_running_worker_without_a_report_is_never_a_stall(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root, settled_bound_s=1)
            self.registering_task(run, 'qa')
            payload = self.attempt_task(root, repo, run, 'qa', pane='w2:p1', dispatch=False)
            self.call('prompt', {**payload, 'prompt': 'run the QA suite', 'worker_session': 'worker',
                                 'herdr_bin': str(self.fake_herdr(root)), 'timeout_ms': 100})
            self.assertEqual(self.show(run)['tasks']['qa']['attempts'][-1]['status'], 'observed')
            checkpoint = {**run, 'stage': 'build', 'evidence': 'qa still running',
                          'host': {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'}}
            time.sleep(2.1)
            self.call('checkpoint', checkpoint)
            # An older record without reliable timestamps stays resumable rather than guessed at.
            state = Path(run['state_root']) / run['run_id'] / 'run.json'
            record = json.loads(state.read_text())
            attempt = record['tasks']['qa']['attempts'][-1]
            attempt['status'] = 'reported'
            Path(attempt['report_path']).write_text('{}')
            attempt.pop('reported_at', None)
            Path(attempt['report_path']).unlink()
            state.write_text(json.dumps(record))
            self.call('checkpoint', {**checkpoint, 'evidence': 'legacy record without a timestamp'})

    def test_an_orca_reviewer_packet_can_seal_the_final_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, prior = self.setup_run(root)
            profile = {'harness': 'antigravity', 'model': 'chosen', 'effort': 'medium'}
            record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                                          'host': {'host': 'orca', 'session': 'runtime',
                                                   'pane': 'caller'},
                                          'profiles': {'reviewer': profile,
                                                       'implementer': profile}, 'base': 'main',
                                          'branch': 'main',
                                          'approved': {'brief': 'fixture', 'plan': 'fixture',
                                                       'seams': ['CLI']}})
            run = {**prior, 'run_id': record['run_id']}
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'review', str(worktree), 'main')
            artifact = root / 'state' / record['run_id'] / 'review.md'
            artifact.write_text('Standards: clean. Spec: clean.\n')
            output = artifact.with_name('independent.txt')
            output.write_text('independent git diff --check passed\n')
            packet = {'target': 'the delivered integration tree', 'change': 'review both axes',
                      'constraints': 'read-only', 'ownership': 'findings artifact only',
                      'acceptance': 'clean review of the final tree', 'purpose': 'acceptance',
                      'profile': profile, 'report_path': str(artifact),
                      'verification_commands': [['git', 'diff', '--check']]}
            intent = {**run, 'job': 'review', 'request_id': 'req', 'native_run': 'native',
                      'native_task': 'task', 'role': 'reviewer', 'worktree': str(worktree),
                      'branch': 'review', 'base': record['baseline'], 'packet': packet}
            self.assertIn('names the reviewer or qa role', self.call('orca-intent', {
                **intent, 'role': 'implementer'}, ok=False))
            self.call('orca-intent', intent)
            self.call('orca-receipt', {**intent, 'dispatch': 'dispatch', 'evidence': 'native receipt'})
            self.call('orca-report', {**intent, 'dispatch': 'dispatch', 'outcome': 'succeeded',
                                      'commit': record['baseline'], 'checks': ['reviewed'],
                                      'questions': [], 'artifact_path': str(artifact),
                                      'evidence': 'native worker_done'})
            gate = {**run, 'job': 'review', 'dispatch': 'dispatch', 'commit': record['baseline'],
                    'host': 'runtime', 'evidence': 'independent inspection'}
            self.call('orca-verify', {**gate, 'verification': {
                'stage': 'reviewer', 'verdict': 'clean', 'must_fix': 0, 'checks': [{
                    'argv': ['git', 'diff', '--check'], 'exit_code': 0,
                    'commit': record['baseline'], 'output_path': str(output)}]}})
            seal = self.show(run)['orca_jobs']['review']['seal']
            self.assertEqual((seal['purpose'], seal['role']), ('acceptance', 'reviewer'))
            self.assertEqual(seal['checks'][0]['command'], ['git', 'diff', '--check'])
            self.call('checkpoint', {**run, 'stage': 'ship', 'evidence': 'reviewer seal on the tree',
                                     'host': {'host': 'orca', 'session': 'runtime', 'pane': 'caller'}})

    def test_an_orca_contract_one_record_keeps_the_older_gates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, prior = self.setup_run(root)
            record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                                          'host': {'host': 'orca', 'session': 'runtime',
                                                   'pane': 'caller'}, 'orca_contract': 1,
                                          'profiles': {}, 'base': 'main', 'branch': 'main',
                                          'purpose': 'delivery'}, full=True)
            run = {**prior, 'run_id': record['run_id']}
            self.assertEqual(record['gate_contract'], 2)
            self.call('checkpoint', {**run, 'stage': 'ship', 'evidence': 'contract-1 recovery run',
                                     'host': {'host': 'orca', 'session': 'runtime', 'pane': 'caller'}})

    def test_a_legacy_orca_packet_keeps_its_digest_and_an_intent_needs_a_purpose(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, existing = self.setup_run(root)
            profile = {'harness': 'codex', 'model': 'gpt-6.1-sol', 'effort': 'medium'}
            record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                                          'host': {'host': 'orca', 'session': 'runtime',
                                                   'pane': 'caller'},
                                          'profiles': {'implementer': profile}, 'base': 'main',
                                          'branch': 'main',
                                          'approved': {'brief': 'fixture', 'plan': 'fixture',
                                                       'seams': ['CLI']}})
            run = {'state_root': str(root / 'state'), 'run_id': record['run_id']}
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'build', str(worktree), 'main')
            artifact = root / 'state' / record['run_id'] / 'build.md'
            packet = {'target': 'the ticket worktree', 'change': 'add details.md',
                      'constraints': 'local only', 'ownership': 'report only',
                      'acceptance': 'details.md holds the reported text',
                      'profile': profile,
                      'report_path': str(artifact),
                      'verification_commands': [['git', 'diff', '--check']]}
            legacy = self.call('orca-task', {'packet': packet})
            # A packet written before the typed purpose keeps its exact spec and digest.
            lines = [field.capitalize() + ': ' + packet[field].strip()
                     for field in ('target', 'change', 'constraints', 'ownership', 'acceptance')]
            lines += ['Profile: ' + json.dumps(packet['profile'], sort_keys=True),
                      'Report: ' + packet['report_path'],
                      'Independent verification commands: ' + json.dumps(packet['verification_commands'])]
            expected = '\n\n'.join(lines)
            self.assertEqual(legacy['spec'], expected)
            self.assertNotIn('Purpose:', legacy['spec'])
            self.assertEqual(legacy['sha256'], hashlib.sha256(expected.encode()).hexdigest())
            self.call('orca-task', {'packet': {**packet, 'purpose': 'bogus'}}, ok=False)
            intent = {**run, 'job': 'build', 'request_id': 'req', 'native_run': 'native',
                      'native_task': 'task', 'role': 'implementer', 'worktree': str(worktree),
                      'branch': 'build', 'base': record['baseline'], 'packet': packet}
            self.assertIn('typed packet purpose', self.call('orca-intent', intent, ok=False))
            self.call('orca-intent', {**intent, 'packet': {**packet, 'purpose': 'implementation'}})

    def test_an_observed_manual_settlement_acknowledges_a_continuation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.implement_run(root)
            payload = self.stage_task(root, repo, run, 'build', pane='w2:p1')
            self.call('continuation-open', {**run, 'continuation_id': 'worker-1', 'kind': 'worker',
                                            'owner': 'fixture', 'task': 'build',
                                            'attempt': payload['attempt'],
                                            'next_observation': 'the build worker report',
                                            'expected_event': 'report registered'})
            ack = {**run, 'continuation_id': 'worker-1', 'acknowledgement': 'observed-settlement',
                   'evidence': 'the report file appeared and was registered', 'observed': True}
            # A worker token waits for its own attempt to be reported or otherwise processed.
            self.assertIn('has not settled', self.call(
                'continuation-ack', {**ack, 'acknowledgement': 'native-wake-up'}, ok=False))
            self.assertIn('has not settled', self.call('continuation-ack', ack, ok=False))
            self.seal_task(payload)
            self.assertIn('observed event', self.call('continuation-ack', {
                **ack, 'observed': False}, ok=False))
            token = self.call('continuation-ack', ack, full=True)['continuations']['worker-1']
            self.assertEqual((token['status'], token['claim']), ('acknowledged', 'observed-settlement'))
            self.assertEqual(token['settlement']['evidence'],
                             'the report file appeared and was registered')
            self.assertNotIn('wake_up', token)
            self.call('checkpoint', {**run, 'stage': 'complete', 'evidence': 'run complete',
                                     'host': {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'}})

    def test_validate_report_refuses_a_superseded_task(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            payload = self.stage_task(root, repo, run, 'old', pane='w2:p1')
            self.bind_fixture_profile(payload)
            attempt = self.show(payload)['tasks']['old']['attempts'][-1]
            report = {'run_id': run['run_id'], 'task': 'old', 'attempt': payload['attempt'],
                      'commit': attempt['base'], 'checks': ['fixture'], 'questions': [],
                      'test_scope': 'none', 'test_evidence': [],
                      'test_reason': 'No source or test changes', 'observed_profile': FIXTURE_PROFILE}
            self.call('validate-report', {**payload, 'report': report})  # the preflight still passes
            self.registering_task(run, 'replacement')
            self.call('supersede', {**run, 'task': 'old', 'replacement': 'replacement',
                                    'coverage': {'task': 'old',
                                                 'evidence': 'replacement rebuilds the seam'}})
            self.assertIn('task superseded',
                          self.call('validate-report', {**payload, 'report': report}, ok=False))

    def test_the_final_tree_never_falls_back_to_a_checkout_head(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, existing = self.setup_run(root)
            record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                                          'base': 'main', 'branch': 'deliver-unsigned',
                                          'host': self.show(existing)['host'],
                                          'approved': {'brief': 'fixture', 'plan': 'fixture',
                                                       'seams': ['CLI']}, 'profiles': {}})
            run = {'state_root': str(root / 'state'), 'run_id': record['run_id']}
            ship = {**run, 'stage': 'ship', 'evidence': 'ship checkpoint',
                    'host': {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'}}
            self.assertIn('record the approved landing ref', self.call('checkpoint', ship, ok=False))
            self.call('approve', {**run, 'approved': {'brief': 'fixture', 'plan': 'fixture',
                                                      'seams': ['CLI'], 'landing_ref': 'main'},
                                  'evidence': 'user approved landing on the default branch'})
            # The landing ref resolves the tree; the missing reviewer seal is then the only refusal.
            self.assertIn('no accepted reviewer seal covers this tree',
                          self.call('checkpoint', ship, ok=False))

    def test_an_older_record_resumes_without_the_new_acceptance_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            state = Path(run['state_root']) / run['run_id'] / 'run.json'
            record = json.loads(state.read_text())
            self.assertEqual(record['gate_contract'], 2)
            record.pop('gate_contract')
            state.write_text(json.dumps(record))
            self.call('checkpoint', {**run, 'stage': 'complete', 'evidence': 'older record resumes',
                                     'host': {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'}})

    def test_run_can_record_intended_branch_before_worktree_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            original = self.show(run)
            record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                                         'base': 'main', 'branch': 'deliver-new',
                                         'host': original['host'], 'approved': original['approved'], 'profiles': {}})
            self.assertEqual(record['branch'], 'deliver-new')
            self.assertEqual(self.git(repo, 'branch', '--list', 'deliver-new'), '')

    def test_create_receipt_is_bounded_unless_full_is_requested(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, _ = self.setup_run(root)
            approved = {'brief': 'é' * 6000}
            payload = {'state_root': str(root / 'state'), 'repo': str(repo),
                       'host': {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'},
                       'approved': approved, 'profiles': FIXTURE_PROFILES,
                       'base': 'main', 'branch': 'main'}
            created = self.run_cli('create', payload)
            self.assertEqual(created.returncode, 0, created.stderr)
            self.assertLessEqual(len(created.stdout.encode()), 4096)
            receipt = json.loads(created.stdout)
            self.assertEqual((receipt['command'], receipt['status'], receipt['branch']),
                             ('create', 'created', 'main'))
            self.assertEqual(receipt['repo'], str(repo.resolve()))
            self.assertNotIn('approved', receipt)
            record = self.show({'state_root': str(root / 'state'), 'run_id': receipt['run_id']})
            self.assertEqual(record['approved'], approved)
            full = self.run_cli('create', {**payload, 'branch': 'full-view'}, '--full')
            self.assertEqual(full.returncode, 0, full.stderr)
            self.assertEqual(json.loads(full.stdout)['approved'], approved)

    def test_draft_run_can_plan_before_recording_user_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, existing = self.setup_run(root)
            original = self.show(existing)
            record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                                         'base': 'main', 'branch': 'draft',
                                         'host': original['host'], 'profiles': {}}, full=True)
            run = {**existing, 'run_id': record['run_id']}
            self.assertEqual(record['approved'], {})
            worktree = root / 'planner'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'plan', str(worktree), 'main')
            resource = {'worktree': str(worktree), 'branch': 'plan', 'workspace': 'w2',
                        'pane': 'w2:p1', 'agent': 'planner', 'session': 'fixture'}
            self.call('task', {**run, 'task': 'build'})
            error = self.call('attempt', {**run, 'task': 'build', 'resource': resource}, ok=False)
            self.assertIn('approved plan', error)
            self.call('task', {**run, 'task': 'planner', 'role': 'planner'})
            self.call('attempt', {**run, 'task': 'planner', 'resource': resource})
            result = self.call('approve', {**run, 'approved': original['approved'],
                                          'evidence': 'user approved brief, plan and seams'}, full=True)
            self.assertEqual(result['approved']['seams'], ['CLI'])

    def test_questions_reject_nonblocking_and_settled_qa_on_herdr(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            approved = {'brief': 'fixture', 'plan': 'fixture', 'seams': ['CLI'],
                        'qa': 'fixture host'}
            repo, run = self.setup_run(root, approved=approved)
            payload = self.stage_task(root, repo, run, 'build', pane='w2:p1')
            self.bind_fixture_profile(payload)
            base = self.show(payload)['tasks']['build']['attempts'][0]['base']

            def report(questions, notes=None):
                body = {'run_id': run['run_id'], 'task': 'build', 'attempt': payload['attempt'],
                        'commit': base, 'checks': ['read plan'], 'questions': questions,
                        'test_scope': 'none', 'test_evidence': [],
                        'test_reason': 'No source or test changes',
                        'observed_profile': FIXTURE_PROFILE}
                if notes is not None:
                    body['notes'] = notes
                return body

            settled = report([{'question': 'Should QA run?', 'decision': 'qa'}])
            nonblocking = report([{'question': 'Should QA run?', 'blocking': False}])
            for candidate in (settled, nonblocking):
                expected = 'settled decision' if candidate is settled else 'nonblocking'
                self.assertIn(expected, self.call('validate-report',
                                                  {**payload, 'report': candidate}, ok=False))
            # Only the canonical markers are refused; alias markers and a non-string
            # decision stay pending questions instead of crashing the shared check.
            aliased = report([{'question': 'QA target?', 'nonblocking': True},
                              {'question': 'QA target?', 'kind': 'note'},
                              {'question': 'QA target?', 'decision': {'key': 'qa'}}])
            self.assertTrue(self.call('validate-report', {**payload, 'report': aliased})['valid'])
            self.assertIn('notes must be a list', self.call(
                'validate-report', {**payload, 'report': report([], 'a note')}, ok=False))
            # The same rules refuse registration, and only a valid retry clears the refusal.
            self.assertIn('settled decision', self.call('report', {
                **payload, 'report': settled, 'asynchronous_contract': 'fixture: worker settled'},
                ok=False))
            attempt = self.show(payload)['tasks']['build']['attempts'][0]
            self.assertEqual(attempt['status'], 'dispatch-uncertain')
            self.assertIn('settled decision', attempt['report_refusal']['message'])
            self.assertEqual(self.show(payload)['tasks']['build']['refusals'], 1)
            valid = report([], ['QA selected for the fixture host', {'text': 'No tracker write'}])
            registered = self.call('report', {**payload, 'report': valid,
                                              'asynchronous_contract': 'fixture: worker settled'},
                                   full=True)
            attempt = registered['tasks']['build']['attempts'][0]
            self.assertNotIn('report_refusal', attempt)
            self.assertEqual(attempt['report_seal']['snapshot']['notes'], valid['notes'])
            self.call('verify', {**payload, 'commit': base, 'host': 'fixture',
                                 'evidence': 'independent fixture check'})
            self.assertIn('attempt not dispatched', self.call('report', {
                **payload, 'report': {**valid, 'questions': ['again']},
                'asynchronous_contract': 'fixture: worker settled'}, ok=False))
            self.assertIn('matching report required', self.call('verify', {
                **payload, 'commit': base, 'host': 'fixture',
                'evidence': 'retry after verification'}, ok=False))
            # A genuine blocker and an unsettled decision key register and block verification.
            blocking = self.stage_task(root, repo, run, 'blocking', pane='w3:p1')
            self.bind_fixture_profile(blocking)
            blocking_base = self.show(blocking)['tasks']['blocking']['attempts'][0]['base']
            self.call('report', {**blocking, 'asynchronous_contract': 'fixture: worker settled',
                                 'report': {
                                     'run_id': run['run_id'], 'task': 'blocking',
                                     'attempt': blocking['attempt'], 'commit': blocking_base,
                                     'checks': ['read plan'],
                                     'questions': ['Which name?',
                                                   {'question': 'Where does it live?',
                                                    'decision': 'migration_placement'},
                                                   {'summary': 'legacy question shape'}],
                                     'test_scope': 'none', 'test_evidence': [],
                                     'test_reason': 'No source or test changes',
                                     'observed_profile': FIXTURE_PROFILE}})
            self.assertEqual(len(self.show(blocking)['tasks']['blocking']
                                  ['attempts'][0]['report_seal']['snapshot']['questions']), 3)
            self.assertIn('unresolved worker questions', self.call('verify', {
                **blocking, 'commit': blocking_base, 'host': 'fixture',
                'evidence': 'independent fixture check'}, ok=False))
            # An explicit QA skip is a settled decision too, and an unannotated report still registers.
            skipped = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                                           'host': {'host': 'herdr', 'session': 'fixture',
                                                    'pane': 'w1:p1'},
                                           'approved': {**approved, 'qa': False},
                                           'profiles': FIXTURE_PROFILES, 'base': 'main',
                                           'branch': 'main'})
            skipped_run = {'state_root': str(root / 'state'), 'run_id': skipped['run_id']}
            self.assertFalse(self.show(skipped_run)['approved']['qa'])
            skipped_task = self.stage_task(root, repo, skipped_run, 'skip-build', pane='w4:p1')
            self.bind_fixture_profile(skipped_task)
            skipped_base = self.show(skipped_task)['tasks']['skip-build']['attempts'][0]['base']
            self.assertIn('settled decision', self.call('validate-report', {
                **skipped_task, 'report': {
                    'run_id': skipped_run['run_id'], 'task': 'skip-build',
                    'attempt': skipped_task['attempt'], 'commit': skipped_base,
                    'checks': ['read plan'],
                    'questions': [{'question': 'Should QA run?', 'decision': 'qa'}],
                    'test_scope': 'none', 'test_evidence': [],
                    'test_reason': 'No source or test changes',
                    'observed_profile': FIXTURE_PROFILE}}, ok=False))
            legacy = {'run_id': skipped_run['run_id'], 'task': 'skip-build',
                      'attempt': skipped_task['attempt'], 'commit': skipped_base,
                      'checks': ['read plan'], 'questions': [], 'test_scope': 'none',
                      'test_evidence': [], 'test_reason': 'No source or test changes',
                      'observed_profile': FIXTURE_PROFILE}
            record = self.call('report', {**skipped_task, 'report': legacy,
                                          'asynchronous_contract': 'fixture: worker settled'},
                               full=True)
            self.assertNotIn('notes', record['tasks']['skip-build']['attempts'][0]['report_seal']['snapshot'])
            self.call('verify', {**skipped_task, 'commit': skipped_base, 'host': 'fixture',
                                 'evidence': 'independent fixture check'})

    def test_questions_reject_nonblocking_and_settled_decisions_on_orca(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, prior = self.setup_run(root)
            record = self.call('create', {
                'state_root': str(root / 'state'), 'repo': str(repo),
                'host': {'host': 'orca', 'session': 'runtime', 'pane': 'caller'},
                'orca_contract': 1, 'profiles': {},
                'approved': {'brief': 'fixture', 'plan': 'fixture', 'seams': ['CLI'],
                             'decisions': {'migration_placement': 'runtime state'}},
                'base': 'main', 'branch': 'main'})
            run = {**prior, 'run_id': record['run_id']}
            base = self.git(repo, 'rev-parse', 'HEAD')
            worker, other = root / 'worker', root / 'other'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'build', str(worker), 'main')

            def job(name, worktree, branch):
                identity = {**run, 'job': name, 'request_id': 'req-' + name,
                            'native_run': 'native', 'native_task': 'task-' + name}
                self.call('orca-intent', {**identity, 'role': 'implementer',
                                          'worktree': str(worktree), 'branch': branch,
                                          'base': base})
                self.call('orca-receipt', {**identity, 'dispatch': 'dispatch-' + name,
                                           'evidence': 'native receipt'})
                return identity

            def completion(identity, questions, **extra):
                return {**identity, 'dispatch': 'dispatch-' + identity['job'],
                        'outcome': 'succeeded', 'commit': base, 'checks': ['fixture'],
                        'questions': questions, 'evidence': 'native settlement', **extra}

            first = job('build1', worker, 'build')
            self.assertIn('nonblocking', self.call('orca-report', completion(
                first, [{'question': 'Should this be queued?', 'blocking': False}]), ok=False))
            self.assertIn('settled decision', self.call('orca-report', completion(
                first, [{'question': 'Where does it live?',
                         'decision': 'migration_placement'}]), ok=False))
            self.call('orca-report', completion(first, [], notes=['migration stays in the runtime']))
            saved = self.show(run)['orca_jobs']['build1']['report']
            self.assertEqual(saved['notes'], ['migration stays in the runtime'])
            self.assertEqual(saved['questions'], [])
            verification = {**run, 'job': 'build1', 'dispatch': 'dispatch-build1',
                            'commit': base, 'host': 'runtime',
                            'evidence': 'independent fixture check'}
            self.call('orca-verify', verification)
            self.assertTrue(self.show(run)['orca_jobs']['build1']['verified'])
            self.call('orca-verify', verification)
            self.assertTrue(self.show(run)['orca_jobs']['build1']['verified'])
            self.assertIn('report is immutable', self.call('orca-report', completion(
                first, ['again']), ok=False))
            # A genuine blocker registers and keeps the job from verifying; legacy reports gain no notes key.
            self.git(repo, 'worktree', 'add', '-q', '-b', 'build2', str(other), 'main')
            second = job('build2', other, 'build2')
            self.call('orca-report', completion(second, ['Which name?']))
            self.assertNotIn('notes', self.show(run)['orca_jobs']['build2']['report'])
            self.assertIn('successful report without pending questions required', self.call(
                'orca-verify', {**run, 'job': 'build2', 'dispatch': 'dispatch-build2',
                                'commit': base, 'host': 'runtime',
                                'evidence': 'independent fixture check'}, ok=False))

    def test_answered_question_allows_followup_and_keeps_original_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            self.call('task', {**run, 'task': 'build'})
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'build', str(worktree), 'main')
            resource = {'worktree': str(worktree), 'branch': 'build', 'workspace': 'w2',
                        'pane': 'w2:p1', 'agent': 'build', 'session': 'fixture'}
            attempt = self.call('attempt', {**run, 'task': 'build', 'resource': resource}, full=True)['tasks']['build']['attempts'][0]
            payload = {**run, 'task': 'build', 'attempt': attempt['id'],
                       'herdr_bin': str(self.settled_herdr(root))}
            self.trust_attempt(payload)
            self.call('dispatch-intent', {**payload, 'prompt': 'build'})
            self.bind_fixture_profile(payload)
            report = {'run_id': run['run_id'], 'task': 'build', 'attempt': attempt['id'],
                      'commit': attempt['base'], 'checks': ['read plan'], 'questions': ['Which name?'],
                      'test_scope': 'none', 'test_evidence': [], 'test_reason': 'No source or test changes',
                      'observed_profile': FIXTURE_PROFILE}
            self.call('report', {**payload, 'report': report})
            self.call('verify', {**payload, 'commit': attempt['base'], 'host': 'fixture', 'evidence': 'checked'}, ok=False)
            self.call('followup', {**payload, 'evidence': 'answer from approved plan: name is greeting'})
            record = self.show(run)
            followup = record['tasks']['build']['attempts'][-1]
            self.assertNotEqual(followup['id'], attempt['id'])
            self.assertEqual(record['tasks']['build']['recoveries'], 0)
            self.assertEqual(json.loads(Path(attempt['report_path']).read_text()), report)
            payload = {**run, 'task': 'build', 'attempt': followup['id'],
                       'herdr_bin': str(self.settled_herdr(root))}
            self.trust_attempt(payload, harness='pi')
            self.call('dispatch-intent', {**payload, 'prompt': 'answer: greeting; continue'})
            self.bind_fixture_profile(payload)
            self.call('report', {**payload, 'report': {**report, 'attempt': followup['id'], 'questions': []}})
            self.call('verify', {**payload, 'commit': attempt['base'], 'host': 'fixture', 'evidence': 'independent checked'})

    def fake_herdr(self, root):
        fake = root / 'herdr'
        fake.write_text('#!/usr/bin/env python3\nimport json,sys\n'
                        'if sys.argv[1:3] == ["agent", "get"]:\n'
                        ' print(json.dumps({"result":{"agent":{"pane_id":"w2:p1",'
                        '"workspace_id":"w2","agent_status":"done","completion_seq":7,'
                        '"agent_session":{"value":"worker"}}}}))\n'
                        'else:\n'
                        ' args=sys.argv[1:]\n'
                        ' sys.exit(0 if args.count("--until")==2 and '
                        '"working" in args and "blocked" in args else 1)\n')
        fake.chmod(0o700)
        return fake

    def refused_report(self, report, attempt):
        short = json.loads(json.dumps(report))
        short['attempt'] = attempt
        short['test_evidence'][0]['test_commit'] = short['test_evidence'][0]['test_commit'][:12]
        return short

    def test_a_refused_report_returns_to_its_worker_through_followup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload, report = self.provenance_fixture(root)
            self.assertIn('full commit hashes', self.call('report', {
                **payload, 'report': self.refused_report(report, payload['attempt'])}, ok=False))
            record = self.show(payload)
            attempt = record['tasks']['build']['attempts'][0]
            self.assertEqual(attempt['status'], 'dispatch-uncertain')
            self.assertIn('report_refusal', attempt, 'a refused report must be recorded on the attempt')
            self.assertEqual(attempt['report_refusal']['message'], 'test provenance requires full commit hashes')
            self.assertFalse(Path(attempt['report_path']).exists())
            self.assertEqual(record['tasks']['build']['refusals'], 1)
            # No user decision: the refusal itself is the evidence, on the same worker.
            record = self.call('followup', payload, full=True)
            old, new = record['tasks']['build']['attempts']
            self.assertEqual((old['status'], old['followup_evidence']),
                             ('continued', attempt['report_refusal']['message']))
            self.assertEqual((new['status'], new['resource'], new['base']),
                             ('ready', old['resource'], report['commit']))
            self.assertNotEqual(new['report_path'], old['report_path'])
            self.trust_attempt({**payload, 'attempt': new['id']}, harness='pi')
            prompt = {**payload, 'attempt': new['id'], 'prompt': 'resend the full test hashes',
                      'herdr_bin': str(self.fake_herdr(root)), 'worker_session': 'worker',
                      'timeout_ms': 100}
            self.assertEqual(self.call('prompt', prompt, full=True)['tasks']['build']['attempts'][-1]['status'],
                             'observed')

    def test_an_unknown_test_commit_refusal_returns_to_its_worker_through_followup(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory))
            unknown = json.loads(json.dumps(report))
            unknown['test_evidence'][0]['test_commit'] = '0' * 40
            self.assertIn('test provenance commit mismatch',
                          self.call('report', {**payload, 'report': unknown}, ok=False))
            record = self.show(payload)
            attempt = record['tasks']['build']['attempts'][0]
            self.assertEqual(attempt['status'], 'dispatch-uncertain')
            self.assertEqual(attempt['report_refusal']['message'], 'test provenance commit mismatch')
            self.assertFalse(Path(attempt['report_path']).exists())
            self.assertEqual(record['tasks']['build']['refusals'], 1)
            record = self.call('followup', payload, full=True)
            old, new = record['tasks']['build']['attempts']
            self.assertEqual((old['status'], old['followup_evidence']),
                             ('continued', 'test provenance commit mismatch'))
            self.assertEqual((new['status'], new['resource'], new['base']),
                             ('ready', old['resource'], report['commit']))

    def test_a_test_path_missing_from_the_cited_commit_is_refused_and_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory))
            missing = json.loads(json.dumps(report))
            missing['test_evidence'][0]['tests'][0]['path'] = 'test_missing.py'
            self.assertIn('test path missing from the cited test commit',
                          self.call('report', {**payload, 'report': missing}, ok=False))
            attempt = self.show(payload)['tasks']['build']['attempts'][0]
            self.assertEqual(attempt['report_refusal']['message'],
                             'test path missing from the cited test commit')
            self.assertFalse(Path(attempt['report_path']).exists())

    def test_a_valid_report_retried_on_a_refused_attempt_clears_the_refusal(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory))
            self.assertIn('full commit hashes', self.call('report', {
                **payload, 'report': self.refused_report(report, payload['attempt'])}, ok=False))
            record = self.call('report', {**payload, 'report': report}, full=True)
            attempt = record['tasks']['build']['attempts'][0]
            self.assertEqual(attempt['status'], 'reported')
            self.assertNotIn('report_refusal', attempt)
            self.assertTrue(Path(attempt['report_path']).exists())

    def test_a_third_refused_report_cannot_loop_through_followup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload, report = self.provenance_fixture(root)
            fake = self.fake_herdr(root)
            attempt = self.show(payload)['tasks']['build']['attempts'][-1]
            for refusals in (1, 2):
                self.call('report', {**payload, 'attempt': attempt['id'],
                                     'report': self.refused_report(report, attempt['id'])}, ok=False)
                attempt = self.call('followup', {
                    **payload, 'attempt': attempt['id']}, full=True)['tasks']['build']['attempts'][-1]
                if refusals == 1:
                    self.trust_attempt({**payload, 'attempt': attempt['id']}, harness='pi')
                self.call('prompt', {**payload, 'attempt': attempt['id'], 'prompt': 'resend',
                                     'herdr_bin': str(fake), 'worker_session': 'worker',
                                     'timeout_ms': 100})
            self.call('report', {**payload, 'attempt': attempt['id'],
                                 'report': self.refused_report(report, attempt['id'])}, ok=False)
            self.assertEqual(self.show(payload)['tasks']['build']['refusals'], 3)
            self.assertIn('two refused reports per task',
                          self.call('followup', {**payload, 'attempt': attempt['id']}, ok=False))

    def test_one_refusal_per_attempt_keeps_the_first_and_spends_one_return(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory))
            self.assertIn('full commit hashes', self.call('report', {
                **payload, 'report': self.refused_report(report, payload['attempt'])}, ok=False))
            unknown = json.loads(json.dumps(report))
            unknown['test_evidence'][0]['test_commit'] = '0' * 40
            self.assertIn('test provenance commit mismatch',
                          self.call('report', {**payload, 'report': unknown}, ok=False))
            record = self.show(payload)
            attempt = record['tasks']['build']['attempts'][0]
            self.assertEqual(record['tasks']['build']['refusals'], 1)
            self.assertEqual(attempt['report_refusal']['message'],
                             'test provenance requires full commit hashes')
            record = self.call('followup', payload, full=True)
            old, new = record['tasks']['build']['attempts']
            self.assertEqual((old['status'], old['followup_evidence'], new['status']),
                             ('continued', 'test provenance requires full commit hashes', 'ready'))
            self.assertIn('stale attempt', self.call('followup', payload, ok=False))

    def worker_fixture(self, root, task='build', branch='build', pane='w2:p1'):
        repo, run = self.setup_run(root)
        self.call('task', {**run, 'task': task})
        worktree = root / 'worker'
        self.git(repo, 'worktree', 'add', '-q', '-b', branch, str(worktree), 'main')
        resource = {'worktree': str(worktree), 'branch': branch, 'workspace': pane.split(':')[0],
                    'pane': pane, 'agent': 'build', 'session': 'fixture'}
        attempt = self.call('attempt', {**run, 'task': task, 'resource': resource}, full=True)['tasks'][task]['attempts'][0]
        return repo, run, worktree, resource, attempt

    def commit_work(self, worktree, name='partial.txt'):
        (worktree / name).write_text('partial work')
        self.git(worktree, 'add', name)
        self.git(worktree, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                 '-c', 'commit.gpgsign=false', 'commit', '-q', '-m', 'partial')
        return self.git(worktree, 'rev-parse', 'HEAD')

    def test_handoff_moves_unreported_work_to_an_authorized_replacement_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, run, worktree, resource, attempt = self.worker_fixture(root)
            payload = {**run, 'task': 'build', 'attempt': attempt['id']}
            self.trust_attempt(payload)
            self.call('dispatch-intent', {**payload, 'prompt': 'build'})
            head = self.commit_work(worktree)
            pi = {'harness': 'pi', 'model': 'deepseek/deepseek-flash', 'effort': 'high', 'mode': 'default'}
            handoff = {**payload, 'evidence': '/tmp/handoff.md: agy quota exhausted mid-task',
                       'worker': {'pane': 'w2:p3', 'agent': 'build-pi'},
                       'requested_profile': pi, 'profile_authorization': 'user switched implementer to pi'}
            self.call('handoff', handoff, ok=False)  # the live worker was never reconciled
            observation = {'session': 'fixture', 'resource': resource, 'agent_state': 'idle',
                           'commit': head, 'dispatch': 'uncertain'}
            self.call('reconcile', {**payload, 'observation': observation})
            self.call('handoff', {**handoff, 'evidence': ''}, ok=False)
            self.call('handoff', {**handoff, 'profile_authorization': ''}, ok=False)
            record = self.call('handoff', handoff, full=True)
            old, new = record['tasks']['build']['attempts']
            self.assertEqual(old['status'], 'handed-off')
            self.assertEqual((new['status'], new['base'], new['previous_attempt']), ('ready', head, old['id']))
            self.assertEqual((new['resource']['pane'], new['resource']['worktree']), ('w2:p3', str(worktree)))
            self.assertEqual(new['requested_profile']['harness'], 'pi')
            self.assertEqual(record['tasks']['build']['recoveries'], 0)
            self.call('dispatch-intent', {**payload, 'prompt': 'stale'}, ok=False)
            replacement = {**run, 'task': 'build', 'attempt': new['id']}
            self.assertIn('worktree trust', self.call('dispatch-intent', {**replacement, 'prompt': 'continue'}, ok=False))
            self.trust_attempt(replacement, harness='pi')
            self.call('dispatch-intent', {**replacement, 'prompt': 'continue'})

    def test_handoff_refuses_reported_work_and_work_changed_after_reconciliation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, run, worktree, resource, attempt = self.worker_fixture(root)
            payload = {**run, 'task': 'build', 'attempt': attempt['id'],
                       'herdr_bin': str(self.settled_herdr(root))}
            self.trust_attempt(payload)
            self.call('dispatch-intent', {**payload, 'prompt': 'build'})
            observation = {'session': 'fixture', 'resource': resource, 'agent_state': 'idle',
                           'commit': attempt['base'], 'dispatch': 'uncertain'}
            self.call('reconcile', {**payload, 'observation': observation})
            self.commit_work(worktree)
            handoff = {**payload, 'evidence': 'prompt delivered but never run', 'worker': {'pane': 'w2:p3'}}
            self.call('handoff', handoff, ok=False)
            head = self.git(worktree, 'rev-parse', 'HEAD')
            self.call('reconcile', {**payload, 'observation': {**observation, 'commit': head}})
            self.bind_fixture_profile(payload)
            self.call('report', {**payload, 'report': {
                'run_id': run['run_id'], 'task': 'build', 'attempt': attempt['id'], 'commit': head,
                'checks': ['fixture'], 'questions': ['blocked'], 'test_scope': 'none',
                'test_evidence': [], 'test_reason': 'No source or test changes',
                'observed_profile': FIXTURE_PROFILE}})
            self.call('handoff', handoff, ok=False)

    def test_handoff_refuses_a_refused_attempt_and_returns_it_through_followup(self):
        with tempfile.TemporaryDirectory() as directory:
            payload, report = self.provenance_fixture(Path(directory))
            self.assertIn('full commit hashes', self.call('report', {
                **payload, 'report': self.refused_report(report, payload['attempt'])}, ok=False))
            attempt = self.show(payload)['tasks']['build']['attempts'][0]
            self.call('reconcile', {**payload, 'observation': {
                'session': 'fixture', 'resource': attempt['resource'], 'agent_state': 'idle',
                'commit': report['commit'], 'dispatch': 'uncertain'}})
            self.assertIn('followup', self.call('handoff', {
                **payload, 'evidence': 'agy quota exhausted; move the refused work to another worker'},
                ok=False))
            record = self.call('followup', payload, full=True)
            old, new = record['tasks']['build']['attempts']
            self.assertEqual((old['status'], 'handoff' in old, new['status'], new['previous_attempt']),
                             ('continued', False, 'ready', old['id']))

    def test_abandon_needs_a_user_decision_and_releases_the_worktree(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, run, _, resource, attempt = self.worker_fixture(root)
            self.trust_attempt({**run, 'task': 'build', 'attempt': attempt['id']})
            self.call('dispatch-intent', {**run, 'task': 'build', 'attempt': attempt['id'], 'prompt': 'build'})
            self.call('task', {**run, 'task': 'proofs'})
            self.call('task', {**run, 'task': 'after', 'dependencies': ['build']})
            self.call('attempt', {**run, 'task': 'proofs', 'resource': resource}, ok=False)
            self.call('abandon', {**run, 'task': 'build', 'evidence': 'proofs blocked'}, ok=False)
            record = self.call('abandon', {**run, 'task': 'build', 'evidence': 'proofs blocked',
                                           'user_decision': 'user chose to skip the proofs'}, full=True)
            self.assertEqual(record['tasks']['build']['abandoned']['user_decision'], 'user chose to skip the proofs')
            self.assertEqual(record['tasks']['build']['attempts'][-1]['status'], 'abandoned')
            self.assertFalse(record['tasks']['build']['verified'])
            self.call('attempt', {**run, 'task': 'build', 'resource': resource}, ok=False)
            self.call('attempt', {**run, 'task': 'after', 'resource': resource}, ok=False)
            self.call('dispatch-intent', {**run, 'task': 'build', 'attempt': attempt['id'], 'prompt': 'x'}, ok=False)
            self.call('attempt', {**run, 'task': 'proofs', 'resource': resource})
            self.call('task', {**run, 'task': 'never-started'})
            self.call('abandon', {**run, 'task': 'never-started', 'evidence': 'superseded',
                                  'user_decision': 'user dropped it'})

    def test_checkpoint_accepts_a_proven_and_confirmed_orchestrator_session_change(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, run, worktree, resource, attempt = self.worker_fixture(root)
            payload = {**run, 'task': 'build', 'attempt': attempt['id']}
            self.trust_attempt(payload)
            self.call('dispatch-intent', {**payload, 'prompt': 'build'})
            moved = {**run, 'stage': 'build', 'evidence': 'restarted orchestrator',
                     'host': {'host': 'herdr', 'session': 'restarted', 'pane': 'w1:p1'}}
            self.call('checkpoint', moved, ok=False)
            proof = {'caller_evidence': 'herdr reports caller session restarted in pane w1:p1',
                     'user_confirmation': 'user confirmed the restart'}
            self.call('checkpoint', {**moved, 'session_change': {**proof, 'user_confirmation': ''}}, ok=False)
            self.call('checkpoint', {**moved, 'host': {**moved['host'], 'host': 'paseo'},
                                     'session_change': proof}, ok=False)
            record = self.call('checkpoint', {**moved, 'session_change': proof}, full=True)
            self.assertEqual(record['host']['session'], 'restarted')
            self.assertEqual(record['previous_sessions'], ['fixture'])
            self.assertEqual(record['evidence'][-1]['session_change'], proof)
            observation = {'session': 'restarted', 'resource': resource, 'agent_state': 'idle',
                           'commit': attempt['base'], 'dispatch': 'uncertain'}
            self.call('reconcile', {**payload, 'observation': observation})
            self.call('task', {**run, 'task': 'other'})
            other = root / 'other'
            self.git(worktree, 'worktree', 'add', '-q', '-b', 'other', str(other), 'main')
            stale = {'worktree': str(other), 'branch': 'other', 'workspace': 'w3',
                     'pane': 'w3:p1', 'agent': 'other', 'session': 'fixture'}
            self.call('attempt', {**run, 'task': 'other', 'resource': stale}, ok=False)
            self.call('attempt', {**run, 'task': 'other', 'resource': {**stale, 'session': 'restarted'}})

    def fake_wait_herdr(self, root, status, pane_text='', read_error='', garbage=False,
                        statuses=None, log=None):
        fake = root / 'herdr'
        sequence = list(statuses) if statuses else [status]
        fake.write_text('#!/usr/bin/env python3\nimport json,sys\n'
                        f'pane = {pane_text!r}\n'
                        f'read_error = {read_error!r}\n'
                        f'garbage = {garbage!r}\n'
                        f'sequence = {sequence!r}\n'
                        f'counter = {str(root / "herdr-calls")!r}\n'
                        f'log = {log!r}\n'
                        'if sys.argv[1:3] == ["agent", "read"]:\n'
                        '    sys.stderr.write(read_error)\n'
                        '    if read_error:\n'
                        '        sys.exit(1)\n'
                        '    if garbage:\n'
                        '        sys.stdout.buffer.write(b"\\xff\\xfe")\n'
                        '    else:\n'
                        '        args = sys.argv[3:]\n'
                        '        limit = int(args[args.index("--lines") + 1]) if "--lines" in args else 0\n'
                        '        body = pane.rstrip().splitlines()\n'
                        '        print("\\n".join(body[-limit:]) if limit else pane, end="")\n'
                        'else:\n'
                        '    try:\n'
                        '        seen = int(open(counter).read())\n'
                        '    except Exception:\n'
                        '        seen = 0\n'
                        '    open(counter, "w").write(str(seen + 1))\n'
                        '    if log:\n'
                        '        open(log, "a").write("agent get\\n")\n'
                        '    agent = {"pane_id":"w2:p1","workspace_id":"w2",'
                        '"agent_status":sequence[seen % len(sequence)],"completion_seq":3}\n'
                        '    print(json.dumps({"result":{"agent":agent}}))\n')
        fake.chmod(0o700)
        return str(fake)

    def wait_fixture(self, pane_text='', status='blocked', **options):
        """A fresh run and attempt per case: the wait budget is two calls per attempt."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        _, run, worktree, _, attempt = self.worker_fixture(root)
        fake = self.fake_wait_herdr(root, status, pane_text, options.pop('read_error', ''),
                                    options.pop('garbage', False), options.pop('statuses', None),
                                    options.pop('log', None))
        payload = {**run, 'task': 'build', 'attempt': attempt['id'], 'timeout_s': 1,
                   'poll_s': 0.1, 'herdr_bin': fake, **options}
        return root, run, worktree, attempt, payload

    def test_wait_separates_reports_blocks_background_tests_and_silent_settling(self):
        root, _, _, _, payload = self.wait_fixture(status='idle')
        self.call('wait', {**payload, 'timeout_s': 601}, ok=False)
        for status, expected in [('blocked', 'blocked'), ('idle', 'settled-no-report'),
                                 ('done', 'settled-no-report'), ('working', 'timeout')]:
            _, _, _, _, payload = self.wait_fixture(status=status)
            result = self.call('wait', payload)
            self.assertEqual((result['state'], result['agent_status']), (expected, status))
        # An idle pane with a test still running in its worktree has not finished.
        root, _, worktree, _, payload = self.wait_fixture()
        test = subprocess.Popen(['bash', '-c', 'exec -a "bun test fixture" sleep 30'], cwd=worktree)
        unrelated = subprocess.Popen(['bash', '-c', 'exec -a "bun test fixture" sleep 30'], cwd=root)
        try:
            result = self.call('wait', {**payload, 'herdr_bin': self.fake_wait_herdr(root, 'idle'),
                                        'busy_pattern': r'\bbun test\b'})
            self.assertEqual(result['state'], 'background-running')
            self.assertEqual([p['pid'] for p in result['busy']], [test.pid])
        finally:
            test.kill()
            test.wait()
            unrelated.kill()
            unrelated.wait()
        _, run, _, attempt, payload = self.wait_fixture(status='working')
        Path(attempt['report_path']).write_text('{}')
        result = self.call('wait', payload)
        self.assertEqual(result['state'], 'reported')
        self.assertEqual(self.show(run)['tasks']['build']['attempts'][0]['status'], 'ready')

    def test_wait_does_not_settle_on_a_single_idle_sample(self):
        # A pane flaps to idle between model turns: one idle sample is not a settlement.
        _, _, _, _, payload = self.wait_fixture(statuses=['idle', 'working'])
        result = self.call('wait', {**payload, 'timeout_s': 1, 'poll_s': 0.1})
        self.assertEqual(result['state'], 'timeout')

    def test_wait_settles_only_after_two_consecutive_idle_samples(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        log = Path(directory.name) / 'wait-calls.log'
        _, _, _, _, payload = self.wait_fixture(status='idle', log=str(log))
        result = self.call('wait', {**payload, 'timeout_s': 5, 'poll_s': 0.1})
        self.assertEqual(result['state'], 'settled-no-report')
        self.assertEqual(log.read_text().count('agent get'), 2)

    def test_wait_budget_refuses_a_third_call(self):
        _, run, _, _, payload = self.wait_fixture()
        self.call('wait', payload)
        self.call('wait', payload)
        self.assertIn('wait budget exhausted', self.call('wait', payload, ok=False))
        self.assertEqual(self.show(run)['tasks']['build']['attempts'][0]['waits'], 2)

    def test_one_wait_call_holds_until_background_work_settles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, run, worktree, _, attempt = self.worker_fixture(root)
            payload = {**run, 'task': 'build', 'attempt': attempt['id'], 'timeout_s': 20,
                       'poll_s': 0.1, 'busy_pattern': r'\bbun test\b'}
            background = subprocess.Popen(['bash', '-c', 'exec -a "bun test fixture" sleep 1'],
                                          cwd=worktree)
            try:
                result = self.call('wait', {**payload, 'herdr_bin': self.fake_wait_herdr(root, 'idle')})
            finally:
                background.kill()
                background.wait()
            self.assertEqual(result['state'], 'settled-no-report')
            self.assertEqual(result['busy'], [])

    def test_wait_returns_one_bounded_pane_tail_instead_of_a_follow_up_poll(self):
        pane = 'which file should I edit\nsecond line\n\n'
        _, _, _, _, payload = self.wait_fixture(pane)
        result = self.call('wait', payload)
        self.assertEqual(result['state'], 'blocked')
        self.assertEqual(result['tail'], 'which file should I edit\nsecond line')
        self.assertFalse(result['tail_truncated'])
        _, _, _, _, payload = self.wait_fixture(pane, tail_lines=1)
        result = self.call('wait', payload)
        self.assertEqual(result['tail'], 'second line')
        self.assertTrue(result['tail_truncated'])
        _, _, _, _, payload = self.wait_fixture('x' * 5000)
        result = self.call('wait', payload)
        self.assertLessEqual(len(result['tail']), 4000)
        self.assertTrue(result['tail'])
        self.assertTrue(result['tail_truncated'])
        _, _, _, _, payload = self.wait_fixture(pane, tail_lines=0)
        self.assertNotIn('tail', self.call('wait', payload))
        _, _, _, _, payload = self.wait_fixture(pane, read_error='pane unavailable')
        result = self.call('wait', payload)
        self.assertEqual(result['tail_error'], 'pane unavailable')
        self.assertNotIn('tail', result)
        _, _, _, _, payload = self.wait_fixture(pane, status='working', garbage=True)
        result = self.call('wait', payload)
        self.assertEqual(result['state'], 'timeout')
        self.assertIn('tail_error', result)
        self.assertNotIn('tail', result)
        _, _, _, _, payload = self.wait_fixture(pane)
        for invalid in (201, -1, True, '40'):
            self.call('wait', {**payload, 'tail_lines': invalid}, ok=False)

    def test_wait_bounds_serialized_output(self):
        # A multibyte tail escapes to six bytes per character in JSON, so the 4000
        # character cap alone can blow the serialized budget.
        pane = ('\n'.join(f'line-{index:03d} ' + 'é' * 40 for index in range(150))
                + '\nNEWEST-SENTINEL-FAILURE')
        _, run, _, _, payload = self.wait_fixture(pane, status='idle')
        attempt = self.show(payload)['tasks']['build']['attempts'][0]
        first = self.run_cli('wait', {**payload, 'timeout_s': 10})
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertLessEqual(len(first.stdout.encode()), 4096)
        receipt = json.loads(first.stdout)
        self.assertEqual((receipt['state'], receipt['agent_status']), ('settled-no-report', 'idle'))
        self.assertEqual(receipt['report_path'], attempt['report_path'])
        self.assertTrue(receipt['truncated'])
        self.assertTrue(receipt['tail_truncated'])
        # Clipping keeps the newest diagnostic, not the oldest lines of the pane.
        self.assertTrue(receipt['tail'].endswith('NEWEST-SENTINEL-FAILURE'))
        self.assertNotIn('line-110', receipt['tail'])
        # The second read of the same attempt replays the bounded receipt, not a poll loop.
        second = self.run_cli('wait', {**payload, 'timeout_s': 10})
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertLessEqual(len(second.stdout.encode()), 4096)
        replay = json.loads(second.stdout)
        self.assertEqual((replay['state'], replay['report_path'], replay['truncated']),
                         (receipt['state'], receipt['report_path'], True))
        self.assertTrue(replay['tail'].endswith('NEWEST-SENTINEL-FAILURE'))
        self.assertEqual(self.show(payload)['tasks']['build']['attempts'][0]['waits'], 2)
        # A failed pane read can carry an operator-sized stderr; it is clipped too.
        _, _, _, _, payload = self.wait_fixture(read_error='é' * 3000 + 'NEWEST-ERROR')
        failed = self.run_cli('wait', payload)
        self.assertEqual(failed.returncode, 0, failed.stderr)
        self.assertLessEqual(len(failed.stdout.encode()), 4096)
        detail = json.loads(failed.stdout)
        self.assertTrue(detail['truncated'])
        self.assertTrue(detail['tail_truncated'])
        self.assertTrue(detail['tail_error'].endswith('NEWEST-ERROR'))
        self.assertNotIn('tail', detail)


    def test_herdr_qa_verify_requires_fresh_scoped_cleanup_and_ignores_unrelated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            driver = self.qa_driver(root)
            first = self.stage_task(root, repo, run, 'qa-accept', pane='w2:p1',
                                    purpose='acceptance', role='qa')
            report = self.seal_task(first, verify=False)
            checks = [{'command': ['python3', 'tests/test-deliver-runtime.py'], 'exit_code': 0,
                       'commit': report['commit']}]
            # The base accepts a QA acceptance seal with no cleanup evidence at all.
            self.assertIn('cleanup receipt', self.call('verify', {
                **first, 'commit': report['commit'], 'host': 'fixture', 'evidence': checks}, ok=False))
            stale = self.qa_launch(first, driver, ['--live', '--owned'])
            # A followup attempt on the same tree supersedes that receipt for good.
            self.call('followup', {**first, 'evidence': 'the same tree is replayed by the QA role'})
            second = {**first, 'attempt': self.show(first)[
                'tasks']['qa-accept']['attempts'][-1]['id']}
            self.trust_attempt(second)
            self.call('dispatch-intent', {**second, 'prompt': 'replay the QA driver'})
            replay = self.seal_task(second, verify=False)
            verify = {**second, 'commit': replay['commit'], 'host': 'fixture',
                      'evidence': [{'command': ['python3', 'tests/test-deliver-runtime.py'],
                                    'exit_code': 0, 'commit': replay['commit']}]}
            self.assertIn('was not recorded', self.call(
                'verify', {**verify, 'cleanup_receipt': stale}, ok=False))
            superseded = self.qa_launch(second, driver, ['--live', '--owned'])
            leaked = self.qa_launch(second, driver, ['--live', '--leak', '--owned'])
            self.assertIn('stale QA cleanup receipt', self.call(
                'verify', {**verify, 'cleanup_receipt': superseded}, ok=False))
            self.assertIn('owned resource not cleaned: scratch', self.call(
                'verify', {**verify, 'cleanup_receipt': leaked}, ok=False))
            # A failed live exit is retained as a harness failure and invalidates the success.
            passed = self.qa_launch(second, driver, ['--live', '--owned'])
            exited = self.qa_launch(second, driver, ['--live', '--exit-42'], ok=False)
            self.assertIn('exited with status 42', exited)
            failed = self.show(second)[
                'tasks']['qa-accept']['attempts'][-1]['qa_cleanup_receipts'][-1]
            self.assertEqual(json.loads(Path(failed['path']).read_text())[
                'harness_failures'][0]['stage'], 'exit')
            self.assertIn('QA harness failures', self.call(
                'verify', {**verify, 'cleanup_receipt': failed}, ok=False))
            self.assertIn('stale QA cleanup receipt', self.call(
                'verify', {**verify, 'cleanup_receipt': passed}, ok=False))
            broken = self.qa_driver(root, 'broken.sh', '#!/usr/bin/env bash\nif true; then\n  echo broken\n')
            self.qa_launch(second, broken, ['--live'], ok=False)
            failed = self.show(second)[
                'tasks']['qa-accept']['attempts'][-1]['qa_cleanup_receipts'][-1]
            self.assertIn('QA harness failures', self.call(
                'verify', {**verify, 'cleanup_receipt': failed}, ok=False))
            attributed = self.qa_launch(second, driver, ['--live', '--owned', '--attributed'])
            self.assertIn('is attributed', self.call(
                'verify', {**verify, 'cleanup_receipt': attributed}, ok=False))
            fresh = self.qa_launch(second, driver, ['--live', '--owned', '--unrelated'])
            record = self.call('verify', {**verify, 'cleanup_receipt': fresh}, full=True)
            self.assertTrue(record['tasks']['qa-accept']['verified'])
            self.assertEqual(record['evidence'][-1]['qa_cleanup']['replay_id'],
                             fresh['replay_id'])
            self.assertEqual(fresh['unrelated_changes'],
                             [{'path': '/tmp/unrelated-native', 'attributed': False}])
            self.assertIn('unverified report', self.call('followup', second, ok=False))

    def test_orca_qa_verify_requires_fresh_scoped_cleanup_and_ignores_unrelated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, prior = self.setup_run(root)
            profile = {'harness': 'pi', 'model': 'deepseek/deepseek-flash', 'effort': 'high'}
            record = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                                          'host': {'host': 'orca', 'session': 'runtime',
                                                   'pane': 'caller'},
                                          'profiles': {'qa': profile}, 'base': 'main',
                                          'branch': 'main',
                                          'approved': {'brief': 'fixture', 'plan': 'fixture',
                                                       'seams': ['CLI']}})
            run = {**prior, 'run_id': record['run_id']}
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'qa', str(worktree), 'main')
            driver = self.qa_driver(root)
            artifact = root / 'state' / record['run_id'] / 'qa.md'
            artifact.write_text('QA before/after evidence at the reviewed commit.\n')
            output = artifact.with_name('independent.txt')
            output.write_text('independent git diff --check passed\n')
            packet = {'target': 'the delivered integration tree',
                      'change': 'run the real QA smokes',
                      'constraints': 'owned scratch only',
                      'ownership': 'QA evidence artifact only',
                      'acceptance': 'the change works and owned inventory is clean',
                      'purpose': 'acceptance', 'profile': profile,
                      'report_path': str(artifact),
                      'verification_commands': [['git', 'diff', '--check']]}
            intent = {**run, 'job': 'qa', 'request_id': 'req', 'native_run': 'native',
                      'native_task': 'task', 'role': 'qa', 'worktree': str(worktree),
                      'branch': 'qa', 'base': record['baseline'], 'packet': packet}
            self.call('orca-intent', intent)
            self.call('orca-receipt', {**intent, 'dispatch': 'dispatch1',
                                       'evidence': 'native receipt'})
            self.call('orca-report', {**intent, 'dispatch': 'dispatch1', 'outcome': 'succeeded',
                                      'commit': record['baseline'], 'checks': ['qa passed'],
                                      'questions': [], 'artifact_path': str(artifact),
                                      'evidence': 'native worker_done'})
            second = {**run, 'job': 'qa2', 'request_id': 'req2', 'native_run': 'native',
                      'native_task': 'task2', 'role': 'qa', 'worktree': str(worktree),
                      'branch': 'qa', 'base': record['baseline'], 'packet': packet}
            self.call('orca-intent', second)
            self.call('orca-receipt', {**second, 'dispatch': 'dispatch2',
                                       'evidence': 'native receipt'})
            self.call('orca-report', {**second, 'dispatch': 'dispatch2', 'outcome': 'succeeded',
                                      'commit': record['baseline'], 'checks': ['qa passed'],
                                      'questions': [], 'artifact_path': str(artifact),
                                      'evidence': 'native worker_done'})
            gate = {**run, 'job': 'qa2', 'dispatch': 'dispatch2', 'commit': record['baseline'],
                    'host': 'runtime', 'evidence': 'independent inspection',
                    'verification': {'stage': 'qa', 'checks': [{
                        'argv': ['git', 'diff', '--check'], 'exit_code': 0,
                        'commit': record['baseline'], 'output_path': str(output)}]}}
            # The base accepts a QA acceptance seal with no cleanup evidence at all.
            self.assertIn('cleanup receipt', self.call('orca-verify', gate, ok=False))
            stale = self.qa_launch({**run, 'job': 'qa', 'dispatch': 'dispatch1'}, driver,
                                   ['--live', '--owned'])
            self.assertIn('was not recorded', self.call(
                'orca-verify', {**gate, 'cleanup_receipt': stale}, ok=False))
            # The same exit gate: a failed live child cannot seal and supersedes the success.
            passed = self.qa_launch({**run, 'job': 'qa2', 'dispatch': 'dispatch2'}, driver,
                                    ['--live', '--owned'])
            exited = self.qa_launch({**run, 'job': 'qa2', 'dispatch': 'dispatch2'}, driver,
                                    ['--live', '--exit-42'], ok=False)
            self.assertIn('exited with status 42', exited)
            failed = self.show(run)['orca_jobs']['qa2']['qa_cleanup_receipts'][-1]
            self.assertEqual(json.loads(Path(failed['path']).read_text())[
                'harness_failures'][0]['stage'], 'exit')
            self.assertIn('QA harness failures', self.call(
                'orca-verify', {**gate, 'cleanup_receipt': failed}, ok=False))
            self.assertIn('stale QA cleanup receipt', self.call(
                'orca-verify', {**gate, 'cleanup_receipt': passed}, ok=False))
            fresh = self.qa_launch({**run, 'job': 'qa2', 'dispatch': 'dispatch2'}, driver,
                                   ['--live', '--owned', '--unrelated'])
            verified = self.call('orca-verify', {**gate, 'cleanup_receipt': fresh}, full=True)
            self.assertTrue(verified['orca_jobs']['qa2']['verified'])
            self.assertEqual(verified['evidence'][-1]['qa_cleanup']['replay_id'],
                             fresh['replay_id'])
            self.assertFalse(verified['orca_jobs']['qa']['verified'])


REPO = Path(__file__).resolve().parents[1]
ACTIVE_DOCS = ('skills/deliver/SKILL.md', 'README.md', 'examples/first-delivery.md',
               'GLOSSARY.md', 'skills/deliver-setup/SKILL.md',
               'skills/deliver-implement/SKILL.md', 'skills/deliver-review/SKILL.md',
               'skills/deliver/agents/openai.yaml')
ACTIVE_DOC_GLOBS = ('skills/deliver/adapters/*.md', 'skills/deliver/references/*.md',
                    'skills/deliver-retro/references/*.md')
PLAN_APPROVAL_STOP_PATTERNS = (
    'plan approval', '## 4. Plan stop', '#4-plan-stop', 'approve the plan', 'approve a plan',
    'user approves the plan', 'user approves the split', 'at the plan stop',
    'before the plan stop', 'after the plan stop', 'after plan approval',
    'user-confirmed seams', 'seams the user confirmed', 'seams the user did not confirm',
    'after their user stop', 'gets a plan and test seams approved', 'planning and review stops',
    'planner before approval', 'brief/plan/seam approval',
    'seams are already confirmed with the user')
# deliver-setup keeps the runtime purpose separation wording; it is not a delivery stop.
KEPT_PLAN_APPROVAL_TEXT = {'skills/deliver-setup/SKILL.md': ('plan approval',)}


class DocGuardTests(unittest.TestCase):
    def text(self, relative):
        return (REPO / relative).read_text()

    def active_docs(self):
        relative_paths = list(ACTIVE_DOCS)
        for pattern in ACTIVE_DOC_GLOBS:
            relative_paths += [str(path.relative_to(REPO)) for path in sorted(REPO.glob(pattern))]
        return relative_paths

    def test_active_docs_have_no_plan_approval_stop(self):
        docs = self.active_docs()
        for required in ('skills/deliver/SKILL.md', 'README.md',
                         'skills/deliver/references/pipeline.md',
                         'skills/deliver/references/intake.md',
                         'skills/deliver/adapters/herdr.md',
                         'skills/deliver/adapters/orca.md',
                         'skills/deliver-retro/references/checks.md'):
            self.assertIn(required, docs)
        for relative in docs:
            text = self.text(relative)
            for pattern in PLAN_APPROVAL_STOP_PATTERNS:
                if pattern in KEPT_PLAN_APPROVAL_TEXT.get(relative, ()):
                    continue
                self.assertNotIn(pattern, text,
                                 f'{relative} still describes the plan as a user stop: {pattern!r}')

    def test_deliver_skill_requires_code_check_evidence_and_slice_seam_report(self):
        skill = self.text('skills/deliver/SKILL.md')
        self.assertIn('## 4. Plan\n', skill)
        self.assertIn("the user's brief confirmation at the grilling stop", skill)
        self.assertIn('your check of the plan and seams against the code', skill)
        self.assertIn('a seam the brief or decisions do not support is a scope change', skill)
        self.assertIn('You confirm the split against the brief and the code and proceed without a user stop',
                      skill)
        self.assertIn('a destructive slice proceeds without a plan-approval stop', skill)
        report = skill.split('## 7. Report', 1)[1]
        self.assertIn('the slices and seams built', report)
        pipeline = self.text('skills/deliver/references/pipeline.md')
        self.assertIn('../SKILL.md#4-plan)', pipeline)
        self.assertNotIn('../SKILL.md#4-plan-stop', pipeline)

    def test_kept_classes_and_runtime_approve_gate_stay_intact(self):
        runtime = self.text('skills/deliver/scripts/deliver-runtime.py')
        self.assertIn("('brief', 'plan', 'seams')", runtime)
        self.assertIn('approved plan and seams or purpose-specific authorization required', runtime)
        self.assertIn('ExitPlanMode', self.text('skills/deliver/adapters/herdr.md'))


def load_tests(loader, tests, pattern):
    """The default CI command reaches the separately classified guard and bootstrap files."""
    root = Path(__file__).resolve().parent
    for name in ('test-deliver-qa-process.py', 'test-deliver-qa-guard.py'):
        path = root / name
        if path.is_file():
            source = importlib.machinery.SourceFileLoader(name.replace('.', '_'), str(path))
            spec = importlib.util.spec_from_loader(source.name, source)
            module = importlib.util.module_from_spec(spec)
            source.exec_module(module)
            tests.addTests(loader.loadTestsFromModule(module))
    return tests




if __name__ == '__main__':
    unittest.main()
