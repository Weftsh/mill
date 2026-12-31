#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Deterministic checks for RULES.md.

Usage: python3 scripts/ci/check_rules.py [--root PATH]
Exit 0 when every check passes, 1 on any violation.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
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
REQUIRED_CHECK_NAMES = ("blood", "rules", "postgres")

# Assembled from pieces so this file does not match its own secret scan.
SECRET_PATTERNS = [
    ("anthropic key", re.compile(r"sk-ant-" + r"[A-Za-z0-9_\-]{20,}")),
    ("stripe secret key", re.compile(r"(?:sk|rk)_live_" + r"[0-9A-Za-z]{16,}")),
    ("aws access key", re.compile(r"AKIA" + r"[0-9A-Z]{16}")),
    ("github token", re.compile(r"gh[pousr]_" + r"[A-Za-z0-9]{20,}")),
    ("github fine-grained token", re.compile(r"github_pat_" + r"[A-Za-z0-9_]{20,}")),
    ("gitlab token", re.compile(r"glpat-" + r"[A-Za-z0-9_\-]{20,}")),
    ("google api key", re.compile(r"AIza" + r"[0-9A-Za-z_\-]{30,}")),
    ("npm token", re.compile(r"npm_" + r"[0-9A-Za-z]{30,}")),
    ("slack token", re.compile(r"xox[baprs]-" + r"[A-Za-z0-9\-]{10,}")),
    ("private key", re.compile(r"-----BEGIN " + r"(?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("postgres URI with password", re.compile(r"postgres(?:ql)?://" + r"[^/\s:@]+:[^/\s@]+@")),
    ("anthropic env assignment", re.compile(r"ANTHROPIC_API_KEY\s*=\s*" + r"'?[A-Za-z0-9_\-]{16,}")),
    (
        "generic credential assignment",
        re.compile(
            r"(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?key|auth[_-]?token|password)"
            + r"\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{16,}"
        ),
    ),
    (
        "authorization bearer literal",
        re.compile(r"(?i)authorization\s*:\s*bearer\s+" + r"[A-Za-z0-9._\-]{20,}"),
    ),
]

SUBJECT = r"\b(?:weft factory|weftsh/mill|this repository|this repo|the mill|mill)\b"
OPEN_SOURCE_CLAIM = re.compile(
    r"(?i)" + SUBJECT + r"[^.\n]{0,80}\bopen[- ]source\b"
)
MIT_CLAIM = re.compile(
    r"(?i)" + SUBJECT + r"[^.\n]{0,80}\b(?:is|are|licensed under|under|as)\s+(?:the\s+)?MIT\b"
)
NEGATION = re.compile(r"(?i)\b(?:not|never|nor|no|without|instead of|rather than)\b")
WEAKENING_TOKENS = (
    "continue-on-error",
    "|| true",
    "set +e",
    "set +o errexit",
    "set +o pipefail",
    "set +o nounset",
    "--skip",
    "if: false",
    "if: ${{ false",
    "@ignore",
    "#[ignore]",
)
EXPECTED_GATE_DIGESTS = {
    ".github/workflows/ci.yml": "9e3e93bb9dadbfd8b55027347515ff8cbcdf2dc4428c4bfc223e21323ede6612",
    "scripts/gates.sh": "4081adc996a043f232b647c654677f29a87e7ce78551d5a3b71d396d2fe88384",
    "scripts/gates-blood.sh": "12f576ee3c4f2828e410f526657bd3955aed86f42af4aab7f462eb836b61cfbd",
    "scripts/gates-rules.sh": "d156fe5ab8069d9c0199a4301c7141a2a1e9490f91f33030cea05409c80f6216",
}
GATE_ACTIVE_COMMANDS = {
    "scripts/gates-blood.sh": (
        "blood check",
        "blood lint",
        "blood test --frozen",
    ),
    "scripts/gates-rules.sh": (
        "python3 scripts/ci/check_rules.py",
        "python3 scripts/ci/test_check_rules.py",
        "python3 scripts/agents/test_merge_pr.py",
    ),
    "scripts/gates.sh": (
        '"$here/gates-blood.sh"',
        '"$here/gates-rules.sh"',
    ),
}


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


def active_lines(text: str) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        out.append((lineno, stripped))
    return out


def exact_digest(root: Path, rel: str) -> str | None:
    path = root / rel
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def allowed_text_bytes(raw: bytes) -> bool:
    """True when bytes are printable ASCII plus LF and tab only."""
    return all(b in (0x09, 0x0A) or 0x20 <= b <= 0x7E for b in raw)


def strip_shell_comment(line: str) -> str:
    quote = ""
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == "\\" and quote == '"':
                i += 2
                continue
            if ch == quote:
                quote = ""
        else:
            if ch in ("'", '"'):
                quote = ch
            elif ch == "#" and (i == 0 or line[i - 1].isspace()):
                return line[:i]
        i += 1
    return line


def top_level_active(text: str) -> list[tuple[int, str]]:
    """Active shell lines outside any conditional loop, case or function body."""
    out: list[tuple[int, str]] = []
    depth = 0
    for lineno, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        clean = re.sub(r"'[^']*'|\"[^\"]*\"", " ", stripped)
        tokens = re.findall(r"\b(?:if|fi|for|done|while|until|case|esac)\b", clean)
        opens = sum(1 for token in tokens if token in ("if", "for", "while", "until", "case"))
        closes = sum(1 for token in tokens if token in ("fi", "done", "esac"))
        if re.match(r"^(?:function\s+\w+|[A-Za-z_]\w*\s*\(\)\s*\{)", clean):
            opens += 1
        if re.match(r"^\}\s*$", clean):
            closes += 1
        depth_before = depth
        depth = max(0, depth + opens - closes)
        if depth_before == 0:
            out.append((lineno, stripped))
    return out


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


def _negated(line: str, match: re.Match[str]) -> bool:
    if NEGATION.search(line[: match.end()]):
        return True
    prefix = line[: match.end()]
    return bool(
        re.search(r"(?i)\bsource-available\b", prefix)
        and re.search(r"(?i)\b(?:imported|third[- ]party|dependencies|only for)\b", line)
    )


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
                if _negated(line, match):
                    continue
                out.append(
                    Violation("R-01", rel, lineno, f"claims open source: {match.group(0)!r}")
                )
            for match in MIT_CLAIM.finditer(line):
                if _negated(line, match):
                    continue
                out.append(
                    Violation("R-01", rel, lineno, f"claims MIT license: {match.group(0)!r}")
                )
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
    workflow_rel = ".github/workflows/ci.yml"
    workflow = read_text(root, workflow_rel) or ""
    if ".blood-version" not in workflow:
        out.append(
            Violation("R-04", workflow_rel, 1, "must install the pinned Blood version from .blood-version")
        )
    if not re.search(r"(?m)^\s*BLOOD_INSTALLER_SHA256:\s*[0-9a-f]{64}\s*$", workflow):
        out.append(
            Violation("R-04", workflow_rel, 1, "must pin the Blood installer with BLOOD_INSTALLER_SHA256")
        )
    workflow_active = [line for _lineno, line in active_lines(workflow)]
    if not any("sha256sum -c" in line for line in workflow_active):
        out.append(
            Violation("R-04", workflow_rel, 1, "must actively verify the Blood installer checksum before running it")
        )
    if re.search(r"curl[^\n|]*\|\s*(?:sh|bash)", workflow):
        out.append(
            Violation("R-04", workflow_rel, 1, "must not pipe the Blood installer directly to a shell")
        )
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

    for shadow in ("unittest.py", "unittest"):
        if (root / shadow).exists():
            out.append(
                Violation("R-06", shadow, 1, f"repository root must not shadow `{shadow}`")
            )

    for rel, expected_digest in EXPECTED_GATE_DIGESTS.items():
        path = root / rel
        if not path.is_file():
            continue
        raw = path.read_bytes()
        if not allowed_text_bytes(raw):
            out.append(
                Violation(
                    "R-06",
                    rel,
                    1,
                    "gate/CI file must use printable ASCII with LF line endings only",
                )
            )
        if rel.endswith(".sh") and not raw.startswith(b"#!/usr/bin/env bash\n"):
            out.append(
                Violation(
                    "R-06",
                    rel,
                    1,
                    "gate script must start with `#!/usr/bin/env bash`",
                )
            )
        if hashlib.sha256(raw).hexdigest() != expected_digest:
            out.append(
                Violation(
                    "R-06",
                    rel,
                    1,
                    "exact gate/CI bytes differ from the pinned reviewed file "
                    "(update the pinned digest in the same reviewed PR for any edit)",
                )
            )

    for rel, commands in GATE_ACTIVE_COMMANDS.items():
        text = read_text(root, rel)
        if text is None:
            out.append(Violation("R-06", rel, 1, "gate script is required"))
            continue
        lines = active_lines(text)
        active = [line for _lineno, line in lines]
        top = [line for _lineno, line in top_level_active(text)]
        if "set -euo pipefail" not in active:
            out.append(Violation("R-06", rel, 1, "gate script must enable `set -euo pipefail`"))
        for command in commands:
            if command not in top:
                out.append(
                    Violation("R-06", rel, 1, f"gate script must actively run `{command}` at top level")
                )
        if rel == "scripts/gates-blood.sh" and not any(
            line.startswith("blood build ") for line in top
        ):
            out.append(Violation("R-06", rel, 1, "gate script must actively run `blood build` at top level"))
        for lineno, line in lines:
            code = strip_shell_comment(line).rstrip()
            if re.search(r"\bexit\b", code) and not re.search(r"\bexit\s+1\b", code):
                out.append(Violation("R-06", rel, lineno, "gate script must not exit early"))
            if "||" in code:
                out.append(Violation("R-06", rel, lineno, "gate script must not swallow failures with `||`"))
            if re.match(r"^set\s+\+", code):
                out.append(Violation("R-06", rel, lineno, "gate script must not disable shell safety"))
            if "<<" in code:
                out.append(Violation("R-06", rel, lineno, "gate script must not use heredocs"))
            if "{" in code or "}" in code:
                out.append(Violation("R-06", rel, lineno, "gate script must not use brace blocks"))
            if code.endswith("\\"):
                out.append(Violation("R-06", rel, lineno, "gate script must not continue lines with backslash"))
            if re.search(r"(?:^|[;&|]\s*)exec\b", code):
                out.append(Violation("R-06", rel, lineno, "gate script must not use `exec`"))
            if re.search(r"(?:^|[;&|]\s*)\(", code) or re.match(r"^\s*\)\s*$", code):
                out.append(Violation("R-06", rel, lineno, "gate script must not use subshells"))
            for token in WEAKENING_TOKENS:
                if token in line:
                    out.append(Violation("R-06", rel, lineno, f"weakening token `{token}`"))

    rules_script = read_text(root, "scripts/gates-rules.sh") or ""
    rules_top = [line for _lineno, line in top_level_active(rules_script)]
    for rel, _text in files:
        if (
            rel.startswith("scripts/")
            and rel.endswith(".py")
            and Path(rel).name.startswith("test_")
        ):
            if f"python3 {rel}" not in rules_top:
                out.append(
                    Violation(
                        "R-06",
                        "scripts/gates-rules.sh",
                        1,
                        f"test file `{rel}` is not run by scripts/gates-rules.sh",
                    )
                )

    workflow_active = [line for _lineno, line in active_lines(workflow)]
    for rel in ("scripts/gates-blood.sh", "scripts/gates-rules.sh"):
        pattern = re.compile(r"^(?:-\s*)?run:\s*\./" + re.escape(rel) + r"\s*$")
        if not any(pattern.match(line) for line in workflow_active):
            out.append(Violation("R-06", workflow_rel, 1, f"CI must actively run `./{rel}`"))
    for lineno, line in enumerate(workflow.splitlines(), start=1):
        if line.strip().startswith("#"):
            continue
        if re.search(r"(?i)['\"]?\bif\b['\"]?\s*:", line):
            out.append(Violation("R-06", workflow_rel, lineno, "CI workflow must not use conditional `if:`"))
    for token in ("pull_request", "push:"):
        if not any(token in line for line in workflow_active):
            out.append(Violation("R-06", workflow_rel, 1, f"CI must run on `{token}`"))
    if not any(line.startswith("branches:") and "main" in line for line in workflow_active):
        out.append(Violation("R-06", workflow_rel, 1, "CI must run on push to main"))
    for name in REQUIRED_CHECK_NAMES:
        if not re.search(rf"(?m)^\s*name:\s*{re.escape(name)}\s*$", workflow):
            out.append(Violation("R-10", workflow_rel, 1, f"CI job `{name}` is a required merge check"))
    for rel in (workflow_rel, *GATE_ACTIVE_COMMANDS):
        text = read_text(root, rel)
        if text is None:
            continue
        for lineno, line in active_lines(text):
            for token in WEAKENING_TOKENS:
                if token in line:
                    out.append(Violation("R-06", rel, lineno, f"weakening token `{token}`"))
    return out


def check_ci_permissions(root: Path, files: list[tuple[str, str]]) -> list[Violation]:
    out: list[Violation] = []
    workflows = [
        (rel, text)
        for rel, text in files
        if rel.startswith(".github/workflows/") and rel.endswith((".yml", ".yaml"))
    ]
    for rel, text in workflows:
        lines = text.splitlines()
        if not any(line == "permissions:" for line in lines):
            out.append(
                Violation("R-07", rel, 1, "workflow must declare top-level `permissions:`")
            )
        if not re.search(r"(?m)^\s+contents:\s*read\s*$", text):
            out.append(
                Violation("R-07", rel, 1, "workflow must grant `contents: read`")
            )
        for lineno, line in enumerate(lines, start=1):
            if re.match(r"^[ \t]+permissions\s*:", line):
                out.append(
                    Violation("R-07", rel, lineno, "job-level permissions are forbidden")
                )
        for lineno, line in active_lines(text):
            if re.search(r"(?i)\bwrite-all\b", line) or re.search(
                r"(?i):\s*['\"]?write['\"]?\b", line
            ):
                out.append(Violation("R-07", rel, lineno, "workflow must not request write"))
            if "pull_request_target" in line:
                out.append(
                    Violation("R-07", rel, lineno, "pull_request_target is forbidden")
                )
            if re.search(r"\bsecrets\b", line):
                out.append(
                    Violation("R-07", rel, lineno, "workflow must not reference secrets")
                )
        checkouts = re.findall(
            r"(?m)^\s*(?:-\s*)?uses:\s*['\"]?(actions/checkout@[^'\"\s#]+)['\"]?",
            text,
        )
        for target in checkouts:
            if not re.fullmatch(r"actions/checkout@[0-9a-f]{40}", target):
                out.append(
                    Violation("R-07", rel, 1, f"`{target}` must be pinned to a 40-char commit SHA")
                )
        persist = len(
            re.findall(r"(?m)^\s+persist-credentials:\s*false\s*$", text)
        )
        if len(checkouts) > persist:
            out.append(
                Violation(
                    "R-07",
                    rel,
                    1,
                    "every actions/checkout must set `persist-credentials: false`",
                )
            )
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
        code = re.sub(r"(?m)//.*$", "", text)
        lines = text.splitlines()
        for lineno, line in enumerate(lines, start=1):
            if re.search(r"\.verdict\s*\.assert_ok\s*\(", line):
                out.append(Violation("R-09", rel, lineno, "do not accept a verdict with assert_ok; assert Proof.Proved"))
            if re.search(r"assert\s+verify\.Proof\.(?:Sampled|Bounded|Unknown)", line):
                out.append(Violation("R-09", rel, lineno, "weak proof verdicts are not accepted as proofs"))
        if "verify.spec<" not in code:
            continue
        if not re.search(r"let\s+assert\s+verify\.Proof\.Proved\s*\{", code):
            out.append(Violation("R-09", rel, 1, "model test must assert `let assert verify.Proof.Proved { .. }`"))
        if "ReachTracker" not in code:
            out.append(Violation("R-09", rel, 1, "model test must include ReachTracker anti-vacuity"))
        for token in (".expect(", ".assert_all()"):
            if token not in code:
                out.append(Violation("R-09", rel, 1, f"ReachTracker must use `{token}`"))
        if "verify.breaks" not in code:
            out.append(Violation("R-09", rel, 1, "model must include a verify.breaks mutation check"))
        if "assert_all_break" not in code:
            out.append(Violation("R-09", rel, 1, "model must assert mutation break results with assert_all_break"))
    return out


def _front_matter_permissions(text: str) -> list[dict[str, str]]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return []
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return []
    rules: list[dict[str, str]] = []
    in_perms = False
    cur: dict[str, str] = {}
    for line in lines[1:end]:
        if re.match(r"^permissions:\s*$", line):
            in_perms = True
            continue
        if not in_perms:
            continue
        if re.match(r"^\S", line):
            break
        m = re.match(r"^\s*-\s*action:\s*(\S+)\s*$", line)
        if m:
            if cur:
                rules.append(cur)
            cur = {"action": m.group(1)}
            continue
        m = re.match(r"^\s*(resource|effect):\s*(.+?)\s*$", line)
        if m and cur:
            cur[m.group(1)] = m.group(2).strip().strip("\"'")
    if cur:
        rules.append(cur)
    return [r for r in rules if {"action", "resource", "effect"} <= r.keys()]


def _permission_decision(rules: list[dict[str, str]], action: str, resource: str) -> str:
    decision = "unset"
    for rule in rules:
        if rule["action"] != action:
            continue
        if fnmatch.fnmatchcase(resource, rule["resource"]):
            decision = rule["effect"]
    return decision


def check_agent_flow(root: Path) -> list[Violation]:
    out: list[Violation] = []
    expected_models = {
        "reviewer": "console-anthropic/claude-opus-5-6",
        "qa": "console-anthropic/claude-opus-5-6",
        "merger": "console-anthropic/claude-sonnet-5-6",
    }
    for name in ("reviewer", "qa", "merger"):
        rel = f".opencode/agents/{name}.md"
        text = read_text(root, rel)
        if text is None:
            out.append(Violation("R-10", rel, 1, "agent definition is required"))
            continue
        expected_model = expected_models[name]
        if not re.search(rf"(?m)^model:\s*{re.escape(expected_model)}\s*$", text):
            out.append(Violation("R-10", rel, 1, f"must pin model {expected_model}"))
        if not re.search(r"(?m)^mode:\s*(subagent|all)\s*$", text):
            out.append(Violation("R-10", rel, 1, "must be a subagent or all-mode agent"))
        if not re.search(r"(?m)^description:\s*\S", text):
            out.append(Violation("R-10", rel, 1, "must have a description"))
        if not text.startswith("---"):
            out.append(Violation("R-10", rel, 1, "must start with front matter"))
        if name in ("reviewer", "qa") and "at most three rounds" not in text:
            out.append(Violation("R-10", rel, 1, "must cap review/QA rounds at three and escalate after a third block/fail"))
        rules = _front_matter_permissions(text)
        if name == "merger":
            expectations = (
                ("shell", "python3 scripts/agents/merge_pr.py 1", "allow"),
                ("shell", "python3 scripts/agents/merge_pr.py 1 --merge", "allow"),
                ("shell", "gh pr merge 1", "deny"),
                ("edit", "src/main.blood", "deny"),
                ("subagent", "x", "deny"),
            )
        elif name == "reviewer":
            expectations = (
                ("shell", "python3 scripts/agents/merge_pr.py 1", "allow"),
                ("edit", "src/main.blood", "deny"),
                ("subagent", "x", "deny"),
            )
        else:
            expectations = (
                ("shell", "gh pr comment 1 --body x", "allow"),
                ("edit", "scripts/testing/check.py", "allow"),
                ("edit", "src/slots_verify.blood", "allow"),
                ("edit", "src/slots.blood", "deny"),
                ("subagent", "x", "deny"),
            )
        for action, resource, want in expectations:
            got = _permission_decision(rules, action, resource)
            if got != want:
                out.append(
                    Violation(
                        "R-10",
                        rel,
                        1,
                        f"permission for {action} {resource!r} is {got}, expected {want} (last matching rule wins)",
                    )
                )
    guard_rel = "scripts/agents/merge_pr.py"
    guard = read_text(root, guard_rel)
    if guard is None:
        out.append(Violation("R-10", guard_rel, 1, "merge guard is required"))
    else:
        for check_name in REQUIRED_CHECK_NAMES:
            if f'"{check_name}"' not in guard:
                out.append(Violation("R-10", guard_rel, 1, f"must require check `{check_name}`"))
        for marker in (
            '"needs-fix"',
            "authorAssociation",
            "Rules impact:",
            "MALFORMED",
            "PROTECTED_PATH_PATTERNS",
            "scripts/testing/**",
            "Owner approval for the protected gate-file change on",
            "OWNER_APPROVAL_LINE",
            "previous_filename",
            "changedFiles",
            "weftybot",
            "createdAt",
            "updatedAt",
            "created_at",
            "updated_at",
            "issues/{number}/comments",
            "author_association",
            "includesCreatedEdit",
            "collaborators",
            "OWNER_LOGINS",
            "hkd987",
            "cannot self-approve",
            "stale/conflicting owner-approval",
        ):
            if marker not in guard:
                out.append(Violation("R-10", guard_rel, 1, f"must enforce `{marker}`"))
    guard_tests_rel = "scripts/agents/test_merge_pr.py"
    guard_tests = read_text(root, guard_tests_rel)
    if guard_tests is None:
        out.append(Violation("R-10", guard_tests_rel, 1, "merge guard needs tests"))
    else:
        for required_test in (
            "test_untrusted_reviewer_verdict_is_ignored",
            "test_block_quoting_pass_line_is_blocked",
            "test_qa_fail_quoting_pass_line_is_blocked",
            "test_malformed_newer_review_verdict_is_blocked",
            "test_malformed_newer_qa_verdict_is_blocked",
            "test_needs_fix_label_blocks_merge",
            "test_missing_rules_impact_blocks_merge",
            "test_empty_rules_impact_line_blocks_merge",
            "test_unsigned_newer_block_blocks_merge",
            "test_changed_signature_newer_block_blocks_merge",
            "test_protected_file_without_owner_approval_blocks",
            "test_owner_approval_on_current_head_passes",
            "test_stale_owner_approval_blocks",
            "test_owner_approval_from_bot_login_blocks",
            "test_owner_approval_from_untrusted_author_blocks",
            "test_truncated_file_list_fails_closed",
            "test_multiple_protected_files_and_rename_delete",
            "test_merge_guard_itself_is_protected",
            "test_owner_approval_refusal_suffixes_block",
            "test_owner_approval_indented_or_quoted_blocks",
            "test_edited_owner_approval_comment_blocks",
            "test_owner_approval_requires_write_permission",
            "test_stale_approval_with_current_review_blocks",
            "test_missing_changed_files_count_fails_closed",
            "test_testing_scripts_are_protected",
            "test_fetch_state_permission_failure_fails_closed",
            "test_fetch_state_permission_403_fails_closed",
            "test_real_github_rest_comment_shape_end_to_end_allows_owner_authored_pr",
            "test_real_rest_comment_edit_updated_at_later_blocks_end_to_end",
            "test_stale_approval_comment_blocks_later_head_until_deleted",
            "test_owner_admin_self_approval_with_member_association_end_to_end",
            "test_non_owner_member_self_approval_blocks",
            "test_non_admin_owner_login_self_approval_blocks",
            "test_fetch_state_non_object_comment_entry_fails_closed",
            "test_rest_untrusted_author_with_rest_shape_blocks",
        ):
            if required_test not in guard_tests:
                out.append(
                    Violation("R-10", guard_tests_rel, 1, f"missing regression test `{required_test}`")
                )
    rules_md = read_text(root, "RULES.md") or ""
    for number in range(1, 16):
        if f"| R-{number:02d} |" not in rules_md:
            out.append(Violation("R-12", "RULES.md", 1, f"RULES.md must define a `| R-{number:02d} |` row"))
    for rel in ("RULES.md", "docs/process/agent-workflow.md", "docs/process/lessons.md"):
        if read_text(root, rel) is None:
            out.append(Violation("R-12", rel, 1, "rules/workflow/lessons document is required"))
    notices = read_text(root, "THIRD-PARTY-NOTICES.md") or ""
    for plugin in ("Weftsh/opencode-github-triggers", "Weftsh/opencode-slack-notify"):
        if plugin not in notices:
            out.append(Violation("R-15", "THIRD-PARTY-NOTICES.md", 1, f"must record MIT plugin `{plugin}` for reuse (R-15)"))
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
    violations += check_ci_permissions(root, files)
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
