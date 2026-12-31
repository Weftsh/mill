#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""HTTP + Postgres integration test for Stripe hosted-checkout billing webhooks.

Requires WEFT_TEST_DATABASE_URL to point at a disposable local Postgres. The script creates a
unique temporary schema, applies db/migrations (including 0004_billing.sql), seeds four
workspaces, builds `mill.http_service.main`, starts it on a loopback port with a non-secret
placeholder `STRIPE_WEBHOOK_SECRET` in the child env only, and drives signed Stripe webhook
fixtures using Python stdlib hmac for test fixture signatures only. It verifies signature and
timestamp rejection before mutation, valid checkout/subscription/invoice state changes,
idempotent replay, stale out-of-order protection, subscription replacement/old-subscription
ignore, canceled terminality, equal-second tie rules, nested API 2025-03-31.basil payload
shapes, incomplete-replacement protection, invoice line service-period precedence, unknown-event ignore, cross-workspace metadata/binding rejection, missing-config
fail-closed 503, observed oversized 413 refusal, metadata-only storage/logs and
temporary-schema cleanup. No real Stripe keys or live secrets are used.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/postgres_stripe_webhook.py
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

from postgres_schema import (  # noqa: E402 - reuse the redacting psql harness
    MIGRATIONS_DIR,
    CheckFailure,
    Psql,
    redact_secrets,
    url_redaction_hints,
)

HOST = "127.0.0.1"
WEBHOOK_PATH = "/webhooks/stripe"
TEST_WEBHOOK_SECRET = "local-billing-placeholder"
SEED_SQL = """
INSERT INTO workspace (id, name) VALUES
    ('ws_a', 'Workspace A'),
    ('ws_b', 'Workspace B'),
    ('ws_c', 'Workspace C'),
    ('ws_d', 'Workspace D');
"""
RAW_PAYLOAD_MARKER = "RAW_PAYLOAD_SHOULD_NOT_STORE"
FIXTURE_EMAIL = "fixture-person@example.invalid"
FIXTURE_CARD_MARKER = "card_fixture_4242"


def find_blood() -> str:
    override = os.environ.get("BLOOD")
    if override:
        return override
    home = Path.home() / ".blood" / "bin" / "blood"
    if home.exists():
        return str(home)
    import shutil

    which = shutil.which("blood")
    if which:
        return which
    raise CheckFailure("blood was not found; put it on PATH or set BLOOD")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((HOST, 0))
        return int(sock.getsockname()[1])


def sign_header(body: bytes, timestamp: int, *, secret: str = TEST_WEBHOOK_SECRET) -> str:
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.".encode("ascii") + body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={timestamp},v1={digest}"


def event_bytes(event_id: str, event_type: str, created: int, obj: dict[str, Any]) -> bytes:
    return json.dumps(
        {
            "id": event_id,
            "type": event_type,
            "created": created,
            "data": {"object": obj},
        },
        separators=(",", ":"),
    ).encode("utf-8")


class Client:
    def __init__(self, port: int):
        self.port = port

    def raw(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        stripe_signature: str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        headers = {"Connection": "close"}
        if body is not None:
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(body))
        if stripe_signature is not None:
            headers["Stripe-Signature"] = stripe_signature
        conn = http.client.HTTPConnection(HOST, self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
        finally:
            conn.close()


def wait_ready(client: Client, proc: subprocess.Popen[bytes], log_path: Path, redact) -> None:
    deadline = time.monotonic() + 20.0
    last = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise CheckFailure(
                f"service exited early with {proc.returncode}; logs: {redact(read_log(log_path))}"
            )
        try:
            status, _, _ = client.raw("GET", "/healthz")
            if status == 200:
                return
            last = f"status={status}"
        except Exception as exc:  # noqa: BLE001 - startup retry
            last = str(exc)
        time.sleep(0.1)
    raise CheckFailure(f"service did not become ready: {redact(last)}")


def read_log(path: Path) -> str:
    if path.exists():
        return path.read_text(encoding="utf-8", errors="replace")
    return ""


def scalar(psql: Psql, sql: str) -> str:
    return psql.scalar(sql)


def billing_row(psql: Psql, workspace_id: str) -> str:
    return scalar(
        psql,
        "SELECT COALESCE(stripe_customer_id, '') || '|' || COALESCE(stripe_subscription_id, '') || "
        "'|' || plan || '|' || server_quantity || '|' || status || '|' || "
        "COALESCE(extract(epoch from current_period_end)::bigint::text, '') || '|' || "
        "cancel_at_period_end || '|' || last_event_created "
        f"FROM workspace_billing WHERE workspace_id = '{workspace_id}';",
    )


def event_count(psql: Psql) -> str:
    return scalar(psql, "SELECT count(*) FROM stripe_webhook_event;")


def metadata_only_scan(psql: Psql) -> bool:
    forbidden_columns = {
        "email", "card", "card_last4", "payload", "raw_body", "body", "secret",
        "signature", "stripe_signature", "customer_name", "name",
    }
    cols = psql.rows(
        "SELECT table_name || ':' || column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() "
        "AND table_name IN ('workspace_billing', 'stripe_webhook_event');"
    )
    if any(row.split(":", 1)[1] in forbidden_columns for row in cols):
        return False
    rows = psql.rows(
        "SELECT row_to_json(b)::text FROM workspace_billing b "
        "UNION ALL SELECT row_to_json(e)::text FROM stripe_webhook_event e;"
    )
    forbidden_values = [
        FIXTURE_EMAIL, FIXTURE_CARD_MARKER, RAW_PAYLOAD_MARKER,
        "customer_details", "payment_method", "4242",
    ]
    for row in rows:
        for marker in forbidden_values:
            if marker in row:
                return False
    return True


def build_service(blood: str, binary: Path, redact) -> None:
    build = subprocess.run(
        [blood, "build", "mill.http_service.main", "-o", str(binary)],
        cwd=str(ROOT),
        env=os.environ.copy(),
        text=True,
        capture_output=True,
        timeout=300,
    )
    if build.returncode != 0:
        raise CheckFailure(f"blood build failed: {redact((build.stderr or build.stdout or '').strip())}")


def service_env(
    url: str,
    schema: str,
    port: int,
    *,
    include_secret: bool,
) -> dict[str, str]:
    env = os.environ.copy()
    env.update({
        "WEFT_DATABASE_URL": url,
        "WEFT_DATABASE_SCHEMA": schema,
        "FACTORY_HOOK_TOKEN": "local-test-hook-placeholder",
        "WEFT_HOOK_WORKSPACE_ID": "ws_a",
        "WEFT_HOOK_PROJECT_ID": "proj_a",
        "WEFT_HOOK_REPO_ID": "repo_a",
        "WEFT_HOOK_REPO": "Weftsh/mill",
        "WEFT_HTTP_PORT": str(port),
    })
    env.pop("STRIPE_WEBHOOK_SECRET", None)
    if include_secret:
        env["STRIPE_WEBHOOK_SECRET"] = TEST_WEBHOOK_SECRET
    return env


def main() -> int:
    url = os.environ.get("WEFT_TEST_DATABASE_URL")
    if not url:
        print(
            "WEFT_TEST_DATABASE_URL is not set.\n"
            "Start a disposable local Postgres and export WEFT_TEST_DATABASE_URL;\n"
            "never commit the URL. Then rerun: python3 scripts/testing/postgres_stripe_webhook.py",
            file=sys.stderr,
        )
        return 1

    schema = f"weft_billing_{os.getpid()}_{secrets.token_hex(6)}"
    if not re.fullmatch(r"weft_billing_[a-z0-9_]{1,64}", schema):
        print("internal error: unsafe schema name", file=sys.stderr)
        return 1

    psql: Psql | None = None
    created = False
    proc: subprocess.Popen[bytes] | None = None
    proc_nosecret: subprocess.Popen[bytes] | None = None
    passed = 0
    failed = 0
    try:
        psql = Psql(url)
        psql.schema = schema
        hints = list(url_redaction_hints(url)) + [TEST_WEBHOOK_SECRET]

        def redact(text: str) -> str:
            if not text:
                return ""
            return redact_secrets(psql.redact(text) if psql else text, hints)

        psql.run(f'CREATE SCHEMA "{schema}";', use_schema=False)
        created = True
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            psql.run(path.read_text(encoding="utf-8"))
        psql.run(SEED_SQL)

        def record(ok: bool, name: str) -> None:
            nonlocal passed, failed
            if ok:
                passed += 1
            else:
                failed += 1
            print(f"{'PASS' if ok else 'FAIL'} {name}")

        port = free_port()
        blood = find_blood()
        with tempfile.TemporaryDirectory(prefix="weft-billing-") as tmp:
            binary = Path(tmp) / "http_service"
            log_path = Path(tmp) / "service.log"
            build_service(blood, binary, redact)
            log_file = log_path.open("wb")
            proc = subprocess.Popen(
                [str(binary)],
                cwd=str(ROOT),
                env=service_env(url, schema, port, include_secret=True),
                stdout=subprocess.DEVNULL,
                stderr=log_file,
            )
            log_file.close()
            client = Client(port)
            wait_ready(client, proc, log_path, redact)

            now = int(time.time())

            def post(
                body: bytes,
                *,
                signature: str | None = None,
                header_value: str | None = None,
            ) -> tuple[int, dict[str, Any]]:
                sig = signature
                if sig is None and header_value is None:
                    sig = sign_header(body, now)
                headers = sig if sig is not None else header_value
                status, _, raw = client.raw(
                    "POST", WEBHOOK_PATH, body=body, stripe_signature=headers,
                )
                try:
                    parsed = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:  # noqa: BLE001
                    parsed = {}
                return status, parsed if isinstance(parsed, dict) else {}

            status, _, raw = client.raw("GET", "/healthz")
            record(
                status == 200
                and b"\"status\":\"ok\"" in raw
                and TEST_WEBHOOK_SECRET.encode() not in raw,
                "GET /healthz returns 200 metadata-only JSON without secrets",
            )

            valid_checkout = event_bytes(
                "evt_checkout_1",
                "checkout.session.completed",
                1700000100,
                {
                    "id": "cs_test_billing_1",
                    "customer": "cus_billing_a",
                    "subscription": "sub_billing_a",
                    "client_reference_id": "ws_a",
                    "customer_details": {"email": FIXTURE_EMAIL, "name": "Fixture Buyer"},
                    "payment_method_types": ["card"],
                    "card": {"last4": "4242", "marker": FIXTURE_CARD_MARKER},
                    "debug_raw_payload": RAW_PAYLOAD_MARKER,
                    "metadata": {"workspace_id": "ws_a", "plan": "hosted", "server_quantity": "3"},
                },
            )

            status, _, raw = client.raw("POST", WEBHOOK_PATH, body=valid_checkout)
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:  # noqa: BLE001
                body = {}
            record(
                status == 401
                and body.get("error") == "unauthorized"
                and event_count(psql) == "0"
                and scalar(psql, "SELECT count(*) FROM workspace_billing;") == "0",
                "missing Stripe-Signature returns 401 with no DB mutation",
            )

            bad_sig = f"t={now},v1={'a' * 64}"
            status, _ = post(valid_checkout, signature=bad_sig)
            record(
                status == 401
                and event_count(psql) == "0"
                and scalar(psql, "SELECT count(*) FROM workspace_billing;") == "0",
                "wrong Stripe signature returns 401 with no DB mutation",
            )

            stale_ts = now - 360
            stale_sig = sign_header(valid_checkout, stale_ts)
            status, _ = post(valid_checkout, signature=stale_sig)
            record(
                status == 401
                and event_count(psql) == "0"
                and scalar(psql, "SELECT count(*) FROM workspace_billing;") == "0",
                "stale Stripe timestamp returns 401 with no DB mutation",
            )

            future_ts = now + 360
            future_sig = sign_header(valid_checkout, future_ts)
            status, _ = post(valid_checkout, signature=future_sig)
            record(
                status == 401
                and event_count(psql) == "0"
                and scalar(psql, "SELECT count(*) FROM workspace_billing;") == "0",
                "future Stripe timestamp beyond tolerance returns 401",
            )

            malformed = b"{not json"
            status, body = post(malformed, signature=sign_header(malformed, now))
            record(
                status == 400
                and body.get("error") == "bad_request"
                and event_count(psql) == "0"
                and scalar(psql, "SELECT count(*) FROM workspace_billing;") == "0",
                "validly signed malformed JSON returns 400 with no DB mutation",
            )

            # Checkout session completes: activate workspace billing metadata.
            status, body = post(valid_checkout)
            record(
                status == 200
                and body.get("status") == "processed"
                and billing_row(psql, "ws_a")
                == "cus_billing_a|sub_billing_a|hosted|3|active||false|1700000100"
                and event_count(psql) == "1"
                and scalar(
                    psql,
                    "SELECT count(*) FROM stripe_webhook_event WHERE event_id = 'evt_checkout_1' "
                    "AND type = 'checkout.session.completed' AND workspace_id = 'ws_a' "
                    "AND stripe_customer_id = 'cus_billing_a' AND stripe_subscription_id = 'sub_billing_a' "
                    "AND object_id = 'cs_test_billing_1' AND status = 'active' AND event_created = 1700000100;",
                ) == "1",
                "valid checkout.session.completed activates workspace_billing with metadata only",
            )
            record(
                metadata_only_scan(psql),
                "billing tables store no raw payload, email or card fields/values",
            )

            # Duplicate event id is an idempotent no-op.
            duplicate_obj = json.loads(valid_checkout.decode("utf-8"))
            duplicate_obj["data"]["object"]["metadata"]["server_quantity"] = "9"
            duplicate_body = json.dumps(duplicate_obj, separators=(",", ":")).encode("utf-8")
            status, body = post(duplicate_body)
            record(
                status == 200
                and body.get("status") == "duplicate"
                and billing_row(psql, "ws_a")
                == "cus_billing_a|sub_billing_a|hosted|3|active||false|1700000100"
                and event_count(psql) == "1",
                "duplicate event id returns 200 duplicate with no double effect",
            )

            # Newer subscription update.
            sub_updated = event_bytes(
                "evt_sub_updated_2",
                "customer.subscription.updated",
                1700000200,
                {
                    "id": "sub_billing_a",
                    "customer": "cus_billing_a",
                    "status": "active",
                    "current_period_end": 1800000000,
                    "cancel_at_period_end": True,
                    "items": {"data": [{"quantity": 5}]},
                    "metadata": {"workspace_id": "ws_a", "plan": "hosted"},
                },
            )
            status, body = post(sub_updated)
            record(
                status == 200
                and body.get("status") == "processed"
                and billing_row(psql, "ws_a")
                == "cus_billing_a|sub_billing_a|hosted|5|active|1800000000|true|1700000200"
                and event_count(psql) == "2",
                "customer.subscription.updated stores quantity, period end and cancel flag",
            )

            # Stale older event must not overwrite newer state.
            stale_event = event_bytes(
                "evt_sub_stale_1",
                "customer.subscription.updated",
                1700000150,
                {
                    "id": "sub_billing_a",
                    "customer": "cus_billing_a",
                    "status": "past_due",
                    "current_period_end": 1700000150,
                    "cancel_at_period_end": False,
                    "items": {"data": [{"quantity": 9}]},
                    "metadata": {"workspace_id": "ws_a", "plan": "hosted"},
                },
            )
            status, body = post(stale_event)
            record(
                status == 200
                and body.get("status") == "ignored"
                and billing_row(psql, "ws_a")
                == "cus_billing_a|sub_billing_a|hosted|5|active|1800000000|true|1700000200",
                "out-of-order older event does not overwrite newer subscription state",
            )

            # Unknown event type: 200 ignored and no mutation (not even an event row).
            unknown_event = event_bytes(
                "evt_unknown_1",
                "customer.created",
                1700000300,
                {
                    "id": "cus_billing_unknown",
                    "email": FIXTURE_EMAIL,
                    "card": {"last4": "4242"},
                    "metadata": {"workspace_id": "ws_a"},
                },
            )
            before_events = event_count(psql)
            before_billing = billing_row(psql, "ws_a")
            status, body = post(unknown_event)
            record(
                status == 200
                and body.get("status") == "ignored"
                and event_count(psql) == before_events
                and billing_row(psql, "ws_a") == before_billing,
                "unknown event type returns 200 ignored with no DB mutation",
            )

            # invoice.payment_failed -> past_due; invoice.paid -> active.
            invoice_failed = event_bytes(
                "evt_invoice_failed_3",
                "invoice.payment_failed",
                1700000400,
                {
                    "id": "in_billing_1",
                    "customer": "cus_billing_a",
                    "subscription": "sub_billing_a",
                    "period_end": 1700000000,
                    "current_period_end": 1700000000,
                    "lines": {"data": [{"period": {"end": 1800000400}}]},
                    "customer_email": FIXTURE_EMAIL,
                    "metadata": {"workspace_id": "ws_a"},
                },
            )
            status, body = post(invoice_failed)
            record(
                status == 200
                and body.get("status") == "processed"
                and billing_row(psql, "ws_a")
                == "cus_billing_a|sub_billing_a|hosted|5|past_due|1800000400|true|1700000400",
                "invoice.payment_failed sets past_due and stores line service period end",
            )
            invoice_paid = event_bytes(
                "evt_invoice_paid_4",
                "invoice.paid",
                1700000500,
                {
                    "id": "in_billing_2",
                    "customer": "cus_billing_a",
                    "subscription": "sub_billing_a",
                    "period_end": 1700000000,
                    "current_period_end": 1700000000,
                    "parent": {"subscription_details": {
                        "metadata": {"workspace_id": "ws_a", "plan": "hosted"},
                    }},
                    "lines": {"data": [{"period": {"end": 1800000500}}]},
                },
            )
            status, body = post(invoice_paid)
            record(
                status == 200
                and body.get("status") == "processed"
                and billing_row(psql, "ws_a")
                == "cus_billing_a|sub_billing_a|hosted|5|active|1800000500|true|1700000500",
                "invoice.paid restores active status and stores line service period end",
            )

            # Subscription deleted -> canceled.
            sub_deleted = event_bytes(
                "evt_sub_deleted_5",
                "customer.subscription.deleted",
                1700000600,
                {
                    "id": "sub_billing_a",
                    "customer": "cus_billing_a",
                    "status": "active",
                    "metadata": {"workspace_id": "ws_a"},
                },
            )
            status, body = post(sub_deleted)
            record(
                status == 200
                and body.get("status") == "processed"
                and billing_row(psql, "ws_a")
                == "cus_billing_a|sub_billing_a|hosted|5|canceled|1800000500|true|1700000600",
                "customer.subscription.deleted sets billing status canceled",
            )

            # Cross-workspace metadata mismatch inside one event -> 400, no mutation.
            before_events = event_count(psql)
            before_a = billing_row(psql, "ws_a")
            mismatch = event_bytes(
                "evt_mismatch_6",
                "checkout.session.completed",
                1700000700,
                {
                    "id": "cs_test_billing_2",
                    "customer": "cus_billing_b",
                    "subscription": "sub_billing_b",
                    "client_reference_id": "ws_b",
                    "metadata": {"workspace_id": "ws_a", "plan": "hosted"},
                },
            )
            status, body = post(mismatch)
            record(
                status == 400
                and body.get("error") == "bad_request"
                and event_count(psql) == before_events
                and billing_row(psql, "ws_a") == before_a
                and scalar(psql, "SELECT count(*) FROM workspace_billing WHERE workspace_id = 'ws_b';") == "0",
                "cross-workspace metadata mismatch returns 400 with no mutation",
            )

            # Cross-workspace binding mismatch: ws_b event cannot claim ws_a's customer/subscription.
            bind_mismatch = event_bytes(
                "evt_bind_mismatch_7",
                "invoice.paid",
                1700000800,
                {
                    "id": "in_billing_3",
                    "customer": "cus_billing_a",
                    "subscription": "sub_billing_a",
                    "metadata": {"workspace_id": "ws_b"},
                },
            )
            status, body = post(bind_mismatch)
            record(
                status == 200
                and body.get("status") == "ignored"
                and event_count(psql) == before_events
                and billing_row(psql, "ws_a") == before_a
                and scalar(psql, "SELECT count(*) FROM workspace_billing WHERE workspace_id = 'ws_b';") == "0",
                "cross-workspace customer/subscription binding is ignored with no mutation",
            )

            missing_ws = event_bytes(
                "evt_missing_ws_8",
                "invoice.paid",
                1700000900,
                {
                    "id": "in_billing_4",
                    "customer": "cus_billing_a",
                    "subscription": "sub_billing_a",
                    "metadata": {},
                },
            )
            status, body = post(missing_ws)
            record(
                status == 400
                and body.get("error") == "bad_request"
                and event_count(psql) == before_events
                and billing_row(psql, "ws_a") == before_a,
                "missing workspace metadata returns 400 with no mutation",
            )

            # Oversized body (> 256 KiB) refused before mutation. Must actually observe 413;
            # repeated connection failures do not count as a pass.
            huge = b"{" + b" " * 270000 + b"}"
            huge_sig = sign_header(huge, now)
            huge_status = 0
            for _attempt in range(2):
                try:
                    huge_status, _ = post(huge, signature=huge_sig)
                    break
                except (http.client.HTTPException, ConnectionError, OSError):
                    continue
            record(
                huge_status == 413
                and event_count(psql) == before_events
                and billing_row(psql, "ws_a") == before_a,
                "oversized webhook body (> 256 KiB) returns observed 413 with no mutation",
            )

            # Missing STRIPE_WEBHOOK_SECRET fails closed 503 with no secret and no mutation.
            port2 = free_port()
            log_path2 = Path(tmp) / "service-nosecret.log"
            log_file2 = log_path2.open("wb")
            proc_nosecret = subprocess.Popen(
                [str(binary)],
                cwd=str(ROOT),
                env=service_env(url, schema, port2, include_secret=False),
                stdout=subprocess.DEVNULL,
                stderr=log_file2,
            )
            log_file2.close()
            client2 = Client(port2)
            wait_ready(client2, proc_nosecret, log_path2, redact)
            status2, _, _ = client2.raw(
                "POST",
                WEBHOOK_PATH,
                body=valid_checkout,
                stripe_signature=sign_header(valid_checkout, int(time.time())),
            )
            record(
                status2 == 503
                and event_count(psql) == before_events
                and billing_row(psql, "ws_a") == before_a,
                "missing STRIPE_WEBHOOK_SECRET fails closed 503 with no mutation",
            )
            proc_nosecret.terminate()
            try:
                proc_nosecret.wait(timeout=10)
                rc2 = proc_nosecret.returncode
            except subprocess.TimeoutExpired:
                proc_nosecret.kill()
                proc_nosecret.wait(timeout=5)
                rc2 = -9
            proc_nosecret = None
            log_text2 = read_log(log_path2)
            record(
                rc2 in (0, 143, -15)
                and TEST_WEBHOOK_SECRET not in log_text2
                and FIXTURE_EMAIL not in log_text2
                and RAW_PAYLOAD_MARKER not in log_text2
                and "weft-http listening" in log_text2,
                "missing-config service stops cleanly and logs contain no secret or payload",
            )

            # Regression 1: a new subscription purchase replaces the old binding; late events
            # for the superseded old subscription cannot overwrite the new active state.
            resub_checkout = event_bytes(
                "evt_ws_a_resub_1",
                "checkout.session.completed",
                1700001000,
                {
                    "id": "cs_resub_1",
                    "customer": "cus_billing_a",
                    "subscription": "sub_billing_new",
                    "client_reference_id": "ws_a",
                    "metadata": {"workspace_id": "ws_a", "plan": "hosted", "server_quantity": "2"},
                },
            )
            status, body = post(resub_checkout)
            record(
                status == 200
                and body.get("status") == "processed"
                and billing_row(psql, "ws_a")
                == "cus_billing_a|sub_billing_new|hosted|2|active||false|1700001000",
                "checkout for a new subscription replaces the old binding",
            )
            old_deleted = event_bytes(
                "evt_ws_a_old_deleted_1",
                "customer.subscription.deleted",
                1700001100,
                {
                    "id": "sub_billing_a",
                    "customer": "cus_billing_a",
                    "status": "active",
                    "metadata": {"workspace_id": "ws_a"},
                },
            )
            status, body = post(old_deleted)
            record(
                status == 200
                and body.get("status") == "ignored"
                and billing_row(psql, "ws_a")
                == "cus_billing_a|sub_billing_new|hosted|2|active||false|1700001000"
                and scalar(
                    psql,
                    "SELECT count(*) FROM stripe_webhook_event "
                    "WHERE event_id = 'evt_ws_a_old_deleted_1';",
                ) == "1",
                "deletion of the superseded subscription is recorded but ignored",
            )
            old_invoice = event_bytes(
                "evt_ws_a_old_invoice_1",
                "invoice.paid",
                1700001200,
                {
                    "id": "in_old_1",
                    "customer": "cus_billing_a",
                    "subscription": "sub_billing_a",
                    "lines": {"data": [{"period": {"end": 1800001200}}]},
                    "metadata": {"workspace_id": "ws_a"},
                },
            )
            status, body = post(old_invoice)
            record(
                status == 200
                and body.get("status") == "ignored"
                and billing_row(psql, "ws_a")
                == "cus_billing_a|sub_billing_new|hosted|2|active||false|1700001000",
                "invoice.paid for the superseded subscription is ignored",
            )

            # Regression 2: canceled is terminal for the same subscription id.
            new_deleted = event_bytes(
                "evt_ws_a_new_deleted_1",
                "customer.subscription.deleted",
                1700001300,
                {
                    "id": "sub_billing_new",
                    "customer": "cus_billing_a",
                    "status": "active",
                    "metadata": {"workspace_id": "ws_a"},
                },
            )
            status, body = post(new_deleted)
            record(
                status == 200
                and body.get("status") == "processed"
                and billing_row(psql, "ws_a")
                == "cus_billing_a|sub_billing_new|hosted|2|canceled||false|1700001300",
                "current subscription deletion sets canceled",
            )
            canceled_invoice = event_bytes(
                "evt_ws_a_new_invoice_after_cancel_1",
                "invoice.paid",
                1700001400,
                {
                    "id": "in_after_cancel_1",
                    "customer": "cus_billing_a",
                    "subscription": "sub_billing_new",
                    "lines": {"data": [{"period": {"end": 1800001400}}]},
                    "metadata": {"workspace_id": "ws_a"},
                },
            )
            status, body = post(canceled_invoice)
            record(
                status == 200
                and body.get("status") == "ignored"
                and billing_row(psql, "ws_a")
                == "cus_billing_a|sub_billing_new|hosted|2|canceled||false|1700001300",
                "invoice.paid cannot reactivate a canceled subscription id",
            )

            # Regression 3: Stripe API 2025-03-31.basil nested shapes and equal-second tie rule.
            ws_c_checkout = event_bytes(
                "evt_ws_c_checkout_1",
                "checkout.session.completed",
                1700002000,
                {
                    "id": "cs_c_1",
                    "customer": "cus_c",
                    "subscription": "sub_c_1",
                    "client_reference_id": "ws_c",
                    "metadata": {"workspace_id": "ws_c", "plan": "hosted", "server_quantity": "1"},
                },
            )
            status, body = post(ws_c_checkout)
            nested_sub = event_bytes(
                "evt_ws_c_nested_sub_1",
                "customer.subscription.updated",
                1700002100,
                {
                    "id": "sub_c_1",
                    "customer": "cus_c",
                    "status": "active",
                    "items": {"data": [
                        {"quantity": 3, "current_period_end": 1800002100},
                    ]},
                    "metadata": {"workspace_id": "ws_c", "plan": "hosted"},
                },
            )
            status_sub, body_sub = post(nested_sub)
            record(
                status == 200
                and status_sub == 200
                and body_sub.get("status") == "processed"
                and billing_row(psql, "ws_c")
                == "cus_c|sub_c_1|hosted|3|active|1800002100|false|1700002100",
                "nested items current_period_end and quantity are read for subscriptions",
            )
            nested_invoice = event_bytes(
                "evt_ws_c_nested_invoice_1",
                "invoice.paid",
                1700002200,
                {
                    "id": "in_c_1",
                    "customer": "cus_c",
                    "parent": {"subscription_details": {
                        "subscription": "sub_c_1",
                        "metadata": {"workspace_id": "ws_c", "plan": "hosted"},
                    }},
                    "lines": {"data": [{"period": {"end": 1800002200}}]},
                },
            )
            status, body = post(nested_invoice)
            record(
                status == 200
                and body.get("status") == "processed"
                and billing_row(psql, "ws_c")
                == "cus_c|sub_c_1|hosted|3|active|1800002200|false|1700002200",
                "nested parent.subscription_details.subscription is read for invoices",
            )
            tie_incomplete = event_bytes(
                "evt_ws_c_tie_incomplete_1",
                "customer.subscription.created",
                1700002200,
                {
                    "id": "sub_c_1",
                    "customer": "cus_c",
                    "status": "incomplete",
                    "items": {"data": [{"quantity": 3}]},
                    "metadata": {"workspace_id": "ws_c", "plan": "hosted"},
                },
            )
            status, body = post(tie_incomplete)
            record(
                status == 200
                and body.get("status") == "ignored"
                and billing_row(psql, "ws_c")
                == "cus_c|sub_c_1|hosted|3|active|1800002200|false|1700002200",
                "equal-second incomplete subscription.created cannot downgrade active state",
            )

            # Regression 4: an incomplete second subscription cannot displace an active one;
            # its deletion/expiry also cannot overwrite, and the old subscription renewal still
            # applies. Invoice service period comes from line periods, not top-level period_end.
            ws_d_checkout = event_bytes(
                "evt_ws_d_checkout_old",
                "checkout.session.completed",
                1700003000,
                {
                    "id": "cs_d_old",
                    "customer": "cus_d",
                    "subscription": "sub_d_old",
                    "client_reference_id": "ws_d",
                    "metadata": {"workspace_id": "ws_d", "plan": "hosted", "server_quantity": "1"},
                },
            )
            status, body = post(ws_d_checkout)
            incomplete_new = event_bytes(
                "evt_ws_d_incomplete_created",
                "customer.subscription.created",
                1700003100,
                {
                    "id": "sub_d_new",
                    "customer": "cus_d",
                    "status": "incomplete",
                    "items": {"data": [{"quantity": 2}]},
                    "metadata": {"workspace_id": "ws_d", "plan": "hosted"},
                },
            )
            status_inc, body_inc = post(incomplete_new)
            record(
                status == 200
                and status_inc == 200
                and body_inc.get("status") == "ignored"
                and billing_row(psql, "ws_d")
                == "cus_d|sub_d_old|hosted|1|active||false|1700003000"
                and scalar(
                    psql,
                    "SELECT count(*) FROM stripe_webhook_event "
                    "WHERE event_id = 'evt_ws_d_incomplete_created';",
                ) == "1",
                "incomplete second subscription is recorded but cannot replace active binding",
            )
            incomplete_deleted = event_bytes(
                "evt_ws_d_incomplete_deleted",
                "customer.subscription.deleted",
                1700003200,
                {
                    "id": "sub_d_new",
                    "customer": "cus_d",
                    "status": "active",
                    "metadata": {"workspace_id": "ws_d"},
                },
            )
            status, body = post(incomplete_deleted)
            record(
                status == 200
                and body.get("status") == "ignored"
                and billing_row(psql, "ws_d")
                == "cus_d|sub_d_old|hosted|1|active||false|1700003000",
                "deletion of an ignored incomplete subscription cannot overwrite binding",
            )
            old_invoice_after_incomplete = event_bytes(
                "evt_ws_d_old_invoice_line_period",
                "invoice.paid",
                1700003300,
                {
                    "id": "in_d_old",
                    "customer": "cus_d",
                    "subscription": "sub_d_old",
                    "period_end": 1700000000,
                    "current_period_end": 1700000000,
                    "lines": {"data": [{"period": {"end": 1800003300}}]},
                    "metadata": {"workspace_id": "ws_d"},
                },
            )
            status, body = post(old_invoice_after_incomplete)
            record(
                status == 200
                and body.get("status") == "processed"
                and billing_row(psql, "ws_d")
                == "cus_d|sub_d_old|hosted|1|active|1800003300|false|1700003300",
                "old subscription invoice still applies and stores line service period end",
            )

            # Stop main service and verify metadata-only logs.
            proc.terminate()
            try:
                rc = proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
                rc = -9
            proc = None
            log_text = read_log(log_path)
            record(
                rc in (0, 143, -15)
                and TEST_WEBHOOK_SECRET not in log_text
                and FIXTURE_EMAIL not in log_text
                and FIXTURE_CARD_MARKER not in log_text
                and RAW_PAYLOAD_MARKER not in log_text
                and "4242" not in log_text
                and "postgres://" not in log_text
                and "Stripe-Signature" not in log_text
                and "weft-http listening" in log_text
                and "weft-http route=3 status=200" in log_text
                and "weft-http route=3 status=401" in log_text
                and "weft-http route=3 status=400" in log_text,
                "service logs are metadata-only without secret, signature, payload, email or card",
            )
            record(
                metadata_only_scan(psql),
                "final DB scan confirms no raw payload, email or card fields/values",
            )

            print(f"INTEGRATION: {passed} passed, {failed} failed")
        code = 0 if failed == 0 else 1
    except Exception as exc:  # noqa: BLE001 - fail with a redacted message
        message = str(exc)
        if psql is not None:
            message = redact_secrets(psql.redact(message), url_redaction_hints(url) + [TEST_WEBHOOK_SECRET])
        else:
            message = redact_secrets(message, url_redaction_hints(url) + [TEST_WEBHOOK_SECRET])
        print(f"FAIL: {message}")
        code = 1
    finally:
        for child in (proc, proc_nosecret):
            if child is not None and child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
        if created and psql is not None:
            try:
                cleanup = psql.run(
                    f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;',
                    use_schema=False,
                    check=False,
                    timeout=30,
                )
            except Exception as exc:  # noqa: BLE001 - never traceback with unredacted output
                print(f"FAIL cleanup temporary schema: {redact_secrets(str(exc), url_redaction_hints(url) + [TEST_WEBHOOK_SECRET])}")
                code = 1
            else:
                if cleanup.returncode == 0:
                    print("PASS cleanup temporary schema")
                else:
                    detail = redact_secrets(
                        (cleanup.stderr or cleanup.stdout or "").strip(),
                        url_redaction_hints(url) + [TEST_WEBHOOK_SECRET],
                    )
                    print(f"FAIL cleanup temporary schema: {detail}")
                    code = 1
    return code


if __name__ == "__main__":
    sys.exit(main())
