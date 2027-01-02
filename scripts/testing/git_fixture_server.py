#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Hostile git repositories over authenticated smart HTTPS, for scripts/testing/repo_checkout.py.

Runs only inside a throwaway container. Builds the fixture repositories, writes their commit IDs
to /tmp/refs.json and serves them through git-http-backend. Each request is logged to stderr
with whether it carried the expected test sentinel. Nothing here is a real credential.
"""

import base64
import http.server
import json
import os
import ssl
import subprocess
import sys
import time

ROOT = "/tmp/repos/acme"
EXPECTED = "Basic " + base64.b64encode(f"x-access-token:{os.environ['SENTINEL']}".encode()).decode()


def git(repo: str, *args: str, data: bytes | None = None) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@fixture.test",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@fixture.test")
    done = subprocess.run(["git", "--git-dir", repo, *args], input=data, capture_output=True,
                          env=env, check=True)
    return done.stdout.decode().strip()


def blob(repo: str, data: bytes) -> str:
    return git(repo, "hash-object", "-w", "--stdin", data=data)


def tree(repo: str, entries: list[tuple[str, str, str]]) -> str:
    """Raw tree object, so that names git itself would refuse can be served."""
    ordered = sorted(entries, key=lambda e: e[1].encode() + (b"/" if e[0] == "40000" else b""))
    raw = b"".join(f"{mode} {name}".encode() + b"\0" + bytes.fromhex(sha) for mode, name, sha in ordered)
    return git(repo, "hash-object", "-t", "tree", "-w", "--literally", "--stdin", data=raw)


def commit(repo: str, root: str, message: str, ref: str, *parents: str) -> str:
    args = ["commit-tree", root, "-m", message]
    for parent in parents:
        args += ["-p", parent]
    sha = git(repo, *args)
    git(repo, "update-ref", ref, sha)
    return sha


def make(name: str) -> str:
    repo = f"{ROOT}/{name}.git"
    subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=main", repo], check=True)
    git(repo, "config", "uploadpack.allowAnySHA1InWant", "true")
    git(repo, "config", "http.receivepack", "true")
    return repo


def simple(name: str, entries) -> str:
    repo = make(name)
    built = [(mode, path, blob(repo, data)) for mode, path, data in entries]
    return commit(repo, tree(repo, built), name, "refs/heads/main")


def build() -> dict:
    refs = {}

    sub = simple("submodule", [("100644", "s", b"submodule content\n")])

    repo = make("basic")
    directory = tree(repo, [("120000", "up", blob(repo, b"../README"))])
    scripts = tree(repo, [("100755", "run.sh", blob(repo, b"#!/bin/sh\necho ran\n"))])
    hooks = tree(repo, [("100755", "post-checkout", blob(repo, b"#!/bin/sh\ntouch /tmp/co/HOOKED\n"))])
    modules = b'[submodule "vendored"]\n\tpath = vendored\n\turl = https://git.fixture.test/acme/submodule.git\n'
    lfs = b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 64 + b"\nsize 12345\n"
    entries = [
        ("100644", "README", blob(repo, b"basic\n")),
        ("100644", ".gitmodules", blob(repo, modules)),
        ("100644", ".gitattributes", blob(repo, b"*.bin filter=lfs\n")),
        ("100644", ".lfsconfig", blob(repo, b"[lfs]\n\turl = https://other.fixture.test/lfs\n")),
        ("100644", "large.bin", blob(repo, lfs)),
        ("40000", "dir", directory),
        ("40000", "bin", scripts),
        ("40000", ".githooks", hooks),
        ("160000", "vendored", sub),
    ]
    root = tree(repo, entries)
    first = commit(repo, root, "first", "refs/heads/old-base")
    refs["basic_old"] = first
    refs["basic_main"] = commit(repo, root, "second", "refs/heads/main", first)
    git(repo, "update-ref", "-d", "refs/heads/old-base")
    refs["basic_feature"] = commit(repo, root, "feature", "refs/heads/feature/x", refs["basic_main"])
    refs["basic_fork"] = commit(repo, root, "fork", "refs/pull/7/head", refs["basic_main"])

    simple("abslink", [("120000", "l", b"/etc/passwd")])
    simple("escape", [("120000", "l", b"../../etc/passwd")])
    simple("chain", [("120000", "a", b"."), ("120000", "b", b"a/..")])
    simple("loop", [("120000", "a", b"b"), ("120000", "b", b"a")])
    simple("reenter", [("120000", "l", b"../repo/x")])
    simple("newline", [("100644", "a\nb", b"x\n")])

    # Review of PR #60: each climbs out through `p/q/a` (lexically one level down) and would come
    # back under the checkout directory, or through /proc, to a different place in the sandbox.
    for name, target in [("climbtmp", b"p/q/a/../../../tmp/co/repo/x"),
                         ("climbproc", b"p/q/a/../../../proc/self/cwd/etc/passwd")]:
        repo = make(name)
        q = tree(repo, [("120000", "a", blob(repo, b"../.."))])
        p = tree(repo, [("40000", "q", q)])
        root = tree(repo, [("40000", "p", p), ("120000", "b", blob(repo, target)),
                           ("100644", "x", blob(repo, b"x\n"))])
        commit(repo, root, name, "refs/heads/main")
    repo = make("chainok")
    v1 = tree(repo, [("100644", "f", blob(repo, b"one\n"))])
    v2 = tree(repo, [("100644", "f", blob(repo, b"two\n"))])
    versions = tree(repo, [("40000", "v1", v1), ("40000", "v2", v2)])
    root = tree(repo, [("40000", "versions", versions), ("120000", "current", blob(repo, b"versions/v2")),
                       ("120000", "latest", blob(repo, b"current/../v1"))])
    commit(repo, root, "chainok", "refs/heads/main")

    attributes = b"wide.txt working-tree-encoding=UTF-32\ncrlf.txt text eol=crlf\nid.txt ident\n"
    simple("attributes", [("100644", ".gitattributes", attributes), ("100644", "wide.txt", b"w\n" * 450_000),
                          ("100644", "crlf.txt", b"a\nb\n"), ("100644", "id.txt", b"$Id$\n")])

    for name, entry in [("dotgit", ".git"), ("dotgitcase", ".GiT")]:
        repo = make(name)
        inner = tree(repo, [("100644", "config", blob(repo, b"[core]\n\tfsmonitor = /bin/false\n"))])
        commit(repo, tree(repo, [("40000", entry, inner)]), name, "refs/heads/main")
    repo = make("dotdot")
    inner = tree(repo, [("100644", "x", blob(repo, b"x\n"))])
    commit(repo, tree(repo, [("40000", "..", inner)]), "dotdot", "refs/heads/main")

    simple("big", [("100644", "big", b"z" * 2_000_000)])
    simple("many", [("100644", f"f{i}", b"x\n") for i in range(30)])
    simple("bomb", [("100644", "expands", b"ab" * 20_000_000)])
    return refs


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def serve(self):
        auth = self.headers.get("Authorization")
        state = "none" if auth is None else ("sentinel" if auth == EXPECTED else "other")
        print(f"request host={self.headers.get('Host')} path={self.path} auth={state}", file=sys.stderr,
              flush=True)
        path, _, query = self.path.partition("?")
        if path.startswith("/acme/slow.git"):
            time.sleep(120)
            return
        if path.startswith("/acme/redirect.git"):
            self.send_response(302)
            self.send_header("Location", "https://other.fixture.test" + self.path.replace("redirect", "basic"))
            self.end_headers()
            return
        if state != "sentinel":
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="fixture"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length") or 0)
        env = dict(os.environ, GIT_PROJECT_ROOT="/tmp/repos", GIT_HTTP_EXPORT_ALL="1", PATH_INFO=path,
                   QUERY_STRING=query, REQUEST_METHOD=self.command,
                   CONTENT_TYPE=self.headers.get("Content-Type") or "", CONTENT_LENGTH=str(length),
                   HTTP_CONTENT_ENCODING=self.headers.get("Content-Encoding") or "",
                   GIT_PROTOCOL=self.headers.get("Git-Protocol") or "", REMOTE_USER="t")
        done = subprocess.run(["git", "http-backend"], input=self.rfile.read(length), capture_output=True, env=env)
        head, _, body = done.stdout.partition(b"\r\n\r\n")
        status, headers = 200, []
        for line in head.decode().split("\r\n"):
            key, _, value = line.partition(": ")
            if key.lower() == "status":
                status = int(value.split()[0])
            elif key:
                headers.append((key, value))
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = serve
    do_POST = serve


if __name__ == "__main__":
    os.makedirs(ROOT)
    refs = build()
    server = http.server.ThreadingHTTPServer(("0.0.0.0", 443), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("/certs/server.crt", "/certs/server.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    with open("/tmp/refs.json", "w") as out:
        json.dump(refs, out)
    server.serve_forever()
