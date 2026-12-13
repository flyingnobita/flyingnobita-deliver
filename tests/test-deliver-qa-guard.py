#!/usr/bin/env python3
"""Historical records and roles outside QA acceptance keep their existing verify gates."""
import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
RUNTIME_TESTS = Path(__file__).resolve().parents[1] / 'tests/test-deliver-runtime.py'


def load(path, name):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


runtime_tests = load(RUNTIME_TESTS, 'runtime_tests')


class GuardTests(unittest.TestCase):
    run_cli = runtime_tests.RuntimeTests.run_cli
    show = runtime_tests.RuntimeTests.show
    call = runtime_tests.RuntimeTests.call
    git = runtime_tests.RuntimeTests.git
    setup_run = runtime_tests.RuntimeTests.setup_run
    stage_task = runtime_tests.RuntimeTests.stage_task
    seal_task = runtime_tests.RuntimeTests.seal_task
    attempt_task = runtime_tests.RuntimeTests.attempt_task
    trust_attempt = runtime_tests.RuntimeTests.trust_attempt
    record_worktree_trust = runtime_tests.RuntimeTests.record_worktree_trust
    bind_fixture_profile = runtime_tests.RuntimeTests.bind_fixture_profile

    def legacy(self, run):
        path = Path(run['state_root']) / run['run_id'] / 'run.json'
        record = json.loads(path.read_text())
        record.pop('qa_contract', None)
        path.write_text(json.dumps(record))

    def test_legacy_records_without_qa_contract_verify_without_cleanup_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            payload = self.stage_task(root, repo, run, 'qa-legacy', pane='w2:p1',
                                      purpose='acceptance', role='qa')
            report = self.seal_task(payload, verify=False)
            self.legacy(payload)
            record = self.call('verify', {**payload, 'commit': report['commit'], 'host': 'fixture',
                                          'evidence': [{'command': ['python3', 'tests/test-deliver-runtime.py'],
                                                        'exit_code': 0,
                                                        'commit': report['commit']}]}, full=True)
            self.assertTrue(record['tasks']['qa-legacy']['verified'])
            # A contract-2 Orca record predating the QA contract keeps its older gates too.
            profile = {'harness': 'pi', 'model': 'deepseek/deepseek-flash', 'effort': 'high'}
            orca = self.call('create', {'state_root': str(root / 'state'), 'repo': str(repo),
                                        'host': {'host': 'orca', 'session': 'runtime',
                                                 'pane': 'caller'},
                                        'profiles': {'qa': profile}, 'base': 'main',
                                        'branch': 'archive',
                                        'approved': {'brief': 'fixture', 'plan': 'fixture',
                                                     'seams': ['CLI']}})
            run2 = {'state_root': str(root / 'state'), 'run_id': orca['run_id']}
            worktree = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', '-b', 'qa-orca', str(worktree), 'main')
            artifact = root / 'state' / orca['run_id'] / 'qa.md'
            artifact.write_text('QA evidence at the reviewed commit.\n')
            output = artifact.with_name('independent.txt')
            output.write_text('independent git diff --check passed\n')
            packet = {'target': 'the delivered tree', 'change': 'run the QA smokes',
                      'constraints': 'owned scratch only', 'ownership': 'QA artifact only',
                      'acceptance': 'the change works and owned inventory is clean',
                      'purpose': 'acceptance', 'profile': profile,
                      'report_path': str(artifact),
                      'verification_commands': [['git', 'diff', '--check']]}
            intent = {**run2, 'job': 'qa', 'request_id': 'req', 'native_run': 'native',
                      'native_task': 'task', 'role': 'qa', 'worktree': str(worktree),
                      'branch': 'qa-orca', 'base': orca['baseline'], 'packet': packet}
            self.call('orca-intent', intent)
            self.call('orca-receipt', {**intent, 'dispatch': 'dispatch', 'evidence': 'native receipt'})
            self.call('orca-report', {**intent, 'dispatch': 'dispatch', 'outcome': 'succeeded',
                                      'commit': orca['baseline'], 'checks': ['qa passed'],
                                      'questions': [], 'artifact_path': str(artifact),
                                      'evidence': 'native worker_done'})
            self.legacy(run2)
            proof = {'stage': 'qa', 'checks': [{'argv': ['git', 'diff', '--check'],
                                                'exit_code': 0, 'commit': orca['baseline'],
                                                'output_path': str(output)}]}
            record = self.call('orca-verify', {**run2, 'job': 'qa', 'dispatch': 'dispatch',
                                               'commit': orca['baseline'], 'host': 'runtime',
                                               'evidence': 'legacy independent inspection',
                                               'verification': proof}, full=True)
            self.assertTrue(record['orca_jobs']['qa']['verified'])

    def test_preparation_qa_and_non_qa_tasks_keep_existing_verify_and_cleanup_check(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, run = self.setup_run(root)
            preparation = self.stage_task(root, repo, run, 'qa-prep', pane='w2:p1',
                                          purpose='preparation', role='qa')
            self.seal_task(preparation)
            review = self.stage_task(root, repo, run, 'review', pane='w3:p1',
                                     purpose='acceptance', role='reviewer')
            base = self.show(review)['tasks']['review']['attempts'][-1]['base']
            self.seal_task(review, checks=[{'command': ['python3', 'tests/test-deliver-runtime.py'],
                                            'exit_code': 0, 'commit': base}])
            attempt = self.show(preparation)['tasks']['qa-prep']['attempts'][-1]
            record = self.call('cleanup-check', {**preparation,
                                                 'observation': attempt['resource'],
                                                 'landed': attempt['base']}, full=True)
            self.assertTrue(record['tasks']['qa-prep']['attempts'][-1]['cleanup_checked'])


if __name__ == '__main__':
    unittest.main()
