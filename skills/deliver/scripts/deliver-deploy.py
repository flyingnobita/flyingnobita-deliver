#!/usr/bin/env python3
"""Host-side deployment coordination, locking, pre-restart checks, and per-service receipts."""
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True

IDENTIFIER_RE = re.compile(r'[a-zA-Z0-9._-]{1,64}')
SHA_RE = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
FORBIDDEN_DEPLOY_OVERRIDES = (
    'state_root', 'deploy_state_root', 'receipt_dir', 'no_lock',
    'command', 'compose_file', 'project_name', 'required_services', 'services',
    'probes', 'pre_restart_check', 'docker_bin',
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def observed_at():
    return datetime.now(timezone.utc).isoformat()


def git(repo, *args):
    return subprocess.check_output(
        ['git', '-C', str(repo), *args], text=True, stderr=subprocess.PIPE
    ).strip()


def git_bytes(repo, *args):
    return subprocess.check_output(
        ['git', '-C', str(repo), *args], stderr=subprocess.PIPE
    )


def ensure_private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(path.is_dir() and not path.is_symlink(), f'private directory invalid or symlinked: {path}')
    info = path.stat()
    require(info.st_uid == os.getuid(), f'private directory must be owned by current user: {path}')
    require((info.st_mode & 0o077) == 0, f'private directory must not allow group/other access: {path}')
    return path


def common_state_root(create=True):
    base = os.environ.get('XDG_STATE_HOME')
    root = (Path(base) if base else Path.home() / '.local/state').expanduser().resolve()
    deliver_dir = root / 'flyingnobita-deliver'
    deploy_dir = deliver_dir / 'deploy'
    if create:
        ensure_private_dir(deliver_dir)
        ensure_private_dir(deploy_dir)
    return deploy_dir


def deploy_state_dir(host, stack, create=True):
    require(isinstance(host, str) and IDENTIFIER_RE.fullmatch(host), 'invalid deploy host identifier')
    require(isinstance(stack, str) and IDENTIFIER_RE.fullmatch(stack), 'invalid deploy stack identifier')
    directory = common_state_root(create=create) / f'{host}__{stack}'
    if create:
        ensure_private_dir(directory)
    return directory


def atomic_write_private_json(path, value):
    ensure_private_dir(path.parent)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.pending-')
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        dir_fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return read_private_json(path)


def read_private_json(path):
    require(path.exists() and not path.is_symlink() and path.is_file(),
            f'missing or non-regular private file: {path}')
    ensure_private_dir(path.parent)
    info = path.stat()
    require(info.st_uid == os.getuid(), f'private file must be owned by current user: {path}')
    require(stat.S_IMODE(info.st_mode) == 0o600,
            f'private file must have 0600 permissions: {path}')
    raw = path.read_bytes()
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def remove_private_file(path):
    if path.exists():
        path.unlink()
        dir_fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


@contextmanager
def _flock_path(lock_path, timeout_s, label):
    require(type(timeout_s) in (int, float) and not isinstance(timeout_s, bool) and timeout_s >= 0,
            'lock_timeout_s must be a non-negative number')
    ensure_private_dir(lock_path.parent)
    require(not lock_path.is_symlink(), 'deployment lock path must not be a symlink')
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    os.fchmod(fd, 0o600)
    acquired = False
    try:
        deadline = time.monotonic() + float(timeout_s)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if timeout_s == 0:
                    raise ValueError(f'{label} lock is busy') from None
                if time.monotonic() >= deadline:
                    raise ValueError(f'timed out waiting for {label} lock') from None
                time.sleep(0.05)
        yield lock_path.parent
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@contextmanager
def host_lock(host, stack, timeout_s=30.0):
    directory = deploy_state_dir(host, stack, create=True)
    with _flock_path(directory / 'lock', timeout_s, f'deployment ({host}/{stack})'):
        yield directory


@contextmanager
def registry_lock(timeout_s=30.0):
    deploy_dir = common_state_root(create=True)
    with _flock_path(deploy_dir / 'registry.lock', timeout_s, 'deployment registry'):
        yield deploy_dir


def resolve_executable(name, label):
    require(isinstance(name, str) and name.strip(), f'{label} command must be a non-empty string')
    if '/' in name:
        path = Path(name).expanduser()
        require(path.is_file() and os.access(path, os.X_OK),
                f'registered {label} executable is missing or not executable: {name}')
        return str(path.resolve())
    resolved = shutil.which(name)
    require(resolved is not None, f'registered {label} executable not found on PATH: {name}')
    return resolved


def default_host_config_path():
    override = os.environ.get('DELIVER_DEPLOY_CONFIG')
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get('XDG_CONFIG_HOME')
    root = (Path(xdg) if xdg else Path.home() / '.config').expanduser()
    return root / 'flyingnobita-deliver' / 'deploy.toml'


def _read_toml_file(path):
    require(path.exists() and not path.is_symlink() and path.is_file(),
            f'deployment config missing or not a regular file: {path}')
    with path.open('rb') as stream:
        return tomllib.load(stream)


def _read_repo_toml(checkout, revision=None):
    rel = 'docs/agents/delivery.toml'
    if revision is not None:
        exists = subprocess.run(
            ['git', '-C', str(checkout), 'cat-file', '-e', f'{revision}:{rel}'],
            capture_output=True, check=False,
        )
        if exists.returncode != 0:
            return None, None
        raw = git_bytes(checkout, 'show', f'{revision}:{rel}')
        return tomllib.loads(raw.decode('utf-8')), f'git:{revision}'
    path = checkout / rel
    if not path.exists():
        return None, None
    require(not path.is_symlink() and path.is_file(), f'{rel} must be a regular file')
    return _read_toml_file(path), str(path.resolve())


def _normalize_probes(raw_probes):
    if raw_probes is None:
        return {}
    require(isinstance(raw_probes, dict), 'deploy probes must be a table')
    probes = {}
    for svc, spec in raw_probes.items():
        require(isinstance(svc, str) and svc.strip(), 'probe service name must be non-empty')
        if isinstance(spec, dict):
            argv = spec.get('command')
        else:
            argv = spec
        require(isinstance(argv, list) and argv and all(isinstance(a, str) and a for a in argv),
                f'probe for {svc} must be a non-empty argv list')
        probes[svc] = list(argv)
    return probes


def _normalize_pre_restart(raw_check):
    if raw_check is None:
        return {}
    require(isinstance(raw_check, dict), 'pre_restart_check must be a table')
    if any(k in raw_check for k in ('service', 'build_paths', 'path_map', 'read_paths', 'command', 'entrypoint')):
        svc = raw_check.get('service')
        require(isinstance(svc, str) and svc.strip(), 'pre_restart_check requires service name')
        items = {svc: raw_check}
    else:
        items = raw_check
    normalized = {}
    for svc, cfg in items.items():
        require(isinstance(svc, str) and svc.strip() and isinstance(cfg, dict),
                'pre_restart_check entries must be keyed by service name')
        build_paths = cfg.get('build_paths', [])
        path_map = cfg.get('path_map', {})
        read_paths = cfg.get('read_paths', [])
        command = cfg.get('command')
        entrypoint = cfg.get('entrypoint', 'sh')
        require(isinstance(build_paths, list) and all(isinstance(p, str) and p for p in build_paths),
                f'pre_restart_check.{svc}.build_paths must be a list of strings')
        require(isinstance(path_map, dict) and all(
            isinstance(k, str) and k and isinstance(v, str) and v for k, v in path_map.items()),
            f'pre_restart_check.{svc}.path_map must map repo prefixes to container prefixes')
        require(not build_paths or path_map,
                f'pre_restart_check.{svc}.path_map is required when build_paths is set')
        require(isinstance(read_paths, list) and all(isinstance(p, str) and p for p in read_paths),
                f'pre_restart_check.{svc}.read_paths must be a list of strings')
        if command is not None:
            require(isinstance(command, list) and command and all(isinstance(a, str) and a for a in command),
                    f'pre_restart_check.{svc}.command must be a non-empty argv list')
        require(isinstance(entrypoint, str) and entrypoint.strip(),
                f'pre_restart_check.{svc}.entrypoint must be a non-empty string')
        normalized[svc] = {
            'build_paths': list(build_paths),
            'path_map': dict(path_map),
            'read_paths': list(read_paths),
            'command': list(command) if command is not None else None,
            'entrypoint': entrypoint,
        }
    return normalized


def _parse_deploy_table(doc, source_label, base_dir=None):
    if doc is None or 'deploy' not in doc:
        return []
    deploy_tbl = doc['deploy']
    require(isinstance(deploy_tbl, dict), f'[deploy] in {source_label} must be a table')
    require(set(deploy_tbl) <= {'hosts'}, f'unknown keys in [deploy] ({source_label})')
    hosts = deploy_tbl.get('hosts', {})
    require(isinstance(hosts, dict), f'[deploy.hosts] in {source_label} must be a table')
    entries = []
    for host, host_tbl in hosts.items():
        require(isinstance(host, str) and IDENTIFIER_RE.fullmatch(host),
                f'invalid deploy host name: {host!r}')
        require(isinstance(host_tbl, dict) and set(host_tbl) <= {'stacks'},
                f'[deploy.hosts.{host}] may contain only stacks')
        stacks = host_tbl.get('stacks', {})
        require(isinstance(stacks, dict), f'[deploy.hosts.{host}.stacks] must be a table')
        for stack, raw in stacks.items():
            require(isinstance(stack, str) and IDENTIFIER_RE.fullmatch(stack),
                    f'invalid deploy stack name: {stack!r}')
            require(isinstance(raw, dict), f'stack {host}/{stack} must be a table')
            allowed = {
                'checkout', 'compose_file', 'project_name', 'docker_bin',
                'command', 'required_services', 'services', 'probes', 'pre_restart_check',
            }
            require(set(raw) <= allowed, f'unknown keys in stack {host}/{stack}')

            raw_checkout = raw.get('checkout')
            if raw_checkout is None:
                require(base_dir is not None,
                        f'stack {host}/{stack} in {source_label} must specify checkout')
                checkout_path = base_dir.resolve()
            else:
                require(isinstance(raw_checkout, str) and raw_checkout.strip(),
                        f'stack {host}/{stack} checkout must be a non-empty string')
                candidate = Path(raw_checkout).expanduser()
                if not candidate.is_absolute():
                    require(base_dir is not None,
                            f'relative checkout in {source_label} requires a repo base')
                    candidate = base_dir / candidate
                checkout_path = candidate.resolve()

            req_svcs = raw.get('required_services')
            svcs = raw.get('services')
            if req_svcs is not None and svcs is not None:
                require(req_svcs == svcs,
                        f'stack {host}/{stack} has conflicting required_services and services')
            services = req_svcs if req_svcs is not None else svcs
            require(isinstance(services, list) and services and all(
                isinstance(s, str) and s.strip() for s in services) and len(set(services)) == len(services),
                f'stack {host}/{stack} requires non-empty unique required_services/services')

            compose_file = raw.get('compose_file')
            project_name = raw.get('project_name')
            docker_bin = raw.get('docker_bin', 'docker')
            require(isinstance(docker_bin, str) and docker_bin.strip(),
                    f'stack {host}/{stack} docker_bin must be a non-empty string')
            if compose_file is not None:
                require(isinstance(compose_file, str) and compose_file.strip(),
                        f'stack {host}/{stack} compose_file must be a non-empty string')
                cf_path = Path(compose_file).expanduser()
                if not cf_path.is_absolute():
                    cf_path = checkout_path / cf_path
                compose_file = str(cf_path.resolve())
                require(isinstance(project_name, str) and project_name.strip(),
                        f'Compose stack {host}/{stack} requires project_name')
            elif project_name is not None:
                require(isinstance(project_name, str) and project_name.strip(),
                        f'stack {host}/{stack} project_name must be a non-empty string')

            command = raw.get('command')
            if command is None:
                require(compose_file is not None,
                        f'stack {host}/{stack} requires compose_file or command')
                command = [docker_bin, 'compose', '--file', compose_file, '--project-name', project_name]
            else:
                require(isinstance(command, list) and command and all(isinstance(a, str) and a for a in command),
                        f'stack {host}/{stack} command must be a non-empty argv list')
                command = list(command)

            probes = _normalize_probes(raw.get('probes'))
            pre_restart = _normalize_pre_restart(raw.get('pre_restart_check'))
            entries.append({
                'host': host,
                'stack': stack,
                'checkout': str(checkout_path),
                'compose_file': compose_file,
                'project_name': project_name,
                'docker_bin': docker_bin,
                'command': command,
                'required_services': list(services),
                'probes': probes,
                'pre_restart_check': pre_restart,
                'source': source_label,
            })
    return entries


def _validate_registry_aliases(entries):
    seen_checkouts = {}
    seen_projects = {}
    for entry in entries:
        key = (entry['host'], entry['stack'])
        co = entry['checkout']
        if co in seen_checkouts:
            other = seen_checkouts[co]
            raise ValueError(
                f'checkout alias conflict: {co} registered by both '
                f'{other[0]}/{other[1]} and {key[0]}/{key[1]}'
            )
        seen_checkouts[co] = key
        if entry['project_name']:
            proj_key = (entry['host'], entry['project_name'])
            if proj_key in seen_projects:
                other = seen_projects[proj_key]
                raise ValueError(
                    f'duplicate (host, project_name) ({proj_key[0]}, {proj_key[1]}) '
                    f'registered by both {other[0]}/{other[1]} and {key[0]}/{key[1]}'
                )
            seen_projects[proj_key] = key


def _validate_entry_executables(entry):
    if entry.get('compose_file'):
        resolve_executable(entry['docker_bin'], f'{entry["host"]}/{entry["stack"]} docker_bin')
    resolve_executable(entry['command'][0], f'{entry["host"]}/{entry["stack"]} command')
    for svc, argv in entry['probes'].items():
        resolve_executable(argv[0], f'{entry["host"]}/{entry["stack"]} probe {svc}')


REGISTRATION_FIELDS = (
    'checkout', 'compose_file', 'project_name', 'docker_bin',
    'command', 'required_services', 'probes', 'pre_restart_check',
)


def _entries_match(first, second):
    return all(first.get(field) == second.get(field) for field in REGISTRATION_FIELDS)


def _merge_config_entries(base_entries, new_entries, conflict_label):
    by_key = {(e['host'], e['stack']): e for e in base_entries}
    for e in new_entries:
        k = (e['host'], e['stack'])
        if k in by_key:
            require(_entries_match(by_key[k], e),
                    f'{conflict_label} for {k[0]}/{k[1]}')
        else:
            base_entries.append(e)
            by_key[k] = e


def _read_persisted_subdir(subdir):
    ensure_private_dir(subdir)
    records = []
    for filename in ('registration.json', 'intent.json', 'receipt.json'):
        path = subdir / filename
        if path.exists():
            data, _ = read_private_json(path)
            require(isinstance(data, dict),
                    f'persisted {filename} in {subdir.name} must be a JSON object')
            records.append((filename, data))
    if not records:
        return None
    anchor_name, anchor = records[0]
    host = anchor.get('host')
    stack = anchor.get('stack')
    checkout = anchor.get('checkout')
    project_name = anchor.get('project_name')
    require(isinstance(host, str) and IDENTIFIER_RE.fullmatch(host)
            and isinstance(stack, str) and IDENTIFIER_RE.fullmatch(stack)
            and subdir.name == f'{host}__{stack}',
            f'persisted state directory {subdir.name} has mismatched host/stack in {anchor_name}')
    require(isinstance(checkout, str) and checkout.strip(),
            f'persisted {anchor_name} missing checkout in {subdir.name}')
    canonical_checkout = str(Path(checkout).expanduser().resolve())
    for filename, rec in records[1:]:
        require(rec.get('host') == host and rec.get('stack') == stack
                and isinstance(rec.get('checkout'), str) and rec.get('checkout').strip()
                and str(Path(rec['checkout']).expanduser().resolve()) == canonical_checkout
                and rec.get('project_name') == project_name,
                f'inconsistent persisted {filename} vs {anchor_name} in {subdir.name}')
    return {
        'host': host,
        'stack': stack,
        'checkout': canonical_checkout,
        'project_name': project_name,
    }


def _persisted_registry_entries(target_dirs=None):
    deploy_dir = common_state_root(create=False)
    if not deploy_dir.exists():
        return []
    ensure_private_dir(deploy_dir)
    target_set = set(target_dirs or ())
    persisted = []
    for subdir in sorted(deploy_dir.iterdir()):
        if '__' not in subdir.name:
            continue
        if subdir.name in target_set:
            rec = _read_persisted_subdir(subdir)
        elif not subdir.is_dir() or subdir.is_symlink():
            continue
        else:
            try:
                rec = _read_persisted_subdir(subdir)
            except (ValueError, OSError, KeyError, TypeError) as error:
                print(f'Warning: ignoring unrelated malformed state directory {subdir.name}: {error}',
                      file=sys.stderr)
                continue
        if rec is not None:
            persisted.append(rec)
    return persisted


def _validate_against_persisted_registry(entries):
    target_dirs = {f"{e['host']}__{e['stack']}" for e in entries}
    persisted = _persisted_registry_entries(target_dirs)
    if not persisted:
        return
    by_key = {(e['host'], e['stack']): e for e in entries}
    combined = list(entries)
    for rec in persisted:
        k = (rec['host'], rec['stack'])
        if k in by_key:
            cur = by_key[k]
            require(rec['checkout'] == cur['checkout'],
                    f'checkout alias conflict: stack {k[0]}/{k[1]} is registered to {rec["checkout"]}, '
                    f'not {cur["checkout"]}')
            require(rec['project_name'] == cur.get('project_name'),
                    f'stack {k[0]}/{k[1]} project_name {cur.get("project_name")!r} '
                    f'conflicts with registered {rec["project_name"]!r}')
        else:
            combined.append(rec)
    _validate_registry_aliases(combined)


def _record_registration(entry):
    state_dir = deploy_state_dir(entry['host'], entry['stack'], create=True)
    reg_path = state_dir / 'registration.json'
    reg_data = {
        'schema': 1,
        'host': entry['host'],
        'stack': entry['stack'],
        'checkout': entry['checkout'],
        'project_name': entry['project_name'],
        'compose_file': entry['compose_file'],
        'command': entry['command'],
    }
    if reg_path.exists():
        existing, _ = read_private_json(reg_path)
        if existing == reg_data:
            return
    atomic_write_private_json(reg_path, reg_data)


def resolve_stack(checkout, host=None, stack=None, config_path=None, revision=None, check_bins=True):
    require(isinstance(checkout, str) and checkout.strip(), 'checkout path is required')
    canonical_checkout = str(Path(checkout).expanduser().resolve())

    entries = []
    host_cfg = default_host_config_path()
    if host_cfg.exists() or os.environ.get('DELIVER_DEPLOY_CONFIG'):
        require(host_cfg.exists(), f'DELIVER_DEPLOY_CONFIG missing: {host_cfg}')
        entries.extend(_parse_deploy_table(_read_toml_file(host_cfg), str(host_cfg.resolve())))

    if config_path is not None:
        require(isinstance(config_path, str) and config_path.strip(), 'config_path must be non-empty')
        cfg_file = Path(config_path).expanduser()
        cfg_entries = _parse_deploy_table(_read_toml_file(cfg_file), str(cfg_file.resolve()))
        _merge_config_entries(entries, cfg_entries, 'config_path conflicts with host deploy config')

    repo_doc, repo_src = _read_repo_toml(Path(canonical_checkout), revision=revision)
    if repo_doc is not None:
        repo_entries = _parse_deploy_table(repo_doc, repo_src, base_dir=Path(canonical_checkout))
        conflict_label = (
            'config_path conflicts with repo deploy config'
            if config_path is not None
            else 'host deploy config conflicts with repo deploy config'
        )
        _merge_config_entries(entries, repo_entries, conflict_label)

    if not entries:
        return None

    _validate_registry_aliases(entries)
    _validate_against_persisted_registry(entries)
    matched = [e for e in entries if e['checkout'] == canonical_checkout]
    if not matched:
        return None
    if host is not None:
        matched = [e for e in matched if e['host'] == host]
    if stack is not None:
        matched = [e for e in matched if e['stack'] == stack]
    require(len(matched) == 1,
            f'registered stack selection failed for {canonical_checkout} '
            f'(host={host!r}, stack={stack!r}, matches={len(matched)})')
    entry = matched[0]
    if check_bins:
        _validate_entry_executables(entry)
    return entry


def lookup(data):
    checkout = data.get('checkout') or data.get('repo')
    entry = resolve_stack(
        checkout,
        host=data.get('host'),
        stack=data.get('stack'),
        config_path=data.get('config_path'),
        revision=data.get('revision'),
        check_bins=True,
    )
    if entry is None:
        return {'registered': False}
    state_dir = deploy_state_dir(entry['host'], entry['stack'], create=False)
    return {
        'registered': True,
        'host': entry['host'],
        'stack': entry['stack'],
        'checkout': entry['checkout'],
        'compose_file': entry['compose_file'],
        'project_name': entry['project_name'],
        'command': entry['command'],
        'required_services': entry['required_services'],
        'state_dir': str(state_dir),
        'receipt_path': str(state_dir / 'receipt.json'),
        'kind': 'compose' if entry['compose_file'] else 'non-compose',
    }


def _compose_cmd(entry, *args):
    return [
        entry['docker_bin'], 'compose',
        '--file', entry['compose_file'],
        '--project-name', entry['project_name'],
        *args,
    ]


def inspect_compose_built_images(entry):
    res = subprocess.run(
        _compose_cmd(entry, 'config', '--format', 'json'),
        cwd=entry['checkout'], capture_output=True, text=True, check=False,
    )
    require(res.returncode == 0, f'docker compose config failed: {res.stderr.strip()}')
    cfg = json.loads(res.stdout)
    services = cfg.get('services') or {}
    built = {}
    for svc in entry['required_services']:
        require(svc in services, f'Compose config missing required service: {svc}')
        image_ref = (services[svc] or {}).get('image') or f'{entry["project_name"]}-{svc}:latest'
        insp = subprocess.run(
            [entry['docker_bin'], 'image', 'inspect', '--format', '{{.Id}}', image_ref],
            cwd=entry['checkout'], capture_output=True, text=True, check=False,
        )
        require(insp.returncode == 0,
                f'failed to inspect built image {image_ref} for {svc}: {insp.stderr.strip()}')
        lines = [line.strip() for line in insp.stdout.splitlines() if line.strip()]
        require(len(lines) == 1, f'ambiguous or missing built image ID for {svc} ({image_ref})')
        built[svc] = lines[0]
    return built


def inspect_compose_live(entry):
    live = {}
    for svc in entry['required_services']:
        ps = subprocess.run(
            _compose_cmd(entry, 'ps', '-q', svc),
            cwd=entry['checkout'], capture_output=True, text=True, check=False,
        )
        require(ps.returncode == 0, f'docker compose ps failed for {svc}: {ps.stderr.strip()}')
        cids = [line.strip() for line in ps.stdout.splitlines() if line.strip()]
        require(len(cids) == 1,
                f'expected exactly 1 container for {svc}, found {len(cids)}')
        cid = cids[0]
        insp = subprocess.run(
            [entry['docker_bin'], 'inspect', cid],
            cwd=entry['checkout'], capture_output=True, text=True, check=False,
        )
        require(insp.returncode == 0, f'docker inspect failed for {svc} ({cid}): {insp.stderr.strip()}')
        arr = json.loads(insp.stdout)
        require(isinstance(arr, list) and len(arr) == 1, f'ambiguous inspect result for {cid}')
        info = arr[0]
        require(info.get('Id') == cid, f'container ID mismatch for {svc}')
        require((info.get('State') or {}).get('Running') is True,
                f'container for {svc} ({cid}) is not running')
        labels = (info.get('Config') or {}).get('Labels') or {}
        require(labels.get('com.docker.compose.project') == entry['project_name']
                and labels.get('com.docker.compose.service') == svc,
                f'container {cid} labels do not match {entry["project_name"]}/{svc}')
        img = info.get('Image')
        require(isinstance(img, str) and img.strip(), f'missing live image ID for {svc}')
        live[svc] = {'container_id': cid, 'running_image_id': img}
    return live


def _map_build_path(repo_rel, path_map):
    matches = [
        (prefix, target)
        for prefix, target in path_map.items()
        if repo_rel == prefix or repo_rel.startswith(prefix.rstrip('/') + '/')
    ]
    require(matches, f'no pre_restart_check path_map entry covers {repo_rel}')
    prefix, target = max(matches, key=lambda item: len(item[0]))
    if repo_rel == prefix:
        return target
    suffix = repo_rel[len(prefix.rstrip('/')):]
    return target.rstrip('/') + suffix


def run_pre_restart_checks(entry, deployed_rev, target_rev):
    checkout = entry['checkout']
    for svc, cfg in entry['pre_restart_check'].items():
        require(svc in entry['required_services'],
                f'pre_restart_check references unknown service: {svc}')
        paths = list(cfg['read_paths'])
        if cfg['build_paths']:
            if deployed_rev:
                cmd = ['diff', '--diff-filter=ACMRT', '--name-only', '-z',
                       deployed_rev, target_rev, '--', *cfg['build_paths']]
            else:
                cmd = ['ls-files', '-z', '--', *cfg['build_paths']]
            proc = subprocess.run(
                ['git', '-C', checkout, *cmd], capture_output=True, check=False,
            )
            require(proc.returncode == 0,
                    f'pre-restart input selection failed for {svc}: {proc.stderr.decode(errors="replace").strip()}')
            selected = [p.decode('utf-8') for p in proc.stdout.split(b'\0') if p]
            for repo_rel in selected:
                paths.append(_map_build_path(repo_rel, cfg['path_map']))
        if paths:
            script = (
                'for p in "$@"; do '
                '[ -r "$p" ] || { echo "Error: candidate cannot read $p as $(id -un)" >&2; exit 1; }; '
                'done'
            )
            res = subprocess.run(
                _compose_cmd(entry, 'run', '--rm', '--no-deps', '--entrypoint', cfg['entrypoint'],
                             svc, '-c', script, '_', *paths),
                cwd=checkout, capture_output=True, text=True, check=False,
            )
            require(res.returncode == 0,
                    f'stopping before restart of {svc}; pre-restart check failed: {res.stderr.strip()}')
        if cfg['command']:
            res = subprocess.run(
                _compose_cmd(entry, 'run', '--rm', '--no-deps', '--entrypoint',
                             cfg['command'][0], svc, *cfg['command'][1:]),
                cwd=checkout, capture_output=True, text=True, check=False,
            )
            require(res.returncode == 0,
                    f'stopping before restart of {svc}; pre-restart command failed: {res.stderr.strip()}')


def run_probes(entry):
    results = {}
    for svc in entry['required_services']:
        require(svc in entry['probes'], f'missing probe configuration for service: {svc}')
        argv = entry['probes'][svc]
        res = subprocess.run(argv, cwd=entry['checkout'], capture_output=True, text=True, check=False)
        require(res.returncode == 0,
                f'live probe failed for {svc} (exit {res.returncode}): {res.stderr.strip()}')
        results[svc] = [{'command': list(argv), 'exit_code': 0, 'checked_at': observed_at()}]
    return results


def _require_clean_checkout(checkout):
    status = git(checkout, 'status', '--porcelain')
    require(status == '', f'deployment checkout has uncommitted changes: {checkout}')


def _validate_receipt_shape(receipt, entry):
    return (
        isinstance(receipt, dict)
        and receipt.get('schema') == 1
        and receipt.get('host') == entry['host']
        and receipt.get('stack') == entry['stack']
        and Path(receipt.get('checkout', '')).resolve() == Path(entry['checkout']).resolve()
        and receipt.get('command') == entry['command']
        and receipt.get('project_name') == entry['project_name']
        and receipt.get('compose_file') == entry['compose_file']
        and isinstance(receipt.get('actual_source'), str)
        and SHA_RE.fullmatch(receipt['actual_source']) is not None
        and isinstance(receipt.get('services'), dict)
    )


def _receipt_matches_live(receipt, entry, expected_source, live):
    if not _validate_receipt_shape(receipt, entry):
        return False
    if receipt['actual_source'] != expected_source:
        return False
    services = receipt['services']
    for svc in entry['required_services']:
        rec = services.get(svc)
        if not isinstance(rec, dict):
            return False
        if rec.get('built_revision') != expected_source:
            return False
        if not rec.get('built_image_id') or rec.get('running_image_id') != rec.get('built_image_id'):
            return False
        if rec.get('container_id') != live[svc]['container_id']:
            return False
        if rec.get('running_image_id') != live[svc]['running_image_id']:
            return False
        probes = rec.get('probes')
        if not isinstance(probes, list) or not probes or any(
            not isinstance(p, dict) or p.get('exit_code') != 0 for p in probes
        ):
            return False
    return True


def _build_receipt(entry, approved_target, actual_source, built_images, live, probe_results):
    return {
        'schema': 1,
        'host': entry['host'],
        'stack': entry['stack'],
        'checkout': entry['checkout'],
        'project_name': entry['project_name'],
        'compose_file': entry['compose_file'],
        'command': entry['command'],
        'approved_target': approved_target,
        'actual_source': actual_source,
        'recorded_at': observed_at(),
        'services': {
            svc: {
                'built_revision': actual_source,
                'built_image_id': built_images[svc],
                'running_image_id': live[svc]['running_image_id'],
                'container_id': live[svc]['container_id'],
                'probes': probe_results[svc],
            }
            for svc in entry['required_services']
        },
    }


def verify_locked_state(entry, expected_receipt=None):
    """Acquire the registry and host/stack locks and validate authoritative receipt.json + live state."""
    with registry_lock(timeout_s=30.0):
        _validate_against_persisted_registry([entry])
    with host_lock(entry['host'], entry['stack'], timeout_s=30.0) as state_dir:
        intent_path = state_dir / 'intent.json'
        receipt_path = state_dir / 'receipt.json'
        require(not intent_path.exists(),
                f'interrupted deployment intent exists for {entry["host"]}/{entry["stack"]}; reconcile first')
        require(receipt_path.exists(),
                f'deployment receipt missing for {entry["host"]}/{entry["stack"]}')
        receipt, receipt_sha256 = read_private_json(receipt_path)
        if expected_receipt is not None:
            require(isinstance(expected_receipt, dict)
                    and isinstance(expected_receipt.get('path'), str)
                    and isinstance(expected_receipt.get('sha256'), str),
                    'expected receipt reference must carry path and sha256')
            require(Path(expected_receipt['path']).expanduser().resolve() == receipt_path.resolve(),
                    'receipt path does not match authoritative host/stack receipt')
            require(expected_receipt['sha256'] == receipt_sha256,
                    'receipt sha256 differs from authoritative host/stack receipt')
        require(_validate_receipt_shape(receipt, entry),
                f'receipt metadata mismatch for {entry["host"]}/{entry["stack"]}')
        actual_source = receipt['actual_source']
        live_head = git(entry['checkout'], 'rev-parse', 'HEAD')
        require(live_head == actual_source,
                f'checkout HEAD ({live_head}) differs from receipt actual_source ({actual_source})')
        if entry['compose_file']:
            live = inspect_compose_live(entry)
            require(_receipt_matches_live(receipt, entry, actual_source, live),
                    'live container or per-service receipt state drifted from deployed revision')
        else:
            for svc in entry['required_services']:
                rec = receipt['services'].get(svc)
                require(isinstance(rec, dict)
                        and rec.get('built_revision') == actual_source
                        and rec.get('built_image_id')
                        and rec.get('running_image_id') == rec.get('built_image_id')
                        and rec.get('container_id')
                        and isinstance(rec.get('probes'), list) and rec['probes']
                        and all(isinstance(p, dict) and p.get('exit_code') == 0 for p in rec['probes']),
                        f'receipt missing valid coverage for service {svc}')
        return {
            'receipt': receipt,
            'receipt_path': str(receipt_path),
            'receipt_sha256': receipt_sha256,
        }


def deploy(data, reconcile_only=False):
    for key in FORBIDDEN_DEPLOY_OVERRIDES:
        require(key not in data, f'per-call override is not permitted: {key}')
    checkout = data.get('checkout') or data.get('repo')
    # Resolve once before creating/acquiring registry_lock so unregistered or
    # non-Compose checkouts reject without creating state directories.
    entry = resolve_stack(
        checkout,
        host=data.get('host'),
        stack=data.get('stack'),
        config_path=data.get('config_path'),
        check_bins=True,
    )
    require(entry is not None, 'checkout is not registered for coordinated deploy')
    require(entry['compose_file'] is not None and entry['project_name'] is not None,
            'registered stack requires compose_file and project_name; '
            'generic non-Compose deploy adapter is outside this Compose pilot')
    for svc in entry['required_services']:
        require(svc in entry['probes'], f'registered Compose stack missing probe for {svc}')

    reconcile_flag = reconcile_only or (data.get('reconcile_only') is True)
    lock_timeout_s = data.get('lock_timeout_s', 30.0)
    target_arg = data.get('target_commit') or data.get('commit')
    approved_target = data.get('approved_target') or target_arg

    with registry_lock(timeout_s=lock_timeout_s):
        _validate_against_persisted_registry([entry])
        _record_registration(entry)

    with host_lock(entry['host'], entry['stack'], timeout_s=lock_timeout_s) as state_dir:
        _require_clean_checkout(entry['checkout'])
        live_head = git(entry['checkout'], 'rev-parse', 'HEAD')
        intent_path = state_dir / 'intent.json'
        receipt_path = state_dir / 'receipt.json'

        if intent_path.exists():
            intent, _ = read_private_json(intent_path)
            require(intent.get('host') == entry['host'] and intent.get('stack') == entry['stack']
                    and Path(intent.get('checkout', '')).resolve() == Path(entry['checkout']).resolve(),
                    'interrupted intent belongs to another host/stack/checkout')
            intent_source = intent.get('actual_source')
            require(isinstance(intent_source, str) and SHA_RE.fullmatch(intent_source),
                    'interrupted intent missing valid actual_source')
            if target_arg is not None:
                resolved_req = git(entry['checkout'], 'rev-parse', '--verify', target_arg + '^{commit}')
                require(resolved_req == intent_source,
                        'requested target differs from interrupted deployment intent')
            require(live_head == intent_source,
                    f'cannot recover interrupted intent: checkout HEAD {live_head} != intent {intent_source}')
            live = inspect_compose_live(entry)
            built_images = intent.get('built_images') or {}
            for svc in entry['required_services']:
                require(svc in built_images and live[svc]['running_image_id'] == built_images[svc],
                        f'live image mismatch during recovery for {svc}')
            probe_results = run_probes(entry)
            receipt_data = _build_receipt(
                entry,
                intent.get('approved_target') or intent_source,
                intent_source,
                built_images,
                live,
                probe_results,
            )
            _, receipt_sha = atomic_write_private_json(receipt_path, receipt_data)
            remove_private_file(intent_path)
            return {
                'status': 'recovered',
                'reused': True,
                'restarted_services': [],
                'host': entry['host'],
                'stack': entry['stack'],
                'checkout': entry['checkout'],
                'approved_target': receipt_data['approved_target'],
                'actual_source': intent_source,
                'receipt_path': str(receipt_path),
                'receipt_sha256': receipt_sha,
            }

        if reconcile_flag:
            require(receipt_path.exists(), 'nothing to reconcile: neither intent.json nor receipt.json exists')
            receipt, receipt_sha = read_private_json(receipt_path)
            live = inspect_compose_live(entry)
            require(_receipt_matches_live(receipt, entry, live_head, live),
                    'live state does not match receipt.json during reconcile')
            run_probes(entry)
            return {
                'status': 'reconciled',
                'reused': True,
                'restarted_services': [],
                'host': entry['host'],
                'stack': entry['stack'],
                'checkout': entry['checkout'],
                'approved_target': receipt['approved_target'],
                'actual_source': receipt['actual_source'],
                'receipt_path': str(receipt_path),
                'receipt_sha256': receipt_sha,
            }

        if data.get('sync_pull') is True:
            fetch_cmd = ['fetch']
            if data.get('remote'):
                require(isinstance(data['remote'], str) and data['remote'].strip(), 'invalid remote')
                fetch_cmd.append(data['remote'])
                if data.get('branch'):
                    require(isinstance(data['branch'], str) and data['branch'].strip(), 'invalid branch')
                    fetch_cmd.append(data['branch'])
            fetch_res = subprocess.run(['git', '-C', entry['checkout'], *fetch_cmd],
                                       capture_output=True, text=True, check=False)
            require(fetch_res.returncode == 0, f'git fetch failed: {fetch_res.stderr.strip()}')
            if target_arg is not None:
                chk = subprocess.run(
                    ['git', '-C', entry['checkout'], 'rev-parse', '--verify', target_arg + '^{commit}'],
                    capture_output=True, text=True, check=False,
                )
                require(chk.returncode == 0,
                        f'foreign or unknown target_commit {target_arg} in {entry["checkout"]}')
            pull_cmd = ['pull', '--ff-only'] + fetch_cmd[1:]
            res = subprocess.run(['git', '-C', entry['checkout'], *pull_cmd],
                                 capture_output=True, text=True, check=False)
            require(res.returncode == 0, f'git pull --ff-only failed: {res.stderr.strip()}')
            live_head = git(entry['checkout'], 'rev-parse', 'HEAD')

        if target_arg is not None:
            chk = subprocess.run(
                ['git', '-C', entry['checkout'], 'rev-parse', '--verify', target_arg + '^{commit}'],
                capture_output=True, text=True, check=False,
            )
            require(chk.returncode == 0,
                    f'foreign or unknown target_commit {target_arg} in {entry["checkout"]}')
            actual_source = chk.stdout.strip()
            if data.get('sync_pull') is True:
                require(live_head == actual_source,
                        f'pulled checkout HEAD ({live_head}) differs from expected commit ({actual_source})')
            elif live_head != actual_source:
                anc = subprocess.run(
                    ['git', '-C', entry['checkout'], 'merge-base', '--is-ancestor', live_head, actual_source],
                    capture_output=True, check=False,
                )
                require(anc.returncode == 0,
                        f'non-fast-forward target {actual_source} from checkout HEAD {live_head}')
                sym = subprocess.run(
                    ['git', '-C', entry['checkout'], 'symbolic-ref', '-q', 'HEAD'],
                    capture_output=True, text=True, check=False,
                )
                if sym.returncode == 0:
                    ff = subprocess.run(
                        ['git', '-C', entry['checkout'], 'merge', '--ff-only', actual_source],
                        capture_output=True, text=True, check=False,
                    )
                    require(ff.returncode == 0, f'fast-forward checkout failed: {ff.stderr.strip()}')
                else:
                    co = subprocess.run(
                        ['git', '-C', entry['checkout'], 'checkout', '--detach', actual_source],
                        capture_output=True, text=True, check=False,
                    )
                    require(co.returncode == 0, f'checkout failed: {co.stderr.strip()}')
                live_head = git(entry['checkout'], 'rev-parse', 'HEAD')
        else:
            actual_source = live_head

        approved_resolved = approved_target or actual_source
        if approved_resolved != actual_source:
            approved_resolved = git(entry['checkout'], 'rev-parse', '--verify', approved_resolved + '^{commit}')

        existing_receipt = None
        if receipt_path.exists():
            existing_receipt, existing_sha = read_private_json(receipt_path)
            try:
                live = inspect_compose_live(entry)
            except ValueError:
                live = None
            if live is not None and _receipt_matches_live(existing_receipt, entry, actual_source, live):
                run_probes(entry)
                return {
                    'status': 'verified',
                    'reused': True,
                    'restarted_services': [],
                    'host': entry['host'],
                    'stack': entry['stack'],
                    'checkout': entry['checkout'],
                    'approved_target': existing_receipt['approved_target'],
                    'actual_source': actual_source,
                    'receipt_path': str(receipt_path),
                    'receipt_sha256': existing_sha,
                    'services': existing_receipt['services'],
                }

        build_res = subprocess.run(
            _compose_cmd(entry, 'build', *entry['required_services']),
            cwd=entry['checkout'], capture_output=True, text=True, check=False,
        )
        require(build_res.returncode == 0, f'docker compose build failed: {build_res.stderr.strip()}')

        built_images = inspect_compose_built_images(entry)
        deployed_rev = existing_receipt['actual_source'] if (
            existing_receipt and _validate_receipt_shape(existing_receipt, entry)
        ) else None
        run_pre_restart_checks(entry, deployed_rev, actual_source)

        intent_data = {
            'schema': 1,
            'host': entry['host'],
            'stack': entry['stack'],
            'checkout': entry['checkout'],
            'project_name': entry['project_name'],
            'compose_file': entry['compose_file'],
            'command': entry['command'],
            'approved_target': approved_resolved,
            'actual_source': actual_source,
            'services': list(entry['required_services']),
            'built_images': built_images,
            'started_at': observed_at(),
        }
        atomic_write_private_json(intent_path, intent_data)

        up_res = subprocess.run(
            _compose_cmd(entry, 'up', '-d', '--no-build', '--pull', 'never',
                         '--force-recreate', *entry['required_services']),
            cwd=entry['checkout'], capture_output=True, text=True, check=False,
        )
        require(up_res.returncode == 0,
                f'docker compose up failed after intent recorded (live containers may be partially updated): '
                f'{up_res.stderr.strip()}')

        live = inspect_compose_live(entry)
        for svc in entry['required_services']:
            require(live[svc]['running_image_id'] == built_images[svc],
                    f'live container image {live[svc]["running_image_id"]} != built image '
                    f'{built_images[svc]} for {svc} after restart')

        probe_results = run_probes(entry)
        receipt_data = _build_receipt(
            entry,
            approved_resolved,
            actual_source,
            built_images,
            live,
            probe_results,
        )
        _, receipt_sha = atomic_write_private_json(receipt_path, receipt_data)
        remove_private_file(intent_path)
        return {
            'status': 'verified',
            'reused': False,
            'restarted_services': list(entry['required_services']),
            'host': entry['host'],
            'stack': entry['stack'],
            'checkout': entry['checkout'],
            'approved_target': approved_resolved,
            'actual_source': actual_source,
            'receipt_path': str(receipt_path),
            'receipt_sha256': receipt_sha,
            'services': receipt_data['services'],
        }


def main():
    require(len(sys.argv) >= 2, 'usage: deliver-deploy.py <lookup|deploy> [--reconcile-only]')
    command = sys.argv[1]
    flags = sys.argv[2:]
    unknown_flags = [f for f in flags if f != '--reconcile-only']
    require(not unknown_flags, 'unsupported CLI flags: ' + ', '.join(unknown_flags))
    raw = sys.stdin.read()
    data = json.loads(raw) if raw.strip() else {}
    require(isinstance(data, dict), 'stdin payload must be a JSON object')
    if command == 'lookup':
        require('--reconcile-only' not in flags, '--reconcile-only is only valid for deploy')
        result = lookup(data)
    elif command == 'deploy':
        result = deploy(data, reconcile_only='--reconcile-only' in flags)
    else:
        raise ValueError(f'unknown command: {command}')
    print(json.dumps(result))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, TypeError, tomllib.TOMLDecodeError,
            json.JSONDecodeError, subprocess.SubprocessError) as error:
        print(f'Error: {error}', file=sys.stderr)
        sys.exit(1)
