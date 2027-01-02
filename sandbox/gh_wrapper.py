#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Fail-closed `gh` wrapper over the per-attempt GitHub broker (ADR-0041, INV-SEC-7).

Only WEFT_GH_BROKER_URL (fixed http://weft-github:8080) and WEFT_GH_BROKER_TOKEN (opaque
per-grant wgb_ token) authenticate these requests. GH_TOKEN/GITHUB_TOKEN are ignored and a raw
GitHub credential is never read or printed. Supported commands only:

  gh issue comment <n> --body <text>       -> POST   /v1/issues/<n>/comments
  gh pr comment <n> --body <text>          -> POST   /v1/issues/<n>/comments (with X-Weft-Head)
  gh issue edit <n> --add-label <label>    -> POST   /v1/issues/<n>/labels
  gh issue edit <n> --remove-label <label> -> DELETE /v1/issues/<n>/labels
  gh pr edit <n> --add-label <label>       -> POST   /v1/issues/<n>/labels (with X-Weft-Head)
  gh pr edit <n> --remove-label <label>    -> DELETE /v1/issues/<n>/labels (with X-Weft-Head)
  gh issue view <n> [--json <fields>]      -> GET    /v1/issues/<n>
  gh pr view <n> [--json <fields>]         -> GET    /v1/pulls/<n> (with X-Weft-Head)
  gh pr diff <n>                           -> GET    /v1/pulls/<n>/files (with X-Weft-Head)

Everything else fails closed. `view` prints the broker's GitHub JSON (optionally top-level field
projection); `pr diff` prints the broker's `/pulls/<n>/files` JSON rather than a unified patch.
The PR head header comes from the checked-out `/workspace/.git/HEAD` (no extra secret or env).
"""

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

MAX_BODY_BYTES = 65536
MAX_RESPONSE_BYTES = 1048576
MAX_LABEL_BYTES = 50
MAX_ITEM_NUMBER = 2147483647
TOKEN_RE = re.compile(r"^wgb_[0-9a-f]{64}$")
HEAD_RE = re.compile(r"^[0-9a-f]{40}$")
FIELDS_RE = re.compile(r"^[A-Za-z0-9_]{1,64}(?:,[A-Za-z0-9_]{1,64}){0,31}$")
ERROR_RE = re.compile(r"^[a-z_]{1,32}$")


class Refused(Exception):
    pass


def fail(message):
    raise Refused(message)


def broker_url():
    raw = os.environ.get("WEFT_GH_BROKER_URL", "").strip()
    if not raw:
        fail("WEFT_GH_BROKER_URL is not set")
    try:
        parts = urllib.parse.urlsplit(raw)
        port = parts.port
    except ValueError:
        fail("WEFT_GH_BROKER_URL is invalid")
    if (
        parts.scheme != "http"
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or parts.path not in ("", "/")
    ):
        fail("WEFT_GH_BROKER_URL is invalid")
    host = parts.hostname or ""
    if host == "weft-github":
        if port != 8080:
            fail("WEFT_GH_BROKER_URL is invalid")
    elif host not in ("127.0.0.1", "localhost"):
        fail("WEFT_GH_BROKER_URL is invalid")
    return f"http://{host}:{port if port is not None else 80}"


def broker_token():
    token = os.environ.get("WEFT_GH_BROKER_TOKEN", "")
    if not TOKEN_RE.fullmatch(token):
        fail("WEFT_GH_BROKER_TOKEN is missing or invalid")
    return token


def read_bounded(path, limit):
    try:
        with open(path, "r", encoding="ascii") as handle:
            return handle.read(limit + 1)
    except (OSError, UnicodeError):
        return ""


def resolve_head(gitdir):
    head = read_bounded(os.path.join(gitdir, "HEAD"), 256).strip()
    if HEAD_RE.fullmatch(head):
        return head
    if not head.startswith("ref:"):
        return None
    ref = head[4:].strip()
    if not ref or ref.startswith("/") or ".." in ref:
        return None
    value = read_bounded(os.path.join(gitdir, *ref.split("/")), 256).strip()
    if HEAD_RE.fullmatch(value):
        return value
    packed = read_bounded(os.path.join(gitdir, "packed-refs"), MAX_RESPONSE_BYTES)
    for line in packed.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref and HEAD_RE.fullmatch(parts[0]):
            return parts[0]
    return None


def workspace_head():
    roots = []
    if os.path.isdir("/workspace"):
        roots.append("/workspace")
    roots.append(os.getcwd())
    for root in roots:
        cur = os.path.abspath(root)
        for _ in range(8):
            marker = os.path.join(cur, ".git")
            if os.path.isdir(marker):
                head = resolve_head(marker)
                if head:
                    return head
            elif os.path.isfile(marker):
                pointer = read_bounded(marker, 512).strip()
                if pointer.startswith("gitdir: "):
                    target = pointer[8:].strip()
                    if not os.path.isabs(target):
                        target = os.path.normpath(os.path.join(cur, target))
                    if os.path.isdir(target):
                        head = resolve_head(target)
                        if head:
                            return head
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    fail("PR head is unavailable (workspace checkout missing)")


def parse_number(text):
    if not text.isdigit():
        fail("invalid number")
    number = int(text)
    if number < 1 or number > MAX_ITEM_NUMBER:
        fail("invalid number")
    return number


def valid_label(label):
    if not 1 <= len(label.encode("utf-8")) <= MAX_LABEL_BYTES:
        fail("unsupported label")
    if label[0] == " " or label[-1] == " ":
        fail("unsupported label")
    for char in label:
        if ord(char) < 0x20 or ord(char) >= 0x7F:
            fail("unsupported label")


def parse_command(argv):
    if len(argv) < 3 or argv[0] not in ("issue", "pr"):
        fail("unsupported command")
    group = argv[0]
    action = argv[1]
    is_pull = group == "pr"
    if action == "comment":
        number = parse_number(argv[2])
        rest = argv[3:]
        if len(rest) != 2 or rest[0] != "--body":
            fail("unsupported command")
        body = rest[1]
        if len(body.encode("utf-8")) > MAX_BODY_BYTES:
            fail("comment body too large")
        return ("POST", f"/v1/issues/{number}/comments", {"body": body}, is_pull, "")
    if action == "edit":
        number = parse_number(argv[2])
        rest = argv[3:]
        if len(rest) != 2 or rest[0] not in ("--add-label", "--remove-label"):
            fail("unsupported command")
        label = rest[1]
        valid_label(label)
        method = "POST" if rest[0] == "--add-label" else "DELETE"
        return (method, f"/v1/issues/{number}/labels", {"label": label}, is_pull, "")
    if action == "view":
        number = parse_number(argv[2])
        rest = argv[3:]
        fields = ""
        if rest:
            if len(rest) != 2 or rest[0] != "--json" or not FIELDS_RE.fullmatch(rest[1]):
                fail("unsupported command")
            fields = rest[1]
        path = f"/v1/pulls/{number}" if is_pull else f"/v1/issues/{number}"
        return ("GET", path, None, is_pull, fields)
    if action == "diff" and is_pull:
        number = parse_number(argv[2])
        if len(argv) != 3:
            fail("unsupported command")
        return ("GET", f"/v1/pulls/{number}/files", None, True, "")
    fail("unsupported command")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def call(url, token, method, path, payload, head):
    data = None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "weft-gh-wrapper/0.1",
    }
    if payload is not None:
        data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if head is not None:
        headers["X-Weft-Head"] = head
    request = urllib.request.Request(url + path, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=30) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                fail("broker response too large")
            return body
    except urllib.error.HTTPError as error:
        code = ""
        try:
            raw = error.read(1024)
            doc = json.loads(raw.decode("utf-8"))
            candidate = doc.get("error") if isinstance(doc, dict) else None
            if isinstance(candidate, str) and ERROR_RE.fullmatch(candidate):
                code = candidate
        except Exception:
            code = ""
        if code:
            fail(f"broker refused the request ({code})")
        fail(f"broker refused the request (HTTP {error.code})")
    except (urllib.error.URLError, OSError, TimeoutError):
        fail("broker unavailable")


def project(body, fields):
    try:
        doc = json.loads(body.decode("utf-8"))
    except (UnicodeError, ValueError):
        fail("broker returned invalid JSON")
    if not isinstance(doc, dict):
        fail("broker returned invalid JSON")
    out = {}
    for field in fields.split(","):
        if field in doc:
            out[field] = doc[field]
    return json.dumps(out, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def run(argv):
    method, path, payload, is_pull, fields = parse_command(argv)
    url = broker_url()
    token = broker_token()
    head = workspace_head() if is_pull else None
    body = call(url, token, method, path, payload, head)
    if fields:
        body = project(body, fields)
    if not body.endswith(b"\n"):
        body += b"\n"
    sys.stdout.buffer.write(body)
    sys.stdout.buffer.flush()


def main(argv):
    if len(argv) == 1:
        sys.stderr.write("gh: unsupported command; brokered gh supports comment/edit/view/diff\n")
        return 2
    try:
        run(argv[1:])
        return 0
    except Refused as error:
        sys.stderr.write(f"gh: {error}\n")
        return 1
    except Exception:
        sys.stderr.write("gh: broker request failed\n")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
