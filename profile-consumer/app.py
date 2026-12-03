#!/usr/bin/env python3
"""
profile-consumer — Minimal REST service for PUT /consumers/{uuid}/profiles

Implements the combined profile upload endpoint that Candlepin itself does not
provide. subscription-manager checks for the "combined_reporting" capability
via GET /status before attempting this call.

Requirements (from task):
  1) Verify {consumer_uuid} is a valid UUID of a registered consumer
  2) Verify uploaded body is valid JSON
  3) Implemented in Python

Behaviour:
  - PUT /candlepin/consumers/<uuid>/profiles  -> 204 on success
  - PUT /consumers/<uuid>/profiles            -> 204 on success (no prefix)
  - Invalid UUID format                       -> 400
  - UUID not found (via Candlepin REST API)   -> 404
  - Invalid JSON body                         -> 400
  - Method not allowed                        -> 405
  - Health check GET /health or /candlepin/status passthrough not needed

Consumer existence is verified via Candlepin REST API (GET /consumers/{uuid})
using Basic Auth (admin/admin by default). This avoids direct database access,
which is fragile across DB types (PostgreSQL vs MariaDB) and schema changes.
"""

import base64
import json
import os
import re
import ssl
import uuid
import logging
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("profile-consumer")

# ---------------------------------------------------------------------------
# Candlepin REST API configuration
# ---------------------------------------------------------------------------
# In the pod, candlepin-app is reachable at http://localhost:8080/candlepin
# (plain HTTP, no TLS). For external or HTTPS deployments, override via env.
CANDLEPIN_URL = os.environ.get("CANDLEPIN_URL", "http://localhost:8080/candlepin")
CANDLEPIN_USER = os.environ.get("CANDLEPIN_USER", "admin")
CANDLEPIN_PASSWORD = os.environ.get("CANDLEPIN_PASSWORD", "admin")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Regex for the combined profile endpoint (with and without /candlepin prefix)
PROFILE_RE = re.compile(r"^(?:/candlepin)?/consumers/([^/]+)/profiles/?$")

def is_valid_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
        return True
    except (ValueError, AttributeError):
        return False

def consumer_exists(consumer_uuid: str) -> tuple[bool, int | None, bytes | None]:
    """
    Check if consumer_uuid exists via Candlepin REST API.
    GET {CANDLEPIN_URL}/consumers/{uuid} with Basic Auth (admin/admin).

    Returns a tuple (exists, error_code, error_body):
      - (True, None, None) on 200 – consumer exists
      - (False, 404, body) on 404 – not found
      - (False, code, body) for other HTTP errors (401, 5xx, …) – pass-through
      - (False, 502, body) for network/timeout errors – Bad Gateway

    error_body is raw bytes (JSON) ready to send to the client. For HTTPError
    we try to preserve Candlepin's original body; for network errors we
    synthesize a JSON error. This avoids masking upstream errors as 404.
    """
    # Validate UUID format locally first, but return via the same tuple so
    # the caller can unify error handling. This satisfies the requirement to
    # verify UUID while still allowing proper error propagation.
    if not is_valid_uuid(consumer_uuid):
        log.info("Invalid UUID format: %s", consumer_uuid)
        body = json.dumps({"error": "Invalid consumer UUID"}).encode()
        return False, 400, body

    url = f"{CANDLEPIN_URL.rstrip('/')}/consumers/{consumer_uuid}"
    # Basic Auth header
    auth_str = f"{CANDLEPIN_USER}:{CANDLEPIN_PASSWORD}"
    auth_b64 = base64.b64encode(auth_str.encode()).decode()
    headers = {
        "Authorization": f"Basic {auth_b64}",
        "Accept": "application/json",
    }
    req = urllib.request.Request(url, headers=headers, method="GET")

    # For HTTPS with self-signed cert (e.g. https://localhost:8443), disable verification
    ctx = None
    if url.startswith("https://"):
        ctx = ssl._create_unverified_context()

    try:
        with urllib.request.urlopen(req, context=ctx, timeout=5) as resp:
            # 200 means consumer exists
            log.info("Candlepin API lookup for %s: 200 found", consumer_uuid)
            return True, None, None
    except urllib.error.HTTPError as e:
        # Preserve Candlepin's original body if available, otherwise synthesize
        try:
            orig_body = e.read()
            if orig_body:
                body = orig_body
            else:
                body = json.dumps({"error": f"Candlepin error: {e.code} {e.reason}"}).encode()
        except Exception:
            body = json.dumps({"error": f"Candlepin error: {e.code} {e.reason}"}).encode()
        if e.code == 404:
            log.info("Candlepin API lookup for %s: 404 not found", consumer_uuid)
        elif e.code == 401:
            log.warning("Candlepin API auth failed for %s: 401 (check CANDLEPIN_USER/PASSWORD)", consumer_uuid)
        else:
            log.warning("Candlepin API lookup for %s failed: HTTP %s %s", consumer_uuid, e.code, e.reason)
        return False, e.code, body
    except Exception as e:
        log.warning("Candlepin API lookup failed for %s: %s", consumer_uuid, e)
        body = json.dumps({"error": f"Unable to contact Candlepin: {e}"}).encode()
        return False, 502, body

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # Route to logging instead of stderr
        log.info("%s - - [%s] %s",
                 self.client_address[0],
                 self.log_date_time_string(),
                 fmt % args)

    def do_PUT(self):
        parsed = urlparse(self.path)
        path = parsed.path

        m = PROFILE_RE.match(path)
        if not m:
            self.send_error(404, "Not Found")
            return

        consumer_uuid = m.group(1)

        # 1) Verify body is valid JSON BEFORE contacting Candlepin.
        # This ensures an invalid JSON body is always reported as 400, even
        # when Candlepin is down (which would otherwise be masked as 404).
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            log.info("Empty body for %s", consumer_uuid)
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": "Empty body, expected JSON"}).encode())
            return

        try:
            json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        except (ValueError, UnicodeDecodeError) as e:
            log.info("Invalid JSON for %s: %s", consumer_uuid, e)
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": "Invalid JSON"}).encode())
            return

        # 2) Verify consumer exists via Candlepin REST API (includes UUID
        # format check). consumer_exists() now returns (exists, code, body)
        # so we can pass-through the original upstream status (401, 5xx, 502
        # for network errors) instead of masking everything as 404.
        exists, err_code, err_body = consumer_exists(consumer_uuid)
        if not exists:
            log.info("Consumer check failed for %s: %s", consumer_uuid, err_code)
            self.send_response(err_code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if err_body:
                self.wfile.write(err_body)
            else:
                self.wfile.write(json.dumps({"error": "Consumer not found"}).encode())
            return

        # Success — in a real service we would store the profile; here we just ACK
        log.info("Accepted combined profile for %s (%d bytes)", consumer_uuid, len(raw))
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        # Health check endpoint for k8s / podman
        if path in ("/health", "/healthz", "/ready", "/profile-consumer/health"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "ok"}).encode())
            return
        # For any other GET, return 404 (proxy will route GET /status to candlepin, not here)
        self.send_error(404, "Not Found")

    def do_POST(self):
        self.send_error(405, "Method Not Allowed")

    def do_DELETE(self):
        self.send_error(405, "Method Not Allowed")

    def do_PATCH(self):
        self.send_error(405, "Method Not Allowed")

def run():
    port = int(os.environ.get("PORT", "8081"))
    host = os.environ.get("HOST", "0.0.0.0")
    server_address = (host, port)
    httpd = HTTPServer(server_address, Handler)
    log.info("profile-consumer listening on %s:%d (Candlepin=%s)", host, port, CANDLEPIN_URL)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    run()
