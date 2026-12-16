"""Cloudflare API access for the bridge tools, in two modes.

Connector mode (default, inside Muse): calls go through the Muse
Cloudflare connector CLI (OAuth). No token is handled here.

Direct mode (self-managed): set CF_API_TOKEN (and usually
CF_ACCOUNT_ID) in the environment and the tools talk to
api.cloudflare.com directly with that token. This lets you deploy and
operate the bridge from your own machine with a scoped API token you
created yourself. Inside Muse, register the token as a
`custom.cloudflare` vault credential (api_key, bearer_header,
host api.cloudflare.com) and set CF_VIA_VAULT=1 instead: requests
carry a Muse surrogate and the proxy swaps in the vault secret.

Never paste a real token into chat, config files, or git.
"""
import json
import os
import subprocess
import tempfile
import urllib.error
import urllib.request
import uuid

CF_CLI = "/opt/hatch/bin/cloudflare"
API_BASE = "https://api.cloudflare.com/client/v4"

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
_env_loaded = False


def parse_env_text(text):
    """Parse KEY=VALUE lines (comments and blanks ignored, quotes stripped)."""
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values


def load_dotenv():
    """Load CF_* / BOT_TOKEN from a repo-root .env into os.environ
    (existing environment wins). Convenience for self-managed runs on
    your own machine; .env is git-ignored. Never commit real tokens."""
    global _env_loaded
    if _env_loaded:
        return
    _env_loaded = True
    for candidate in (os.path.join(_ROOT, ".env"), os.path.join(_HERE, ".env")):
        try:
            with open(candidate, encoding="utf-8") as fh:
                values = parse_env_text(fh.read())
        except OSError:
            continue
        for key, value in values.items():
            os.environ.setdefault(key, value)
        return


def _getenv(name):
    load_dotenv()
    return os.environ.get(name, "").strip()


def _token():
    return _getenv("CF_API_TOKEN") or None


def _vault_mode():
    """Inside Muse with the token in Secure Vault (custom.cloudflare):
    requests carry a surrogate that Muse swaps for the real token."""
    return _getenv("CF_VIA_VAULT") == "1"


def mode():
    return "direct" if (_token() or _vault_mode()) else "connector"


def env_account_id():
    return _getenv("CF_ACCOUNT_ID") or None


def explain_error(envelope):
    """Turn a Cloudflare error envelope into an actionable hint."""
    if not isinstance(envelope, dict):
        return ""
    detail = str(envelope.get("__cf_error", ""))
    errors = envelope.get("errors") or []
    codes = [str(e.get("code", "")) for e in errors if isinstance(e, dict)]
    messages = " ".join(str(e.get("message", "")) for e in errors if isinstance(e, dict))
    blob = detail + " " + messages + " " + " ".join(codes)
    if any(c in codes for c in ("9109", "10000")) or "Invalid API Token" in blob or "HTTP 401" in blob:
        return ("the API token was rejected (invalid, expired, or revoked). "
                "Create a new token in the Cloudflare dashboard "
                "(My Profile -> API Tokens) and update CF_API_TOKEN / the vault entry.")
    if "HTTP 403" in blob or "10002" in codes or "permission" in blob.lower():
        return ("the token lacks a required permission. It needs, on your account: "
                "Workers Scripts: Edit, D1: Edit, Account Settings: Read "
                "(start from the 'Edit Cloudflare Workers' template and add D1: Edit).")
    if "subdomain" in blob.lower():
        return ("the workers.dev subdomain is missing or unusable. Set one in the "
                "dashboard (Workers & Pages -> Choose a subdomain), then re-run.")
    if "HTTP 404" in blob:
        return ("resource not found - check CF_ACCOUNT_ID and that the token's "
                "Account Resources include this account.")
    if "HTTP 429" in blob:
        return "Cloudflare rate limit hit; wait a minute and re-run (deploy is idempotent)."
    return ""


def verify_token(account_id=None):
    """Check the direct-mode token. Returns (ok, detail). User tokens
    verify at /user/tokens/verify; account-owned tokens need the
    account endpoint."""
    env = _direct_http("GET", "/user/tokens/verify")
    if isinstance(env, dict) and env.get("success"):
        result = env.get("result") or {}
        return True, f"user token active (id {result.get('id', '?')}, status {result.get('status', '?')})"
    if account_id:
        env = _direct_http("GET", f"/accounts/{account_id}/tokens/verify")
        if isinstance(env, dict) and env.get("success"):
            result = env.get("result") or {}
            return True, f"account token active (id {result.get('id', '?')}, status {result.get('status', '?')})"
    return False, explain_error(env) or json.dumps(env)[:300]


def preflight(account_id):
    """Read-only permission probes for direct mode. Returns a list of
    (check, ok, detail). Write access is proven by deploy itself (or
    doctor.py --write-test)."""
    checks = []
    ok, detail = verify_token(account_id)
    checks.append(("token_verify", ok, detail))
    if not ok:
        return checks
    probes = [
        ("workers_scripts_read", f"/accounts/{account_id}/workers/scripts",
         "Workers Scripts: Edit"),
        ("d1_read", f"/accounts/{account_id}/d1/database", "D1: Edit"),
        ("workers_subdomain_read", f"/accounts/{account_id}/workers/subdomain",
         "Account Settings: Read / workers.dev subdomain set"),
    ]
    for name, path, permission in probes:
        env = _direct_http("GET", path)
        if isinstance(env, dict) and env.get("success"):
            checks.append((name, True, "ok"))
        elif name == "workers_subdomain_read" and isinstance(env, dict) and "__cf_error" not in env:
            checks.append((name, False, "no workers.dev subdomain yet - set one in the dashboard"))
        else:
            hint = explain_error(env)
            checks.append((name, False, hint or f"needs {permission}: {json.dumps(env)[:200]}"))
    return checks


# ---------------------------------------------------------------- connector

def _execute_js(code, account_id=None):
    args = {"code": code, "truncate": False}
    if account_id:
        args["account_id"] = account_id
    with tempfile.TemporaryDirectory() as tmp:
        out_file = os.path.join(tmp, "cf-out.json")
        proc = subprocess.run(
            [CF_CLI, "execute", "--json-output-file", out_file,
             "--arguments-json", json.dumps(args)],
            capture_output=True, text=True, timeout=180,
        )
        if proc.returncode != 0:
            raise SystemExit("cloudflare execute failed: " + (proc.stderr or proc.stdout)[:800])
        text = ""
        if os.path.exists(out_file) and os.path.getsize(out_file) > 0:
            with open(out_file, encoding="utf-8") as fh:
                text = fh.read()
        if not text.strip():
            text = proc.stdout or ""
        parsed = json.loads(text)
    if isinstance(parsed, dict) and parsed.get("ok") is False:
        raise SystemExit("cloudflare connector error: " + json.dumps(parsed)[:800])
    value = parsed
    for _ in range(4):
        if isinstance(value, dict) and "result" in value and (
            "success" in value or "ok" in value
        ) and not isinstance(value.get("result"), list):
            value = value["result"]
        elif isinstance(value, dict) and set(value.keys()) <= {"ok", "result"}:
            value = value["result"]
        else:
            break
    return value


def _connector_request(method, path, body, account_id):
    code = (
        "async () => { try { return await cloudflare.request({"
        f" method: {json.dumps(method)}, path: {json.dumps(path)},"
        f" body: {json.dumps(body)} }}); }}"
        " catch (e) { return { __cf_error: String((e && e.message) || e) }; } }"
    )
    return _execute_js(code, account_id)


# ---------------------------------------------------------------- direct

def _direct_http(method, path, body=None, content_type="application/json", opener=None):
    data = None
    headers = {}
    token = _token()
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
        headers["Content-Type"] = content_type
    req = urllib.request.Request(API_BASE + path, data=data, headers=headers, method=method)
    if opener is None and not token and _vault_mode():
        # Muse Secure Vault surrogate for custom.cloudflare; the real
        # token is swapped in by Muse's proxy, never seen here.
        import sys as _sys
        _sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import add_surrogate_to_request
        add_surrogate_to_request(req, "custom.cloudflare",
                                 allowed_hosts=["api.cloudflare.com"])

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                raise RuntimeError("redirect refused on authenticated request")

        opener = urllib.request.build_opener(_NoRedirect()).open
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        return {"__cf_error": f"HTTP {exc.code}: {detail}"}
    except Exception as exc:  # network errors are setup states for callers
        return {"__cf_error": str(exc)}


def build_multipart(metadata, code_text):
    """Worker upload body: metadata part + module part. Returns
    (body_bytes, content_type)."""
    boundary = "----muse-bridge-" + uuid.uuid4().hex
    parts = []
    parts.append(
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="metadata"\r\n'
        "Content-Type: application/json\r\n\r\n"
        + json.dumps(metadata) + "\r\n"
    )
    parts.append(
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="worker.js"; filename="worker.js"\r\n'
        "Content-Type: application/javascript+module\r\n\r\n"
        + code_text + "\r\n"
    )
    parts.append(f"--{boundary}--\r\n")
    return "".join(parts).encode("utf-8"), f"multipart/form-data; boundary={boundary}"


# ---------------------------------------------------------------- public API

def request(method, path, body=None, account_id=None):
    """Cloudflare API call. Returns the API envelope, or
    {"__cf_error": "..."} when the call itself failed."""
    if mode() == "direct":
        return _direct_http(method, path, body)
    return _connector_request(method, path, body, account_id)


def upload_worker(account_id, worker_name, code_text, metadata):
    if mode() == "direct":
        body, content_type = build_multipart(metadata, code_text)
        return _direct_http(
            "PUT", f"/accounts/{account_id}/workers/scripts/{worker_name}",
            body, content_type=content_type)
    code = (
        "async () => {\n"
        f"  const metadata = {json.dumps(metadata)};\n"
        "  const form = new FormData();\n"
        "  form.append('metadata', new Blob([JSON.stringify(metadata)], { type: 'application/json' }));\n"
        f"  form.append('worker.js', new Blob([{json.dumps(code_text)}], {{ type: 'application/javascript+module' }}), 'worker.js');\n"
        f"  return cloudflare.request({{ method: 'PUT', path: `/accounts/${{accountId}}/workers/scripts/{worker_name}`, body: form }});\n"
        "}"
    )
    return _execute_js(code, account_id)


def find_query_result(obj):
    """Locate a D1 QueryResult ({results, meta, ...}) inside an envelope."""
    if isinstance(obj, dict):
        if isinstance(obj.get("results"), list) and ("meta" in obj or "success" in obj):
            return obj
        for key in ("result", "data", "value", "output"):
            if key in obj:
                found = find_query_result(obj[key])
                if found is not None:
                    return found
        for value in obj.values():
            found = find_query_result(value)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = find_query_result(item)
            if found is not None:
                return found
    return None


def normalize_d1(envelope):
    """Normalize a D1 /query envelope to {success, results, meta}."""
    if isinstance(envelope, dict) and "__cf_error" in envelope:
        raise SystemExit("Cloudflare D1 error: " + str(envelope["__cf_error"])[:500])
    if isinstance(envelope, dict) and envelope.get("success") is False:
        raise SystemExit("Cloudflare D1 error: " + json.dumps(envelope.get("errors"))[:500])
    found = find_query_result(envelope)
    if found is None:
        raise SystemExit("could not parse D1 response: " + json.dumps(envelope)[:500])
    return {
        "success": found.get("success", True),
        "results": found.get("results") or [],
        "meta": found.get("meta") or {},
    }


def d1_query(account_id, d1_id, sql, params=None):
    if mode() == "direct":
        if not account_id:
            raise SystemExit(
                "direct mode needs an account id: set CF_ACCOUNT_ID or "
                "account_id in tools/config.json")
        envelope = _direct_http(
            "POST", f"/accounts/{account_id}/d1/database/{d1_id}/query",
            {"sql": sql, "params": params or []})
        return normalize_d1(envelope)
    code = (
        "async () => {\n"
        "  const r = await cloudflare.request({ method: 'POST',"
        f" path: `/accounts/${{accountId}}/d1/database/{d1_id}/query`,"
        f" body: {{ sql: {json.dumps(sql)}, params: {json.dumps(params or [])} }} }});\n"
        "  const arr = Array.isArray(r.result) ? r.result : [r.result];\n"
        "  const first = arr[0] || {};\n"
        "  return { success: r.success, results: first.results || [], meta: first.meta || {} };\n"
        "}"
    )
    value = _execute_js(code, account_id)
    found = find_query_result(value)
    if found is None:
        raise SystemExit("could not parse D1 response: " + json.dumps(value)[:500])
    return {
        "success": found.get("success", True),
        "results": found.get("results") or [],
        "meta": found.get("meta") or {},
    }
