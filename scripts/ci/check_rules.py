#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Deterministic checks for RULES.md.

Usage: python3 scripts/ci/check_rules.py [--root PATH]
Exit 0 when every check passes, 1 on any violation.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

SPDX = "SPDX-License-Identifier: FSL-1.1-ALv2"
TEXT_SUFFIXES = {".blood", ".py", ".sh", ".yml", ".yaml"}
SKIP_DIRS = {".git", ".blood", "node_modules", "__pycache__", ".venv"}
SKIP_FILES = {".DS_Store"}
ROOT_SPDX_FILES = ("package.blood",)
RULES_DOCS = ("RULES.md",)
REQUIRED_CHECK_NAMES = ("blood", "rules")

# Assembled from pieces so this file does not match its own secret scan.
SECRET_PATTERNS = [
    ("anthropic key", re.compile(r"sk-ant-" + r"[A-Za-z0-9_\-]{20,}")),
    ("aws access key", re.compile(r"AKIA" + r"[0-9A-Z]{16}")),
    ("github token", re.compile(r"gh[pousr]_" + r"[A-Za-z0-9]{20,}")),
    ("github fine-grained token", re.compile(r"github_pat_" + r"[A-Za-z0-9_]{20,}")),
    ("slack token", re.compile(r"xox[baprs]-" + r"[A-Za-z0-9\-]{10,}")),
    ("private key", re.compile(r"-----BEGIN " + r"(?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("postgres URI with password", re.compile(r"postgres(?:ql)?://" + r"[^/\s:@]+:[^/\s@]+@")),
    ("anthropic env assignment", re.compile(r"ANTHROPIC_API_KEY\s*=\s*" + r"'?[A-Za-z0-9_\-]{16,}")),
]

OPEN_SOURCE_CLAIM = re.compile(
    r"(?i)\b(?:weft factory|weftsh/mill|this repository|this repo|the mill)\b"
    r"[^.\n]{0,60}\b(?:is|are|be|as)\b[^.\n]{0,25}\bopen[- ]source\b"
)
MIT_CLAIM = re.compile(
    r"(?i)\b(?:weft factory|weftsh/mill|this repository)\b[^.\n]{0,40}"
    r"\b(?:is|are|licensed under)\s+(?:the\s+)?MIT\b"
)
WEAKENING_TOKENS = (
    "continue-on-error",
    "|| true",
    "set +e",
    "--skip",
    "if: false",
    "@ignore",
    "#[ignore]",
)


@dataclass(frozen=True)
class Violation:
    rule: str
    path: str
    line: int
    message: str

    def render(self) -> str:
        return f"{self.rule} {self.path}:{self.line}: {self.message}"


def iter_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            if name in SKIP_FILES:
                continue
            path = Path(dirpath) / name
            rel = path.relative_to(root).as_posix()
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw:
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            yield rel, text


def read_text(root: Path, rel: str) -> str | None:
    path = root / rel
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def first_lines(text: str, n: int = 3) -> str:
    return "\n".join(text.splitlines()[:n])


def check_spdx(root: Path, files: list[tuple[str, str]]) -> list[Violation]:
    out: list[Violation] = []
    for rel, text in files:
        in_scope = rel in ROOT_SPDX_FILES or any(
            rel.startswith(prefix) for prefix in ("src/", "scripts/", ".github/")
        )
        if not in_scope:
            continue
        suffix = Path(rel).suffix
        if rel not in ROOT_SPDX_FILES and suffix not in TEXT_SUFFIXES:
            continue
        if SPDX not in first_lines(text):
            out.append(Violation("R-02", rel, 1, f"missing `{SPDX}` in first three lines"))
    return out


def check_labeling(root: Path, files: list[tuple[str, str]]) -> list[Violation]:
    out: list[Violation] = []
    for required in ("README.md", "LICENSE.md"):
        text = read_text(root, required)
        if text is None or "FSL-1.1-ALv2" not in text:
            out.append(Violation("R-01", required, 1, "must state the FSL-1.1-ALv2 license"))
    for rel, text in files:
        if not rel.endswith(".md"):
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            for match in OPEN_SOURCE_CLAIM.finditer(line):
                snippet = match.group(0)
                prefix = re.split(r"[.;\n]", line[: match.start()])[-1]
                if re.search(r"(?i)\b(not|never|nor|no|without)\b", prefix + " " + snippet):
                    continue
                out.append(
                    Violation("R-01", rel, lineno, f"claims open source: {snippet!r}")
                )
            for match in MIT_CLAIM.finditer(line):
                out.append(Violation("R-01", rel, lineno, f"claims MIT license: {match.group(0)!r}"))
    return out


def check_secrets(files: list[tuple[str, str]]) -> list[Violation]:
    out: list[Violation] = []
    for rel, text in files:
        for lineno, line in enumerate(text.splitlines(), start=1):
            for label, pattern in SECRET_PATTERNS:
                if pattern.search(line):
                    out.append(Violation("R-03", rel, lineno, f"possible {label} literal"))
    return out


def check_blood_pin(root: Path, files: list[tuple[str, str]]) -> list[Violation]:
    out: list[Violation] = []
    version = read_text(root, ".blood-version")
    if version is None or not re.fullmatch(r"\d+\.\d+\.\d+\s*", version):
        out.append(Violation("R-04", ".blood-version", 1, "must contain an exact x.y.z version"))
    package = read_text(root, "package.blood")
    if package is None or 'name: "mill"' not in package:
        out.append(Violation("R-04", "package.blood", 1, 'must declare name: "mill"'))
    lock = read_text(root, "package.lock")
    if lock is None or "verify" not in lock:
        out.append(Violation("R-04", "package.lock", 1, "must exist and lock the verify package"))
    workflow = read_text(root, ".github/workflows/ci.yml") or ""
    if ".blood-version" not in workflow:
        out.append(Violation("R-04", ".github/workflows/ci.yml", 1, "must install the pinned Blood version from .blood-version"))
    for rel, _text in files:
        if rel.startswith("src/") and Path(rel).suffix != ".blood":
            out.append(Violation("R-04", rel, 1, "src/ may contain only .blood first-party logic"))
    return out


def check_postgres_only(root: Path, files: list[tuple[str, str]]) -> list[Violation]:
    out: list[Violation] = []
    in_scope = [
        (rel, text)
        for rel, text in files
        if rel in ("package.blood", "package.lock") or rel.startswith("src/")
    ]
    for rel, text in in_scope:
        for lineno, line in enumerate(text.splitlines(), start=1):
            if "sqlite" in line.lower():
                out.append(Violation("R-05", rel, lineno, "SQLite is forbidden; Postgres only"))
    return out


def check_gates(root: Path, files: list[tuple[str, str]]) -> list[Violation]:
    out: list[Violation] = []
    workflow_rel = ".github/workflows/ci.yml"
    workflow = read_text(root, workflow_rel)
    if workflow is None:
        out.append(Violation("R-06", workflow_rel, 1, "CI workflow is required"))
        return out
    blood_rel = "scripts/gates-blood.sh"
    rules_rel = "scripts/gates-rules.sh"
    units = {
        blood_rel: ("blood check", "blood lint", "blood test --frozen"),
        rules_rel: ("scripts/ci/check_rules.py",),
    }
    for rel, commands in units.items():
        text = read_text(root, rel)
        if text is None:
            out.append(Violation("R-06", rel, 1, "gate script is required"))
            continue
        for command in commands:
            if command not in text:
                out.append(Violation("R-06", rel, 1, f"gate script must run `{command}`"))
        for lineno, line in enumerate(text.splitlines(), start=1):
            for token in WEAKENING_TOKENS:
                if token in line:
                    out.append(Violation("R-06", rel, lineno, f"weakening token `{token}`"))
    if blood_rel not in workflow:
        out.append(Violation("R-06", workflow_rel, 1, f"CI must run `{blood_rel}`"))
    if rules_rel not in workflow:
        out.append(Violation("R-06", workflow_rel, 1, f"CI must run `{rules_rel}`"))
    if "pull_request" not in workflow:
        out.append(Violation("R-06", workflow_rel, 1, "CI must run on pull_request"))
    if "push:" not in workflow or "main" not in workflow:
        out.append(Violation("R-06", workflow_rel, 1, "CI must run on push to main"))
    for name in REQUIRED_CHECK_NAMES:
        if not re.search(rf"(?m)^\s*name:\s*{re.escape(name)}\s*$", workflow):
            out.append(Violation("R-10", workflow_rel, 1, f"CI job `{name}` is a required merge check"))
    for rel in (workflow_rel, blood_rel, rules_rel):
        text = read_text(root, rel)
        if text is None:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            for token in WEAKENING_TOKENS:
                if token in line:
                    out.append(Violation("R-06", rel, lineno, f"weakening token `{token}`"))
    return out


def check_ci_permissions(root: Path) -> list[Violation]:
    out: list[Violation] = []
    rel = ".github/workflows/ci.yml"
    text = read_text(root, rel)
    if text is None:
        return out
    if not re.search(r"(?m)^\s*permissions:\s*$", text) or not re.search(
        r"(?m)^\s*contents:\s*read\s*$", text
    ):
        out.append(Violation("R-07", rel, 1, "CI must declare top-level permissions with contents: read"))
    if re.search(r"(?m)^\s*contents:\s*write\s*$", text):
        out.append(Violation("R-07", rel, 1, "CI must not request contents: write"))
    if re.search(r"\bsecrets\.", text):
        out.append(Violation("R-07", rel, 1, "CI workflow must not reference secrets"))
    return out


def check_module_tests(root: Path, files: list[tuple[str, str]]) -> list[Violation]:
    out: list[Violation] = []
    src = {rel: text for rel, text in files if rel.startswith("src/") and rel.endswith(".blood")}
    for rel in sorted(src):
        stem = Path(rel).stem
        if stem == "main" or stem.endswith("_verify"):
            continue
        expected = f"src/{stem}_verify.blood"
        if expected not in src:
            out.append(Violation("R-08", rel, 1, f"missing verification file `{expected}`"))
    for rel, text in sorted(src.items()):
        if not rel.endswith("_verify.blood"):
            continue
        if 'test "' not in text:
            out.append(Violation("R-08", rel, 1, 'must contain at least one test "..." block'))
    return out


def check_proof_strength(files: list[tuple[str, str]]) -> list[Violation]:
    out: list[Violation] = []
    for rel, text in files:
        if not (rel.startswith("src/") and rel.endswith(".blood")) and not rel.startswith("scripts/testing/"):
            continue
        lines = text.splitlines()
        for lineno, line in enumerate(lines, start=1):
            if ".verdict.assert_ok(" in line:
                out.append(Violation("R-09", rel, lineno, "do not accept a verdict with assert_ok; assert Proof.Proved"))
        if "verify.spec<" not in text:
            continue
        if not any(token in text for token in ("Proof.Proved", "assert_proved", "assert_all_break")):
            out.append(Violation("R-09", rel, 1, "model test must assert Proof.Proved or mutation break"))
        if "ReachTracker" not in text:
            out.append(Violation("R-09", rel, 1, "model test must include ReachTracker anti-vacuity"))
        if not any(token in text for token in ("verify.breaks", "assert_all_break", "verify.break")):
            out.append(Violation("R-09", rel, 1, "model must include a verify.breaks mutation check"))
    return out


def check_agent_flow(root: Path) -> list[Violation]:
    out: list[Violation] = []
    for name in ("reviewer", "qa", "merger"):
        rel = f".opencode/agents/{name}.md"
        text = read_text(root, rel)
        if text is None:
            out.append(Violation("R-10", rel, 1, "agent definition is required"))
            continue
        if not re.search(r"(?m)^model:\s*console-anthropic/claude-sonnet-5-6\s*$", text):
            out.append(Violation("R-10", rel, 1, "must pin model console-anthropic/claude-sonnet-5-6"))
        if not re.search(r"(?m)^mode:\s*(subagent|all)\s*$", text):
            out.append(Violation("R-10", rel, 1, "must be a subagent or all-mode agent"))
        if not re.search(r"(?m)^description:\s*\S", text):
            out.append(Violation("R-10", rel, 1, "must have a description"))
        for heading in ("---",):
            if not text.startswith(heading):
                out.append(Violation("R-10", rel, 1, "must start with front matter"))
    guard = read_text(root, "scripts/agents/merge_pr.py")
    if guard is None:
        out.append(Violation("R-10", "scripts/agents/merge_pr.py", 1, "merge guard is required"))
    else:
        for check_name in REQUIRED_CHECK_NAMES:
            if f'"{check_name}"' not in guard:
                out.append(Violation("R-10", "scripts/agents/merge_pr.py", 1, f"must require check `{check_name}`"))
    if read_text(root, "scripts/agents/test_merge_pr.py") is None:
        out.append(Violation("R-10", "scripts/agents/test_merge_pr.py", 1, "merge guard needs tests"))
    for rel in ("RULES.md", "docs/process/agent-workflow.md", "docs/process/lessons.md"):
        if read_text(root, rel) is None:
            out.append(Violation("R-12", rel, 1, "rules/workflow/lessons document is required"))
    return out


def run_checks(root: Path) -> list[Violation]:
    files = list(iter_files(root))
    violations: list[Violation] = []
    violations += check_spdx(root, files)
    violations += check_labeling(root, files)
    violations += check_secrets(files)
    violations += check_blood_pin(root, files)
    violations += check_postgres_only(root, files)
    violations += check_gates(root, files)
    violations += check_ci_permissions(root)
    violations += check_module_tests(root, files)
    violations += check_proof_strength(files)
    violations += check_agent_flow(root)
    return violations


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".", help="repository root (default: cwd)")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    violations = run_checks(root)
    if violations:
        for violation in violations:
            print(violation.render(), file=sys.stderr)
        print(f"fail: rules ({len(violations)} violation(s))", file=sys.stderr)
        return 1
    print("ok: rules")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
