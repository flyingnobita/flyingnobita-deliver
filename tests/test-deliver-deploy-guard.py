#!/usr/bin/env python3
"""Guard tests: unconfigured exact-target deploy-verify, [hosts.herdr.roles.*], and retained doc contracts."""
import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
REPO = Path(__file__).resolve().parents[1]
RUNTIME_TESTS = REPO / 'tests/test-deliver-runtime.py'


def load(path, name):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


runtime_tests = load(RUNTIME_TESTS, 'runtime_tests')


class DeployGuardTests(unittest.TestCase):
    run_cli = runtime_tests.RuntimeTests.run_cli
    call = runtime_tests.RuntimeTests.call
    show = runtime_tests.RuntimeTests.show
    git = runtime_tests.RuntimeTests.git
    setup_run = runtime_tests.RuntimeTests.setup_run

    def test_unconfigured_repo_with_herdr_roles_keeps_exact_target_deploy_verify(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, _ = self.setup_run(root)
            (repo / 'docs/agents').mkdir(parents=True, exist_ok=True)
            (repo / 'docs/agents/delivery.toml').write_text(
                '[delivery]\n'
                'max_workers = 2\n\n'
                '[hosts.herdr.roles.implementer]\n'
                'harness = "codex"\n'
                'model = "gpt-6.1-sol"\n'
                'effort = "medium"\n'
                'mode = "auto"\n'
            )
            self.git(repo, 'add', 'docs/agents/delivery.toml')
            self.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-qm', 'add herdr roles config')

            parsed = tomllib.loads((repo / 'docs/agents/delivery.toml').read_text())
            roles = self.call('herdr-project-roles', {'config': parsed})
            self.assertEqual(roles['layout'], 'hosts')
            self.assertIsNone(roles['warning'])
            self.assertEqual(roles['roles']['implementer']['harness'], 'codex')

            host = {'host': 'herdr', 'session': 'fixture', 'pane': 'w1:p1'}
            run = {'state_root': str(root / 'state'), 'run_id': self.call('create', {
                'state_root': str(root / 'state'), 'repo': str(repo), 'host': host,
                'profiles': runtime_tests.FIXTURE_PROFILES, 'base': 'main', 'branch': 'deliver',
                'purpose': 'implement', 'approved': {'tickets': 'DLV-67'},
                'completion_scope': 'live-deploy'})['run_id']}
            self.git(repo, 'branch', 'deliver', 'main')
            worker = root / 'worker'
            self.git(repo, 'worktree', 'add', '-q', str(worker), 'deliver')
            (worker / 'change.txt').write_text('v1\n')
            self.git(worker, 'add', 'change.txt')
            self.git(worker, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-qm', 'work\n\nRefs #82')
            head = self.git(worker, 'rev-parse', 'HEAD')

            self.call('publication-check', {
                **run, 'head': head, 'pr_title': 'Unconfigured deploy',
                'pr_body': 'Refs #82', 'merge_message': 'Unconfigured deploy (#82)\n\nRefs #82',
                'issues': [82]})
            self.git(repo, 'checkout', '-q', 'main')
            self.git(repo, 'merge', '--squash', '-q', 'deliver')
            self.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                     '-c', 'commit.gpgsign=false', 'commit', '-qm',
                     'Unconfigured deploy (#82)\n\nRefs #82')
            merged = self.git(repo, 'rev-parse', 'HEAD')

            self.call('approve', {**run, 'approved': {
                'tickets': 'DLV-67', 'landing_ref': 'refs/heads/main'},
                'evidence': 'approved'})
            shipped = self.call('checkpoint', {
                **run, 'stage': 'ship', 'host': host, 'evidence': 'shipped',
                'merged_commit': merged}, full=True)
            self.assertEqual(shipped['deploy']['target']['commit'], merged)

            approved = self.call('deploy-approve', {
                **run, 'commit': merged, 'evidence': 'user said deploy'}, full=True)
            self.assertEqual(approved['deploy']['status'], 'approved')

            checks = [{'command': ['deploy-check'], 'exit_code': 0, 'commit': merged}]
            self.assertIn('deployment target', self.call('deploy-verify', {
                **run, 'commit': head, 'checks': checks, 'evidence': 'wrong commit'}, ok=False))
            verified = self.call('deploy-verify', {
                **run, 'commit': merged, 'checks': checks,
                'evidence': 'unconfigured exact-target check'}, full=True)
            self.assertEqual(verified['deploy']['status'], 'verified')

            # Second pass keeps verified state tied to the exact target.
            self.call('deploy-verify', {
                **run, 'commit': merged, 'checks': checks, 'evidence': 'idempotent retry'})
            self.assertEqual(self.show(run)['deploy']['target']['commit'], merged)
            self.call('tracker-close', {**run, 'issues': [82], 'evidence': 'closing'})
            self.call('tracker-close', {**run, 'issues': [82], 'evidence': 'read back',
                                        'read_back': 'DLV-67 (#82) closed'})
            completed = self.call('checkpoint', {
                **run, 'stage': 'complete', 'host': host, 'evidence': 'done'}, full=True)
            self.assertEqual(completed['stage'], 'complete')

    def test_glossary_and_active_docs_keep_plan_and_target_contracts(self):
        glossary = (REPO / 'GLOSSARY.md').read_text()
        self.assertIn('**Approved deployment target**:', glossary)
        self.assertIn('**Deployment receipt**:', glossary)
        for relative in ('skills/deliver/references/configuration.md',
                         'skills/deliver/references/run-record.md',
                         'skills/deliver/references/ship.md',
                         'skills/deliver/adapters/herdr.md',
                         'GLOSSARY.md'):
            text = (REPO / relative).read_text()
            for pattern in runtime_tests.PLAN_APPROVAL_STOP_PATTERNS:
                self.assertNotIn(pattern, text,
                                 f'{relative} regressed plan-stop contract: {pattern!r}')


if __name__ == '__main__':
    unittest.main()
