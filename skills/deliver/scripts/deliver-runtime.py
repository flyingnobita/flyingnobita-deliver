#!/usr/bin/env python3
"""Delivery's deterministic JSON boundary. Host evidence is supplied by the caller."""
import ast
import fcntl
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from datetime import datetime, timezone


def require(condition, message):
    if not condition:
        raise ValueError(message)


def observed_at():
    return datetime.now(timezone.utc).isoformat()


def select_hosts(data):
    hosts = ('herdr', 'paseo', 'orca')
    require(all(data.get(h) in ('confirmed', 'absent') for h in hosts),
            'broken or ambiguous host identity; inspect failed check')
    present = [h for h in hosts if data[h] == 'confirmed']
    require(present, 'no confirmed host')
    if len(present) > 1:
        require(data.get('choice') in present, 'multiple hosts confirmed; choose a confirmed host')
        return {'host': data['choice']}
    require(data.get('choice', present[0]) == present[0], 'chosen host is absent')
    return {'host': present[0]}


def select(data):
    # Retain the original two-host CLI for already-deployed adapter callers.
    # Updated callers use select-host, which requires explicit Orca evidence.
    return select_hosts({'orca': 'absent', **data})


def concurrency(value):
    require(type(value) is int and value > 0, 'concurrency must be a positive integer')
    return value


def completion_scope(data, previous=None):
    approved = data.get('approved') or {}
    require(isinstance(approved, dict), 'approved decisions must be an object')
    chosen = data.get('completion_scope')
    if chosen is None:
        chosen = approved.get('completion_scope')
    require(chosen is None or chosen in COMPLETION_SCOPES,
            'completion_scope must be code-only or live-deploy')
    return previous if chosen is None else chosen


PURPOSES = {
    'delivery': (('brief', 'plan', 'seams'), ('planner', 'implementer', 'reviewer', 'qa')),
    'setup': (('setup',), ('smoke',)),
    'review-only': (('review',), ('reviewer',)),
    'review-repair': (('review', 'seams'), ('reviewer', 'implementer')),
    'implement': (('tickets',), ('implementer',)),
}

# A task's purpose types what its verification proves. Only an acceptance seal
# carried by the reviewer, or by QA when it was selected, can gate shipping.
TASK_PURPOSES = ('preparation', 'findings', 'implementation', 'acceptance')
CLEANUP_OPERATIONS = ('worktree-remove', 'workspace-close', 'worker-release')
SETTLED_BOUND_S = 300
# Serialized stdout budget: callers read these bounded views, not transcripts.
STDOUT_LIMIT = 4096
GATE_CONTRACT = 2
QA_CONTRACT = 1
# An attempt in one of these states is processed; nothing about it is pending.
SETTLED_STATUSES = ('verified', 'recovered', 'continued', 'handed-off', 'abandoned', 'superseded')
COMPLETION_SCOPES = ('code-only', 'live-deploy')
DEPLOY_HANDOFF = 'Waiting on you - say deploy'
CLOSING_REFERENCE = re.compile(
    r'\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b\s*:?\s*'
    r'(?:https?://github\.com/[^\s/]+/[^\s/]+/issues/\d+|'
    r'(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#\d+)', re.IGNORECASE)


def purpose_of(task):
    return task.get('purpose', 'implementation')


def authorize_role(record, role):
    purpose = record.get('purpose', 'delivery')
    fields, roles = PURPOSES[purpose]
    require(role in roles, 'role is outside run purpose')
    if purpose == 'delivery' and role == 'planner':
        return
    require(all(record['approved'].get(k) for k in fields),
            'approved plan and seams or purpose-specific authorization required')


def migrate_orca(data):
    """Preview only: retain every legacy value and require decisions for changed semantics."""
    legacy = data['legacy']
    require(isinstance(legacy, dict), 'legacy config must be an object')
    legacy_roles = legacy.get('roles', {})
    require(isinstance(legacy_roles, dict), 'legacy roles must be a table')
    roles = {}
    for role in ('implementer', 'reviewer'):
        old = legacy_roles.get(role)
        require(old is None or isinstance(old, dict), 'legacy role must be a table')
        if old:
            require(isinstance(old.get('agent'), str) and old['agent'], 'legacy role needs agent')
            roles[role] = {'harness': old['agent']}
            roles[role].update({k: old[k] for k in ('model', 'effort') if k in old})
    setup = legacy.get('worktree_setup', 'run')
    require(setup in ('run', 'skip', 'inherit'), 'invalid worktree setup policy')
    return {'config': {'delivery': {'max_workers': concurrency(legacy.get('max_workers', 4)),
                                    'human_schedule': 'normal', 'landing': 'leave'},
                       'hosts': {'orca': {'worktree_setup': setup, 'roles': roles}}},
            'legacy': legacy,
            'missing_roles': [role for role in ('planner', 'implementer', 'reviewer', 'qa') if role not in roles],
            'decisions': [
                'Choose planner and QA profiles; validate all effective Orca launch settings.',
                'Keep the initiating orchestrator; old orchestrator/fixer profiles remain in legacy only.',
                'Landing stays leave until explicitly chosen; legacy local merge is not PR merge authority.',
                'Use the default branch unless a different base is explicitly approved for this run.',
                'Questions unresolved by the approved plan block; timeouts never authorize assumptions.',
                'Review legacy sandbox/network/unknown fields; do not modify host permissions automatically.'
            ]}


DELIVERY_ROLES = ('planner', 'implementer', 'reviewer', 'qa')
PROFILE_FIELDS = ('harness', 'model', 'effort', 'mode')


def herdr_project_roles(data):
    """Herdr's project layer lives under [hosts.herdr.roles.<role>]; legacy top-level tables still read."""
    config = data['config']
    require(isinstance(config, dict), 'project config must be an object')
    hosts = config.get('hosts', {})
    require(isinstance(hosts, dict), 'project hosts must be a table')
    herdr = hosts.get('herdr', {})
    require(isinstance(herdr, dict), 'project hosts.herdr must be a table')
    if 'roles' in herdr:
        roles = herdr['roles']
        require(isinstance(roles, dict) and set(roles) <= set(DELIVERY_ROLES)
                and all(isinstance(table, dict) for table in roles.values()),
                'Herdr roles must be known role tables')
        return {'layout': 'hosts', 'roles': roles, 'warning': None}
    legacy = {role: config[role] for role in DELIVERY_ROLES if role in config}
    require(all(isinstance(table, dict) for table in legacy.values()), 'Herdr role must be a table')
    warning = None
    if legacy:
        warning = ('docs/agents/delivery.toml uses outdated top-level role tables; '
                   'move them under [hosts.herdr.roles.<role>] with deliver-setup')
    return {'layout': 'legacy' if legacy else 'defaults', 'roles': legacy, 'warning': warning}


def profiles(data):
    layers = [data.get(key, {}) for key in ('defaults', 'project', 'run')]
    result = {}
    sessions = data.get('opencode_sessions', {})
    require(isinstance(sessions, dict), 'OpenCode session bindings must be an object')
    agy_worktrees = data.get('agy_worktrees', {})
    require(isinstance(agy_worktrees, dict), 'agy worktree bindings must be an object')
    roles = set(DELIVERY_ROLES)
    require(all(isinstance(layer, dict) and set(layer) <= roles for layer in layers),
            'unknown delivery role')
    for role in set().union(*layers):
        profile = {}
        for layer in layers:
            profile.update(layer.get(role, {}))
        require(set(profile) <= {'harness', 'model', 'effort', 'mode', 'provider', 'features'},
                'unsupported profile field')
        harness, model, effort, mode = (profile[k] for k in ('harness', 'model', 'effort', 'mode'))
        require(harness in ('codex', 'claude', 'agy', 'pi', 'omp', 'opencode'), 'unsupported harness')
        require(isinstance(model, str) and model and not model.startswith('-'), 'invalid model')
        require(not profile.get('provider') and not profile.get('features'),
                'provider/features require a verified native mapping; cannot drop settings')
        if harness == 'claude':
            require(effort in ('low', 'medium', 'high', 'xhigh', 'max'), 'unsupported Claude effort')
            require(mode in ('plan', 'auto', 'manual', 'dontAsk', 'acceptEdits', 'bypassPermissions'),
                    'unsupported Claude permission mode')
            argv = ['--model', model, '--effort', effort, '--permission-mode', mode]
        elif harness == 'pi':
            require(effort in ('off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'),
                    'unsupported Pi thinking level')
            require(mode == 'default', 'unsupported Pi mode; use default')
            argv = ['--model', model, '--thinking', effort]
        elif harness == 'omp':
            require(effort in ('off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'auto'),
                    'unsupported omp thinking level')
            require(mode in ('default', 'always-ask', 'always-ask-cached', 'write', 'yolo'),
                    'unsupported omp approval mode')
            argv = ['--model', model, '--thinking', effort]
            if mode != 'default':
                argv += ['--approval-mode', mode]
        elif harness == 'opencode':
            require(re.fullmatch(r'[^\s#/]+/[^\s#]+', model),
                    'OpenCode model must be provider/model without a variant suffix')
            require(effort in ('minimal', 'low', 'medium', 'high', 'xhigh', 'max'),
                    'unsupported OpenCode model variant')
            require(mode == 'default',
                    'unsupported OpenCode mode; preserve native approvals with default')
            # V2 Mini has no Herdr reporter. Bind a native session before full-TUI startup.
            argv = None
            provider, model_id = model.split('/', 1)
            session_request = {'model': {'providerID': provider, 'id': model_id, 'variant': effort}}
            if role in sessions:
                binding = sessions[role]
                require(isinstance(binding, dict) and set(binding) == {'directory', 'session'},
                        'OpenCode binding requires expected directory and native session')
                directory = binding['directory']
                require(isinstance(directory, str) and Path(directory).is_absolute()
                        and Path(directory).is_dir(), 'OpenCode worktree directory must exist and be absolute')
                session = binding['session']
                require(isinstance(session, dict) and
                        session.get('model') == session_request['model'],
                        'OpenCode session model/variant differs from requested profile')
                require(isinstance(session.get('location'), dict), 'OpenCode native session location required')
                location = session['location'].get('directory')
                require(isinstance(location, str) and Path(location).is_absolute()
                        and Path(location).resolve() == Path(directory).resolve(),
                        'OpenCode session belongs to another directory')
                session_id = session.get('id')
                require(isinstance(session_id, str) and re.fullmatch(r'ses_[A-Za-z0-9]+', session_id),
                        'invalid OpenCode native session ID')
                argv = ['--session', session_id]
        elif harness == 'agy':
            require(effort in ('low', 'medium', 'high', 'xhigh', 'max'), 'unsupported agy effort')
            require(mode in ('plan', 'auto', 'accept-edits', 'dangerously-skip-permissions'),
                    'unsupported agy permission mode')
            argv = ['--model', model, '--effort', effort]
            argv += (['--dangerously-skip-permissions'] if mode == 'dangerously-skip-permissions'
                     else ['--mode', mode])
            if role in agy_worktrees:
                directory = agy_worktrees[role]
                require(isinstance(directory, str) and Path(directory).is_absolute()
                        and Path(directory).is_dir(),
                        'agy worktree directory must exist and be absolute')
                # One --settings object: a later one would replace this trust entry.
                argv += ['--settings', json.dumps({'trustedWorkspaces': [str(Path(directory).resolve())]},
                                                  separators=(',', ':'))]
        else:
            require(effort in ('low', 'medium', 'high', 'xhigh'), 'unsupported Codex effort')
            require(mode in ('full-access', 'auto', 'read-only'), 'unsupported Codex permission mode')
            argv = ['--model', model, '-c', 'model_reasoning_effort=' + json.dumps(effort)]
            if mode == 'full-access':
                argv += ['--dangerously-bypass-approvals-and-sandbox']
            else:
                argv += ['--sandbox', 'read-only' if mode == 'read-only' else 'workspace-write',
                         '--ask-for-approval', 'on-request']
        result[role] = {'profile': profile, 'argv': argv, 'availability_verified': False}
        if harness == 'opencode':
            result[role]['session_request'] = session_request
    require(all(role in result and result[role]['profile']['harness'] == 'opencode' for role in sessions),
            'OpenCode session binding has no matching OpenCode role')
    require(all(role in result and result[role]['profile']['harness'] == 'agy' for role in agy_worktrees),
            'agy worktree binding has no matching agy role')
    return result


def identifier(value):
    require(isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', value),
            'invalid identifier')
    return value


def orca_task(data):
    packet = data['packet']
    require(isinstance(packet, dict), 'structured task packet required')
    fields = ('target', 'change', 'constraints', 'ownership', 'acceptance')
    for field in fields:
        value = packet.get(field)
        require(isinstance(value, str) and value.strip() and
                not re.fullmatch(r'<[^>]+>', value.strip()), 'complete task field required: ' + field)
    profile = packet.get('profile')
    require(isinstance(profile, dict) and set(profile) <= {'harness', 'model', 'effort'}
            and isinstance(profile.get('harness'), str) and profile['harness'].strip(),
            'selected native profile required')
    for field in ('model', 'effort'):
        require(field not in profile or isinstance(profile[field], str) and profile[field].strip(),
                'invalid native profile field')
    require(not profile.get('effort') or profile.get('model'), 'effort requires explicit model')
    path = packet.get('report_path')
    require(isinstance(path, str) and Path(path).is_absolute(), 'absolute report path required')
    commands = packet.get('verification_commands')
    require(isinstance(commands, list) and commands and all(
        isinstance(argv, list) and argv and all(isinstance(arg, str) and arg for arg in argv)
        for argv in commands), 'explicit verification command argv required')
    require(packet.get('axis') in (None, 'standards', 'spec'), 'unknown review axis')
    purpose = packet.get('purpose')
    require(purpose is None or purpose in TASK_PURPOSES,
            'task packet purpose must be preparation, findings, implementation or acceptance')
    lines = [field.capitalize() + ': ' + packet[field].strip() for field in fields]
    if purpose:
        # Only a typed packet adds this line, so a legacy packet keeps its original digest.
        lines.append('Purpose: ' + purpose)
    lines += ['Profile: ' + json.dumps(profile, sort_keys=True), 'Report: ' + path,
              'Independent verification commands: ' + json.dumps(commands)]
    if packet.get('axis'):
        lines.append('Review axis: ' + packet['axis'])
    spec = '\n\n'.join(lines)
    return {'spec': spec, 'sha256': hashlib.sha256(spec.encode()).hexdigest()}


def orca_artifact(path, directory, nonempty=True):
    path = Path(path)
    require(path.is_absolute() and not path.is_symlink() and path.is_file(),
            'durable regular artifact required')
    resolved = path.resolve()
    require(resolved.is_relative_to(directory.resolve()) and path.stat().st_uid == os.getuid(),
            'artifact must be owned and inside this private run directory')
    digest = hashlib.sha256()
    size = 0
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(65536), b''):
            size += len(block)
            digest.update(block)
    require(not nonempty or size, 'report artifact is empty')
    return {'path': str(resolved), 'sha256': digest.hexdigest(), 'bytes': size}


def orca_verification(data, record, job, directory):
    require(orca_artifact(job['report']['artifact']['path'], directory) == job['report']['artifact'],
            'settled report artifact changed')
    proof = data.get('verification')
    require(isinstance(proof, dict) and proof.get('stage') == job['role'],
            'explicit stage-specific independent verification required')
    checks = proof.get('checks')
    require(isinstance(checks, list) and len(checks) == len(job['packet']['verification_commands']),
            'every planned independent check required')
    captured = []
    for expected, check in zip(job['packet']['verification_commands'], checks):
        require(isinstance(check, dict) and check.get('argv') == expected
                and type(check.get('exit_code')) is int and check['exit_code'] == 0
                and check.get('commit') == data['commit'], 'independent check failed or mismatched')
        artifact = orca_artifact(check['output_path'], directory, nonempty=False)
        require(artifact['path'] != job['report']['artifact']['path'],
                'worker report is not independent check output')
        captured.append({**check, 'output': artifact})
    if job['role'] == 'reviewer':
        require(proof.get('verdict') == 'clean' and type(proof.get('must_fix')) is int
                and proof['must_fix'] == 0, 'clean review verdict with zero must-fix required')
    return {**proof, 'checks': captured}


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True,
                                   stderr=subprocess.PIPE).strip()


def patch_ids(repo, base, tip):
    """The stable patch-id of each commit in base..tip, oldest first; merges are refused."""
    require(not git(repo, 'rev-list', '--merges', base + '..' + tip), 'merge commit in range')
    ids = []
    for commit in git(repo, 'rev-list', '--reverse', base + '..' + tip).split():
        diff = subprocess.check_output(['git', '-C', str(repo), 'show', '--format=', '--patch', commit])
        line = subprocess.run(['git', '-C', str(repo), 'patch-id', '--stable'], input=diff,
                              capture_output=True, check=True).stdout.decode().split()
        ids.append(line[0] if line else '')
    return ids


def state_root(data, create=True):
    default = Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state')) / 'flyingnobita-deliver'
    root = Path(data.get('state_root', default)).expanduser().resolve()
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(root.is_dir(), 'state root missing')
    require(root.stat().st_uid == os.getuid() and root.stat().st_mode & 0o077 == 0,
            'state root must be private and owned by current user')
    return root


def atomic(path, value):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.pending-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_snapshot(path):
    """The record and its file identity from one read; writers replace the file atomically."""
    with path.open('rb') as stream:
        info = os.fstat(stream.fileno())
        raw = stream.read()
    return json.loads(raw), {'path': str(path), 'bytes': info.st_size,
                             'mtime': datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(),
                             'read_at': observed_at()}


def stdout_size(value):
    """Actual UTF-8 stdout size, final newline included."""
    return len((json.dumps(value) + '\n').encode())


def require_bounded(command, value):
    require(stdout_size(value) <= STDOUT_LIMIT,
            f'{command} exceeds {STDOUT_LIMIT} bytes; inspect with show --full')


def bounded_receipt(command, receipt):
    """An oversized receipt still names the committed status; its detail stays in the record."""
    if stdout_size(receipt) <= STDOUT_LIMIT:
        return receipt
    return {'run_id': receipt.get('run_id'), 'command': command, 'status': receipt.get('status'),
            'truncated': True,
            'detail': f'receipt exceeds {STDOUT_LIMIT} bytes; the command was applied; '
                      'inspect with show --full'}


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(65536), b''):
            digest.update(block)
    return digest.hexdigest()


class writer_lock:
    """The run's mutation lock, held only for a brief read/modify/write around live work."""

    def __init__(self, directory):
        self.directory = directory

    def __enter__(self):
        self.handle = (self.directory / 'writer.lock').open('a')
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.handle.close()
            raise ValueError('another orchestrator is mutating this run') from None
        return self

    def __exit__(self, *_error):
        self.handle.close()


def create(data):
    repo = Path(git(data['repo'], 'rev-parse', '--show-toplevel')).resolve()
    common = Path(git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir')).resolve()
    root = state_root(data)
    require(not root.is_relative_to(repo), 'state must be outside project checkout')
    require(data['host'].get('host') in ('herdr', 'paseo', 'orca') and data['host'].get('session')
            and data['host'].get('pane'), 'host/session/pane binding required')
    require(isinstance(data.get('approved', {}), dict), 'approved decisions must be an object')
    baseline = git(repo, 'rev-parse', '--verify', data['base'] + '^{commit}')
    git(repo, 'check-ref-format', '--branch', data['branch'])
    branch_ref = 'refs/heads/' + data['branch']
    exists = subprocess.run(['git', '-C', str(repo), 'show-ref', '--verify', '--quiet', branch_ref],
                            check=False).returncode
    require(exists in (0, 1), 'cannot inspect integration branch')
    if exists == 0:
        require(baseline == git(repo, 'rev-parse', branch_ref + '^{commit}'),
                'integration branch does not match approved base')
    limit = concurrency(data.get('concurrency', 3))
    bound = data.get('settled_bound_s', SETTLED_BOUND_S)
    require(type(bound) is int and 1 <= bound <= 86400, 'settled bound must be 1-86400 seconds')
    purpose = data.get('purpose', 'delivery')
    require(purpose in PURPOSES, 'unknown run purpose')
    scope = completion_scope(data)
    run_id = uuid.uuid4().hex
    directory = root / run_id
    directory.mkdir(mode=0o700)
    (directory / 'reports').mkdir(mode=0o700)
    record = {'schema': 1, 'run_id': run_id, 'repo': str(repo), 'common_dir': str(common),
              'baseline': baseline, 'base': data['base'], 'branch': data['branch'], 'stage': 'setup',
              'host': data['host'], 'approved': data.get('approved', {}), 'profiles': data['profiles'],
              'tasks': {}, 'evidence': [], 'concurrency': limit, 'purpose': purpose,
              'settled_bound_s': bound, 'gate_contract': GATE_CONTRACT,
              'test_contract': 1, 'profile_contract': 1, 'receipt_contract': 1,
              'qa_contract': QA_CONTRACT}
    if scope is not None:
        record['completion_scope'] = scope
        if scope == 'live-deploy':
            record['deploy'] = {'status': 'pending-approval', 'history': []}
    if data['host']['host'] == 'orca':
        contract = data.get('orca_contract', 2)
        require(type(contract) is int and contract in (1, 2), 'unsupported Orca contract')
        record['orca_contract'] = contract
    atomic(directory / 'run.json', record)
    return record


def orca_head(record, job):
    worktree = Path(job['worktree']).resolve()
    require(worktree != Path(record['repo']), 'worker must use isolated worktree')
    require(git(worktree, 'rev-parse', '--path-format=absolute', '--git-common-dir') == record['common_dir'],
            'worktree belongs to another repository')
    require(git(worktree, 'symbolic-ref', '--short', 'HEAD') == job['branch'], 'branch mismatch')
    return git(worktree, 'rev-parse', 'HEAD')


def orca_evidence(command, data, record, directory):
    """Journal native identities; Orca alone decides lifecycle, retries and settlement."""
    require(record['host']['host'] == 'orca', 'Orca host required')
    jobs = record.setdefault('orca_jobs', {})
    key = identifier(data['job'])
    if command == 'orca-intent':
        require(key not in jobs, 'dispatch already intended; reconcile native request before retry')
        role = data['role']
        authorize_role(record, role)
        require(sum('report' not in j and 'rejection' not in j for j in jobs.values()) < record['concurrency'],
                'concurrency limit reached')
        for field in ('request_id', 'native_run', 'native_task'):
            identifier(data[field])
        require(all(j['request_id'] != data['request_id'] for j in jobs.values()), 'request already recorded')
        require(record.get('orca_run', data['native_run']) == data['native_run'], 'native run mismatch')
        job = {k: data[k] for k in ('request_id', 'native_run', 'native_task', 'role', 'worktree', 'branch', 'base')}
        job['worktree'] = str(Path(job['worktree']).resolve())
        require(orca_head(record, job) == data['base'], 'base changed before dispatch')
        for old in jobs.values():
            if 'report' not in old and 'rejection' not in old:
                require(old['worktree'] != job['worktree'] and old['branch'] != job['branch'],
                        'workspace already has a pending dispatch')
        if record.get('orca_contract', 1) >= 2:
            packet = data.get('packet')
            compiled = orca_task({'packet': packet})
            require(gate_contract(record) < GATE_CONTRACT or packet.get('purpose'),
                    'a new Orca intent needs a typed packet purpose')
            require(packet.get('purpose') != 'acceptance' or role in ('reviewer', 'qa'),
                    'an acceptance packet names the reviewer or qa role')
            require(packet['profile'] == record['profiles'].get(role), 'task profile differs from selected role')
            report_path = Path(packet['report_path']).resolve()
            require(report_path.is_relative_to(directory.resolve()) and
                    not report_path.is_relative_to(Path(job['worktree'])),
                    'task report must be inside private run directory, outside worktree')
            job['packet'], job['compiled_task'] = packet, compiled
        job['verified'] = False
        job['created_at'] = observed_at()
        if job['role'] == 'qa' and record.get('qa_contract') == QA_CONTRACT:
            job['qa_nonce'] = uuid.uuid4().hex
        jobs[key] = job
        record['orca_run'] = data['native_run']
        return
    job = jobs[key]
    require('rejection' not in job, 'rejected intent is immutable')
    if command == 'orca-receipt':
        require('dispatch' not in job and data.get('evidence'), 'receipt already recorded or missing evidence')
        require(all(data.get(k) == job[k] for k in ('native_run', 'native_task', 'request_id')),
                'native receipt identity mismatch')
        dispatch = identifier(data['dispatch'])
        require(all(j.get('dispatch') != dispatch for j in jobs.values()), 'dispatch already bound')
        job['dispatch'] = dispatch
        job['receipt'] = data['evidence']
    elif command == 'orca-report':
        require(job.get('dispatch') and all(data.get(k) == job[k] for k in ('native_run', 'native_task', 'dispatch')),
                'native completion identity mismatch')
        require('report' not in job, 'report is immutable')
        require(data.get('outcome') in ('succeeded', 'failed') and data.get('checks')
                and isinstance(data.get('questions'), list) and data.get('evidence'), 'incomplete completion report')
        validate_questions(record, data)
        require(data['commit'] == orca_head(record, job), 'report commit mismatch')
        report = {k: data[k] for k in ('native_run', 'native_task', 'dispatch', 'outcome', 'commit',
                                      'checks', 'questions', 'evidence')}
        if 'notes' in data:
            report['notes'] = data['notes']
        if record.get('orca_contract', 1) >= 2:
            require(data.get('artifact_path') == job['packet']['report_path'],
                    'matching packet report artifact required')
            report['artifact'] = orca_artifact(data['artifact_path'], directory)
        path = directory / 'reports' / (key + '-orca.json')
        if path.exists():
            require(json.loads(path.read_text()) == report, 'report is immutable')
        else:
            atomic(path, report)
        job['report'] = report
        job['report_path'] = str(path)
    elif command == 'orca-rejected':
        require('dispatch' not in job and 'report' not in job, 'dispatch exists; use native settlement')
        require(all(data.get(k) == job[k] for k in ('native_run', 'native_task', 'request_id')),
                'native rejection identity mismatch')
        recorded = data.get('request_state') == 'completed' and data.get('task_state') in ('ready', 'failed')
        # Orca rejects blocked Tasks before its request journal starts. A missing
        # receipt alone remains uncertain; retain the exact matching direct refusal.
        refusal = data.get('preflight_rejection')
        error = refusal.get('error', {}) if isinstance(refusal, dict) else {}
        error_data = error.get('data', {}) if isinstance(error, dict) else {}
        direct = (data.get('request_state') == 'absent' and data.get('task_state') == 'pending'
                  and isinstance(refusal, dict) and refusal.get('ok') is False
                  and isinstance(error, dict) and error.get('code') == 'task_not_startable'
                  and isinstance(error_data, dict) and error_data.get('status') == 'pending'
                  and error_data.get('taskId') == job['native_task']
                  and error_data.get('orchestrationRequestId') == job['request_id'])
        require((recorded or direct) and data.get('dispatch_absent') is True and data.get('evidence'),
                'recorded rejection or matching direct preflight refusal and inspected absence of dispatch required')
        require(orca_head(record, job) == job['base'] and
                not git(job['worktree'], 'status', '--porcelain', '--untracked-files=all'),
                'work changed; preserve and inspect')
        job['rejection'] = {k: data[k] for k in ('request_state', 'task_state', 'dispatch_absent', 'evidence')}
        if direct:
            job['rejection']['preflight_rejection'] = refusal
    elif command == 'orca-rebased':
        # The orchestrator's landing rebase onto a moved target; only identical patches qualify.
        report = job.get('report', {})
        require(report.get('outcome') == 'succeeded' and not job.get('verified')
                and data.get('evidence'), 'rebase claim requires an unverified successful report and evidence')
        head = orca_head(record, job)
        require(data.get('commit') == head and
                not git(job['worktree'], 'status', '--porcelain', '--untracked-files=all'),
                'rebased commit must be the clean worktree HEAD')
        onto = git(record['repo'], 'rev-parse', '--verify', data['onto'] + '^{commit}')
        require(onto != job['base'] and subprocess.run(
            ['git', '-C', record['repo'], 'merge-base', '--is-ancestor', job['base'], onto],
            capture_output=True, check=False).returncode == 0,
                'rebase target must descend from the job base')
        require(git(record['repo'], 'merge-base', onto, head) == onto, 'commit is not on the rebase target')
        require(patch_ids(record['repo'], onto, head) == patch_ids(record['repo'], job['base'], report['commit']),
                'patches differ from the reported commits; return the conflict to the worker')
        job['rebased'] = {'onto': onto, 'commit': head, 'evidence': data['evidence'], 'at': observed_at()}
    elif command == 'orca-verify':
        report = job.get('report', {})
        require(report.get('outcome') == 'succeeded' and not report.get('questions'),
                'successful report without pending questions required')
        require(data.get('dispatch') == job['dispatch'] and data.get('host') == record['host']['session'],
                'dispatch/host mismatch')
        landed = job.get('rebased', {}).get('commit', report['commit'])
        require(data.get('evidence') and data['commit'] == landed == orca_head(record, job),
                'independent verification/commit mismatch')
        require(not git(job['worktree'], 'status', '--porcelain', '--untracked-files=all'),
                'uncommitted work; verify committed result')
        proof = orca_verification(data, record, job, directory) if record.get('orca_contract', 1) >= 2 else None
        cleanup = None
        if record.get('qa_contract') == QA_CONTRACT and job['role'] == 'qa' \
                and (job.get('packet') or {}).get('purpose') == 'acceptance' \
                and record.get('orca_contract', 1) >= 2:
            cleanup = validate_qa_cleanup(record, job,
                                          {'job': key, 'dispatch': job['dispatch'],
                                           'commit': data['commit']},
                                          data.get('cleanup_receipt'), directory)
        job['verified'] = True
        job['seal'] = {'purpose': (job.get('packet') or {}).get('purpose', 'implementation'),
                       'role': job['role'], 'commit': data['commit'],
                       'tree': git(record['repo'], 'rev-parse', data['commit'] + '^{tree}'),
                       'checks': [{'command': check.get('argv'), 'exit_code': check.get('exit_code'),
                                   'commit': check.get('commit')}
                                  for check in ((proof or {}).get('checks') or [])],
                       'at': observed_at()}
        record['evidence'].append({'job': key, 'dispatch': job['dispatch'], 'commit': data['commit'],
                                   'verification': proof or data['evidence'],
                                   **({'qa_cleanup': cleanup} if cleanup else {})})
    else:
        raise ValueError('unsupported Orca evidence operation')


def check_resource(record, resource):
    require(all(resource.get(k) for k in ('worktree', 'branch', 'workspace', 'pane', 'agent', 'session')),
            'complete resource binding required')
    require(resource['session'] in (record['host']['session'], *record.get('previous_sessions', [])),
            'resource host mismatch')
    worktree = Path(resource['worktree']).resolve()
    require(worktree != Path(record['repo']), 'worker must use isolated worktree')
    require(git(worktree, 'rev-parse', '--path-format=absolute', '--git-common-dir') == record['common_dir'],
            'worktree belongs to another repository')
    require(git(worktree, 'symbolic-ref', '--short', 'HEAD') == resource['branch'], 'branch mismatch')
    return git(worktree, 'rev-parse', 'HEAD')


TRUST_METHODS = ('harness-config', 'native-flag', 'operator-accepted', 'not-required')


def planned_harness(attempt):
    return (attempt.get('requested_profile') or {}).get('harness')


def trusts_checkout(entry, attempt):
    """Whether a recorded acknowledgement covers this attempt's checkout and planned harness."""
    harness = planned_harness(attempt)
    path = str(Path(attempt['resource']['worktree']).resolve())
    return bool(harness) and entry['harness'] == harness and entry['trusted_path'] == path


def worktree_trust(task, attempt):
    """The acknowledgement for this attempt's exact checkout and planned harness, if recorded."""
    return next((entry for entry in task.get('worktree_trust', []) if trusts_checkout(entry, attempt)), None)


def require_worktree_trust(task, attempt):
    require(planned_harness(attempt), 'record the planned profile before dispatch')
    require(worktree_trust(task, attempt) is not None,
            'record the worktree trust acknowledgement for this checkout and harness before dispatch')


def test_commit(repo, value):
    require(isinstance(value, str) and re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', value),
            'test provenance requires full commit hashes')
    try:
        resolved = git(repo, 'rev-parse', '--verify', value + '^{commit}')
    except subprocess.CalledProcessError:
        resolved = None
    require(resolved == value, 'test provenance commit mismatch')


def test_report(record, task, attempt, report):
    # Legacy runs remain resumable; opting into proof always validates it.
    required = task['role'] == 'implementer' and record.get('test_contract') == 1
    if not required and 'test_scope' not in report and 'test_evidence' not in report:
        return []
    scope, groups = report.get('test_scope'), report.get('test_evidence')
    require(scope in ('changed', 'none', 'docs-only') and isinstance(groups, list),
            'test_scope and test_evidence required for implementer reports')
    changed = git(record['repo'], 'diff', '--name-only', '--diff-filter=ACMRT',
                  attempt['base'], report['commit']).splitlines()
    # Catch omission of conventional test files; custom seams still need review.
    changed_tests = {p for p in changed if
                     set(Path(p).parts[:-1]) & {'test', 'tests', '__tests__', 'spec', 'specs'}
                     or Path(p).name.startswith('test_')
                     or re.search(r'(?:_test\.[^.]+|\.(?:test|spec)\.[^.]+|\.bats)$', p)}
    if scope != 'changed':
        require(not groups and isinstance(report.get('test_reason'), str) and report['test_reason'].strip(),
                'no-test exemption requires a reason and empty test_evidence')
        require(not changed_tests, 'changed test files cannot use a no-test exemption')
        if scope == 'docs-only':
            paths = git(record['repo'], 'diff', '--name-only', attempt['base'], report['commit']).splitlines()
            require(all(Path(p).suffix.lower() in ('.md', '.rst', '.txt', '.adoc') for p in paths),
                    'docs-only exemption contains non-document changes')
        return []
    require(groups, 'changed tests require provenance groups')
    ids = set()
    covered = set()
    for group in groups:
        require(isinstance(group, dict) and isinstance(group.get('id'), str) and group['id']
                and group['id'] not in ids, 'test provenance needs unique group ids')
        ids.add(group['id'])
        kind = group.get('kind')
        require(kind in ('behavioral', 'guard', 'bootstrap'), 'unknown test provenance kind')
        for field in ('subject_commit', 'test_commit'):
            test_commit(record['repo'], group.get(field))
        require(kind != 'behavioral' or group['subject_commit'] != report['commit'],
                'behavioral red subject is the final green commit')
        require(kind == 'behavioral' or (isinstance(group.get('reason'), str) and group['reason'].strip()),
                'guard/bootstrap classification requires its plan-backed reason')
        tests = group.get('tests')
        require(isinstance(tests, list) and tests, 'test paths and content hashes required')
        paths = set()
        for test in tests:
            require(isinstance(test, dict), 'test path/hash entry must be an object')
            path = test.get('path')
            require(isinstance(path, str) and path and not Path(path).is_absolute()
                    and '..' not in Path(path).parts and path not in paths,
                    'test paths must be unique checkout-relative files')
            paths.add(path)
            covered.add(path)
            try:
                blob = subprocess.check_output(['git', '-C', record['repo'], 'cat-file', 'blob',
                                                group['test_commit'] + ':' + path],
                                               stderr=subprocess.PIPE)
            except subprocess.CalledProcessError:
                raise ValueError('test path missing from the cited test commit') from None
            require(test.get('sha256') == hashlib.sha256(blob).hexdigest(),
                    'test content hash differs from cited test commit')
    require(changed_tests <= covered, 'changed test paths missing from provenance groups')
    return groups


def test_results(record, task, attempt, report, data):
    groups = test_report(record, task, attempt, report)
    results = data.get('test_results', [])
    require(isinstance(results, list) and len(results) == len(groups),
            'independent before/after receipts required for every test group')
    require(all(isinstance(row, dict) and isinstance(row.get('id'), str) for row in results),
            'test results require group ids')
    indexed = {row['id']: row for row in results}
    require(set(indexed) == {group['id'] for group in groups}, 'test receipt group mismatch')
    proof = []
    for group in groups:
        for phase in ('before', 'after'):
            reference = indexed[group['id']][phase]
            path = Path(reference['path'])
            require(path.is_absolute() and path.is_file() and not path.is_symlink()
                    and not path.resolve().is_relative_to(Path(attempt['resource']['worktree']).resolve()),
                    'independent receipt must be a regular file outside the worker checkout')
            content = path.read_bytes()
            require(reference.get('sha256') == hashlib.sha256(content).hexdigest(),
                    'independent receipt hash mismatch')
            if record.get('receipt_contract') == 1:
                # A hand-written receipt can claim an exit status nobody observed.
                require(any(entry.get('sha256') == reference['sha256'] and entry.get('group') == group['id']
                            and entry.get('phase') == phase for entry in attempt.get('runtime_receipts', [])),
                        'receipt was not produced by the runtime receipt command for this group and phase')
            receipt = json.loads(content)
            require(isinstance(receipt, dict), 'independent receipt must be an object')
            expected = {'run_id': record['run_id'], 'task': data['task'], 'attempt': attempt['id'],
                        'phase': phase, 'test_commit': group['test_commit'], 'tests': group['tests'],
                        'subject_commit': group['subject_commit'] if phase == 'before' else report['commit']}
            require(all(receipt.get(k) == v for k, v in expected.items()),
                    'independent receipt identity, commit or test content mismatch')
            command = receipt.get('command')
            require(isinstance(command, list) and command and all(isinstance(arg, str) for arg in command),
                    'independent receipt command argv required')
            rc = receipt.get('returncode')
            require(type(rc) is int, 'receipt returncode must be an integer')
            failure = phase == 'before' and group['kind'] in ('behavioral', 'bootstrap')
            expected_class = ('assertion-failure' if group['kind'] == 'behavioral' else 'bootstrap-absence') if failure else 'passed'
            require((0 < rc <= 255 if failure else rc == 0)
                    and receipt.get('classification') == expected_class,
                    'receipt is not the required assertion failure, bootstrap absence or pass')
            proof.append({'group': group['id'], **reference, 'receipt': receipt})
    return proof


FAILURE_CLASSES = {'behavioral': 'assertion-failure', 'bootstrap': 'bootstrap-absence'}


FAILURE_LINE = re.compile(r'error|fail|assert|expected|unable|cannot|not found|traceback', re.I)
ANSI_ESCAPE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')


def failure_excerpt(output):
    # The red proof needs the failing line; the full log stays out of the private record.
    lines = (ANSI_ESCAPE.sub('', line).strip() for line in output.decode('utf-8', 'replace').splitlines())
    return [line[:200] for line in lines if FAILURE_LINE.search(line)][:12]


def record_receipt(record, task, attempt, data, directory):
    """Run one test-group command at its phase commit and write the receipt itself.

    The returncode comes from this process, so a receipt can never claim an
    exit status that was not observed. Before-phase runs check out the subject
    commit with the cited test files from the test commit; after-phase runs the
    reported (or landed) commit.
    """
    require(attempt['status'] == 'reported', 'matching report required')
    report = sealed_report(attempt)
    groups = {group['id']: group for group in report.get('test_evidence') or []}
    group = groups.get(data.get('group'))
    require(group is not None, 'receipt group must be one of the report\'s test groups')
    phase = data.get('phase')
    require(phase in ('before', 'after'), 'receipt phase must be before or after')
    command = data.get('command')
    require(isinstance(command, list) and command and all(isinstance(arg, str) and arg for arg in command),
            'receipt command argv required')
    timeout = data.get('timeout_s', 900)
    require(type(timeout) is int and 1 <= timeout <= 3600, 'receipt timeout must be 1-3600 seconds')
    subject = group['subject_commit'] if phase == 'before' else attempt.get('rebased', {}).get(
        'commit', report['commit'])
    scratch = Path(tempfile.mkdtemp(prefix='deliver-receipt-'))
    checkout = scratch / 'checkout'
    try:
        git(record['repo'], 'worktree', 'add', '-q', '--detach', str(checkout), subject)
        try:
            if phase == 'before':
                for test in group['tests']:
                    blob = subprocess.check_output(['git', '-C', record['repo'], 'cat-file', 'blob',
                                                    group['test_commit'] + ':' + test['path']])
                    target = checkout / test['path']
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(blob)
            try:
                result = subprocess.run(command, cwd=checkout, capture_output=True, timeout=timeout,
                                        env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
                rc, output = result.returncode, result.stdout + result.stderr
            except subprocess.TimeoutExpired:
                raise ValueError('receipt command timed out') from None
            except FileNotFoundError:
                raise ValueError('receipt command not found') from None
        finally:
            subprocess.run(['git', '-C', record['repo'], 'worktree', 'remove', '--force', str(checkout)],
                           capture_output=True)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if rc == 0:
        require(not (phase == 'before' and group['kind'] in FAILURE_CLASSES),
                f'the command passed on the base; a {group["kind"]} group must fail there')
        classification = 'passed'
    else:
        require(rc > 0, 'receipt command was killed by a signal')
        classification = FAILURE_CLASSES.get(group['kind'])
        require(classification is not None and phase == 'before',
                f'the command failed with exit {rc}; a {group["kind"]} group must pass in this phase')
    receipt = {'run_id': record['run_id'], 'task': data['task'], 'attempt': attempt['id'],
               'phase': phase, 'subject_commit': subject, 'test_commit': group['test_commit'],
               'tests': group['tests'], 'command': command, 'returncode': rc,
               'classification': classification, 'producer': 'deliver-runtime receipt',
               'output_sha256': hashlib.sha256(output).hexdigest(), 'at': observed_at()}
    if rc != 0:
        receipt['failure_excerpt'] = failure_excerpt(output)
    receipts = directory / 'receipts'
    receipts.mkdir(mode=0o700, exist_ok=True)
    path = receipts / f'{data["task"]}-{attempt["id"]}-{group["id"]}-{phase}.json'
    require(not path.exists(), 'receipt already recorded for this group and phase')
    content = json.dumps(receipt, indent=1).encode()
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'wb') as handle:
        handle.write(content)
    attempt.setdefault('runtime_receipts', []).append(
        {'group': group['id'], 'phase': phase, 'path': str(path),
         'sha256': hashlib.sha256(content).hexdigest(), 'returncode': rc,
         'classification': classification})


def qa_driver(value):
    require(isinstance(value, str) and value, 'QA driver path required')
    path = Path(value)
    require(path.is_absolute() and path.is_file() and not path.is_symlink()
            and path.stat().st_uid == os.getuid(), 'QA driver must be an owned regular file')
    return path.resolve()


def qa_arguments(value, name):
    require(isinstance(value, list) and value and all(isinstance(arg, str) and arg for arg in value),
            name + ' must be a nonempty argv list')
    return value


def qa_strings(value, name):
    require(isinstance(value, list) and all(isinstance(item, str) and item for item in value),
            name + ' must be a list of nonempty strings')
    return value


def qa_environment(value):
    require(value is None or isinstance(value, dict), 'QA env must be an object')
    env = value or {}
    require(all(isinstance(key, str) and key and isinstance(item, str) for key, item in env.items()),
            'QA env must map names to string values')
    return env


def qa_timeout(value):
    require(type(value) in (int, float) and 0 < value <= 3600, 'QA timeout must be 0-3600 seconds')
    return value


def qa_prefix(value):
    require(isinstance(value, str) and re.fullmatch(r'qa[0-9A-Za-z_-]{1,40}', value),
            'QA owner prefix must start with qa and name this work')
    return value


def qa_syntax(driver):
    head = driver.open('rb').readline(200).decode(errors='replace')
    if driver.suffix in ('.sh', '.bash') or 'bash' in head or head.rstrip().endswith('/sh'):
        result = subprocess.run(['bash', '-n', str(driver)], capture_output=True, text=True,
                                timeout=30)
        # Diagnostics stay typed: driver text may carry caller data and is never echoed.
        require(result.returncode == 0, 'QA driver shell syntax error')
    elif driver.suffix == '.py' or 'python' in head:
        try:
            ast.parse(driver.read_text(), filename=str(driver))
        except SyntaxError as error:
            raise ValueError(f'QA driver Python syntax error at line {error.lineno}') from None


def qa_sources(driver, value):
    """The exact driver-adjacent Python sources, resolved once with their bytes at rest."""
    require(value is None or isinstance(value, list), 'embedded_python must be a path list')
    sources = []
    for entry in value or []:
        require(isinstance(entry, str) and entry, 'embedded Python paths must be nonempty strings')
        path = Path(entry)
        path = path if path.is_absolute() else driver.parent / path
        require(path.is_file() and not path.is_symlink(),
                'embedded Python file required: ' + str(path))
        sources.append({'path': str(path.resolve()), 'sha256': file_sha256(path)})
    return sources


def qa_parse_sources(sources):
    for source in sources:
        try:
            ast.parse(Path(source['path']).read_text(), filename=source['path'])
        except SyntaxError as error:
            raise ValueError(f'embedded Python syntax error in {source["path"]} '
                             f'at line {error.lineno}') from None


def qa_sources_verified(driver, evidence, stage):
    """Prove the bytes checked and the bytes launched are the same file content."""
    try:
        current = [{'path': evidence['driver'], 'sha256': file_sha256(driver)}]
        current += [{'path': item['path'], 'sha256': file_sha256(item['path'])}
                    for item in evidence['source_files']]
    except OSError:
        raise ValueError('QA driver or declared Python changed ' + stage) from None
    expected = [{'path': evidence['driver'], 'sha256': evidence['driver_sha256']}]
    expected += evidence['source_files']
    require(current == expected, 'QA driver or declared Python changed ' + stage)


def qa_inline_sources(value):
    require(value is None or isinstance(value, list), 'embedded_python_sources must be a source list')
    sources = []
    for index, source in enumerate(value or []):
        require(isinstance(source, str) and source, 'embedded Python sources must be nonempty strings')
        try:
            ast.parse(source, filename=f'embedded-{index}.py')
        except SyntaxError as error:
            raise ValueError(f'embedded Python syntax error in source {index} '
                             f'at line {error.lineno}') from None
        sources.append({'path': f'embedded-{index}.py',
                        'sha256': hashlib.sha256(source.encode()).hexdigest()})
    return sources


def qa_child_env(env, context, scratch, report):
    """Select the environment: no value reaches a receipt, and no undisclosed key reaches the driver."""
    base = {key: os.environ[key] for key in ('PATH', 'HOME', 'TMPDIR', 'LANG') if key in os.environ}
    base.setdefault('PATH', '/usr/local/bin:/usr/bin:/bin')
    return {**base, **env, 'PYTHONDONTWRITEBYTECODE': '1',
            'DELIVER_QA_REPLAY_ID': context['replay_id'], 'DELIVER_QA_NONCE': context['nonce'],
            'DELIVER_QA_OWNER_PREFIX': context['owner_prefix'], 'DELIVER_QA_SCRATCH': scratch,
            'DELIVER_QA_REPORT': report}


def qa_env_digest(nonce, env, keys):
    """A per-invocation digest per key: it proves the value reached the driver, and is never stored."""
    return {key: hashlib.sha256((nonce + '\0' + key + '\0' + env[key]).encode()).hexdigest()
            for key in keys}


def qa_preflight(data, context=None):
    """Check the driver's syntax, sources, required env and argv/env/scratch round trip."""
    driver = qa_driver(data.get('driver'))
    args = qa_arguments(data.get('preflight_args'), 'preflight_args')
    required = qa_strings(data.get('required_env', []), 'required_env')
    env = qa_environment(data.get('env'))
    timeout = qa_timeout(data.get('timeout_s', 60))
    context = context or {'replay_id': 'preflight-' + uuid.uuid4().hex[:12],
                          'nonce': uuid.uuid4().hex, 'owner_prefix': 'qa'}
    driver_digest = file_sha256(driver)
    sources = qa_sources(driver, data.get('embedded_python'))
    qa_syntax(driver)
    qa_parse_sources(sources)
    missing = [key for key in required if key not in env]
    require(not missing, 'required environment missing: ' + ', '.join(missing))
    evidence = {'driver': str(driver), 'driver_sha256': driver_digest, 'source_files': sources}
    scratch = Path(tempfile.mkdtemp(prefix=context['owner_prefix'] + '-preflight-'))
    report = scratch / 'report.json'
    child_env = qa_child_env(env, context, str(scratch), str(report))
    try:
        try:
            result = subprocess.run([str(driver), *args], cwd=str(scratch), env=child_env,
                                    capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise ValueError('QA preflight timed out') from None
        except OSError:
            raise ValueError('QA driver is not executable') from None
        require(result.returncode == 0,
                'QA preflight failed with exit ' + str(result.returncode))
        require(report.is_file(), 'QA preflight did not write its report')
        try:
            body = json.loads(report.read_text())
        except (OSError, ValueError):
            raise ValueError('QA preflight report is not JSON') from None
        report.unlink()
        require(isinstance(body, dict), 'QA preflight report must be an object')
        require(body.get('argv') == args, 'QA preflight argv round trip failed')
        submitted = body.get('env_digest')
        require(isinstance(submitted, dict),
                'QA preflight report needs its per-key environment digests')
        expected = qa_env_digest(context['nonce'], child_env, required)
        missed = [key for key in required if submitted.get(key) != expected[key]]
        require(not missed, 'QA preflight env round trip failed: ' + ', '.join(missed))
        inline = qa_inline_sources(body.get('embedded_python_sources'))
        leftover = sorted(entry.name for entry in scratch.iterdir())
        require(not leftover, 'QA preflight left scratch behind: ' + ', '.join(leftover))
        qa_sources_verified(driver, evidence, 'during preflight')
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return {**evidence, 'embedded_python': sources + inline, 'argv': args,
            'required_env': sorted(required), 'env_verified': True, 'scratch_empty': True}


def qa_target(record, data):
    """Resolve the Herdr attempt or Orca job a QA launch is bound to."""
    if data.get('job'):
        require(record['host']['host'] == 'orca', 'an Orca job needs an Orca run')
        job = record.get('orca_jobs', {}).get(identifier(data['job']))
        require(job is not None, 'unknown Orca job')
        require(job['role'] == 'qa', 'QA launch requires the qa role')
        require(job.get('dispatch'), 'record the native dispatch before a QA launch')
        require(isinstance(job.get('qa_nonce'), str), 'recorded dispatch has no QA nonce')
        return job, {'job': data['job'], 'dispatch': job['dispatch']}, orca_head(record, job)
    task_id = identifier(data.get('task', ''))
    task = record['tasks'].get(task_id)
    require(task is not None, 'unknown task')
    require(task['role'] == 'qa', 'QA launch requires the qa role')
    attempt = next((entry for entry in task['attempts'] if entry['id'] == data.get('attempt')), None)
    require(attempt is not None, 'stale attempt')
    require(attempt['status'] not in SETTLED_STATUSES, 'that attempt is already processed')
    require(isinstance(attempt.get('qa_nonce'), str), 'recorded attempt has no QA nonce')
    return attempt, {'task': task_id, 'attempt': attempt['id']}, \
        check_resource(record, attempt['resource'])


def qa_commit(record, identity):
    if 'job' in identity:
        return orca_head(record, record['orca_jobs'][identity['job']])
    task = record['tasks'][identity['task']]
    attempt = next(entry for entry in task['attempts'] if entry['id'] == identity['attempt'])
    return check_resource(record, attempt['resource'])


def qa_leftovers(scratch):
    return sorted(str(path.relative_to(scratch)) for path in Path(scratch).rglob('*'))


def qa_wrapper_run(driver, live_args, nonce, timeout, env):
    wrapper = Path(__file__).resolve().with_name('deliver-qa-process.py')
    require(wrapper.is_file(), 'deliver-qa-process.py is missing beside the runtime')
    try:
        result = subprocess.run([sys.executable, str(wrapper), 'run', '--marker', nonce,
                                 '--timeout-s', str(timeout), '--', str(driver), *live_args],
                                env=env, capture_output=True, text=True, timeout=timeout * 2 + 60)
    except subprocess.TimeoutExpired:
        raise ValueError('the owned-child wrapper timed out') from None
    # Exit status only: the child inherits the wrapper's stderr, so its text may be caller data.
    require(result.returncode == 0,
            'the owned-child wrapper failed with exit ' + str(result.returncode))
    try:
        launch = json.loads(result.stdout)
    except ValueError:
        raise ValueError('the owned-child wrapper output is not JSON') from None
    require(launch.get('action') in ('released', 'signaled'), 'the owned child did not exit')
    return {'launched': True, 'argv': launch.get('argv'), 'returncode': launch.get('returncode'),
            'signal_sent': launch.get('signal_sent') is True, 'signal': launch.get('signal'),
            'identity_verified': launch.get('identity_verified') is True,
            'reaped': launch.get('reaped') is True, 'action': launch.get('action'),
            'elapsed_s': launch.get('elapsed_s')}


def qa_live_report(path):
    path = Path(path)
    require(path.is_file() and not path.is_symlink(), 'the QA driver wrote no live report')
    try:
        body = json.loads(path.read_text())
    except (OSError, ValueError):
        raise ValueError('the QA live report is not JSON') from None
    require(isinstance(body, dict), 'the QA live report must be an object')
    return body


def qa_unrelated(value):
    require(value is None or isinstance(value, list), 'unrelated_changes must be a list')
    changes = []
    for entry in value or []:
        require(isinstance(entry, dict) and isinstance(entry.get('path'), str) and entry['path'],
                'an unrelated change needs its observed path')
        require('attributed' not in entry or type(entry['attributed']) is bool,
                'an unrelated change attributed state must be a boolean')
        changes.append({key: entry[key] for key in ('path', 'attributed') if key in entry})
    return changes


def qa_owned_resources(expected, live, launch, report):
    """What the runtime observed cleaned, plus what the driver declared and a local check can confirm."""
    leftover = qa_leftovers(live)
    owned = {
        'child': {'cleaned': launch.get('reaped') is True,
                  'evidence': 'runtime: the owned foreground child was reaped'},
        'scratch': {'cleaned': not leftover,
                    'evidence': 'runtime: the driver emptied its scratch directory',
                    'path': str(live), 'leftovers': leftover},
    }
    if launch.get('signal_sent'):
        owned['child']['identity_verified'] = launch.get('identity_verified') is True
    for entry in report.get('owned') or []:
        require(isinstance(entry, dict) and isinstance(entry.get('name'), str) and entry['name'],
                'a QA owned resource needs its name')
        require(entry['name'] not in ('child', 'scratch'),
                'a QA driver cannot claim a runtime-owned resource: ' + entry['name'])
        require(type(entry.get('cleaned')) is bool, 'a QA owned resource needs its cleaned state')
        path = entry.get('path')
        require(path is None or isinstance(path, str), 'a QA owned resource path must be a string')
        absent = None if path is None else not Path(path).exists()
        owned[entry['name']] = {'cleaned': entry['cleaned'] and absent is not False,
                                'evidence': 'driver: declared in its live report'}
        if path is not None:
            owned[entry['name']].update(path=path, path_absent=absent)
    for name in expected:
        owned.setdefault(name, {'cleaned': False,
                                'evidence': 'runtime: no observation for this owned resource'})
    return owned


def qa_record_receipt(directory, identity, receipt):
    """List the receipt on its attempt or job under the run lock, after writing it privately."""
    receipts = directory / 'receipts'
    receipts.mkdir(mode=0o700, exist_ok=True)
    name = 'qa-' + (identity.get('task') or identity.get('job')) + '-' + receipt['replay_id'] + '.json'
    path = receipts / name
    require(not path.exists(), 'cleanup receipt already recorded for this replay')
    content = json.dumps(receipt, indent=1).encode()
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'wb') as handle:
        handle.write(content)
    reference = {'path': str(path), 'sha256': hashlib.sha256(content).hexdigest()}
    with writer_lock(directory):
        record = json.loads((directory / 'run.json').read_text())
        if 'job' in identity:
            target = record['orca_jobs'][identity['job']]
        else:
            target = next(entry for entry in record['tasks'][identity['task']]['attempts']
                          if entry['id'] == identity['attempt'])
        entries = target.setdefault('qa_cleanup_receipts', [])
        require(all(entry.get('replay_id') != receipt['replay_id'] for entry in entries),
                'cleanup receipt already recorded')
        entries.append({**reference, 'replay_id': receipt['replay_id'],
                        'recorded_at': receipt['recorded_at'],
                        'launched': (receipt.get('launch') or {}).get('launched') is True})
        atomic(directory / 'run.json', record)
    return reference


def qa_launch(data):
    """Preflight the driver, run one guarded live launch, and record the observed cleanup receipt."""
    directory = state_root(data) / identifier(data['run_id'])
    require(directory.is_dir() and not directory.is_symlink(), 'run missing or symlinked')
    driver = qa_driver(data.get('driver'))
    preflight_args = qa_arguments(data.get('preflight_args'), 'preflight_args')
    live_args = qa_arguments(data.get('live_args'), 'live_args')
    require(preflight_args != live_args, 'QA launch needs distinct preflight and live arguments')
    owner = qa_prefix(data.get('owner_prefix'))
    expected = qa_strings(data.get('expected_owned', ['child', 'scratch']), 'expected_owned')
    require(expected, 'expected_owned must name at least one owned resource')
    required = qa_strings(data.get('required_env', []), 'required_env')
    env = qa_environment(data.get('env'))
    timeout = qa_timeout(data.get('timeout_s', 120))
    embedded = data.get('embedded_python')
    with writer_lock(directory):
        record = json.loads((directory / 'run.json').read_text())
        require(record.get('qa_contract') == QA_CONTRACT, 'this run has no QA contract')
        target, identity, commit = qa_target(record, data)
        # The recorded attempt/job nonce is the ownership token; only the replay is fresh.
        replay_id, nonce = uuid.uuid4().hex, target['qa_nonce']
        # Reserve the current replay before the live work: a pending or failed newer replay
        # invalidates every earlier receipt, so an old success can never seal the task.
        target['latest_qa_replay_id'] = replay_id
        atomic(directory / 'run.json', record)
    context = {'replay_id': replay_id, 'nonce': nonce, 'owner_prefix': owner}
    receipt = {'schema': QA_CONTRACT, 'kind': 'qa-cleanup', 'run_id': record['run_id'],
               'replay_id': replay_id, 'nonce': nonce, 'recorded_at': observed_at(),
               'owner_prefix': owner, **identity, 'commit': commit,
               'driver': {'path': str(driver)}, 'expected_owned': expected,
               'owned_resources': {}, 'scratch_dirs': [], 'files': [],
               'harness_failures': [], 'unrelated_changes': [],
               'launch': {'launched': False}}
    try:
        preflight = qa_preflight({'driver': str(driver), 'preflight_args': preflight_args,
                                  'embedded_python': embedded, 'required_env': required,
                                  'env': env, 'timeout_s': timeout}, context)
    except ValueError as error:
        receipt['harness_failures'].append({'stage': 'preflight', 'error': str(error)})
        reference = qa_record_receipt(directory, identity, receipt)
        raise ValueError('QA preflight blocked launch: ' + str(error)
                         + '; cleanup receipt ' + reference['path']) from None
    receipt['driver'] = {'path': preflight['driver'], 'sha256': preflight['driver_sha256']}
    receipt['embedded_python'] = preflight['embedded_python']
    receipt['env_keys'] = preflight['required_env']
    receipt['env_verified'] = preflight['env_verified']
    receipt['preflight'] = preflight
    try:
        # The preflight verdict is not a cache: re-check the exact bytes before the live work.
        qa_sources_verified(driver, preflight, 'before launch')
    except ValueError as error:
        receipt['harness_failures'].append({'stage': 'source', 'error': str(error)})
        reference = qa_record_receipt(directory, identity, receipt)
        raise ValueError('QA launch blocked: ' + str(error)
                         + '; cleanup receipt ' + reference['path']) from None
    scratch = Path(tempfile.mkdtemp(prefix=owner + '-'))
    live = scratch / 'live'
    live.mkdir(mode=0o700)
    report_path = scratch / 'live.json'
    receipt['scratch_dirs'] = [str(live)]
    receipt['files'] = [str(report_path)]
    launch, failure = None, None
    try:
        launch = qa_wrapper_run(driver, live_args, nonce, timeout,
                                qa_child_env(env, context, str(live), str(report_path)))
        receipt['launch'] = launch
    except ValueError as error:
        failure = error
    if launch is not None:
        # A failed, timed-out or signalled child is never a passing cleanup acceptance.
        if launch['signal_sent']:
            receipt['harness_failures'].append(
                {'stage': 'timeout', 'error': 'the owned child timed out and was signalled'})
        elif launch['returncode'] != 0:
            receipt['harness_failures'].append(
                {'stage': 'exit', 'error': 'the owned child exited with status '
                                           + str(launch['returncode'])})
        try:
            body = qa_live_report(report_path)
            receipt['unrelated_changes'] = qa_unrelated(body.get('unrelated_changes'))
            receipt['owned_resources'] = qa_owned_resources(expected, live, launch, body)
        except ValueError as error:
            failure = failure or error
            # Keep the cleanup evidence the runtime itself observed, even without a report.
            receipt['owned_resources'] = qa_owned_resources(expected, live, launch, {})
    receipt['scratch_leftovers'] = qa_leftovers(live)
    shutil.rmtree(scratch, ignore_errors=True)
    receipt['scratch_absent'] = not scratch.exists()
    if failure is not None:
        receipt['harness_failures'].append({'stage': 'launch', 'error': str(failure)})
    if receipt['harness_failures']:
        reference = qa_record_receipt(directory, identity, receipt)
        raise ValueError('QA launch recorded a harness failure: '
                         + str(receipt['harness_failures'][0]['error'])
                         + '; cleanup receipt ' + reference['path']) from None
    try:
        with writer_lock(directory):
            latest = json.loads((directory / 'run.json').read_text())
        after = qa_commit(latest, identity)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        after = None
        receipt['harness_failures'].append({'stage': 'commit', 'error': str(error)})
    if after is not None and after != commit:
        receipt['harness_failures'].append(
            {'stage': 'commit', 'error': 'the QA tree moved during the launch'})
    if after is not None:
        receipt['commit'] = after
    reference = qa_record_receipt(directory, identity, receipt)
    return {**receipt, **reference}


def validate_qa_cleanup(record, target, identity, reference, directory):
    """One fresh, runtime-recorded receipt: current replay, matching attempt/job and commit, own cleanup."""
    require(isinstance(reference, dict) and isinstance(reference.get('path'), str)
            and isinstance(reference.get('sha256'), str),
            'QA acceptance needs the cleanup receipt from qa-launch: {path, sha256}')
    artifact = orca_artifact(reference['path'], directory)
    require(artifact['sha256'] == reference['sha256'], 'cleanup receipt artifact changed')
    listed = [entry for entry in target.get('qa_cleanup_receipts') or []
              if entry.get('path') == artifact['path'] and entry.get('sha256') == artifact['sha256']]
    require(listed, 'cleanup receipt was not recorded for this attempt or job')
    receipt = json.loads(Path(artifact['path']).read_text())
    require(isinstance(receipt, dict) and receipt.get('kind') == 'qa-cleanup',
            'not a QA cleanup receipt')
    require(receipt.get('run_id') == record['run_id'], 'cleanup receipt run mismatch')
    require(receipt.get('replay_id') == target.get('latest_qa_replay_id'),
            'stale QA cleanup receipt: a newer replay replaced it')
    for key, value in identity.items():
        require(receipt.get(key) == value, 'cleanup receipt ' + key + ' mismatch')
    require(receipt.get('nonce') == target.get('qa_nonce'), 'cleanup receipt nonce mismatch')
    require(datetime.fromisoformat(receipt['recorded_at'])
            >= datetime.fromisoformat(target['created_at']), 'cleanup receipt predates the attempt')
    require(receipt.get('harness_failures') == [],
            'QA harness failures: ' + json.dumps(receipt.get('harness_failures')))
    prefix = receipt.get('owner_prefix')
    require(isinstance(prefix, str) and prefix.startswith('qa') and len(prefix) > 2,
            'cleanup receipt owner prefix must start with qa')
    expected = receipt.get('expected_owned')
    require(isinstance(expected, list) and expected
            and all(isinstance(name, str) and name for name in expected),
            'cleanup receipt has no expected owned resources')
    owned = receipt.get('owned_resources')
    require(isinstance(owned, dict), 'cleanup receipt has no owned resource observations')
    for name in expected:
        entry = owned.get(name)
        require(isinstance(entry, dict) and entry.get('cleaned') is True,
                'owned resource not cleaned: ' + name)
    for path in receipt.get('scratch_dirs') or []:
        require(not Path(path).exists(), 'QA scratch still present: ' + path)
    for path in receipt.get('files') or []:
        require(not Path(path).exists(), 'QA file still present: ' + path)
    launch = receipt.get('launch') or {}
    require(launch.get('launched') is True, 'cleanup receipt records no live launch')
    require(launch.get('reaped') is True, 'the owned child was not reaped')
    if launch.get('signal_sent'):
        require(launch.get('identity_verified') is True,
                'signaled child identity was not verified')
    for change in receipt.get('unrelated_changes') or []:
        require(isinstance(change, dict) and change.get('attributed') is not True,
                'unattributed inventory change is attributed: ' + str(change.get('path')))
    return {'path': artifact['path'], 'sha256': artifact['sha256'],
            'replay_id': receipt['replay_id'], 'commit': receipt['commit'],
            'unrelated_changes': receipt.get('unrelated_changes') or []}


def settled_age(record, attempt):
    """Seconds since an attempt became an unprocessed settlement, or None.

    A settled report is either registered (`reported_at`) or present as a report
    file the run never registered, which is the original failure case. An attempt
    still running has no file and no bound, so a long QA run is never refused.
    """
    if attempt.get('status') in SETTLED_STATUSES:
        return None
    then = None
    if attempt.get('status') == 'reported' and attempt.get('reported_at'):
        try:
            then = datetime.fromisoformat(attempt['reported_at'])
        except (TypeError, ValueError):
            then = None
    if then is None:
        try:
            then = datetime.fromtimestamp(Path(attempt['report_path']).stat().st_mtime, timezone.utc)
        except (KeyError, OSError, OverflowError, TypeError, ValueError):
            then = None
    if then is None and attempt.get('status') == 'dispatch-uncertain':
        try:
            then = datetime.fromisoformat(attempt.get('dispatched_at'))
        except (TypeError, ValueError):
            then = None
    if then is None:
        # No reliable timestamp: an older record stays resumable instead of guessed.
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return max(0, int((datetime.now(timezone.utc) - then).total_seconds()))


def is_aged(record, attempt):
    age = settled_age(record, attempt)
    return age is not None and age > record.get('settled_bound_s', SETTLED_BOUND_S)


def settled_settlements(record, exclude=None):
    """Every aged, unprocessed settlement a checkpoint refusal would name."""
    bound = record.get('settled_bound_s', SETTLED_BOUND_S)
    stale = []
    for task_id, task in record['tasks'].items():
        if task.get('superseded'):
            continue
        for attempt in task['attempts']:
            age = settled_age(record, attempt)
            if age is not None and age > bound and (task_id, attempt['id']) != exclude:
                stale.append({'task': task_id, 'attempt': attempt['id'],
                              'status': attempt['status'], 'age_s': age})
    return stale


def require_settled_processed(record, data, exclude=None):
    """Refuse unrelated advancement while an attempt sat settled past the run's bound.

    The command's own attempt is excluded, so draining an aged report or
    reconciling an uncertain attempt never needs an acknowledgement. An explicit
    reason is the only override; the caller journals it in the run evidence.
    """
    stale = settled_settlements(record, exclude)
    if not stale:
        return None
    bound = record.get('settled_bound_s', SETTLED_BOUND_S)
    named = ', '.join(f"{row['task']}/{row['attempt']} {row['status']} {row['age_s']}s" for row in stale)
    reason = data.get('acknowledgement')
    require(isinstance(reason, str) and reason.strip(),
            f'settled attempt needs processing before this stage transition ({named}); '
            'verify, follow up or reconcile one of them, or pass an acknowledgement with the reason')
    return {'reason': reason, 'bound_s': bound, 'settled': stale}


def superseding_task(record, task_id):
    """The verified later task that covers a superseded one, if any."""
    replacement = (record['tasks'][task_id].get('superseded') or {}).get('by')
    for _ in range(len(record['tasks'])):
        if replacement not in record['tasks'] or replacement == task_id:
            return None
        target = record['tasks'][replacement]
        if target['verified']:
            return target
        if target.get('abandoned'):
            return None  # an abandoned replacement covers nothing
        replacement = (target.get('superseded') or {}).get('by')
    return None


def resolved_task(record, task_id):
    """Whether a task is closed: verified, abandoned by a user decision, or superseded to verified work."""
    task = record['tasks'][task_id]
    return bool(task['verified'] or task.get('abandoned') or superseding_task(record, task_id))


def job_state(job):
    for key, name in (('rejection', 'rejected'), ('verified', 'verified'),
                      ('report', 'unverified report'), ('dispatch', 'dispatched')):
        if job.get(key):
            return name
    return 'intent'


def resolved_job(job):
    """An Orca job closes on independent verification or an observed, recorded rejection."""
    return bool(job.get('verified') or job.get('rejection'))


def gate_contract(record):
    """The gate version this record carries; an Orca contract-1 record keeps the older gates."""
    if (record.get('host') or {}).get('host') == 'orca' and record.get('orca_contract', 2) < 2:
        return 1
    return record.get('gate_contract', 1)


def acceptance_seals(record):
    """Verified acceptance seals a task attempt or Orca job actually proved, with structured checks."""
    seals = [task['seal'] for task in record['tasks'].values()
             if task['verified'] and acceptance_seal(task.get('seal'))]
    seals += [job['seal'] for job in record.get('orca_jobs', {}).values()
              if job['verified'] and acceptance_seal(job.get('seal'))]
    return seals


def acceptance_seal(seal):
    """Only a reviewer or QA acceptance seal carrying successful independent checks counts."""
    if not (isinstance(seal, dict) and seal.get('purpose') == 'acceptance'
            and seal.get('role') in ('reviewer', 'qa')):
        return False
    checks = seal.get('checks')
    return bool(isinstance(checks, list) and checks and all(
        isinstance(check, dict) and isinstance(check.get('command'), list) and check['command']
        and check.get('exit_code') == 0 and check.get('commit') == seal.get('commit')
        for check in checks))


def final_tree(record):
    """The run's integration tree: its branch tip, or the approved landing ref recorded after a merge."""
    branch = 'refs/heads/' + record['branch']
    landing = (record.get('approved') or {}).get('landing_ref')
    require(landing is None or isinstance(landing, str), 'approved landing ref must be a ref or commit')
    publication = record.get('publication') or {}
    if (not ref_exists(record, branch) and record.get('completion_scope') == 'live-deploy'
            and publication.get('tree')):
        # Cleanup removed the delivered branch: the reviewed publication tree
        # still covers the run after the destination advances.
        require(landing and ref_exists(record, landing),
                'the run branch ' + record['branch'] + ' is missing from the run repo; '
                'record the approved landing ref as approved.landing_ref before this checkpoint')
        return publication['tree'], landing
    for ref in [branch] + ([landing] if landing else []):
        if ref_exists(record, ref):
            return git(record['repo'], 'rev-parse', ref + '^{tree}'), ref
    raise ValueError('the run branch ' + record['branch'] + ' is missing from the run repo; '
                     'record the approved landing ref as approved.landing_ref before this checkpoint')


def ref_exists(record, ref):
    return subprocess.run(['git', '-C', record['repo'], 'rev-parse', '--verify', '--quiet', ref],
                          capture_output=True, check=False).returncode == 0


def destination_ref(record):
    return ((record.get('approved') or {}).get('landing_ref')
            or 'refs/heads/' + record['branch'])


def validate_publication(record, data):
    """Validate the exact pre-publication payload; closing refs are held for live deploys."""
    require(record.get('completion_scope') == 'live-deploy',
            'publication-check applies to live-deploy runs')
    head = data.get('head')
    require(isinstance(head, str) and re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', head),
            'publication-check requires the full approved head commit ID')
    head = git(record['repo'], 'rev-parse', '--verify', head + '^{commit}')
    branch = 'refs/heads/' + record['branch']
    require(ref_exists(record, branch),
            'the run branch is missing; the publication head cannot be approved')
    require(git(record['repo'], 'rev-parse', branch + '^{commit}') == head,
            'publication head differs from the approved branch head; recheck the publication payload')
    title, body = data.get('pr_title'), data.get('pr_body')
    require(isinstance(title, str) and title.strip(),
            'publication-check requires the exact proposed pr_title')
    require(isinstance(body, str) and body.strip(),
            'publication-check requires the exact proposed pr_body')
    messages = data.get('commit_messages')
    output = subprocess.check_output(
        ['git', '-C', record['repo'], 'log', '--format=%B%x00',
         record['baseline'] + '..' + head], text=True)
    outgoing = [message.strip() for message in output.split('\x00') if message.strip()]
    require(outgoing, 'publication-check requires the outgoing commit messages')
    require(messages is None or (isinstance(messages, list) and all(
        isinstance(message, str) and message.strip() for message in messages)),
            'publication-check requires the outgoing commit messages')
    merge = data.get('merge_message')
    require(isinstance(merge, str) and merge.strip(),
            'publication-check requires the exact merged/squash message')
    issues = data.get('issues')
    require(isinstance(issues, list) and issues
            and all(type(issue) is int and issue > 0 for issue in issues),
            'publication-check requires the affected issue numbers as positive integers')
    require(len(set(issues)) == len(issues),
            'publication-check issues must be unique affected ticket numbers')
    texts = [('pr_title', title), ('pr_body', body), ('merge message', merge)] + [
        ('commit message', message) for message in outgoing + (messages or [])]
    for field, text in texts:
        match = CLOSING_REFERENCE.search(text)
        if match is not None:
            raise ValueError('closing reference in ' + field + ': ' + match.group(0))
    require(messages is None or [message.strip() for message in messages] == outgoing,
            'commit_messages differ from the outgoing Git commit messages')
    combined = '\n'.join([title, body, merge, *outgoing])
    for issue in issues:
        require(re.search(r'(?<![\w/])#%d(?!\d)' % issue, combined)
                or re.search(r'/issues/%d(?!\d)' % issue, combined),
                'nonclosing reference required for issue #%d' % issue)
    return {'head': head, 'tree': git(record['repo'], 'rev-parse', head + '^{tree}'),
            'digest': hashlib.sha256(json.dumps(
                {'head': head, 'pr_title': title, 'pr_body': body,
                 'commit_messages': outgoing, 'merge_message': merge,
                 'issues': issues}, sort_keys=True).encode()).hexdigest(),
            'merge_message': merge, 'issues': issues}


def record_publication(previous, current):
    entry = {**current, 'at': observed_at()}
    if isinstance(previous, dict):
        entry['history'] = (previous.get('history') or []) + [
            {key: previous[key] for key in ('head', 'tree', 'digest', 'issues', 'at') if key in previous}]
    return entry


def record_ship_target(record, data):
    """Record the exact merged commit on the destination as the deployment target."""
    publication = record.get('publication')
    require(isinstance(publication, dict) and publication.get('head') and publication.get('digest'),
            'a recorded publication-check is required before the live-deploy ship checkpoint')
    branch = 'refs/heads/' + record['branch']
    if ref_exists(record, branch):
        # The exact published head, not merely its tree, is the approved revision.
        require(git(record['repo'], 'rev-parse', branch + '^{commit}') == publication.get('head'),
                'the run branch moved after the publication check; recheck the publication payload')
    else:
        require((record.get('approved') or {}).get('landing_ref'),
                'record the approved landing ref before the work branch is removed')
    deploy = record.setdefault('deploy', {'status': 'pending-approval', 'history': []})
    merged = data.get('merged_commit') or (deploy.get('target') or {}).get('commit')
    require(isinstance(merged, str) and re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', merged),
            'the exact merged commit on the destination is required')
    merged = git(record['repo'], 'rev-parse', '--verify', merged + '^{commit}')
    destination = destination_ref(record)
    require(ref_exists(record, destination),
            'the destination ref for the deployment target is missing')
    require(subprocess.run(['git', '-C', record['repo'], 'merge-base', '--is-ancestor',
                            merged, destination], capture_output=True, check=False).returncode == 0,
            'the merged commit is not on the approved destination')
    tree = git(record['repo'], 'rev-parse', merged + '^{tree}')
    require(tree == publication.get('tree'),
            'the merged commit tree differs from the accepted publication tree; '
            'record the commit that landed it')
    message = git(record['repo'], 'log', '-1', '--format=%B', merged)
    match = CLOSING_REFERENCE.search(message)
    if match is not None:
        raise ValueError('closing reference in the landed commit message: ' + match.group(0))
    require(message == (publication.get('merge_message') or '').strip(),
            'the landed commit message differs from the checked merge message')
    target = {'commit': merged, 'tree': tree,
              'head': publication['head'], 'head_tree': publication['tree'],
              'ref': destination, 'at': observed_at()}
    previous = deploy.get('target')
    if previous is not None and previous.get('commit') != merged:
        deploy.setdefault('history', []).append({
            'target': previous, 'status': deploy.get('status'),
            'approval': deploy.get('approval'), 'verification': deploy.get('verification'),
            'at': observed_at()})
        deploy['status'] = 'pending-approval'
        deploy.pop('approval', None)
        deploy.pop('verification', None)
    deploy['target'] = target
    if deploy.get('status') in ('approved', 'verified'):
        deploy.pop('handoff', None)
    else:
        deploy['status'] = 'pending-approval'
        deploy['handoff'] = DEPLOY_HANDOFF


def require_target_current(record):
    deploy = record.get('deploy') or {}
    target = deploy.get('target')
    require(isinstance(target, dict) and target.get('commit') and target.get('head_tree'),
            'a recorded deployment target is required; record the merged commit at the ship checkpoint')
    require(git(record['repo'], 'rev-parse', '--verify',
                target['commit'] + '^{commit}') == target['commit'],
            'the recorded deployment target commit no longer resolves')
    branch = 'refs/heads/' + record['branch']
    if ref_exists(record, branch):
        require(git(record['repo'], 'rev-parse', branch + '^{tree}') == target['head_tree'],
                'deployment target is stale: the run branch moved after the target was recorded')
    destination = target.get('ref') or destination_ref(record)
    require(ref_exists(record, destination),
            'the destination ref for the deployment target is missing')
    require(subprocess.run(['git', '-C', record['repo'], 'merge-base', '--is-ancestor',
                            target['commit'], destination],
                           capture_output=True, check=False).returncode == 0,
            'deployment target is stale: the merged commit is not on ' + destination)
    return target


_DEPLOY_MODULE = None


def _load_deploy_module():
    global _DEPLOY_MODULE
    if _DEPLOY_MODULE is None:
        path = Path(__file__).with_name('deliver-deploy.py')
        require(path.is_file(), 'deliver-deploy.py helper is missing')
        loader = importlib.machinery.SourceFileLoader('deliver_deploy', str(path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        _DEPLOY_MODULE = module
    return _DEPLOY_MODULE


def _resolve_pinned_deploy(record, commit, host=None, stack=None):
    deploy_mod = _load_deploy_module()
    return deploy_mod.resolve_stack(
        record['repo'], host=host, stack=stack, revision=commit, check_bins=True)


def _validate_target_checks(checks, target_commit):
    require(isinstance(checks, list) and checks and all(
        isinstance(check, dict) and isinstance(check.get('command'), list) and check['command']
        and all(isinstance(arg, str) and arg for arg in check['command'])
        and check.get('exit_code') == 0 and check.get('commit') == target_commit
        for check in checks),
            'deploy verification needs successful checks: a list of '
            '{command: [argv strings], exit_code: 0, commit} for the recorded target')


def require_deploy_verified(record):
    deploy = record.get('deploy') or {}
    status = deploy.get('status')
    if status == 'pending-approval':
        require(False, 'deployment is pending user authorization: ' + DEPLOY_HANDOFF)
    require(status == 'verified', 'deployment is approved but not verified for the recorded target')
    target = require_target_current(record)
    verification = deploy.get('verification') or {}
    require(verification.get('commit') == target['commit'] and verification.get('tree') == target['tree'],
            'deploy verification differs from the recorded deployment target')
    approval = deploy.get('approval') or {}
    pinned = _resolve_pinned_deploy(
        record, target['commit'],
        host=verification.get('host') or approval.get('host'),
        stack=verification.get('stack') or approval.get('stack'))
    if pinned is not None or verification.get('host') or approval.get('host'):
        require(pinned is not None, 'configured deployment registration missing for recorded verification')
        require(verification.get('host') == pinned['host'] and verification.get('stack') == pinned['stack'],
                'deploy verification host/stack differs from pinned registration')
        require(verification.get('required_services') == pinned['required_services'],
                'deploy verification required_services differs from pinned registration')
        deploy_mod = _load_deploy_module()
        live_state = deploy_mod.verify_locked_state(pinned, expected_receipt=verification.get('receipt'))
        receipt = live_state['receipt']
        require(receipt.get('actual_source') == verification.get('actual_source'),
                'live receipt actual_source drifted from recorded verification')
        artifacts = verification.get('artifacts') or {}
        for svc in pinned['required_services']:
            rec = receipt['services'].get(svc) or {}
            expected = artifacts.get(svc) or {}
            require(rec.get('container_id') == expected.get('container_id')
                    and rec.get('running_image_id') == expected.get('running_image_id')
                    and rec.get('built_revision') == verification.get('actual_source'),
                    f'live container artifact drifted for {svc} after deploy verification')


def _validate_batch_authorization(record, target, batch_auth):
    require(isinstance(batch_auth, dict), 'batch_authorization must be an object')
    actual_commit = batch_auth.get('actual_commit')
    require(isinstance(actual_commit, str) and re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', actual_commit),
            'batch_authorization requires a full actual_commit SHA')
    require(isinstance(batch_auth.get('evidence'), str) and batch_auth['evidence'].strip(),
            'batch_authorization requires evidence')
    resolved_actual = git(record['repo'], 'rev-parse', '--verify', actual_commit + '^{commit}')
    require(subprocess.run(['git', '-C', record['repo'], 'merge-base', '--is-ancestor',
                            target['commit'], resolved_actual],
                           capture_output=True, check=False).returncode == 0,
            'batch_authorization actual_commit must descend from the approved target commit')
    destination = target.get('ref') or destination_ref(record)
    require(ref_exists(record, destination),
            'the destination ref for the deployment target is missing')
    require(subprocess.run(['git', '-C', record['repo'], 'merge-base', '--is-ancestor',
                            resolved_actual, destination],
                           capture_output=True, check=False).returncode == 0,
            'batch_authorization actual_commit is not on ' + destination)
    return {'actual_commit': resolved_actual, 'evidence': batch_auth['evidence']}


def deploy_approve(record, data):
    require(record.get('completion_scope') == 'live-deploy',
            'deploy-approve applies to live-deploy runs')
    deploy = record.setdefault('deploy', {'status': 'pending-approval', 'history': []})
    target = deploy.get('target')
    require(isinstance(target, dict) and target.get('commit'),
            'record the merged deployment target at the ship checkpoint first')
    require_target_current(record)
    require(data.get('commit') == target['commit'],
            'deploy-approve commit differs from the recorded deployment target')
    require(isinstance(data.get('evidence'), str) and data['evidence'].strip(),
            'the user deploy authorization evidence is required')
    for forbidden in ('deploy_state_root', 'receipt_dir', 'no_lock'):
        require(forbidden not in data, f'per-call override is not permitted: {forbidden}')
    pinned = _resolve_pinned_deploy(record, target['commit'], host=data.get('host'), stack=data.get('stack'))
    batch_auth = data.get('batch_authorization')
    if batch_auth is not None:
        require(pinned is not None, 'batch_authorization is not supported for unconfigured deployments')
        batch_auth = _validate_batch_authorization(record, target, batch_auth)
    approval = {'evidence': data['evidence'], 'commit': target['commit'], 'at': observed_at()}
    if pinned is not None:
        if 'checkout' in data:
            require(Path(data['checkout']).expanduser().resolve() == Path(pinned['checkout']).resolve(),
                    'deploy-approve checkout differs from registered checkout')
        if 'command' in data:
            require(data['command'] == pinned['command'],
                    'deploy-approve command differs from registered command')
        if 'required_services' in data or 'services' in data:
            req = data.get('required_services') if 'required_services' in data else data.get('services')
            require(req == pinned['required_services'],
                    'deploy-approve required_services cannot narrow or alter registered services')
        approval.update(
            host=pinned['host'],
            stack=pinned['stack'],
            checkout=pinned['checkout'],
            command=list(pinned['command']),
            required_services=list(pinned['required_services']),
        )
        if pinned.get('project_name'):
            approval['project_name'] = pinned['project_name']
        if pinned.get('compose_file'):
            approval['compose_file'] = pinned['compose_file']
        if batch_auth is not None:
            approval['batch_authorization'] = batch_auth
    previous_batch = (deploy.get('approval') or {}).get('batch_authorization')
    deploy.setdefault('history', []).append(
        {'status': deploy.get('status'), 'commit': target['commit'],
         'evidence': data['evidence'], 'at': observed_at()})
    deploy['approval'] = approval
    if deploy.get('status') == 'verified' and previous_batch == approval.get('batch_authorization'):
        deploy.pop('handoff', None)
    else:
        if deploy.get('status') == 'verified':
            deploy.pop('verification', None)
        deploy['status'] = 'approved'
        deploy.pop('handoff', None)


def deploy_verify(record, data):
    require(record.get('completion_scope') == 'live-deploy',
            'deploy-verify applies to live-deploy runs')
    deploy = record.get('deploy') or {}
    target = deploy.get('target')
    require(isinstance(target, dict) and target.get('commit'),
            'record the merged deployment target at the ship checkpoint first')
    require(deploy.get('status') in ('approved', 'verified'),
            'deployment must be authorized before verification')
    require_target_current(record)
    require(data.get('commit') == target['commit'],
            'deploy verification commit differs from the recorded deployment target')
    require(isinstance(data.get('evidence'), str) and data['evidence'].strip(),
            'deploy verification evidence is required')
    for forbidden in ('deploy_state_root', 'receipt_dir', 'no_lock'):
        require(forbidden not in data, f'per-call override is not permitted: {forbidden}')

    approval = deploy.get('approval') or {}
    pinned = _resolve_pinned_deploy(
        record, target['commit'], host=approval.get('host'), stack=approval.get('stack'))
    if pinned is None and not approval.get('host'):
        require(data.get('batch_authorization') is None and 'batch_authorization' not in approval,
                'batch_authorization is not supported for unconfigured deployments')
        checks = data.get('checks')
        _validate_target_checks(checks, target['commit'])
        deploy.setdefault('history', []).append(
            {'status': deploy.get('status'), 'commit': target['commit'],
             'evidence': data['evidence'], 'at': observed_at()})
        deploy['verification'] = {'commit': target['commit'], 'tree': target['tree'],
                                  'checks': checks, 'evidence': data['evidence'],
                                  'at': observed_at()}
        deploy['status'] = 'verified'
        deploy.pop('handoff', None)
        return

    require(pinned is not None and approval.get('host') == pinned['host']
            and approval.get('stack') == pinned['stack']
            and approval.get('required_services') == pinned['required_services']
            and approval.get('command') == pinned['command'],
            'configured deployment requires pinned registration from deploy-approve')
    if 'host' in data:
        require(data['host'] == approval['host'], 'host differs from pinned deploy approval')
    if 'stack' in data:
        require(data['stack'] == approval['stack'], 'stack differs from pinned deploy approval')
    if 'checkout' in data:
        require(Path(data['checkout']).expanduser().resolve() == Path(approval['checkout']).resolve(),
                'checkout differs from pinned deploy approval')
    if 'command' in data:
        require(data['command'] == approval['command'], 'command differs from pinned deploy approval')
    if 'required_services' in data or 'services' in data:
        req = data.get('required_services') if 'required_services' in data else data.get('services')
        require(req == approval['required_services'],
                'required_services cannot be downgraded or changed from pinned deploy approval')

    deploy_mod = _load_deploy_module()
    verified_host = deploy_mod.verify_locked_state(pinned, expected_receipt=data.get('receipt'))
    receipt = verified_host['receipt']
    actual_source = receipt['actual_source']
    batch_auth = approval.get('batch_authorization')
    checks = data.get('checks')

    if actual_source == target['commit']:
        if batch_auth is not None:
            require(batch_auth['actual_commit'] == actual_source,
                    'receipt actual_source differs from batch_authorization actual_commit')
        if checks is not None:
            _validate_target_checks(checks, target['commit'])
        else:
            checks = []
    else:
        require(isinstance(batch_auth, dict) and batch_auth.get('actual_commit') == actual_source,
                'receipt actual_source differs from approved target without matching batch_authorization')
        if data.get('batch_authorization') is not None:
            require(isinstance(data['batch_authorization'], dict)
                    and data['batch_authorization'].get('actual_commit') == actual_source,
                    'batch_authorization differs from pinned deploy approval')
        _validate_batch_authorization(record, target, batch_auth)
        _validate_target_checks(checks, target['commit'])

    artifacts = {
        svc: {
            'built_revision': receipt['services'][svc]['built_revision'],
            'built_image_id': receipt['services'][svc]['built_image_id'],
            'running_image_id': receipt['services'][svc]['running_image_id'],
            'container_id': receipt['services'][svc]['container_id'],
        }
        for svc in approval['required_services']
    }
    deploy.setdefault('history', []).append(
        {'status': deploy.get('status'), 'commit': target['commit'],
         'evidence': data['evidence'], 'at': observed_at()})
    verification = {
        'commit': target['commit'],
        'tree': target['tree'],
        'actual_source': actual_source,
        'host': approval['host'],
        'stack': approval['stack'],
        'checkout': approval['checkout'],
        'required_services': list(approval['required_services']),
        'artifacts': artifacts,
        'receipt': {'path': verified_host['receipt_path'], 'sha256': verified_host['receipt_sha256']},
        'checks': checks,
        'evidence': data['evidence'],
        'at': observed_at(),
    }
    if batch_auth is not None:
        verification['batch_authorization'] = batch_auth
    deploy['verification'] = verification
    deploy['status'] = 'verified'
    deploy.pop('handoff', None)


def tracker_close(record, data):
    """The closure precondition: authorize, write, then report the tracker read-back."""
    if record.get('completion_scope') == 'live-deploy':
        require_deploy_verified(record)
    issues = data.get('issues')
    require(isinstance(issues, list) and issues
            and all(type(issue) is int and issue > 0 for issue in issues),
            'tracker-close requires unique positive ticket numbers')
    require(len(set(issues)) == len(issues), 'tracker-close requires unique positive ticket numbers')
    require(isinstance(data.get('evidence'), str) and data['evidence'].strip(),
            'tracker-close evidence is required')
    previous = record.get('tracker_close')
    require(previous is None or previous.get('issues') == issues,
            'tracker closure was recorded for different tickets')
    history = (previous or {}).get('history') or []
    if previous is not None:
        history = history + [{key: previous[key] for key in
                              ('status', 'issues', 'evidence', 'read_back', 'at') if key in previous}]
    entry = {'issues': issues, 'evidence': data['evidence'], 'history': history,
             'at': observed_at()}
    read_back = data.get('read_back')
    if read_back in (None, ''):
        require(not previous or previous.get('status') != 'closed',
                'tracker closure is already recorded from its read-back')
        entry['status'] = 'authorized'
    else:
        require(isinstance(read_back, str) and read_back.strip(),
                'tracker closure requires the observed tracker read-back')
        entry.update(status='closed', read_back=read_back)
    record['tracker_close'] = entry


def require_final_tree(record, stage):
    """A shipping or complete checkpoint carries no unresolved work and an accepted final tree."""
    unresolved = []
    for task_id, task in record['tasks'].items():
        if resolved_task(record, task_id):
            continue
        status = task['attempts'][-1]['status'] if task['attempts'] else 'no attempt'
        unresolved.append(f'{task_id} ({status})')
    require(not unresolved, f'unresolved tasks block the {stage} checkpoint: ' + ', '.join(unresolved))
    jobs = [f'{key} ({job_state(job)})' for key, job in record.get('orca_jobs', {}).items()
            if not resolved_job(job)]
    require(not jobs, f'unresolved Orca jobs block the {stage} checkpoint: ' + ', '.join(jobs))
    pending = [operation_id for operation_id, operation in record.get('operations', {}).items()
               if operation['status'] != 'observed' and not operation.get('disposition')]
    require(not pending, 'native operation intents need an observed result or a retained/unavailable '
            'disposition: ' + ', '.join(pending))
    if record.get('purpose', 'delivery') == 'delivery' and gate_contract(record) >= GATE_CONTRACT:
        final, ref = final_tree(record)
        seals = acceptance_seals(record)
        require(any(seal['tree'] == final and seal['role'] == 'reviewer' for seal in seals),
                'no accepted reviewer seal covers this tree; accepted '
                + (', '.join(sorted(f"{seal['role']}:{seal['tree']}" for seal in seals)) or 'none')
                + ', final tree ' + final + ' at ' + ref)
        if (record.get('approved') or {}).get('qa'):
            require(any(seal['tree'] == final and seal['role'] == 'qa' for seal in seals),
                    'QA was selected; an accepted final-tree QA seal is required')


def acceptance_gates(record):
    """The reviewer/QA gates require_final_tree applies, listed only while they are open."""
    if record.get('purpose', 'delivery') != 'delivery' or gate_contract(record) < GATE_CONTRACT:
        return []
    roles = ['reviewer']
    if (record.get('approved') or {}).get('qa'):
        roles.append('qa')
    try:
        tree, _ = final_tree(record)
    except ValueError:
        return [{'id': 'acceptance:' + role, 'status': 'integration branch missing'}
                for role in roles]
    seals = acceptance_seals(record)
    open_gates = []
    for role in roles:
        if any(seal['tree'] == tree and seal['role'] == role for seal in seals):
            continue
        other = any(seal['role'] == role for seal in seals)
        open_gates.append({'id': 'acceptance:' + role,
                           'status': 'different tree' if other else 'missing'})
    return open_gates


def live_deploy_gates(record):
    """The live-deploy gates record_ship_target and require_deploy_verified apply, while open."""
    if record.get('completion_scope') != 'live-deploy':
        return []
    gates = []
    publication = record.get('publication') or {}
    branch = 'refs/heads/' + record['branch']
    if not (publication.get('head') and publication.get('digest')):
        gates.append({'id': 'deploy:publication', 'status': 'missing'})
    elif ref_exists(record, branch) and git(record['repo'], 'rev-parse',
                                           branch + '^{commit}') != publication['head']:
        gates.append({'id': 'deploy:publication', 'status': 'stale'})
    deploy = record.get('deploy') or {}
    if (deploy.get('target') or {}).get('commit') and deploy.get('status') != 'verified':
        gates.append({'id': 'deploy:target', 'status': deploy.get('status', 'unknown')})
    return gates


def summary_of(record, snapshot):
    """Stage, actionable attempts with their paths, and every unresolved gate."""
    attempts, jobs, gates = [], [], []
    for task_id, task in record['tasks'].items():
        if resolved_task(record, task_id):
            continue
        gates.append({'id': 'task:' + task_id, 'status': dependency_state(task)})
        if task['attempts']:
            attempt = task['attempts'][-1]
            row = {'task': task_id, 'attempt': attempt['id'], 'report_path': attempt['report_path']}
            paths = [entry['path'] for entry in attempt.get('runtime_receipts') or []]
            if paths:
                row['receipts'] = paths
            attempts.append(row)
    for job_id, job in (record.get('orca_jobs') or {}).items():
        if resolved_job(job):
            continue
        gates.append({'id': 'orca:' + job_id, 'status': job_state(job)})
        if job.get('report_path'):
            jobs.append({'job': job_id, 'report_path': job['report_path']})
    for operation_id, operation in (record.get('operations') or {}).items():
        if operation['status'] != 'observed' and not operation.get('disposition'):
            gates.append({'id': 'operation:' + operation_id, 'status': operation['status']})
    for token_id, token in (record.get('continuations') or {}).items():
        if token['status'] == 'pending':
            gates.append({'id': 'continuation:' + token_id, 'status': 'pending'})
    for row in settled_settlements(record):
        gates.append({'id': 'settled:' + row['task'] + '/' + row['attempt'],
                      'status': f"{row['status']} {row['age_s']}s"})
    gates += acceptance_gates(record) + live_deploy_gates(record)
    summary = {'run_id': record['run_id'], 'stage': record.get('stage', 'unknown'),
               'snapshot': snapshot, 'attempts': attempts}
    if jobs:
        summary['jobs'] = jobs
    summary['gates'] = gates
    return summary


def summary(data):
    """A lock-free read of one atomically written snapshot; it creates no state."""
    directory = state_root(data, create=False) / identifier(data['run_id'])
    require(directory.is_dir() and not directory.is_symlink(), 'run missing or symlinked')
    path = directory / 'run.json'
    require(path.is_file() and not path.is_symlink(), 'run record missing or symlinked')
    record, snapshot = read_snapshot(path)
    require(record['schema'] == 1, 'unsupported state schema')
    return summary_of(record, snapshot)


def canonical_profile(role, value):
    require(isinstance(value, dict), 'complete profile object required')
    require(all(field in value for field in PROFILE_FIELDS),
            'complete profile requires harness, model, effort and mode')
    compiled = profiles({'defaults': {role if role in DELIVERY_ROLES else 'qa': value}})
    profile = next(iter(compiled.values()))['profile']
    return {field: profile[field] for field in PROFILE_FIELDS}


def report_profile(task, attempt, report):
    """A report must name its effective profile in the same canonical vocabulary as its request."""
    observed = report.get('observed_profile')
    require(isinstance(observed, dict), 'report must name its effective profile as observed_profile')
    actual = canonical_profile(task['role'], observed)
    if attempt.get('requested_profile') is not None:
        require(actual == attempt['requested_profile'],
                'report effective profile differs from authorized request')
    return actual


def requested_profile(record, task, data, previous=None):
    current = (previous or {}).get('requested_profile')
    if current is None:
        row = record['profiles'].get(task['role'], {})
        current = row.get('profile', row) or None
    if current is not None:
        current = canonical_profile(task['role'], current)
    chosen = data.get('requested_profile', current)
    if chosen is not None:
        chosen = canonical_profile(task['role'], chosen)
    if chosen != current:
        require(isinstance(data.get('profile_authorization'), str) and data['profile_authorization'].strip(),
                'profile selection/change requires recorded user authorization')
    return chosen


def canonical_report(report):
    return json.dumps(report, sort_keys=True, separators=(',', ':'))


def report_digest(report):
    return hashlib.sha256(canonical_report(report).encode()).hexdigest()


def report_settlement(record, attempt, data):
    """A fresh native settled observation; an explicit asynchronous contract is the only alternative."""
    contract = data.get('asynchronous_contract')
    if contract:
        require(isinstance(contract, str) and contract.strip(),
                'explicit asynchronous-report contract requires its evidence')
        return {'asynchronous_contract': contract, 'at': observed_at()}
    binary = data.get('herdr_bin', 'herdr')
    pattern = data.get('busy_pattern', r'\b(test|pytest|vitest|jest)\b')
    pause = data.get('settlement_poll_s', 1)
    require(isinstance(pause, (int, float)) and 0 < pause <= 5,
            'settlement poll must be bounded to 5 seconds')
    pane, workspace = attempt['resource']['pane'], attempt['resource']['workspace']
    worktree = Path(attempt['resource']['worktree']).resolve()
    head = check_resource(record, attempt['resource'])
    quiet, observation = 0, None
    while quiet < 2:
        try:
            agent = json.loads(subprocess.check_output([binary, 'agent', 'get', pane],
                                                       text=True, timeout=10))['result']['agent']
        except (subprocess.SubprocessError, OSError, ValueError, KeyError) as error:
            raise ValueError(f'cannot observe the worker for settlement: {error}') from None
        require(agent.get('pane_id') == pane and agent.get('workspace_id') == workspace,
                'settlement observation is for another pane or workspace')
        session = (agent.get('agent_session') or {}).get('value')
        if attempt.get('worker_session'):
            require(session == attempt['worker_session'],
                    'settlement observation is for another worker session')
        status = agent.get('agent_status')
        if status in ('idle', 'done', 'exited'):
            require(not busy_processes(worktree, pattern),
                    'worker has background work in the checkout; observe a real settlement')
        if status == 'idle':
            quiet += 1
            if quiet < 2:
                time.sleep(pause)
        elif status in ('done', 'exited'):
            quiet = 2
        else:
            require(False, f'worker is {status or "unknown"}, not settled; wait for a bounded '
                           'native settlement observation or record an explicit asynchronous contract')
        observation = {'agent_status': status, 'pane': pane, 'agent_session': session}
    require(check_resource(record, attempt['resource']) == head,
            'checkout work changed during the settlement observation')
    return {**observation, 'commit': head, 'at': observed_at()}


def sealed_report(attempt):
    """The canonical snapshot sealed at registration; historical reports remain readable."""
    seal = attempt.get('report_seal')
    if seal is None:
        return json.loads(Path(attempt['report_path']).read_text())
    require(report_digest(seal['snapshot']) == seal.get('sha256'), 'sealed report digest mismatch')
    path = Path(attempt['report_path'])
    require(path.is_file(), 'report file missing after registration')
    require(report_digest(json.loads(path.read_text())) == seal['sha256'],
            'report changed after registration; a worker correction needs a new attempt')
    return seal['snapshot']


def same_stored_report(attempt, report):
    """Any existing body must be canonically identical; type-equal JSON is not enough."""
    path = Path(attempt['report_path'])
    if path.exists():
        require(report_digest(json.loads(path.read_text())) == report_digest(report),
                'report is immutable')


def validate_report_command(data):
    """Read-only worker preflight: report validation without the writer lock or a write."""
    directory = state_root(data, create=False) / identifier(data['run_id'])
    require(directory.is_dir() and not directory.is_symlink(), 'run missing or symlinked')
    record = json.loads((directory / 'run.json').read_text())
    require(record['schema'] == 1, 'unsupported state schema')
    require(data['task'] in record['tasks'], 'task not found')
    task = record['tasks'][data['task']]
    require(not task.get('abandoned'), 'task abandoned')
    require(not task.get('superseded'), 'task superseded')
    require(task['attempts'], 'no task attempt')
    attempt = task['attempts'][-1]
    require(data['attempt'] == attempt['id'], 'stale attempt')
    require(attempt['status'] in ('dispatch-uncertain', 'observed'), 'attempt not dispatched')
    require(record['host']['host'] == 'herdr', 'native report requires Herdr')
    candidate = data.get('report')
    if candidate is None:
        path = Path(data['report_path'])
        require(path.is_file(), 'report file missing')
        candidate = json.loads(path.read_text())
    validate_report(record, task, data, attempt, candidate)
    same_stored_report(attempt, candidate)
    return {'valid': True, 'sha256': report_digest(candidate)}


def settled_decisions(record):
    """The approved decision keys a worker question must not reopen."""
    approved = record.get('approved') or {}
    settled = {key for key, value in approved.items() if key != 'decisions' and value is not None}
    decisions = approved.get('decisions')
    if isinstance(decisions, dict):
        settled |= {key for key, value in decisions.items() if value is not None}
    if record.get('completion_scope'):
        settled.add('completion_scope')
    return settled


def question_label(item):
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        text = item.get('question', item.get('text'))
        return text if isinstance(text, str) else json.dumps(item, sort_keys=True)
    return str(item)


def validate_questions(record, report):
    """Only genuine blockers belong in questions; explicit nonblocking or settled ones are refused."""
    questions = report.get('questions')
    require(isinstance(questions, list), 'questions must be a list')
    settled = settled_decisions(record)
    for item in questions:
        if isinstance(item, dict):
            require(item.get('blocking') is not False,
                    'explicit nonblocking question belongs in notes, not questions: '
                    + question_label(item))
            decision = item.get('decision')
            # A non-string decision is an unrecognized legacy shape, not a settled key.
            require(not (isinstance(decision, str) and decision in settled),
                    'question references a settled decision: ' + str(decision))
    notes = report.get('notes')
    if notes is not None:
        require(isinstance(notes, list), 'notes must be a list')
        for note in notes:
            if isinstance(note, str):
                require(note.strip(), 'notes require non-empty text')
            else:
                require(isinstance(note, dict) and any(
                    isinstance(note.get(key), str) and note[key].strip()
                    for key in ('text', 'note')),
                    'notes require non-empty text or a text/note object')


def validate_report(record, task, data, attempt, report):
    """The one validation path shared by registration and the worker's dry run."""
    require(isinstance(report, dict), 'report must be a JSON object')
    require(all(report.get(k) == v for k, v in
                [('run_id', record['run_id']), ('task', data['task']), ('attempt', attempt['id'])]),
            'report identity mismatch')
    require(isinstance(report.get('checks'), list) and report['checks'],
            'checks must be a nonempty list')
    validate_questions(record, report)
    require(report.get('commit') == check_resource(record, attempt['resource']), 'report commit mismatch')
    test_report(record, task, attempt, report)
    if record.get('profile_contract') == 1:
        report_profile(task, attempt, report)


def journal_refusal(record, task, data, attempt, report, directory, error):
    """Only a valid-identity current-HEAD body/provenance defect is a refused report."""
    if 'report_refusal' in attempt or not isinstance(report, dict):
        return
    identity = all(report.get(k) == v for k, v in
                   [('run_id', record['run_id']), ('task', data['task']), ('attempt', attempt['id'])])
    commit = report.get('commit')
    if not identity or commit != check_resource(record, attempt['resource']):
        return
    task['refusals'] = task.get('refusals', 0) + 1
    attempt['report_refusal'] = {'message': str(error), 'commit': commit, 'at': observed_at()}
    atomic(directory / 'run.json', record)


def dependency_state(task):
    """The state that keeps an unverified dependency blocking, named in the refusal."""
    if task.get('abandoned') or task.get('superseded'):
        return 'abandoned' if task.get('abandoned') else 'superseded'
    if not task['attempts']:
        return 'no attempt'
    status = task['attempts'][-1]['status']
    return 'reported but unverified' if status == 'reported' else status


def update_task(command, data, record, directory):
    task = record['tasks'][data['task']]
    require(not task.get('abandoned'), 'task abandoned')
    require(not task.get('superseded'), 'task superseded')
    if command == 'supersede':
        require(isinstance(data.get('replacement'), str) and data['replacement'],
                'supersession needs a replacement task id')
        replacement = identifier(data['replacement'])
        require(replacement != data['task'] and replacement in record['tasks'],
                'supersession needs an existing replacement task')
        order = list(record['tasks'])
        require(order.index(replacement) > order.index(data['task']),
                'the replacement must be a later task')
        coverage = data.get('coverage')
        require(isinstance(coverage, dict) and coverage.get('task') == data['task']
                and isinstance(coverage.get('evidence'), str) and coverage['evidence'].strip(),
                'supersession needs explicit coverage of this task: {task, evidence}')
        require(not task['verified'], 'a verified task is never superseded')
        if task['attempts']:
            require(task['attempts'][-1]['status'] != 'observed',
                    'a running attempt is reconciled or handed off before supersession')
        task['superseded'] = {'by': replacement, 'coverage': coverage, 'at': observed_at()}
        if task['attempts']:
            task['attempts'][-1]['status'] = 'superseded'
        record['tasks'][replacement].setdefault('supersedes', []).append(data['task'])
        return
    if command == 'abandon':
        require(not task['verified'] and data.get('evidence') and data.get('user_decision'),
                'abandoning an unverified task requires evidence and the user decision')
        if task['attempts'] and task['attempts'][-1]['status'] != 'recovered':
            task['attempts'][-1]['status'] = 'abandoned'
        task['abandoned'] = {'evidence': data['evidence'], 'user_decision': data['user_decision'],
                             'at': observed_at()}
        return
    if command == 'attempt':
        require(not task['verified'], 'task already verified')
        authorize_role(record, task['role'])
        blocking = [f'{dependency} ({dependency_state(record["tasks"][dependency])})'
                    for dependency in task['dependencies']
                    if not record['tasks'][dependency]['verified']]
        require(not blocking, 'dependencies incomplete: ' + ', '.join(blocking))
        require(not task['attempts'] or task['attempts'][-1]['status'] == 'recovered',
                'existing attempt requires reconciliation')
        active = sum(bool(t['attempts']) and not t['verified'] and not t.get('abandoned') and
                     not t.get('superseded') and t['attempts'][-1]['status'] != 'recovered'
                     for t in record['tasks'].values())
        require(active < record['concurrency'], 'concurrency limit reached')
        resource = data['resource']
        require(resource.get('session') == record['host']['session'], 'resource host mismatch')
        commit = check_resource(record, resource)
        approved = data.get('approved_base')
        if approved not in (None, ''):
            # A branch or tag always resolves to the worktree's own HEAD, so only a commit ID is accepted.
            require(isinstance(approved, str) and re.fullmatch(r'[0-9a-fA-F]{4,64}', approved),
                    'approved_base must be a commit ID, not a ref')
            try:
                resolved = git(record['repo'], 'rev-parse', '--verify', approved + '^{commit}')
            except subprocess.CalledProcessError:
                raise ValueError(f'approved_base {approved} does not resolve to a commit') from None
            # Git resolves a hex-looking ref name too, so the value must be a prefix of the commit ID.
            require(resolved.lower().startswith(approved.lower()),
                    'approved_base must be a commit ID, not a ref')
            require(commit == record['baseline'] or resolved == commit,
                    'worker base differs from approved baseline')
        else:
            require(commit == record['baseline'], 'worker base differs from approved baseline')
        for other in record['tasks'].values():
            if other['verified'] or other.get('abandoned') or other.get('superseded'):
                continue
            for previous in other['attempts']:
                require(all(previous['resource'][key] != resource[key]
                            for key in ('worktree', 'pane', 'agent', 'workspace', 'branch')),
                        'resource collision with recorded attempt')
        attempt_id = uuid.uuid4().hex
        task['attempts'].append({'id': attempt_id, 'resource': resource, 'base': commit,
                                 'created_at': observed_at(),
                                 'requested_profile': requested_profile(record, task, data),
                                 'profile_authorization': data.get('profile_authorization'),
                                 'status': 'ready', 'report_path': str(directory / 'reports' /
                                 (data['task'] + '-' + attempt_id + '.json')),
                                 **({'qa_nonce': uuid.uuid4().hex}
                                    if task['role'] == 'qa'
                                    and record.get('qa_contract') == QA_CONTRACT else {})})
        return
    require(task['attempts'], 'no task attempt')
    attempt = task['attempts'][-1]
    if command != 'recover':
        require(data['attempt'] == attempt['id'], 'stale attempt')
    acknowledgement = None
    if command in ('followup', 'verify') and not is_aged(record, attempt):
        acknowledgement = require_settled_processed(record, data, (data['task'], attempt['id']))
    if command == 'worktree-trust':
        require(attempt['status'] == 'ready', 'worktree trust precedes dispatch; inspect the existing attempt')
        path = str(Path(attempt['resource']['worktree']).resolve())
        require(isinstance(data.get('trusted_path'), str) and Path(data['trusted_path']).is_absolute()
                and str(Path(data['trusted_path']).resolve()) == path,
                'trusted path must be the attempt worktree')
        harness = data.get('harness')
        require(isinstance(harness, str) and harness.strip(), 'trusted harness required')
        require(planned_harness(attempt), 'record the planned profile before the worktree trust acknowledgement')
        require(planned_harness(attempt) == harness, 'trusted harness must be the planned profile harness')
        require(data.get('method') in TRUST_METHODS, 'unsupported trust acknowledgement method')
        require(data.get('evidence') not in (None, '', {}, []), 'observed trust acknowledgement required')
        trust = task.setdefault('worktree_trust', [])
        require(not any(trusts_checkout(entry, attempt) for entry in trust),
                'worktree trust already recorded; inspect before retry')
        trust.append({'method': data['method'], 'harness': harness, 'trusted_path': path,
                      'evidence': data['evidence'], 'acknowledged_at': observed_at(),
                      'attempt': attempt['id']})
    elif command == 'profile-bind':
        require('profile_proof' not in attempt and attempt['status'] not in ('continued', 'verified', 'recovered'),
                'profile proof is immutable; use a followup attempt for a replacement')
        chosen = requested_profile(record, task, data, attempt)
        actual = canonical_profile(task['role'], data.get('observed_profile'))
        require(chosen is not None and actual == chosen, 'observed profile differs from authorized request')
        require(data.get('worker_session') and data.get('evidence') and data.get('availability_verified') is True,
                'startup evidence, availability verification and harness session required')
        require(attempt.get('worker_session', data['worker_session']) == data['worker_session'],
                'profile proof harness session mismatch')
        attempt['requested_profile'] = chosen
        attempt['profile_authorization'] = data.get('profile_authorization', attempt.get('profile_authorization'))
        attempt['worker_session'] = data['worker_session']
        attempt['profile_proof'] = {'requested_profile': chosen, 'observed_profile': actual,
                                    'worker_session': data['worker_session'], 'availability_verified': True,
                                    'evidence': data['evidence'], 'bound_at': observed_at()}
    elif command == 'prompt':
        require(record['host']['host'] == 'herdr', 'native prompt requires Herdr')
        require(attempt['status'] == 'ready', 'prompt already intended; inspect before retry')
        require_worktree_trust(task, attempt)
        require(data.get('worker_session'), 'recognized worker harness session required')
        require(not attempt.get('profile_proof')
                or attempt['profile_proof']['worker_session'] == data['worker_session'],
                'dispatch differs from the bound profile session; use a followup')
        timeout = data.get('timeout_ms', 30000)
        require(isinstance(timeout, int) and 1 <= timeout <= 60000, 'wait must be bounded to 60 seconds')
        binary = data.get('herdr_bin', 'herdr')
        target = attempt['resource']['pane']
        agent = json.loads(subprocess.check_output([binary, 'agent', 'get', target],
                           text=True, timeout=10))['result']['agent']
        require(agent.get('pane_id') == target and
                agent.get('workspace_id') == attempt['resource']['workspace'] and
                agent.get('agent_session', {}).get('value') == data['worker_session'],
                'worker identity mismatch')
        require(agent.get('agent_status') in ('idle', 'done'),
                'worker is not ready; inspect its pane for a startup or approval dialog instead of typing into it')
        update_task('dispatch-intent', data, record, directory)
        attempt['worker_session'] = data['worker_session']
        attempt['completion_baseline'] = agent.get('completion_seq')
        atomic(directory / 'run.json', record)
        deadline = time.monotonic() + timeout / 1000
        try:
            response = subprocess.run([binary, 'agent', 'prompt', target, data['prompt'],
                                       '--wait', '--until', 'working', '--until', 'blocked',
                                       '--timeout', str(timeout)], text=True,
                                      capture_output=True, timeout=timeout / 1000 + 5, check=False)
            attempt['dispatch_response'] = {'returncode': response.returncode,
                                            'stdout': response.stdout, 'stderr': response.stderr}
            if response.returncode == 0:
                attempt['status'] = 'observed'
                attempt['acknowledged_at'] = observed_at()
            elif 'agent_prompt_stalled' in response.stderr:
                # Herdr's fixed 5 s start check is shorter than a slow harness's first turn.
                # The prompt was accepted; watch for it to start, never resend it.
                while time.monotonic() < deadline:
                    late = json.loads(subprocess.check_output([binary, 'agent', 'get', target],
                                      text=True, timeout=10))['result']['agent']
                    if late.get('agent_status') in ('working', 'blocked') or \
                            (late.get('completion_seq') or 0) > (attempt['completion_baseline'] or 0):
                        attempt['status'] = 'observed'
                        attempt['acknowledged_at'] = observed_at()
                        attempt['late_acknowledgement'] = late.get('agent_status')
                        break
                    time.sleep(0.5)
        except (subprocess.SubprocessError, OSError, ValueError, KeyError) as error:
            attempt['dispatch_response'] = {'error': str(error)}
        # Even success is only an observation. A matching report and verification are separate gates.
    elif command == 'dispatch-intent':
        require(attempt['status'] == 'ready', 'prompt already intended; inspect before retry')
        require_worktree_trust(task, attempt)
        require(isinstance(data['prompt'], str) and data['prompt'], 'empty prompt')
        attempt['prompt_sha256'] = hashlib.sha256(data['prompt'].encode()).hexdigest()
        attempt['status'] = 'dispatch-uncertain'
        attempt['dispatched_at'] = observed_at()
    elif command == 'followup':
        refusal = attempt.get('report_refusal') if attempt['status'] != 'reported' else None
        require((attempt['status'] == 'reported' or refusal) and not task['verified']
                and (data.get('evidence') or refusal),
                'followup requires an unverified report or refused report, plus answer/decision evidence')
        if refusal:
            require(task.get('refusals', 0) <= 2,
                    'refused report limit reached: at most two refused reports per task; abandon with a user decision')
            head = check_resource(record, attempt['resource'])
            require(head == refusal['commit'], 'work changed since refusal; inspect before followup')
        else:
            head = check_resource(record, attempt['resource'])
            require(head in (sealed_report(attempt)['commit'],
                             attempt.get('rebased', {}).get('commit')),
                    'work changed since report; inspect before followup')
        chosen = requested_profile(record, task, data, attempt)
        attempt['status'] = 'continued'
        attempt['followup_evidence'] = data.get('evidence') or refusal['message']
        attempt_id = uuid.uuid4().hex
        task['attempts'].append({'id': attempt_id, 'resource': dict(attempt['resource']),
                                 'created_at': observed_at(), 'requested_profile': chosen,
                                 'profile_authorization': data.get('profile_authorization', attempt.get('profile_authorization')),
                                 'base': head, 'status': 'ready', 'previous_attempt': attempt['id'],
                                 'report_path': str(directory / 'reports' /
                                 (data['task'] + '-' + attempt_id + '.json')),
                                 **({'qa_nonce': uuid.uuid4().hex}
                                    if task['role'] == 'qa'
                                    and record.get('qa_contract') == QA_CONTRACT else {})})
        if acknowledgement:
            record['evidence'].append({'settled_acknowledgement': acknowledgement})
    elif command == 'handoff':
        require(attempt['status'] in ('ready', 'dispatch-uncertain', 'observed'),
                'handoff requires an unreported attempt; after a report use followup')
        require('report_refusal' not in attempt,
                'report was refused; return it to its own worker through followup')
        require(not Path(attempt['report_path']).exists(), 'report exists; record it and use followup')
        require(data.get('evidence'), 'handoff evidence required')
        observation = attempt.get('reconciliation', {})
        head = check_resource(record, attempt['resource'])
        clean = not git(attempt['resource']['worktree'], 'status', '--porcelain', '--untracked-files=all')
        require(observation.get('commit') == head and observation.get('clean') == clean,
                'reconcile the live worker before handoff; work changed since reconciliation')
        worker = data.get('worker') or {}
        resource = {**attempt['resource'], **{k: worker[k] for k in ('workspace', 'pane', 'agent') if worker.get(k)},
                    'session': record['host']['session']}
        check_resource(record, resource)
        for other_id, other in record['tasks'].items():
            if other_id == data['task'] or other['verified'] or other.get('abandoned') or other.get('superseded'):
                continue
            for previous in other['attempts']:
                require(all(previous['resource'][key] != resource[key] for key in ('pane', 'agent')),
                        'resource collision with recorded attempt')
        chosen = requested_profile(record, task, data, attempt)
        attempt['status'] = 'handed-off'
        attempt['handoff'] = {'evidence': data['evidence'], 'commit': head, 'clean': clean, 'at': observed_at()}
        attempt_id = uuid.uuid4().hex
        task['attempts'].append({'id': attempt_id, 'resource': resource, 'base': head,
                                 'created_at': observed_at(), 'requested_profile': chosen,
                                 'profile_authorization': data.get('profile_authorization', attempt.get('profile_authorization')),
                                 'status': 'ready', 'previous_attempt': attempt['id'],
                                 'report_path': str(directory / 'reports' /
                                 (data['task'] + '-' + attempt_id + '.json')),
                                 **({'qa_nonce': uuid.uuid4().hex}
                                    if task['role'] == 'qa'
                                    and record.get('qa_contract') == QA_CONTRACT else {})})
    elif command == 'cleanup-check':
        require(task['verified'] and data.get('observation') == attempt['resource'],
                'verified task and current ownership required')
        head = check_resource(record, attempt['resource'])
        require(not git(attempt['resource']['worktree'], 'status', '--porcelain', '--untracked-files=all'),
                'dirty worktree; preserve')
        landed = git(record['repo'], 'rev-parse', '--verify', data['landed'] + '^{commit}')
        ancestor = subprocess.run(['git', '-C', record['repo'], 'merge-base', '--is-ancestor', head, landed],
                                  capture_output=True, check=False).returncode == 0
        same_tree = git(record['repo'], 'rev-parse', head + '^{tree}') == git(record['repo'], 'rev-parse', landed + '^{tree}')
        require(ancestor or same_tree, 'landing not verified by ancestry or identical tree')
        attempt['cleanup_checked'] = {'head': head, 'landed': landed, 'ownership': data['observation']}
    elif command == 'reconcile':
        observation = data['observation']
        require(observation.get('session') == record['host']['session'] and
                observation.get('resource') == attempt['resource'], 'live ownership/session mismatch')
        head = check_resource(record, attempt['resource'])
        require(observation.get('commit') == head, 'live Git observation mismatch')
        require(observation.get('agent_state') in ('idle', 'done', 'working', 'blocked', 'unknown', 'exited'),
                'invalid live agent state')
        clean = not git(attempt['resource']['worktree'], 'status', '--porcelain', '--untracked-files=all')
        attempt['reconciliation'] = {**observation, 'clean': clean}
    elif command == 'recover':
        observation = attempt.get('reconciliation', {})
        require(task['recoveries'] < 2, 'automatic recovery limit exhausted')
        require(attempt['status'] in ('ready', 'dispatch-uncertain', 'observed'),
                'preserve reported or recovered work')
        require(observation.get('agent_state') == 'exited' and
                observation.get('dispatch') == 'not-submitted' and observation.get('clean') and
                observation.get('commit') == attempt['base'], 'ambiguous outcome; preserve and inspect')
        require(check_resource(record, attempt['resource']) == attempt['base'] and
                not git(attempt['resource']['worktree'], 'status', '--porcelain', '--untracked-files=all') and
                not Path(attempt['report_path']).exists(), 'work changed since reconciliation')
        attempt['status'] = 'recovered'
        task['recoveries'] += 1
    elif command == 'report':
        report = data['report']
        require(attempt['status'] in ('dispatch-uncertain', 'observed'), 'attempt not dispatched')
        require(record['host']['host'] == 'herdr', 'native report requires Herdr')
        try:
            validate_report(record, task, data, attempt, report)
        except ValueError as error:
            # A refused report goes back to its own worker through followup; record
            # only a valid-identity current-HEAD body/provenance defect.
            journal_refusal(record, task, data, attempt, report, directory, error)
            raise
        # Settlement is a registration gate, not a report finding: it never counts
        # as a refusal and never goes back to the worker as a body defect.
        settlement = report_settlement(record, attempt, data)
        if 'commit' in settlement:
            require(settlement['commit'] == report['commit'], 'report commit mismatch')
        attempt.pop('report_refusal', None)
        same_stored_report(attempt, report)
        path = Path(attempt['report_path'])
        if not path.exists():
            atomic(path, report)
        attempt['report_settlement'] = settlement
        attempt['report_seal'] = {'sha256': report_digest(report), 'snapshot': report}
        attempt['status'] = 'reported'
        attempt['reported_at'] = observed_at()
    elif command == 'rebased':
        # The orchestrator's landing rebase onto a moved target; only identical patches qualify.
        require(attempt['status'] == 'reported' and not task['verified'] and data.get('evidence'),
                'rebase claim requires an unverified report and evidence')
        report = sealed_report(attempt)
        head = check_resource(record, attempt['resource'])
        require(data.get('commit') == head and
                not git(attempt['resource']['worktree'], 'status', '--porcelain', '--untracked-files=all'),
                'rebased commit must be the clean worktree HEAD')
        onto = git(record['repo'], 'rev-parse', '--verify', data['onto'] + '^{commit}')
        require(onto != attempt['base'] and subprocess.run(
            ['git', '-C', record['repo'], 'merge-base', '--is-ancestor', attempt['base'], onto],
            capture_output=True, check=False).returncode == 0,
                'rebase target must descend from the attempt base')
        require(git(record['repo'], 'merge-base', onto, head) == onto, 'commit is not on the rebase target')
        require(patch_ids(record['repo'], onto, head) == patch_ids(record['repo'], attempt['base'], report['commit']),
                'patches differ from the reported commits; return the conflict to the worker')
        attempt['rebased'] = {'onto': onto, 'commit': head, 'evidence': data['evidence'], 'at': observed_at()}
    elif command == 'receipt':
        record_receipt(record, task, attempt, data, directory)
    elif command == 'verify':
        require(attempt['status'] == 'reported', 'matching report required')
        report = sealed_report(attempt)
        require(not report['questions'], 'unresolved worker questions')
        require(data.get('host') == record['host']['session'], 'revalidate host before verification')
        landed = attempt.get('rebased', {}).get('commit', report['commit'])
        require(data.get('evidence') and data['commit'] == landed ==
                check_resource(record, attempt['resource']), 'independent verification/commit mismatch')
        proof = test_results(record, task, attempt, report, data)
        profile = attempt.get('profile_proof')
        if record.get('profile_contract') == 1 or profile is not None:
            require(profile and profile.get('availability_verified') is True
                    and profile['observed_profile'] == attempt['requested_profile']
                    and profile['worker_session'] == attempt.get('worker_session'),
                    'matching effective profile proof required before verification')
        if record.get('profile_contract') == 1:
            report_profile(task, attempt, report)
        purpose = purpose_of(task)
        cleanup = None
        if record.get('qa_contract') == QA_CONTRACT and task['role'] == 'qa' \
                and purpose == 'acceptance':
            cleanup = validate_qa_cleanup(record, attempt,
                                          {'task': data['task'], 'attempt': attempt['id'],
                                           'commit': data['commit']},
                                          data.get('cleanup_receipt'), directory)
        checks = data['evidence']
        if purpose == 'acceptance' and gate_contract(record) >= GATE_CONTRACT:
            # An acceptance seal must carry its own successful independent checks for this commit.
            require(isinstance(checks, list) and checks and all(
                isinstance(check, dict) and isinstance(check.get('command'), list) and check['command']
                and all(isinstance(arg, str) and arg for arg in check['command'])
                and check.get('exit_code') == 0
                and check.get('commit') == data['commit'] for check in checks),
                'an acceptance seal needs successful independent checks: a list of '
                '{command: [argv strings], exit_code: 0, commit} for this commit')
            require(not git(attempt['resource']['worktree'], 'status', '--porcelain',
                            '--untracked-files=all'),
                    'uncommitted work; seal the reviewed commit, not a dirty checkout')
        task['verified'] = True
        attempt['status'] = 'verified'
        attempt['verified_at'] = observed_at()
        task['seal'] = {'purpose': purpose, 'role': task['role'], 'commit': data['commit'],
                        'tree': git(record['repo'], 'rev-parse', data['commit'] + '^{tree}'),
                        'checks': checks if isinstance(checks, list) else [],
                        'at': observed_at()}
        record['evidence'].append({'task': data['task'], 'attempt': attempt['id'],
                                   'commit': data['commit'], 'verification': data['evidence'],
                                   'test_results': proof, 'profile_proof': profile,
                                   **({'qa_cleanup': cleanup} if cleanup else {}),
                                   **({'settled_acknowledgement': acknowledgement}
                                      if acknowledgement else {})})
    else:
        raise ValueError('unsupported task operation')


def ancestors():
    pids, pid = set(), os.getpid()
    while pid > 1 and pid not in pids:
        pids.add(pid)
        try:
            pid = int(Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            break
    return pids


def darwin_busy_processes(worktree, pattern):
    """macOS has no procfs; inspect same-user candidates with native ps/lsof."""
    output = subprocess.check_output(['ps', '-axo', 'pid=,ppid=,uid=,args='], text=True, timeout=10)
    processes = {}
    for line in output.splitlines():
        fields = line.strip().split(None, 3)
        if len(fields) == 4 and all(value.isdigit() for value in fields[:3]):
            pid, parent, uid = map(int, fields[:3])
            processes[pid] = (parent, uid, fields[3])
    own, pid = set(), os.getpid()
    while pid > 1 and pid not in own:
        own.add(pid)
        pid = processes.get(pid, (0,))[0]
    found = []
    for pid, (_, uid, command) in processes.items():
        if pid in own or uid != os.getuid() or not re.search(pattern, command):
            continue
        result = subprocess.run(['lsof', '-a', '-p', str(pid), '-d', 'cwd', '-Fpn0'],
                                capture_output=True, timeout=10, check=False)
        if result.returncode:
            # A candidate can exit between ps and lsof. A still-live unreadable
            # process is unknown, not evidence that background work has settled.
            exists = subprocess.run(['ps', '-p', str(pid), '-o', 'pid='],
                                    capture_output=True, timeout=10, check=False)
            require(exists.returncode == 1 and not exists.stdout.strip(),
                    'cannot inspect live background process cwd')
            continue
        paths = [Path(os.fsdecode(field[1:])) for field in result.stdout.split(b'\0')
                 if field.startswith(b'n')]
        require(paths, 'background process cwd missing from lsof output')
        if any(cwd == worktree or worktree in cwd.parents for cwd in paths):
            found.append({'pid': pid, 'command': command})
    return sorted(found, key=lambda process: process['pid'])


def busy_processes(worktree, pattern):
    """Processes running in the worktree whose command line matches pattern, never this waiter."""
    if sys.platform == 'darwin':
        return darwin_busy_processes(worktree, pattern)
    own, found = ancestors(), []
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit() or int(entry.name) in own:
            continue
        try:
            cwd = Path(os.readlink(entry / 'cwd'))
            command = (entry / 'cmdline').read_bytes().replace(b'\0', b' ').decode(errors='replace').strip()
        except OSError:
            continue
        if (cwd == worktree or worktree in cwd.parents) and re.search(pattern, command):
            found.append({'pid': int(entry.name), 'command': command})
    return sorted(found, key=lambda process: process['pid'])


def pane_tail(binary, pane, lines, timeout):
    """One bounded terminal read for the wait receipt; a failed read is evidence, not a crash.

    Asks for one line more than it returns: a longer answer proves the tail was
    cut, so a full-looking receipt is distinguishable from a truncated one.
    """
    try:
        result = subprocess.run([binary, 'agent', 'read', pane, '--source', 'recent-unwrapped',
                                 '--lines', str(lines + 1)], text=True, capture_output=True,
                                timeout=timeout, check=False)
    except (subprocess.SubprocessError, OSError, ValueError) as error:
        return {'tail_error': str(error)}
    if result.returncode:
        return {'tail_error': result.stderr.strip() or 'agent read failed'}
    body = result.stdout.rstrip().splitlines()
    text = '\n'.join(body[-lines:])
    return {'tail': text[-4000:], 'tail_truncated': len(body) > lines or len(text) > 4000}


def bounded_wait(receipt):
    """A wait receipt keeps its identity fields; excerpts shrink to the serialized budget."""
    if stdout_size(receipt) <= STDOUT_LIMIT:
        return receipt
    receipt = {**receipt, 'truncated': True}
    if receipt.get('busy'):
        # Command lines are operator-controlled; the PID still identifies the process.
        receipt['busy'] = [{'pid': row['pid']} for row in receipt['busy']]
    # Keep the newest bytes: the final lines carry the failure or last worker status.
    for field in ('tail', 'tail_error'):
        while receipt.get(field) and stdout_size(receipt) > STDOUT_LIMIT:
            text = receipt[field]
            keep = len(text) * 3 // 4
            receipt[field] = text[len(text) - keep:]
            receipt['tail_truncated'] = True
    if stdout_size(receipt) > STDOUT_LIMIT:
        receipt.pop('tail', None)
        receipt.pop('tail_error', None)
        receipt['tail_truncated'] = True
    while receipt.get('busy') and stdout_size(receipt) > STDOUT_LIMIT:
        receipt['busy'].pop()
    return receipt


def claim_wait(directory, data):
    """Record one wait against the attempt's budget under the writer lock; a third call is refused."""
    with (directory / 'writer.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('another orchestrator is mutating this run') from None
        record = json.loads((directory / 'run.json').read_text())
        attempt = record['tasks'][data['task']]['attempts'][-1]
        require(data['attempt'] == attempt['id'], 'stale attempt')
        require(attempt.get('waits', 0) < 2,
                'wait budget exhausted for this attempt; followup, handoff or abandon instead')
        attempt['waits'] = attempt.get('waits', 0) + 1
        atomic(directory / 'run.json', record)
    return attempt


def wait(data):
    """Bounded wait on one attempt: report, blocked prompt, background work or silence.

    One call holds through background work and returns the observed status and a
    bounded pane tail, so no second observation command is needed to inspect it.
    The attempt may be waited on twice; the third call is refused, so polling has
    no path through this command.
    """
    directory = state_root(data) / identifier(data['run_id'])
    require(directory.is_dir() and not directory.is_symlink(), 'run missing or symlinked')
    timeout, poll = data.get('timeout_s', 300), data.get('poll_s', 5)
    require(isinstance(timeout, (int, float)) and 0 < timeout <= 600 and
            isinstance(poll, (int, float)) and 0 < poll <= timeout, 'wait must be bounded to 600 seconds')
    lines = data.get('tail_lines', 40)
    require(type(lines) is int and 0 <= lines <= 200, 'wait tail must be bounded to 200 lines')
    attempt = claim_wait(directory, data)
    pattern = data.get('busy_pattern', r'\b(test|pytest|vitest|jest)\b')
    binary = data.get('herdr_bin', 'herdr')
    worktree = Path(attempt['resource']['worktree']).resolve()
    # Reserve the one-shot pane read inside the same deadline, never after it.
    read_budget = min(10.0, timeout / 2) if lines else 0.0
    deadline = time.monotonic() + timeout - read_budget
    # An idle sample is not a settlement: a worker flaps to idle between model
    # turns, so silence needs two consecutive idle samples to count as quiet.
    quiet = 0
    while True:
        status, busy = 'unknown', []
        if Path(attempt['report_path']).exists():
            state = 'reported'
        else:
            try:
                status = json.loads(subprocess.check_output(
                    [binary, 'agent', 'get', attempt['resource']['pane']],
                    text=True, timeout=10))['result']['agent'].get('agent_status', 'unknown')
            except (subprocess.SubprocessError, OSError, ValueError, KeyError):
                pass
            busy = busy_processes(worktree, pattern) if status in ('idle', 'done') else []
            state = {'blocked': 'blocked', 'exited': 'exited'}.get(status)
            if status in ('idle', 'done'):
                if busy:
                    quiet = 0
                    state = 'background-running'
                else:
                    quiet += 1
                    state = 'settled-no-report' if quiet >= 2 else None
            else:
                # Any working, blocked, exited or unknown sample restarts the count.
                quiet = 0
        if state not in (None, 'background-running') or time.monotonic() >= deadline:
            receipt = {'state': state or 'timeout', 'agent_status': status, 'busy': busy,
                       'report_path': attempt['report_path']}
            if lines:
                receipt.update(pane_tail(binary, attempt['resource']['pane'], lines,
                                         min(read_budget, max(0.1, deadline + read_budget - time.monotonic()))))
            return bounded_wait(receipt)
        time.sleep(poll)


RECEIPT_STATUS = {'task': 'created', 'create': 'created', 'approve': 'approved', 'abandon': 'abandoned',
                  'supersede': 'superseded', 'worktree-trust': 'trusted',
                  'profile-bind': 'bound', 'reconcile': 'reconciled',
                  'cleanup-check': 'checked', 'rebased': 'rebased', 'receipt': 'recorded'}


def mutation_receipt(command, record, data):
    """The entity one mutating command changed: its IDs and paths, not the run record."""
    receipt = {'run_id': record['run_id'], 'command': command,
               'status': RECEIPT_STATUS.get(command, 'applied')}
    if command == 'create':
        receipt.update(repo=record['repo'], common_dir=record['common_dir'],
                       branch=record['branch'], baseline=record['baseline'])
    task = record['tasks'].get(data.get('task')) if isinstance(data.get('task'), str) else None
    if task is not None:
        receipt['task'] = data['task']
        if task['attempts']:
            attempt = task['attempts'][-1]
            receipt.update(attempt=attempt['id'], report_path=attempt['report_path'])
            if attempt.get('runtime_receipts'):
                receipt['receipt_path'] = attempt['runtime_receipts'][-1]['path']
            if command not in RECEIPT_STATUS:
                receipt['status'] = attempt['status']
    elif command.startswith('orca-'):
        job = record['orca_jobs'][data['job']]
        receipt.update(job=data['job'], status=job_state(job))
        if job.get('report_path'):
            receipt['report_path'] = job['report_path']
    elif command.startswith('operation-'):
        receipt.update(operation=data['operation_id'],
                       status=record['operations'][data['operation_id']]['status'])
    elif command.startswith('continuation-'):
        receipt.update(continuation=data['continuation_id'],
                       status=record['continuations'][data['continuation_id']]['status'])
    elif command == 'publication-check':
        receipt.update(head=record['publication']['head'], status='checked')
    elif command.startswith('deploy-'):
        deploy = record.get('deploy') or {}
        receipt['status'] = deploy.get('status', 'applied')
        if (deploy.get('target') or {}).get('commit'):
            receipt['commit'] = deploy['target']['commit']
    elif command == 'tracker-close':
        closure = record['tracker_close']
        receipt.update(issues=closure['issues'], status=closure['status'])
    if command == 'checkpoint':
        receipt['status'] = record['stage']
    if command == 'receipt':
        receipt.update(group=data['group'], phase=data['phase'])
    return receipt


def run_command(command, data, full=False):
    directory = state_root(data) / identifier(data['run_id'])
    require(directory.is_dir() and not directory.is_symlink(), 'run missing or symlinked')
    with (directory / 'writer.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('another orchestrator is mutating this run') from None
        record, snapshot = read_snapshot(directory / 'run.json')
        require(record['schema'] == 1, 'unsupported state schema')
        if command == 'show':
            return record if full else summary_of(record, snapshot)
        if command == 'approve':
            approved = data['approved']
            require(isinstance(approved, dict) and
                    all(approved.get(k) for k in PURPOSES[record.get('purpose', 'delivery')][0])
                    and data.get('evidence'), 'purpose-specific user authorization plus evidence required')
            previous_scope = record.get('completion_scope')
            scope = completion_scope(data, previous_scope)
            require(previous_scope != 'live-deploy' or scope == 'live-deploy',
                    'a live-deploy run cannot be demoted to code-only through approve')
            record['evidence'].append({'previous_approved': record['approved'],
                                       'approved': approved, 'user_approval': data['evidence']})
            record['approved'] = approved
            if scope is not None:
                record['completion_scope'] = scope
                if scope == 'live-deploy':
                    record.setdefault('deploy', {'status': 'pending-approval', 'history': []})
        elif command == 'publication-check':
            publication = validate_publication(record, data)
            if data.get('dry_run') is True:
                return {'valid': True, **publication}
            record['publication'] = record_publication(record.get('publication'), publication)
        elif command == 'deploy-approve':
            deploy_approve(record, data)
        elif command == 'deploy-verify':
            deploy_verify(record, data)
        elif command == 'tracker-close':
            tracker_close(record, data)
        elif command == 'checkpoint':
            host = data.get('host')
            require(isinstance(host, dict),
                    'checkpoint host must be an object: {host, session, pane}')
            change = data.get('session_change') or {}
            moved = host.get('session') != record['host']['session']
            require(host.get('host') == record['host']['host'] and host.get('session') and
                    host.get('pane') and data.get('evidence') and data.get('stage') and
                    (not moved or (change.get('caller_evidence') and change.get('user_confirmation'))),
                    'revalidated same host, stage and evidence required; a session change needs '
                    'caller evidence and user confirmation')
            require(Path(git(record['repo'], 'rev-parse', '--path-format=absolute', '--git-common-dir')).resolve()
                    == Path(record['common_dir']), 'canonical repository changed')
            acknowledgement = require_settled_processed(record, data)
            if data['stage'] in ('ship', 'complete'):
                require_final_tree(record, data['stage'])
            if record.get('completion_scope') == 'live-deploy':
                if data['stage'] == 'ship':
                    record_ship_target(record, data)
                elif data['stage'] == 'complete':
                    require_deploy_verified(record)
            if data['stage'] == 'complete':
                pending = [key for key, token in record.get('continuations', {}).items()
                           if token['status'] == 'pending']
                require(not pending,
                        'pending continuations block the complete checkpoint: ' + ', '.join(pending))
            record['evidence'].append({'previous_host': record['host'], 'host': host,
                                       'stage': data['stage'], 'verification': data['evidence'],
                                       **({'session_change': change} if moved else {}),
                                       **({'settled_acknowledgement': acknowledgement}
                                          if acknowledgement else {})})
            if moved:
                record.setdefault('previous_sessions', []).append(record['host']['session'])
            record['host'] = host
            record['stage'] = data['stage']
        elif command == 'operation-intent':
            operations = record.setdefault('operations', {})
            operation_id = identifier(data['operation_id'])
            require(operation_id not in operations, 'operation already intended; inspect before retry')
            require(data['operation'] in ('worktree-create', 'agent-start', 'worktree-remove', 'workspace-close',
                                         'run-create', 'task-create', 'worker-release', 'opencode-session-create'),
                    'unsupported resource operation')
            require(isinstance(data['target'], dict) and data['target'], 'exact target required')
            operations[operation_id] = {'operation': data['operation'], 'target': data['target'], 'status': 'uncertain'}
        elif command == 'operation-result':
            operation = record['operations'][identifier(data['operation_id'])]
            require(operation['status'] == 'uncertain' and data.get('result'), 'operation already reconciled or no result')
            operation['result'] = data['result']
            operation['status'] = 'observed'
        elif command == 'operation-disposition':
            operation = record['operations'][identifier(data['operation_id'])]
            require(operation['status'] == 'uncertain' and 'disposition' not in operation,
                    'operation already reconciled or disposed')
            disposition = data.get('disposition')
            require(disposition in ('retained', 'unavailable'),
                    'disposition must be retained or unavailable')
            require(data.get('evidence'), 'observed evidence for the disposition required')
            require(operation['operation'] in CLEANUP_OPERATIONS,
                    'only a cleanup intent can be retained or unavailable; reconcile the others')
            operation['disposition'] = {'disposition': disposition, 'evidence': data['evidence'],
                                        'at': observed_at()}
        elif command in ('continuation-open', 'continuation-ack'):
            tokens = record.setdefault('continuations', {})
            key = identifier(data['continuation_id'])
            if command == 'continuation-open':
                require(key not in tokens, 'continuation already recorded; acknowledge it first')
                require(data.get('kind') in ('worker', 'hosted'), 'continuation kind must be worker or hosted')
                require(data.get('owner') == record['host']['session'],
                        'continuation owner must be the current orchestrator session')
                for field in ('next_observation', 'expected_event'):
                    require(isinstance(data.get(field), str) and data[field].strip(),
                            'continuation requires its ' + field.replace('_', ' '))
                token = {'kind': data['kind'], 'owner': data['owner'], 'status': 'pending',
                         'next_observation': data['next_observation'],
                         'expected_event': data['expected_event'], 'opened_at': observed_at()}
                if data['kind'] == 'worker':
                    require(isinstance(data.get('task'), str) and data['task'] in record['tasks'],
                            'a worker continuation names its registered task')
                    task = record['tasks'][data['task']]
                    attempt = next((a for a in task['attempts'] if a['id'] == data.get('attempt')), None)
                    require(attempt is not None, 'a worker continuation names that task\'s attempt')
                    require(attempt['status'] not in SETTLED_STATUSES,
                            'that attempt is already processed')
                    token.update(task=data['task'], attempt=attempt['id'])
                else:
                    require(isinstance(data.get('gate'), str) and data['gate'].strip(),
                            'a hosted continuation names its gate')
                    token['gate'] = data['gate']
                tokens[key] = token
            else:
                token = tokens[key]
                require(token['status'] == 'pending', 'continuation already acknowledged')
                require(data.get('evidence'), 'observed settlement evidence required')
                acknowledgement = data.get('acknowledgement')
                if acknowledgement in ('native-wake-up', 'observed-settlement'):
                    # A wake-up is a claim about the harness: only the observed event records it.
                    require(data.get('observed') is True,
                            'a closing acknowledgement requires the observed event')
                    if token['kind'] == 'worker':
                        bound = next((attempt for attempt in
                                      (record['tasks'].get(token['task']) or {}).get('attempts', [])
                                      if attempt['id'] == token['attempt']), None)
                        require(bound is not None and (bound['status'] == 'reported'
                                                       or bound['status'] in SETTLED_STATUSES),
                                'the bound attempt has not settled; keep the continuation pending')
                    if acknowledgement == 'native-wake-up':
                        token['wake_up'] = {'observed': True, 'evidence': data['evidence']}
                    else:
                        token['settlement'] = {'observed': True, 'evidence': data['evidence']}
                    token['claim'] = acknowledgement
                    token.update(status='acknowledged', evidence=data['evidence'],
                                 acknowledged_at=observed_at())
                elif acknowledgement == 'continuation-handoff':
                    handoff = data.get('handoff') or {}
                    require(isinstance(handoff.get('owner'), str) and handoff['owner'].strip()
                            and isinstance(handoff.get('next_observation'), str)
                            and handoff['next_observation'].strip(),
                            'a continuation handoff names its owner and next observation')
                    require(isinstance(data.get('limitation'), str) and data['limitation'].strip(),
                            'record the wake-up limitation this handoff replaces')
                    # A handoff moves responsibility; it proves no settlement, so the token stays pending.
                    token['handoff'] = {'owner': handoff['owner'],
                                        'next_observation': handoff['next_observation'],
                                        'limitation': data['limitation'],
                                        'recorded_at': observed_at()}
                else:
                    raise ValueError('continuation acknowledgement must be native-wake-up '
                                     'or continuation-handoff')
        elif command == 'task':
            task_id = identifier(data['task'])
            require(task_id not in record['tasks'], 'task already exists')
            dependencies = data.get('dependencies', [])
            require(len(set(dependencies)) == len(dependencies) and
                    all(d in record['tasks'] for d in dependencies), 'invalid dependencies')
            purpose = data.get('purpose', 'implementation')
            require(purpose in TASK_PURPOSES,
                    'task purpose must be preparation, findings, implementation or acceptance')
            require(purpose != 'acceptance' or data.get('role', 'implementer') in ('reviewer', 'qa'),
                    'an acceptance task carries the reviewer or qa role')
            record['tasks'][task_id] = {'dependencies': dependencies, 'recoveries': 0,
                                        'attempts': [], 'verified': False, 'purpose': purpose,
                                        'role': data.get('role', 'implementer')}
        elif command.startswith('orca-'):
            orca_evidence(command, data, record, directory)
        else:
            update_task(command, data, record, directory)
        atomic(directory / 'run.json', record)
        return record if full else mutation_receipt(command, record, data)


def main():
    data = json.load(sys.stdin)
    command = sys.argv[1]
    full = '--full' in sys.argv[2:]
    if command == 'orca-settle':
        command = 'orca-report'
    standalone = {'select': select, 'select-host': select_hosts, 'profiles': profiles, 'wait': wait,
                  'herdr-project-roles': herdr_project_roles, 'validate-report': validate_report_command,
                  'create': create, 'migrate-orca': migrate_orca, 'orca-task': orca_task,
                  'qa-preflight': lambda payload: {'ok': True, **qa_preflight(payload)},
                  'summary': summary}
    if command == 'qa-launch':
        result = qa_launch(data)
    elif command in standalone:
        result = standalone[command](data)
        if command == 'create' and not full:
            result = bounded_receipt(command, mutation_receipt(command, result, data))
    else:
        result = run_command(command, data, full)
        # A dry run is the publication-check's own answer, not a mutation receipt.
        if command != 'show' and not full and not (command == 'publication-check'
                                                   and data.get('dry_run') is True):
            result = bounded_receipt(command, result)
    if command == 'summary' or (command == 'show' and not full):
        require_bounded(command, result)
    print(json.dumps(result))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, IndexError, TypeError, subprocess.SubprocessError) as error:
        print(f'Error: {error}', file=sys.stderr)
        sys.exit(1)
