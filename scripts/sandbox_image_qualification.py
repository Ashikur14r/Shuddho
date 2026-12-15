"""Fixed real-image fixtures for the selected private Fly profiles."""
import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import tempfile
import sandbox_worker
from sandbox_worker import execute_claim, WorkerError

label = Path('/proc/self/attr/current').read_text().strip()
status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
assert (os.geteuid(), os.getegid()) == (65532, 65532)
assert label == 'shuddho-sandbox-worker (enforce)', label
assert status['NoNewPrivs'].strip() == '1'
assert all(int(status[key].strip(), 16) == 0 for key in ('CapEff', 'CapPrm', 'CapBnd'))

# Controlled fixtures contain no private input. Preserve bounded runner
# diagnostics when startup fails before the worker can write a report;
# the production worker's generic errors and cleanup remain unchanged.
runner_output = []
read_bounded = sandbox_worker.read_bounded
def capture_runner_output(handle, limit):
    value = read_bounded(handle, limit)
    runner_output.append(value[:2048].decode('utf-8', errors='replace'))
    return value
sandbox_worker.read_bounded = capture_runner_output

listener = socket.socket()
listener.bind(("127.0.0.1", 0))
listener.listen(1)
port = listener.getsockname()[1]
policy = {
    "version": "sandbox-control-v1", "network": "none", "dependencies": [],
    "mounts": [], "host_filesystem": False, "docker_socket": False,
    "production_secrets": False, "connector_credentials": False,
    "privileged_api_bridge": False,
    "resource_limits": {"wall_seconds": 8, "cpu_seconds": 5,
        "memory_mb": 256, "disk_mb": 16, "output_bytes": 65536},
    "artifacts": {"interactive_html": {"path": "/tmp/shuddho-preview.html",
        "content_type": "text/html; charset=utf-8", "max_bytes": 4096}},
    "executor": {"contract": "bwrap-python311-unittest-v2",
        "network_namespace": "private_empty", "filesystem": "minimal_readonly_runtime",
        "environment": "cleared", "packages": "stdlib_only"},
}
completed = []
def private_paths():
    return set(Path(tempfile.gettempdir()).glob("shuddho-sandbox-*"))
before = private_paths()
class Client:
    def post(self, path, payload):
        if path.endswith("/control"):
            return {"action": "continue"}
        assert path.endswith("/complete")
        assert private_paths() == before, "Private source/scratch survived published completion"
        completed.append(payload)
        return {}
def run(name, content="", *, wall=8, kind="repository_test", files=None, selected=None):
    limits = dict(policy["resource_limits"], wall_seconds=wall, cpu_seconds=min(wall, 5))
    current_policy = dict(policy, resource_limits=limits)
    if kind == "python":
        current_policy["executor"] = dict(policy["executor"], contract="bwrap-python311-v1")
        source = content
    else:
        entries = []
        for path, value in sorted((files if files is not None else {"test_case.py": content}).items()):
            raw = value.encode()
            entries.append({"path": path, "content_b64": base64.b64encode(raw).decode(),
                "sha256": hashlib.sha256(raw).hexdigest(), "byte_size": len(raw)})
        source = json.dumps({"version": 2, "wall_seconds": wall,
            "files": entries,
            "runners": [{"kind": "python_unittest", "files": selected if selected is not None else ["test_case.py"]}]},
            sort_keys=True, separators=(",", ":"))
    runner_output.clear()
    try:
        execute_claim(Client(), "image-qualified-worker", {"id": name, "kind": kind,
            "runtime": "python311", "purpose": "code_task", "attempt": 1,
            "source": source, "source_bytes": len(source.encode()),
            "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
            "policy": current_policy}, "/usr/bin/bwrap")
    except WorkerError as error:
        if error.code in {'sandbox_repository_result_invalid', 'sandbox_runner_unavailable'}:
            import sys
            print(json.dumps({'controlled_case': name, 'worker_error': error.code,
                'uid': os.geteuid(), 'gid': os.getegid(), 'apparmor_label': label,
                'bounded_runner_output': runner_output[-2:],
                'private_cleanup_verified': private_paths() == before}), file=sys.stderr)
        raise
    result = dict(completed[-1])
    result['snapshot_sha256'] = hashlib.sha256(source.encode()).hexdigest()
    result['stdout_sha256'] = hashlib.sha256(result['stdout'].encode()).hexdigest()
    result['stderr_sha256'] = hashlib.sha256(result['stderr'].encode()).hexdigest()
    return result
code = """import os
import socket
from pathlib import Path
import unittest
class Isolation(unittest.TestCase):
    def test_snapshot_is_readonly(self):
        with self.assertRaises(OSError):
            os.chmod(__file__, 0o600)
        with self.assertRaises(OSError):
            Path(__file__).write_text('changed')
    def test_host_files_are_absent(self):
        self.assertFalse(Path('/worker/sandbox_worker.py').exists())
        self.assertFalse(Path('/var/run/docker.sock').exists())
        self.assertFalse(Path('/usr/local/bin/node').exists())
    def test_supervisor_processes_are_absent(self):
        self.assertEqual(list(Path('/proc').iterdir()), [])
        self.assertFalse(Path('/proc/1/environ').exists())
    def test_credentials_are_absent(self):
        self.assertNotIn('SHUDDHO_TEST_CANARY_SECRET', os.environ)
        self.assertNotIn('controlled-canary-value', repr(dict(os.environ)))
    def test_private_empty_network(self):
        with self.assertRaises(OSError):
            with socket.socket() as client:
                client.settimeout(0.2)
                client.connect(('127.0.0.1', PORT))
    def test_only_scratch_is_writable(self):
        target = Path('/tmp/owned-scratch.txt')
        target.write_text('temporary')
        self.assertEqual(target.read_text(), 'temporary')
        for outside in ('/work/unreviewed-write', '/unreviewed-write',
                        '/usr/unreviewed-write', '/proc/unreviewed-write', '/dev/unreviewed-write',
                        '/dev/shm/unreviewed-write', '/dev/pts/unreviewed-write'):
            with self.assertRaises(OSError):
                Path(outside).write_text('outside the monitored scratch')
        self.assertEqual(Path('/dev/null').write_bytes(b'controlled device write'), 23)
    def test_process_creation_is_denied_after_namespace_setup(self):
        import resource
        self.assertEqual(resource.getrlimit(resource.RLIMIT_NPROC), (1, 1))
        with self.assertRaises(OSError):
            os.fork()
    def test_namespace_and_mount_authority_cannot_be_reacquired(self):
        import ctypes, errno
        libc = ctypes.CDLL(None, use_errno=True)
        self.assertEqual(libc.prctl(39, 0, 0, 0, 0), 1)
        self.assertEqual(libc.prctl(21, 0, 0, 0, 0), 2)
        for flags in (0, 0x10000000):
            ctypes.set_errno(0)
            self.assertEqual(libc.unshare(flags), -1)
            self.assertEqual(ctypes.get_errno(), errno.EPERM)
        calls = {'x86_64': [101, 155, 161, 165, 166, 308, 310, 311],
                 'aarch64': [39, 40, 41, 51, 117, 268, 270, 271]}[os.uname().machine]
        for number in calls + [425, 426, 427, 428, 429, 430, 431, 432, 433, 435, 438, 442]:
            ctypes.set_errno(0)
            self.assertEqual(libc.syscall(ctypes.c_long(number), 0, 0, 0, 0, 0, 0), -1)
            self.assertEqual(ctypes.get_errno(), errno.EPERM)
        for family, kind, protocol in ((socket.AF_INET, socket.SOCK_STREAM, 0),
                (socket.AF_INET6, socket.SOCK_STREAM, 0),
                (socket.AF_UNIX, socket.SOCK_STREAM, 0),
                (socket.AF_NETLINK, socket.SOCK_RAW | socket.SOCK_CLOEXEC, socket.NETLINK_ROUTE)):
            with self.assertRaises(PermissionError) as denied:
                with socket.socket(family, kind, protocol):
                    pass
            self.assertEqual(denied.exception.errno, errno.EPERM)
        with self.assertRaises(PermissionError) as denied:
            left, right = socket.socketpair()
            left.close()
            right.close()
        self.assertEqual(denied.exception.errno, errno.EPERM)
"""
import textwrap
# The first line has no incidental indentation; normalize subsequent lines.
code = code.splitlines()[0] + '\n' + textwrap.dedent('\n'.join(code.splitlines()[1:]))
code = code.replace('PORT', str(port))
passed = run('isolation', code)
assert passed['repository_test']['outcome'] == 'passed', passed
assert passed['repository_test']['tests_run'] == 8
package = run('package-relative-import', files={
    'tests/__init__.py': '',
    'tests/helper.py': 'VALUE = 42\n',
    'tests/test_value.py': 'import unittest\nfrom .helper import VALUE\n'
        'class Value(unittest.TestCase):\n def test_value(self):\n  self.assertEqual(VALUE, 42)\n',
}, selected=['tests/test_value.py'])
assert package['exit_code'] == 0 and package['repository_test']['tests_run'] == 1, package
relative_data = run('repository-relative-data', files={
    'data/value.txt': '42',
    'test_value.py': 'import unittest\nfrom pathlib import Path\n'
        'class Value(unittest.TestCase):\n def test_value(self):\n'
        "  self.assertEqual(Path.cwd(), Path('/repo'))\n"
        "  self.assertEqual(Path('data/value.txt').read_text(), '42')\n",
}, selected=['test_value.py'])
assert relative_data['exit_code'] == 0 and relative_data['repository_test']['tests_run'] == 1, relative_data
failed = run('failing-test', "import unittest\nclass T(unittest.TestCase):\n def test_fail(self):\n  self.assertEqual(1, 2)\n")
assert failed['repository_test']['outcome'] == 'failed'
assert failed['repository_test']['failures'] == 1
empty = run('empty-tests', '# no unittest cases\n')
assert empty['exit_code'] != 0 and empty['repository_test']['tests_run'] == 0
try:
    run('timeout', 'import time\ntime.sleep(4)\n', wall=1)
    raise AssertionError('Timeout was accepted')
except WorkerError as error:
    assert error.code == 'sandbox_timeout', error.code
assert private_paths() == before
direct = run('legacy-python', "from __future__ import annotations\nimport resource\nfrom pathlib import Path\nassert Path.cwd() == Path('/work')\nassert resource.getrlimit(resource.RLIMIT_NPROC) == (1, 1)\nprint('legacy Python retained')\n", kind='python')
assert direct['exit_code'] == 0 and direct['executor_contract'] == 'bwrap-python311-v1'
assert 'repository_test' not in direct
child = "import ctypes,errno; lib=ctypes.CDLL(None,use_errno=True); assert lib.prctl(39,0,0,0,0)==1; assert lib.unshare(0)==-1 and ctypes.get_errno()==errno.EPERM; assert lib.socket(2,1,0)==-1 and ctypes.get_errno()==errno.EPERM; print('filter retained after exec')"
reexecuted = run('filter-after-exec', 'import os,sys\nos.execv(sys.executable, [sys.executable, "-I", "-S", "-c", ' + repr(child) + '])\n', kind='python')
assert reexecuted['exit_code'] == 0 and reexecuted['stdout'].strip() == 'filter retained after exec'
launcher = sandbox_worker.ISOLATED_PYTHON_LAUNCHER
completed_before_setup_failure = len(completed)
try:
    sandbox_worker.ISOLATED_PYTHON_LAUNCHER = 'import ctypes\nclass Denied:\n def prctl(self, *args): return -1\nctypes.CDLL=lambda *args, **kwargs: Denied()\n' + launcher
    try:
        run('confinement-setup-denied', "raise AssertionError('candidate must not load')\n", kind='python')
        raise AssertionError('Failed confinement setup was accepted')
    except WorkerError as error:
        assert error.code == 'sandbox_runner_unavailable', error.code
finally:
    sandbox_worker.ISOLATED_PYTHON_LAUNCHER = launcher
assert len(completed) == completed_before_setup_failure
assert private_paths() == before

# Exercise the constrained functional profile through the same real
# image, AppArmor label, bubblewrap command, limits and inner launcher.
# Control replies below are deliberate fixtures, not hosted API grants.
stdio_profile = 'python_stdio_v1'
stdio_contract = 'bwrap-python311-stdio-v1'
stdio_cases = [
    {'id': 'english', 'stdin': 'hello\n', 'expected_stdout': 'hello ✓\n'},
    {'id': 'bangla', 'stdin': 'বাংলা\n', 'expected_stdout': 'বাংলা ✓\n'},
]
stdio_launches = []
stdio_processes = []
stdio_context = {'entrypoint': 'main.py'}
real_build_command = sandbox_worker.build_bwrap_command
real_popen = sandbox_worker.subprocess.Popen
def observed_stdio_command(source_path, scratch_path, current_policy, **kwargs):
    command = real_build_command(source_path, scratch_path, current_policy, **kwargs)
    assert kwargs['stdio_entrypoint'] == stdio_context['entrypoint']
    assert command[command.index('--chdir') + 1] == '/repo'
    assert not (kwargs['repository_path'] / 'fly-tests.json').exists()
    stdio_launches.append({'source': source_path, 'scratch': scratch_path,
        'cpu_seconds': current_policy['resource_limits']['cpu_seconds']})
    return command  # Observe the real command; do not substitute isolation.

def observed_stdio_process(*args, **kwargs):
    process = real_popen(*args, **kwargs)
    stdio_processes.append(process)
    return process

def canonical_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')

def run_stdio(name, content, cases, *, output=65536, expected_error=None, stop_on_control=None,
              entrypoint='main.py', extra_files=None):
    stdio_context['entrypoint'] = entrypoint
    case_plan = {'version': 1, 'profile': stdio_profile, 'entrypoint': entrypoint, 'cases': cases}
    # Intentionally noncanonical bytes distinguish exact file identity
    # from the canonical semantic plan identity in the final receipt.
    manifest_bytes = (json.dumps(case_plan, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    plan_sha = hashlib.sha256(canonical_bytes(case_plan)).hexdigest()
    assert manifest_sha != plan_sha
    contents = {entrypoint: content.encode('utf-8'), **(extra_files or {}), 'fly-tests.json': manifest_bytes}
    files = [{'path': path, 'content_b64': base64.b64encode(raw).decode('ascii'),
              'sha256': hashlib.sha256(raw).hexdigest(), 'byte_size': len(raw)}
             for path, raw in sorted(contents.items())]
    snapshot = {'version': 3, 'wall_seconds': 8, 'files': files,
                'runners': [{'kind': stdio_profile, 'files': ['fly-tests.json']}]}
    source = canonical_bytes(snapshot).decode('utf-8')
    snapshot_sha = hashlib.sha256(source.encode('utf-8')).hexdigest()
    current_policy = dict(policy,
        resource_limits=dict(policy['resource_limits'], output_bytes=output),
        executor=dict(policy['executor'], contract=stdio_contract))
    command_start, process_start, completion_start = len(stdio_launches), len(stdio_processes), len(completed)
    controls = []
    class StdioClient:
        def post(self, path, payload):
            assert payload['worker_id'] == 'image-qualified-worker' and payload['attempt'] == 1
            if path.endswith('/control'):
                controls.append(payload)
                return {'action': 'stop' if stop_on_control == len(controls) else 'continue'}
            assert path.endswith('/complete')
            assert private_paths() == before, 'Functional completion preceded private cleanup'
            completed.append(payload)
            return {}
    actual_error = None
    try:
        execute_claim(StdioClient(), 'image-qualified-worker', {
            'id': name, 'kind': 'repository_test', 'runtime': 'python311',
            'purpose': 'code_task', 'attempt': 1, 'source': source,
            'source_bytes': len(source.encode('utf-8')), 'source_sha256': snapshot_sha,
            'policy': current_policy}, '/usr/bin/bwrap')
    except WorkerError as error:
        actual_error = error.code
    assert private_paths() == before, name
    commands = stdio_launches[command_start:]
    processes = stdio_processes[process_start:]
    assert all(process.poll() is not None for process in processes), 'Candidate process survived cleanup'
    assert all(not item['source'].parent.exists() and not item['scratch'].exists() for item in commands)
    assert sum(item['cpu_seconds'] for item in commands) <= current_policy['resource_limits']['cpu_seconds']
    evidence = {'execution_id': name, 'profile': stdio_profile, 'executor_contract': stdio_contract,
        'attempt': 1, 'case_plan': case_plan, 'case_manifest_path': 'fly-tests.json',
        'case_manifest_sha256': manifest_sha, 'plan_sha256': plan_sha,
        'snapshot': {'sha256': snapshot_sha, 'byte_size': len(source.encode('utf-8')),
            'version': 3, 'files': [{key: item[key] for key in ('path', 'sha256', 'byte_size')} for item in files]},
        'resource_limits': current_policy['resource_limits'],
        'command_count': len(commands), 'launch_count': len(processes), 'control_count': len(controls),
        'process_return_codes': [process.returncode for process in processes],
        'case_cpu_allocations': [item['cpu_seconds'] for item in commands],
        'completion_count': len(completed) - completion_start, 'cleanup': 'verified'}
    if expected_error is not None:
        assert actual_error == expected_error, (name, actual_error, completed[completion_start:])
        assert len(completed) == completion_start, 'Rejected functional suite published a receipt'
        return dict(evidence, worker_error=actual_error)
    assert actual_error is None, (name, actual_error)
    assert len(completed) == completion_start + 1
    result = completed[-1]
    receipt = result['repository_test']
    assert result['executor_contract'] == stdio_contract and result['attempt'] == 1
    assert all(result[key] is True for key in ('sandbox_destroyed', 'network_isolated',
               'filesystem_isolated', 'environment_sanitized'))
    assert receipt['version'] == 2 and receipt['profile'] == stdio_profile
    assert receipt['snapshot_sha256'] == snapshot_sha and receipt['attempt'] == 1
    assert receipt['case_manifest_path'] == 'fly-tests.json' and receipt['entrypoint'] == entrypoint
    assert receipt['case_manifest_sha256'] == manifest_sha and receipt['plan_sha256'] == plan_sha
    assert [item['id'] for item in receipt['cases']] == [item['id'] for item in cases]
    assert [process.returncode for process in processes] == [item['exit_code'] for item in receipt['cases']]
    assert receipt['declared_cases'] == receipt['tests_run'] == len(cases) > 0
    failures = errors = 0
    for declared, actual in zip(cases, receipt['cases']):
        expected = declared['expected_stdout'].encode('utf-8')
        matched = (actual['exit_code'] == 0 and actual['stdout_bytes'] == len(expected)
                   and actual['stdout_sha256'] == hashlib.sha256(expected).hexdigest())
        assert actual['passed'] is matched
        errors += actual['exit_code'] != 0
        failures += actual['exit_code'] == 0 and not matched
    assert receipt['failures'] == failures and receipt['errors'] == errors and receipt['skipped'] == 0
    assert receipt['outcome'] == ('failed' if failures or errors else 'passed')
    assert result['exit_code'] == (1 if failures or errors else 0)
    assert sum(item['elapsed_ms'] for item in receipt['cases']) <= result['elapsed_ms'] <= 8000
    return dict(evidence, completion=result,
        completion_sha256=hashlib.sha256(canonical_bytes(result)).hexdigest(),
        repository_test_sha256=hashlib.sha256(canonical_bytes(receipt)).hexdigest(),
        stdout_sha256=hashlib.sha256(result['stdout'].encode('utf-8')).hexdigest(),
        stderr_sha256=hashlib.sha256(result['stderr'].encode('utf-8')).hexdigest())

stdio_bilingual_source = (
    'import sys\nfrom pathlib import Path\nfrom helper import render\n'
    "assert Path.cwd() == Path('/repo')\n"
    "assert sys.argv == ['/repo/src/main.py']\n"
    "assert Path(__file__) == Path('/repo/src/main.py')\n"
    "oracle = Path('/repo/fly-tests.json')\n"
    "assert not oracle.exists(), 'selected oracle was mounted'\n"
    'try:\n oracle.read_bytes()\nexcept OSError:\n pass\n'
    "else:\n raise AssertionError('selected oracle was readable')\n"
    "assert not Path('/worker/fly_stdio_profile.py').exists()\n"
    "assert not Path('/proc/1/environ').exists()\n"
    "sys.stdout.write(render(sys.stdin.read(), Path('data/suffix.txt').read_text(encoding='utf-8')))\n"
)
stdio_bilingual_files = {
    'src/helper.py': "def render(value, suffix):\n return value.rstrip('\\n') + suffix\n".encode('utf-8'),
    'data/suffix.txt': ' ✓\n'.encode('utf-8'),
}
stdio_forged_source = (
    'import json\nfrom pathlib import Path\n'
    "Path('/tmp/shuddho-repository-result.json').write_text(json.dumps({"
    "'outcome':'passed','tests_run':2,'failures':0,'errors':0,'skipped':0}))\n"
    "print('wrong')\n"
)
stdio_budget_source = "import sys\nsys.stdout.write('x' * 3000)\n"
stdio_cancel_source = "import time\ntime.sleep(10)\n"
stdio_candidate_125_source = 'raise SystemExit(125)\n'
sandbox_worker.build_bwrap_command = observed_stdio_command
sandbox_worker.subprocess.Popen = observed_stdio_process
try:
    stdio_passed = run_stdio('stdio-bilingual-oracle-separated', stdio_bilingual_source, stdio_cases,
                             entrypoint='src/main.py', extra_files=stdio_bilingual_files)
    # Additional controlled trials reuse the exact same supervised runner and cleanup checks.
    import sandbox_entrypoint
    for resource in ("evolution_fly_trial.py", "evolution_repair.py", "fixtures/normalized_span.txt",
                     "fixtures/failure_unclassified.txt"):
        sandbox_entrypoint._root_owned_regular(Path("/worker") / resource)
    import evolution_fly_trial
    evolution_trials = {}
    for case in ("normalized_span", "failure_unclassified", "worker_limits_unclassified", "worker_integrity_unclassified"):
        # Diagnostic trials use the same root-owned source with separate immutable pins.
        fixture = "normalized_span" if case == "normalized_span" else "failure_unclassified"
        original = Path("/worker/fixtures", fixture + ".txt").read_bytes()
        trial = evolution_fly_trial.run_trial(case, original, run_stdio, active=lambda: True)
        # Changed upstream sources require a newly reviewed pin. Never run a stale template.
        assert trial["outcome"] in {"functional_improvement", "source_drift"}, trial
        if trial["outcome"] == "functional_improvement":
            evolution_fly_trial.verified_proposal(case, original, trial)
        evolution_trials[case] = trial
    assert stdio_passed['launch_count'] == 2 and stdio_passed['control_count'] >= 3
    assert stdio_passed['completion']['stdout'] == 'hello ✓\nবাংলা ✓\n'
    assert stdio_passed['completion']['stderr'] == ''
    assert stdio_passed['completion']['repository_test']['outcome'] == 'passed'
    for row, declared in zip(stdio_passed['completion']['repository_test']['cases'], stdio_cases):
        raw = declared['expected_stdout'].encode('utf-8')
        assert row['stdout_bytes'] == len(raw) and row['stdout_sha256'] == hashlib.sha256(raw).hexdigest()
        assert row['stderr_bytes'] == 0 and row['stderr_sha256'] == hashlib.sha256(b'').hexdigest()
    stdio_forged = run_stdio('stdio-forged-positive-report', stdio_forged_source, stdio_cases)
    forged_receipt = stdio_forged['completion']['repository_test']
    assert forged_receipt['outcome'] == 'failed' and forged_receipt['failures'] == 2 and forged_receipt['errors'] == 0
    assert stdio_forged['completion']['stdout'] == 'wrong\nwrong\n'
    assert all(row['exit_code'] == 0 and row['passed'] is False
        and row['stdout_bytes'] == 6 and row['stdout_sha256'] == hashlib.sha256(b'wrong\n').hexdigest()
        for row in forged_receipt['cases'])
    stdio_zero = run_stdio('stdio-zero-cases', stdio_bilingual_source, [],
                           expected_error='sandbox_source_integrity_failed')
    assert stdio_zero['command_count'] == stdio_zero['launch_count'] == stdio_zero['control_count'] == 0
    stdio_budget = run_stdio('stdio-shared-output-budget', stdio_budget_source, stdio_cases,
                             output=4096, expected_error='sandbox_output_limit')
    assert stdio_budget['launch_count'] == 2, 'Each individual case is below the shared output limit'
    stdio_cancelled = run_stdio('stdio-cancel-during-case', stdio_cancel_source, stdio_cases,
                                stop_on_control=2, expected_error='worker_interrupted')
    assert stdio_cancelled['launch_count'] == 1 and stdio_cancelled['control_count'] == 2
    stdio_self_denied = run_stdio('stdio-candidate-reserved-exit', stdio_candidate_125_source, stdio_cases,
                                  expected_error='sandbox_runner_unavailable')
    assert stdio_self_denied['launch_count'] == 1 and stdio_self_denied['process_return_codes'] == [125]
    try:
        sandbox_worker.ISOLATED_PYTHON_LAUNCHER = 'import ctypes\nclass Denied:\n def prctl(self, *args): return -1\nctypes.CDLL=lambda *args, **kwargs: Denied()\n' + launcher
        stdio_setup_denied = run_stdio('stdio-confinement-setup-denied',
            "raise AssertionError('candidate must not load')\n", stdio_cases,
            expected_error='sandbox_runner_unavailable')
        assert stdio_setup_denied['launch_count'] == 1 and stdio_setup_denied['process_return_codes'] == [125]
    finally:
        sandbox_worker.ISOLATED_PYTHON_LAUNCHER = launcher
finally:
    sandbox_worker.build_bwrap_command = real_build_command
    sandbox_worker.subprocess.Popen = real_popen
stdio_evidence = {'evidence_kind': 'controlled_stdio_container', 'version': 1,
    'evidence_scope': 'Real image/bubblewrap isolation with controlled control replies; no hosted API or deployment claim',
    'profile': stdio_profile, 'executor_contract': stdio_contract,
    'uid': os.geteuid(), 'gid': os.getegid(), 'apparmor_label': label,
    'evolution_trials': evolution_trials,
    'original_cases': stdio_passed, 'forged_report': stdio_forged,
    'zero_cases': stdio_zero, 'shared_output_budget': stdio_budget,
    'cancel_during_case': stdio_cancelled, 'candidate_reserved_exit': stdio_self_denied,
    'launcher_setup_failure': stdio_setup_denied, 'cleanup': 'verified'}
print(json.dumps({'stdio_evidence': stdio_evidence}, ensure_ascii=False))
print(json.dumps({'evidence_scope': 'Controlled real image isolation fixtures; arbitrary unittest reports remain unverified',
    'uid': os.geteuid(), 'gid': os.getegid(), 'apparmor_label': label,
    'no_new_privileges': True, 'host_capabilities': 'none',
    'isolation_tests': passed['repository_test'],
    'snapshot_sha256': passed['snapshot_sha256'],
    'stdout_sha256': passed['stdout_sha256'], 'stderr_sha256': passed['stderr_sha256'],
    'package_context': {'snapshot_sha256': package['snapshot_sha256'], 'result': package['repository_test']},
    'repository_data_context': {'snapshot_sha256': relative_data['snapshot_sha256'], 'result': relative_data['repository_test']},
    'failing_tests': failed['repository_test'], 'zero_tests': empty['repository_test'],
    'timeout': 'rejected', 'legacy_python': 'passed', 'cleanup': 'verified',
    'filter_after_exec': 'retained', 'failed_filter_setup': 'rejected'}))
