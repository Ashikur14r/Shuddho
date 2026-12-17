"""Deterministic, inert repairs for pinned Python development failures.

The proposer sees only failed check IDs and one source blob. It has no shell,
credentials, evaluator, permission to choose paths or ability to run its output.
A repair addresses one diagnosed cause at a time against the original source.
"""
from __future__ import annotations

from dataclasses import dataclass
import difflib
from hashlib import sha256
from types import MappingProxyType


@dataclass(frozen=True)
class Target:
    path: str
    test_path: str
    sha256: str
    first: tuple[str, ...]
    remaining: tuple[str, ...]


TARGETS = MappingProxyType({
    "normalized_span": Target(
        "services/normalizer/shuddho_normalizer/normalizer.py",
        "tests/test_evolution_normalized_span.py",
        "715afbd6406a68f34def3201b0cac21661f358f9685757062a4f8d710ee2d65a",
        ("collapsed", "expanded", "crlf"), ("crlf",)),
    "failure_unclassified": Target(
        "services/coworker/evolution_diagnosis.py",
        "tests/test_evolution_failure_unclassified.py",
        "7e2e5f5e0d6220c0e1e768ecf4d2040a756a6f8d1088f8a5244c6aaf94eb6c77",
        ("sandbox_timeout", "sandbox_resource_limit"), ("sandbox_resource_limit",)),
    "worker_integrity_unclassified": Target(
        "services/coworker/evolution_diagnosis.py",
        "tests/test_evolution_worker_integrity.py",
        "ded86dad9150a2e3767cbae7bea3d3f388e847a7b258b3ab0ed26524e9110f0a",
        ("sandbox_source_integrity_failed", "sandbox_repository_result_invalid"),
        ("sandbox_repository_result_invalid",)),
    "worker_limits_unclassified": Target(
        "services/coworker/evolution_diagnosis.py",
        "tests/test_evolution_worker_output_limits.py",
        "0d9a020a7184eda177f697ae00dbfc0f6313be37367572559ef07fb51b17817a",
        ("sandbox_output_limit", "sandbox_artifact_limit"), ("sandbox_artifact_limit",)),
})


@dataclass(frozen=True)
class Proposal:
    attempt: int
    source: bytes
    test: bytes
    patch: bytes

    @property
    def patch_sha256(self) -> str:
        return sha256(self.patch).hexdigest()


def _diff(path: str, original: str, changed: str) -> str:
    header = f"diff --git a/{path} b/{path}\n"
    if not original:
        header += "new file mode 100644\n"
    return header + "".join(difflib.unified_diff(
        original.splitlines(keepends=True), changed.splitlines(keepends=True),
        f"a/{path}" if original else "/dev/null", f"b/{path}"))


def _span_fix(source: str, repair: bool) -> tuple[str, str]:
    # Adjacent normalized characters need not be adjacent in the original.
    source = source.replace("if end <= 0:", "if end <= max(start, 0):")
    if repair:
        source = source.replace(
            "        return mapped_start, mapped_end",
            '        # Normalization maps a Windows newline to the position of its CR.\n'
            '        if self.original_text.startswith("\\r\\n", mapped_end - 1):\n'
            '            mapped_end += 1\n'
            '        return mapped_start, mapped_end')
    test = '''from services.normalizer.shuddho_normalizer.normalizer import BanglaNormalizer


def test_empty_span_stays_empty_across_collapsed_and_expanded_text():
    for text, position, expected in (("a  b", 2, 3), ("ক…খ", 2, 1), ("Hi\\r\\nবাংলা", 3, 4)):
        result = BanglaNormalizer().normalize(text)
        assert result.to_original_span(position, position) == (expected, expected)


def test_mixed_language_newline_covers_the_whole_original_separator():
    for separator in ("\\r\\n", "\\r", "\\n"):
        text = "আমি" + separator + "write"
        result = BanglaNormalizer().normalize(text)
        newline = result.text.index("\\n")
        assert text[slice(*result.to_original_span(newline, newline + 1))] == separator
        assert text[slice(*result.to_original_span(0, newline + 1))] == "আমি" + separator
        assert text[slice(*result.to_original_span(newline + 1, len(result.text)))] == "write"
'''
    return source, test


def _diagnosis_fix(source: str, repair: bool, case: str) -> tuple[str, str]:
    marker = '    "sandbox_runner_unavailable": "sandbox_or_worker_failure",\n'
    codes = TARGETS[case].first
    additions = "".join(f'    "{code}": "sandbox_or_worker_failure",\n'
                        for code in (codes if repair else codes[:1]))
    source = source.replace(marker, marker + additions)
    if case == "worker_integrity_unclassified":
        return source, '''from services.coworker.evolution_diagnosis import diagnose


def test_worker_integrity_errors_are_not_product_failures():
    for code in ("sandbox_source_integrity_failed", "sandbox_repository_result_invalid"):
        assert diagnose(code) == "sandbox_or_worker_failure"
    assert diagnose("sandbox_timeout") == "sandbox_or_worker_failure"
    assert diagnose("provider_unavailable") == "provider_failure"
    assert diagnose("sandbox_unreviewed_integrity_error") is None
'''
    if case == "worker_limits_unclassified":
        return source, '''from services.coworker.evolution_diagnosis import diagnose


def test_worker_output_limits_are_distinct_from_provider_and_unknown_failures():
    for code in ("sandbox_output_limit", "sandbox_artifact_limit"):
        assert diagnose(code) == "sandbox_or_worker_failure"
    assert diagnose("provider_unavailable") == "provider_failure"
    assert diagnose("sandbox_unknown_limit") is None
'''
    test = '''from services.coworker.evolution_diagnosis import diagnose


def test_worker_limits_are_distinct_from_provider_and_unknown_failures():
    for code in ("sandbox_timeout", "sandbox_resource_limit", "sandbox_runner_unavailable"):
        assert diagnose(code) == "sandbox_or_worker_failure"
    assert diagnose("provider_unavailable") == "provider_failure"
    assert diagnose("unknown") is None
'''
    return source, test


def propose(case: str, original: bytes, failed: tuple[str, ...], *, previous: Proposal | None) -> Proposal:
    target = TARGETS.get(case)
    if target is None or len(original) > 65536 or sha256(original).hexdigest() != target.sha256:
        raise ValueError("Unapproved target or source drift.")
    if previous is not None:
        if previous != propose(case, original, target.first, previous=None) or failed != target.remaining:
            raise ValueError("Repair unavailable for this evidence or attempt.")
    elif failed != target.first:
        raise ValueError("No matching baseline diagnosis.")
    before = original.decode()
    if case == "normalized_span":
        after, test = _span_fix(before, previous is not None)
    else:
        after, test = _diagnosis_fix(before, previous is not None, case)
    patch = _diff(target.path, before, after) + _diff(target.test_path, "", test)
    return Proposal(1 if previous is None else 2, after.encode(), test.encode(), patch.encode())
