#!/usr/bin/env python3
"""One owned foreground child: clean release first, identity-checked signal only as a fallback."""
import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
POLL_S = 0.02
REFUSAL_WAIT_S = 10.0
# A process-table or boot read that fails at any boundary is a refusal, never a crash.
READ_FAILURES = (ValueError, OSError, KeyError, subprocess.SubprocessError)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def boot_id():
    if sys.platform == 'linux':
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    if sys.platform == 'darwin':
        text = subprocess.check_output(['sysctl', '-n', 'kern.boottime'], text=True,
                                       env={**os.environ, 'LC_ALL': 'C'})
        body = text.split('}')[0].split('{')[-1]
        fields = dict(part.strip().split(' = ') for part in body.split(','))
        return 'darwin-' + fields['sec'].strip() + '-' + fields['usec'].strip()
    raise ValueError('unsupported platform for process identity: ' + sys.platform)


def read_process(pid):
    """One snapshot of a live process from the lowest identity boundary this OS offers."""
    if sys.platform == 'linux':
        try:
            stat = Path(f'/proc/{pid}/stat').read_text()
            status = Path(f'/proc/{pid}/status').read_text().splitlines()
            args = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        except OSError as error:
            raise ValueError('the process left the process table: ' + str(error)) from None
        fields = stat[stat.rindex(')') + 2:].split()
        uid = next((line.split()[1:] for line in status if line.startswith('Uid:')), None)
        require(uid is not None and len(uid) >= 2, 'the process has no readable UID')
        return {'pid': pid, 'boot_id': boot_id(), 'state': fields[0], 'start_id': fields[19],
                'uid': int(uid[0]), 'ruid': int(uid[1]),
                'args': [arg.decode(errors='replace') for arg in args if arg]}
    if sys.platform == 'darwin':
        try:
            text = subprocess.check_output(
                ['ps', '-p', str(pid), '-o', 'pid=,ppid=,pgid=,ruid=,uid=,stat=,lstart=,args='],
                text=True, env={**os.environ, 'LC_ALL': 'C'})
        except subprocess.CalledProcessError:
            raise ValueError('the process left the process table') from None
        fields = text.strip().split(None, 11)
        require(len(fields) == 12, 'macOS inspection needs pid, owner, start and command line')
        # ps exposes one command string, so the marker is matched as a token of it.
        return {'pid': pid, 'boot_id': boot_id(), 'state': fields[5],
                'start_id': ' '.join(fields[6:11]), 'uid': int(fields[4]), 'ruid': int(fields[3]),
                'args': fields[11].split()}
    raise ValueError('unsupported platform for process identity: ' + sys.platform)


def verify_identity(pid, baseline):
    try:
        live = read_process(pid)
    except READ_FAILURES as error:
        return {'verified': False, 'action': 'refused', 'reason': str(error)}
    marker = baseline['marker']
    checks = {
        'boot': live['boot_id'] == baseline['boot_id'],
        'uid': live['uid'] == os.getuid() == baseline['uid'],
        'ruid': live['ruid'] == os.getuid() == baseline['ruid'],
        'start': live['start_id'] == baseline['start_id'],
        'state': live['state'][:1] not in ('Z', ''),
        'marker': any(arg == marker or arg == '--qa-marker=' + marker for arg in live['args']),
    }
    failed = sorted(name for name, ok in checks.items() if not ok)
    return {'verified': not failed, 'action': 'refused' if failed else 'verified',
            'checks': checks, 'pid': pid,
            'reason': '' if not failed else 'identity mismatch: ' + ', '.join(failed)}


def run_owned_foreground(command, marker, timeout_s, release_file=None, env=None, cwd=None,
                         graceful_s=5.0):
    """Run one foreground child; release it cleanly, and signal only while its identity holds."""
    require(timeout_s > 0, 'the owned-child timeout must be positive')
    require(not release_file or Path(release_file).is_absolute(), 'release file must be absolute')
    owned = [*command, '--qa-marker=' + marker]
    started = time.monotonic()
    deadline = started + timeout_s
    proc = subprocess.Popen(owned, stdin=subprocess.PIPE if release_file else subprocess.DEVNULL,
                            env=env, cwd=cwd)
    try:
        baseline = read_process(proc.pid)
    except READ_FAILURES:
        # A quick child can exit before the first inspection; a native read can also fail.
        # Without a start identity this wrapper never signals: wait and report what it saw.
        baseline = None
    if baseline is not None:
        baseline['marker'] = marker
    if release_file:
        while proc.poll() is None and time.monotonic() < deadline \
                and not Path(release_file).exists():
            time.sleep(POLL_S)
        try:
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass
    signaled = verdict = None
    refused = baseline is None
    while proc.poll() is None:
        now = time.monotonic()
        if now < deadline:
            time.sleep(min(POLL_S, deadline - now))
            continue
        if refused or signaled == 'SIGKILL' \
                or (verdict is not None and not verdict['verified']):
            break
        verdict = verify_identity(proc.pid, baseline)
        if not verdict['verified']:
            # Never signal an unverified child; give the real one a bounded window to exit.
            deadline = now + REFUSAL_WAIT_S
            continue
        name = 'SIGTERM' if signaled is None else 'SIGKILL'
        os.kill(proc.pid, getattr(signal, name))
        signaled = name
        deadline = now + min(graceful_s, max(timeout_s, 0.05))
    returncode = proc.poll()
    if signaled:
        action, verified = 'signaled', verdict['verified'] is True
    elif verdict is not None and not verdict['verified']:
        action, verified = 'refused', False
    elif returncode is not None:
        action, verified = 'released', None
    else:
        action, verified = 'refused', False
    reason = (verdict or {}).get('reason') or ''
    if refused and not reason:
        reason = 'start identity was not observed'
    return {'action': action, 'pid': proc.pid, 'argv': owned, 'marker': marker,
            'returncode': returncode, 'reaped': returncode is not None,
            'timed_out': signaled is not None or action == 'refused',
            'signal_sent': signaled is not None, 'signal': signaled,
            'identity_verified': verified,
            'identity': (verdict or {}).get('checks'), 'reason': reason,
            'elapsed_s': round(time.monotonic() - started, 3)}


def main(argv):
    command = argv[0] if argv else ''
    if command == 'boot-id':
        print(json.dumps({'boot_id': boot_id()}))
        return
    if command == 'inspect':
        parser = argparse.ArgumentParser(prog='deliver-qa-process.py inspect')
        parser.add_argument('--pid', type=int, required=True)
        print(json.dumps(read_process(parser.parse_args(argv[1:]).pid)))
        return
    if command == 'run':
        parser = argparse.ArgumentParser(prog='deliver-qa-process.py run')
        parser.add_argument('--marker', required=True)
        parser.add_argument('--timeout-s', type=float, required=True)
        parser.add_argument('--graceful-s', type=float, default=5.0)
        parser.add_argument('--release-file')
        parser.add_argument('--cwd')
        parser.add_argument('rest', nargs=argparse.REMAINDER)
        args = parser.parse_args(argv[1:])
        line = args.rest[1:] if args.rest[:1] == ['--'] else args.rest
        require(line, 'the owned child command is required after --')
        print(json.dumps(run_owned_foreground(line, args.marker, args.timeout_s,
                                              args.release_file, cwd=args.cwd,
                                              graceful_s=args.graceful_s)))
        return
    raise ValueError('unsupported operation: ' + command)


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(f'Error: {error}', file=sys.stderr)
        sys.exit(1)
