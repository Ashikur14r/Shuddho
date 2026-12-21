"""Exact policy identity and fail-closed image entry; no host policy mutations."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

from scripts import sandbox_apparmor as policy
from scripts import sandbox_entrypoint as entry


POLICY_DIR = Path(__file__).resolve().parents[1] / "infra"


@pytest.fixture
def receipt():
    return {
        "version": policy.CONTRACT,
        "sources": policy.source_hashes(POLICY_DIR),
        "profiles": {name: {
            "binary_sha256": hashlib.sha256(name.encode()).hexdigest(),
            "kernel_raw_sha256": hashlib.sha256(name.encode()).hexdigest(),
            "mode": "enforce",
        } for name in policy.PROFILES},
        "apparmor_enabled": True,
        "global_mode": "enforce",
        "observed_at": time.time(),
    }


@pytest.fixture
def kernel_tree(tmp_path, receipt, monkeypatch):
    root = tmp_path / "apparmor"
    for index, (name, record) in enumerate(receipt["profiles"].items()):
        target = root / "policy" / "profiles" / f"{name}.{index}"
        target.mkdir(parents=True)
        (target / "name").write_text(name + "\n")
        (target / "mode").write_text("enforce\n")
        (target / "raw_sha256").write_text(record["binary_sha256"] + "\n")
    parameters = tmp_path / "parameters"
    parameters.mkdir()
    (parameters / "enabled").write_text("Y\n")
    (parameters / "mode").write_text("enforce\n")
    monkeypatch.setattr(policy, "APPARMOR_PARAMETERS", parameters)
    return root


def test_readback_requires_actual_enforced_kernel_bytes(kernel_tree, receipt):
    actual = policy.verify_kernel_policy(kernel_tree, receipt)
    assert actual["profiles"] == receipt["profiles"]


@pytest.mark.parametrize("corruption", ["missing", "complain", "wrong_hash", "no_hash"])
def test_kernel_readback_rejects_missing_or_different_policy(kernel_tree, receipt, corruption):
    folder = next((kernel_tree / "policy" / "profiles").iterdir())
    if corruption == "missing":
        shutil.rmtree(folder)
    elif corruption == "complain":
        (folder / "mode").write_text("complain\n")
    elif corruption == "wrong_hash":
        (folder / "raw_sha256").write_text("0" * 64)
    elif corruption == "no_hash":
        (folder / "raw_sha256").unlink()
    with pytest.raises(policy.PolicyError):
        policy.verify_kernel_policy(kernel_tree, receipt)


def test_add_only_preflight_refuses_a_preexisting_name(kernel_tree):
    with pytest.raises(policy.PolicyError, match="already_loaded"):
        policy.require_profiles_absent(kernel_tree)


@pytest.mark.parametrize("setting,value", [("enabled", "N"), ("mode", "complain"), ("mode", "unconfined")])
def test_global_mode_must_enforce_even_when_profile_hash_and_mode_match(kernel_tree, receipt, setting, value):
    (policy.APPARMOR_PARAMETERS / setting).write_text(value)
    with pytest.raises(policy.PolicyError, match="global_enforcement_required"):
        policy.verify_kernel_policy(kernel_tree, receipt)


@pytest.mark.parametrize("uid,github,runner", [(1000, "true", "github-hosted"),
    (0, "false", "github-hosted"), (0, "true", "self-hosted")])
def test_kernel_mutation_requires_the_explicit_disposable_host_context(monkeypatch, uid, github, runner):
    monkeypatch.setattr(policy.os, "geteuid", lambda: uid)
    monkeypatch.setenv("GITHUB_ACTIONS", github)
    monkeypatch.setenv("RUNNER_ENVIRONMENT", runner)
    with pytest.raises(policy.PolicyError, match="disposable_host_authorization"):
        policy._require_disposable_ci()


def test_cleanup_does_not_remove_replaced_live_policy(monkeypatch, kernel_tree, receipt, tmp_path):
    manifest = dict(receipt, loaded=list(policy.PROFILES), attempted=list(policy.PROFILES))
    folder = policy._profile_directories(kernel_tree)[policy.SETUP_PROFILE]
    (folder / "raw_sha256").write_text("0" * 64)
    invoked = []
    monkeypatch.setattr(policy, "APPARMOR_ROOT", kernel_tree)
    monkeypatch.setattr(policy, "_require_disposable_ci", lambda: None)
    monkeypatch.setattr(policy, "_state", lambda _: manifest)
    monkeypatch.setattr(policy, "_ensure_no_policy_containers", lambda: None)
    monkeypatch.setattr(policy, "_invoke", lambda command: invoked.append(command))
    with pytest.raises(policy.PolicyError, match="kernel_policy_mismatch"):
        policy.unload_profiles(tmp_path, parser="not-a-real-parser")
    assert invoked == []
    assert (folder / "name").exists()


def test_kernel_add_with_lost_acknowledgement_is_reconciled_before_cleanup(monkeypatch, kernel_tree, receipt, tmp_path):
    for folder in (kernel_tree / "policy" / "profiles").iterdir():
        shutil.rmtree(folder)
    state = tmp_path / "state"
    def compile_fake(directory, output, **kwargs):
        output.mkdir()
        return copy.deepcopy(receipt)
    def parser(command):
        name = policy.PROFILES[-1]
        folder = kernel_tree / "policy" / "profiles" / (name + ".1")
        if "-a" in command:
            folder.mkdir()
            (folder / "name").write_text(name)
            (folder / "mode").write_text("enforce")
            (folder / "raw_sha256").write_text(receipt["profiles"][name]["binary_sha256"])
            raise policy.PolicyError("parser response lost after kernel add")
        assert "-R" in command
        shutil.rmtree(folder)
    monkeypatch.setattr(policy, "APPARMOR_ROOT", kernel_tree)
    monkeypatch.setattr(policy, "_require_disposable_ci", lambda: None)
    monkeypatch.setattr(policy, "compile_profiles", compile_fake)
    monkeypatch.setattr(policy, "_invoke", parser)
    monkeypatch.setattr(policy, "_state", lambda _: json.loads((state / "state.json").read_text()))
    monkeypatch.setattr(policy, "_ensure_no_policy_containers", lambda: None)
    with pytest.raises(policy.PolicyError, match="response lost"):
        policy.load_profiles(POLICY_DIR, state, parser="fake-parser")
    assert policy._profile_directories(kernel_tree)
    result = policy.unload_profiles(state, parser="fake-parser")
    assert result["removed"] == [policy.PROFILES[-1]]
    assert policy._profile_directories(kernel_tree) == {}


def test_cli_refuses_host_load_before_creating_state(tmp_path):
    state = tmp_path / "never-created"
    result = subprocess.run([sys.executable, str(POLICY_DIR.parent / "scripts" / "sandbox_apparmor.py"),
        "load", "--state-dir", str(state)], capture_output=True, text=True,
        env=dict(os.environ, GITHUB_ACTIONS="false"), timeout=5, check=False)
    assert result.returncode == 1
    assert "disposable_host_authorization_required" in result.stderr
    assert not state.exists()


def check_entry(receipt, **changes):
    inputs = {
        "label": policy.SETUP_PROFILE + " (enforce)",
        "status": "NoNewPrivs:\t1\nCapEff:\t0000000000000000\nCapPrm:\t0\nCapBnd:\t0\n",
        "mountinfo": "29 20 0:1 /receipt /run/shuddho-sandbox/apparmor.json ro,relatime - tmpfs tmpfs rw\n",
        "receipt": receipt,
        "expected_sources": policy.source_hashes(POLICY_DIR),
        "now": time.time(),
    }
    inputs.update(changes)
    entry.validate_enforcement(**inputs)


def test_verified_entry_accepts_enforced_hash_bound_receipt(receipt):
    check_entry(receipt)


@pytest.mark.parametrize("label", ["unconfined", "docker-default (enforce)",
    policy.SETUP_PROFILE + " (complain)", policy.SETUP_PROFILE + "//&unexpected (enforce)"])
def test_entry_rejects_wrong_actual_label(receipt, label):
    with pytest.raises(policy.PolicyError):
        check_entry(receipt, label=label)


@pytest.mark.parametrize("status", ["NoNewPrivs:\t0\nCapEff:\t0\n", "NoNewPrivs:\t1\nCapEff:\t1\n", ""])
def test_entry_rejects_missing_privilege_controls(receipt, status):
    with pytest.raises(policy.PolicyError):
        check_entry(receipt, status=status)


@pytest.mark.parametrize("field", ["CapPrm", "CapBnd"])
def test_entry_requires_permitted_and_bounding_capabilities_dropped(receipt, field):
    fields = {"NoNewPrivs": "1", "CapEff": "0", "CapPrm": "0", "CapBnd": "0"}
    fields[field] = "1"
    with pytest.raises(policy.PolicyError, match="privilege_controls_required"):
        check_entry(receipt, status="\n".join(f"{name}:\t{value}" for name, value in fields.items()))


@pytest.mark.parametrize("corruption", ["source", "kernel_hash", "mode", "global_mode", "profile", "legacy_contract", "stale", "future"])
def test_profile_name_alone_or_stale_receipt_never_authorizes_entry(receipt, corruption):
    receipt = copy.deepcopy(receipt)
    first = receipt["profiles"][policy.SETUP_PROFILE]
    if corruption == "source":
        receipt["sources"][policy.SOURCE_FILES[0]] = "0" * 64
    elif corruption == "kernel_hash":
        first["kernel_raw_sha256"] = "0" * 64
    elif corruption == "mode":
        first["mode"] = "complain"
    elif corruption == "global_mode":
        receipt["global_mode"] = "complain"
    elif corruption == "profile":
        receipt["profiles"].pop(policy.PROFILES[-1])
    elif corruption == "legacy_contract":
        receipt["version"] = "shuddho-sandbox-apparmor-v1"
    else:
        receipt["observed_at"] += -600 if corruption == "stale" else 600
    with pytest.raises(policy.PolicyError):
        check_entry(receipt)


@pytest.mark.parametrize("mountinfo", ["", "29 20 0:1 /receipt /run/shuddho-sandbox/apparmor.json rw - tmpfs tmpfs rw\n"])
def test_entry_requires_readonly_receipt_mount(receipt, mountinfo):
    with pytest.raises(policy.PolicyError):
        check_entry(receipt, mountinfo=mountinfo)


def test_entry_dispatches_only_fixed_root_owned_image_programs():
    assert entry.trusted_command([])[-1] == "/worker/sandbox_worker.py"
    assert entry.trusted_command(["qualify"])[-1] == "/worker/sandbox_image_qualification.py"
    for command in (["python3.11", "-c", "print('unreviewed')"], ["/tmp/other.py"], ["qualify", "extra"]):
        with pytest.raises(policy.PolicyError):
            entry.trusted_command(command)


def test_failed_entry_never_executes_worker(monkeypatch, capsys):
    executed = []
    monkeypatch.setattr(entry, "check_image_environment", lambda: (_ for _ in ()).throw(policy.PolicyError("wrong_hash")))
    monkeypatch.setattr(entry.os, "execve", lambda *args: executed.append(args))
    assert entry.main([]) == 78
    assert executed == []
    assert "wrong_hash" in capsys.readouterr().err


def test_actual_image_entry_fails_without_verified_host_mount():
    result = subprocess.run([sys.executable, "-I", "-S", str(POLICY_DIR.parent / "scripts" / "sandbox_entrypoint.py")],
        capture_output=True, text=True, timeout=5, check=False)
    assert result.returncode == 78
    assert "error" in json.loads(result.stderr)
    assert not result.stdout


def test_bubblewrap_staging_proc_bind_does_not_mount_candidate_procfs():
    source = (POLICY_DIR / "sandbox-worker.apparmor").read_text()
    rules = [line.split("#", 1)[0].strip() for line in source.splitlines()]
    staging_bind = "mount options=(rw, silent, rbind) /oldroot/proc/ -> /proc/,"
    # The only proc mount is on the temporary setup root. Neither a fresh
    # procfs nor a bind into /newroot (the candidate root) may be allowed.
    assert [
        rule for rule in rules
        if rule.startswith("mount ") and ("/proc" in rule or "fstype=proc" in rule)
    ] == [staging_bind]
    assert rules.index("pivot_root oldroot=/tmp/oldroot/ /tmp/,") < rules.index(staging_bind)
    assert rules.index(staging_bind) < rules.index("pivot_root oldroot=/newroot/ /newroot/,")


def test_selected_real_profile_compiles_without_downgraded_rules(tmp_path):
    parser = os.environ.get("SHUDDHO_TEST_APPARMOR_PARSER") or shutil.which("apparmor_parser")
    if not parser:
        pytest.skip("AppArmor parser is required in the mandatory profile qualification lane")
    include = os.environ.get("SHUDDHO_TEST_APPARMOR_INCLUDE")
    features = os.environ.get("SHUDDHO_TEST_APPARMOR_FEATURES")
    manifest = policy.compile_profiles(POLICY_DIR, tmp_path / "compiled", parser=parser,
        include_dirs=[Path(include)] if include else [], kernel_features=Path(features) if features else None)
    assert set(manifest["profiles"]) == set(policy.PROFILES)
    assert manifest["sources"] == policy.source_hashes(POLICY_DIR)
    for name, record in manifest["profiles"].items():
        raw = (tmp_path / "compiled" / (name + ".bin")).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == record["binary_sha256"]


@pytest.mark.parametrize("modern", [False, True])
def test_compilation_uses_same_uncompressed_bytes_as_kernel_hash(monkeypatch, tmp_path, modern):
    # Parser 5's default -S output is a container header plus Zstd frame; the
    # kernel hashes the unpacked policy. Model that actual CI serialization
    # difference while retaining the legacy parser's accepted option set.
    raw_policy = b"\x04\x08\x00version\x00\x02\x05\x00\x00\x00controlled-policy"
    compressed_container = b"\x01\x03\x00\x00\x00\x00\x00\x00\x28\xb5\x2f\xfdcompressed"
    def parser(command):
        if "--version" in command:
            output = b"AppArmor parser version " + (b"5.0.2" if modern else b"3.0.8") + b"\n"
        elif "--help" in command:
            output = b"--zstd-compress-level" if modern else b"--stdout"
        elif "-N" in command:
            output = policy.PROFILES[0].encode() + b"\n"
        else:
            assert "-S" in command
            if not modern:
                assert "--zstd-compress-level=0" not in command
            output = compressed_container if modern and "--zstd-compress-level=0" not in command else raw_policy
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr=b"")
    monkeypatch.setattr(policy, "_invoke", parser)
    manifest = policy.compile_profiles(POLICY_DIR, tmp_path / "compiled", parser="controlled-parser")
    for name, record in manifest["profiles"].items():
        assert (tmp_path / "compiled" / (name + ".bin")).read_bytes() == raw_policy
        assert record["binary_sha256"] == hashlib.sha256(raw_policy).hexdigest()


def test_compilation_refuses_compressed_parser_output_even_if_raw_was_requested(monkeypatch, tmp_path):
    def parser(command):
        if "--version" in command:
            output = b"AppArmor parser version 5.0.2\n"
        elif "--help" in command:
            output = b"--zstd-compress-level"
        elif "-N" in command:
            output = policy.PROFILES[0].encode() + b"\n"
        else:
            output = b"\x01\x03\x00\x00\x00\x00\x00\x00\x28\xb5\x2f\xfdcompressed"
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr=b"")
    monkeypatch.setattr(policy, "_invoke", parser)
    with pytest.raises(policy.PolicyError, match="raw_serialization_required"):
        policy.compile_profiles(POLICY_DIR, tmp_path / "compiled", parser="controlled-parser")


def container_double(monkeypatch, tmp_path, receipt, *, lost="", remove_fails=False, stdout=None):
    """Real host lifecycle functions with only Docker/kernel observation faked."""
    state = tmp_path / "state"
    state.mkdir()
    manifest = dict(receipt, loaded=list(policy.PROFILES), attempted=list(policy.PROFILES), owner_nonce="a" * 32)
    policy._write_json(state / "state.json", manifest)
    container_id, image_id = "c" * 64, "sha256:" + "d" * 64
    containers, commands = {}, []
    def docker(arguments, **kwargs):
        commands.append(arguments)
        output = b""
        if arguments[:2] == ["image", "inspect"]:
            output = image_id.encode()
        elif arguments[0] == "create":
            containers[container_id] = {"id": container_id, "name": "/shuddho-sandbox-ci-" + "a" * 32,
                "profile": policy.SETUP_PROFILE, "labels": {"org.shuddho.apparmor.owner": "a" * 32},
                "image": image_id, "running": False}
            if lost == "create":
                raise policy.PolicyError("docker response uncertain")
            output = container_id.encode()
        elif arguments[0] == "start":
            containers[container_id]["running"] = True
            if lost == "start":
                raise policy.PolicyError("docker response uncertain")
            output = stdout if stdout is not None else b'{"stdio_evidence":{"profile":"python_stdio_v1"}}\n{"cleanup":"verified"}\n'
        elif arguments[0] == "ps":
            output = "\n".join(containers).encode()
        elif arguments[0] == "inspect":
            item = containers[arguments[-1]]
            output = "\n".join(json.dumps(item[field]) for field in ("id", "name", "profile", "labels", "image", "running")).encode()
        elif arguments[0] == "rm":
            if remove_fails:
                raise policy.PolicyError("daemon removal unconfirmed")
            assert arguments == ["rm", "--force", container_id]
            del containers[container_id]
        else:
            raise AssertionError(arguments)
        return subprocess.CompletedProcess(arguments, 0, stdout=output, stderr=b"")
    monkeypatch.setattr(policy, "_require_disposable_ci", lambda: None)
    monkeypatch.setattr(policy, "_state", lambda _: json.loads((state / "state.json").read_text()))
    monkeypatch.setattr(policy, "readback_profiles", lambda _: receipt)
    monkeypatch.setattr(policy, "_docker", docker)
    return state, containers, commands


@pytest.mark.parametrize("lost", ["create", "start"])
def test_container_lost_ack_or_timeout_is_destroyed_by_exact_owned_id(monkeypatch, tmp_path, receipt, lost):
    state, containers, commands = container_double(monkeypatch, tmp_path, receipt, lost=lost)
    with pytest.raises(policy.PolicyError, match="response uncertain"):
        policy.run_container(state, "controlled-image:ci")
    assert not containers
    assert ["rm", "--force", "c" * 64] in commands
    assert json.loads((state / "state.json").read_text())["container"]["phase"] == "removed"


def test_uncertain_container_destruction_prevents_all_policy_unloads(monkeypatch, tmp_path, receipt):
    state, containers, commands = container_double(monkeypatch, tmp_path, receipt, lost="start", remove_fails=True)
    invoked = []
    monkeypatch.setattr(policy, "_invoke", lambda command: invoked.append(command))
    with pytest.raises(policy.PolicyError, match="removal unconfirmed"):
        policy.run_container(state, "controlled-image:ci")
    with pytest.raises(policy.PolicyError, match="removal unconfirmed"):
        policy.unload_profiles(state, parser="not-a-parser")
    assert containers
    assert invoked == []


def test_successful_image_evidence_requires_destroyed_container_and_live_readback(monkeypatch, tmp_path, receipt):
    state, containers, commands = container_double(monkeypatch, tmp_path, receipt)
    report = policy.run_container(state, "controlled-image:ci")
    assert not containers
    assert report["stdio_evidence"] == {"profile": "python_stdio_v1"}
    assert report["cleanup"] == "verified"
    assert report["host_enforcement"]["container_id"] == "c" * 64
    assert report["host_enforcement"]["container_removed"] is True
    assert report["host_enforcement"]["policy"] == receipt
    create = next(command for command in commands if command[0] == "create")
    assert "--privileged" not in create and "--cap-add" not in create and "apparmor=unconfined" not in create


@pytest.mark.parametrize("stdout", [
    b'{"cleanup":"verified"}\n',
    b'{"stdio_evidence":{}}\n{"cleanup":"verified"}\n{}\n',
    b'{"stdio_evidence":null}\n{"cleanup":"verified"}\n',
    b'{"stdio_evidence":{}}\n{"host_enforcement":{"container_removed":true}}\n',
    b'{"stdio_evidence":{}}\n{"stdio_evidence":{}}\n',
    b'{"stdio_evidence":{}}\nnot-json\n',
])
def test_image_reports_cannot_omit_functional_receipts_or_supply_host_attestation(monkeypatch, tmp_path, receipt, stdout):
    state, containers, commands = container_double(monkeypatch, tmp_path, receipt, stdout=stdout)
    with pytest.raises(policy.PolicyError, match="image_report_invalid"):
        policy.run_container(state, "controlled-image:ci")
    assert not containers
    assert ["rm", "--force", "c" * 64] in commands
    assert not (state / "run.json").exists()


@pytest.mark.parametrize("running", [True, False])
def test_untracked_policy_container_prevents_unload_even_when_exited(monkeypatch, tmp_path, receipt, running):
    state, containers, commands = container_double(monkeypatch, tmp_path, receipt)
    container_id = "e" * 64
    containers[container_id] = {"id": container_id, "name": "/another-container",
        "profile": policy.SETUP_PROFILE, "labels": {}, "image": "sha256:" + "d" * 64,
        "running": running}
    invoked = []
    monkeypatch.setattr(policy, "_invoke", lambda command: invoked.append(command))
    with pytest.raises(policy.PolicyError, match="container_still_exists"):
        policy.unload_profiles(state, parser="not-a-parser")
    assert invoked == []
    assert container_id in containers
    assert not any(command[0] == "rm" for command in commands)
