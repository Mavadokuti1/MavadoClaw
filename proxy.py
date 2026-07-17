#!/usr/bin/env python3
"""
Hermes Composio Proxy
=====================

A tiny, dependency-free front door for the MavadoClaw Render service.

Topology (set up by boot.sh):

    Internet ──▶  this proxy  ──(localhost)──▶  Hermes gateway
              :$PORT                          127.0.0.1:$UPSTREAM_PORT

The Hermes gateway keeps doing all the real work (chat, models, runs). This
proxy sits in front and adds exactly two new endpoints so the browser frontend
can use Composio tools without ever seeing the Composio API key:

    GET  /v1/tools?toolkits=gmail,twitter
         -> { "tools": [ <OpenAI function schema>, ... ] }

    POST /v1/tools/execute   { "name", "arguments", "entityId" }
         -> { "result": <composio response> }

Everything else (/v1/chat/completions, /v1/models, /health, ...) is streamed
straight through to the gateway untouched — including SSE — so the existing
chat path is unaffected.

Why Python stdlib and not Node/Express: the base image (nousresearch/
hermes-agent) already ships Python and no Node toolchain. Using only the
standard library means zero new dependencies and nothing extra that can break
the Render build.

Config (all via environment):
    PORT                     public port Render routes to        (default 10000)
    UPSTREAM_PORT            internal Hermes gateway port         (default 8642)
    UPSTREAM_HOST            internal Hermes gateway host         (default 127.0.0.1)
    API_SERVER_KEY           bearer token guarding the tool routes (required for tools)
    COMPOSIO_API_KEY         server-side Composio key             (required for tools)
    COMPOSIO_API_BASE        Composio REST base                   (default https://backend.composio.dev/api/v3)
    API_SERVER_CORS_ORIGINS  comma-separated browser allowlist    (default: reflect origin)
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "10000"))
UPSTREAM_HOST = os.environ.get("UPSTREAM_HOST", "127.0.0.1")
UPSTREAM_PORT = int(os.environ.get("UPSTREAM_PORT", "8642"))
UPSTREAM = f"http://{UPSTREAM_HOST}:{UPSTREAM_PORT}"

API_SERVER_KEY = os.environ.get("API_SERVER_KEY", "")
COMPOSIO_API_KEY = os.environ.get("COMPOSIO_API_KEY", "")
COMPOSIO_API_BASE = os.environ.get("COMPOSIO_API_BASE", "https://backend.composio.dev/api/v3").rstrip("/")
CORS_ORIGINS = [o.strip() for o in os.environ.get("API_SERVER_CORS_ORIGINS", "").split(",") if o.strip()]

# Hop-by-hop headers must not be forwarded (RFC 7230 §6.1).
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-length",
}
STREAM_CHUNK = 8192


# --------------------------------------------------------------------------- #
# Composio REST helpers                                                        #
# --------------------------------------------------------------------------- #

def _composio_request(method, path, query=None, body=None):
    """Call the Composio REST API with the server-side key. Returns parsed JSON."""
    url = f"{COMPOSIO_API_BASE}{path}"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("x-api-key", COMPOSIO_API_KEY)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read().decode("utf-8")
    return json.loads(raw) if raw else {}


def _to_openai_tool(item):
    """Map one Composio tool object to an OpenAI function-tool schema."""
    name = item.get("slug") or item.get("name") or item.get("enum")
    params = (
        item.get("input_parameters")
        or item.get("parameters")
        or {"type": "object", "properties": {}}
    )
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": item.get("description") or "",
            "parameters": params,
        },
    }


def fetch_tools(toolkits):
    """List tools for the given toolkit slugs, mapped to OpenAI schemas."""
    tools, seen = [], set()
    for slug in toolkits:
        slug = slug.strip().lower()
        if not slug:
            continue
        data = _composio_request("GET", "/tools", query={"toolkit_slug": slug, "limit": 50})
        items = data.get("items") or data.get("data") or data.get("tools") or []
        for it in items:
            tool = _to_openai_tool(it)
            fn = tool["function"]["name"]
            if fn and fn not in seen:
                seen.add(fn)
                tools.append(tool)
    return tools


def execute_tool(name, arguments, entity_id):
    """Execute a Composio tool on behalf of the given user/entity."""
    body = {"user_id": entity_id or "default", "arguments": arguments or {}}
    return _composio_request("POST", f"/tools/execute/{urllib.parse.quote(name)}", body=body)


def list_connections(entity_id):
    """List the entity's connected accounts as [{toolkit, status, id}]."""
    data = _composio_request("GET", "/connected_accounts", query={"user_ids": entity_id or "default"})
    items = data.get("items") or data.get("data") or []
    out = []
    for it in items:
        tk = it.get("toolkit") or {}
        out.append({
            "id": it.get("id") or it.get("nanoid"),
            "toolkit": (tk.get("slug") or it.get("toolkit_slug") or "").lower(),
            "status": it.get("status"),
        })
    return out


def _find_auth_config(slug):
    """Return an existing auth config id for the toolkit, or None."""
    data = _composio_request("GET", "/auth_configs", query={"toolkit_slug": slug, "limit": 1})
    items = data.get("items") or data.get("data") or []
    if not items:
        return None
    ac = items[0]
    return ac.get("id") or ac.get("nanoid")


def _create_auth_config(slug):
    """Create a Composio-managed auth config for the toolkit and return its id."""
    body = {"toolkit": {"slug": slug}, "auth_config": {"type": "use_composio_managed_auth"}}
    data = _composio_request("POST", "/auth_configs", body=body)
    ac = data.get("auth_config") or data
    return ac.get("id") or data.get("id") or data.get("nanoid")


def initiate_connection(slug, entity_id, callback_url=None):
    """Start an OAuth/link connection for a toolkit; returns a redirect_url the
    browser opens so the user can authorize the account."""
    slug = (slug or "").lower()
    auth_config_id = _find_auth_config(slug) or _create_auth_config(slug)
    body = {"auth_config_id": auth_config_id, "user_id": entity_id or "default"}
    if callback_url:
        body["callback_url"] = callback_url
    data = _composio_request("POST", "/connected_accounts/link", body=body)
    redirect = (
        data.get("redirect_url")
        or (data.get("connection_data") or {}).get("redirect_url")
        or (data.get("connectionData") or {}).get("redirectUrl")
    )
    return {
        "redirect_url": redirect,
        "connection_id": data.get("id") or data.get("nanoid"),
        "auth_config_id": auth_config_id,
    }


# --------------------------------------------------------------------------- #
# HTTP handler                                                                 #
# --------------------------------------------------------------------------- #

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "HermesComposioProxy/1.0"

    # ---- CORS ----
    def _cors_origin(self):
        origin = self.headers.get("Origin")
        if not origin:
            return None
        if not CORS_ORIGINS or "*" in CORS_ORIGINS or origin in CORS_ORIGINS:
            return origin
        return None

    def _send_cors(self):
        origin = self._cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Credentials", "true")

    def _send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._send_cors()
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        auth = self.headers.get("Authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        return API_SERVER_KEY and token == API_SERVER_KEY

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        return self.rfile.read(length) if length else b""

    # ---- routing ----
    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            self.headers.get("Access-Control-Request-Headers", "Authorization, Content-Type"),
        )
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/v1/tools":
            return self.handle_list_tools()
        if path == "/v1/connections":
            return self.handle_list_connections()
        return self.proxy_pass()

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/v1/tools/execute":
            return self.handle_execute()
        if path == "/v1/connections/initiate":
            return self.handle_initiate_connection()
        return self.proxy_pass()

    # Other verbs simply proxy through to the gateway.
    def do_PUT(self):
        return self.proxy_pass()

    def do_DELETE(self):
        return self.proxy_pass()

    def do_PATCH(self):
        return self.proxy_pass()

    # ---- Composio tool endpoints ----
    def handle_list_tools(self):
        if not self._authorized():
            return self._send_json(401, {"error": "Unauthorized"})
        if not COMPOSIO_API_KEY:
            return self._send_json(500, {"error": "COMPOSIO_API_KEY is not set on the server."})
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        toolkits = []
        for v in qs.get("toolkits", []):
            toolkits.extend(v.split(","))
        try:
            tools = fetch_tools(toolkits)
            return self._send_json(200, {"tools": tools})
        except urllib.error.HTTPError as e:
            return self._send_json(e.code, {"error": f"Composio tool discovery failed: {e.reason}"})
        except Exception as e:  # noqa: BLE001
            return self._send_json(502, {"error": f"Composio tool discovery failed: {e}"})

    def handle_execute(self):
        if not self._authorized():
            return self._send_json(401, {"error": "Unauthorized"})
        if not COMPOSIO_API_KEY:
            return self._send_json(500, {"error": "COMPOSIO_API_KEY is not set on the server."})
        try:
            payload = json.loads(self._read_body() or b"{}")
        except json.JSONDecodeError:
            return self._send_json(400, {"error": "Invalid JSON body."})
        name = payload.get("name")
        if not name:
            return self._send_json(400, {"error": "Missing tool name."})
        try:
            result = execute_tool(name, payload.get("arguments") or {}, payload.get("entityId"))
            return self._send_json(200, {"result": result})
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:500]
            return self._send_json(e.code, {"error": f"Composio execution failed: {e.reason}", "detail": detail})
        except Exception as e:  # noqa: BLE001
            return self._send_json(502, {"error": f"Composio execution failed: {e}"})

    # ---- Composio connection endpoints (native Integrations Hub) ----
    def handle_list_connections(self):
        if not self._authorized():
            return self._send_json(401, {"error": "Unauthorized"})
        if not COMPOSIO_API_KEY:
            return self._send_json(500, {"error": "COMPOSIO_API_KEY is not set on the server."})
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        entity = (qs.get("entityId", ["default"]) or ["default"])[0]
        try:
            return self._send_json(200, {"connections": list_connections(entity)})
        except urllib.error.HTTPError as e:
            return self._send_json(e.code, {"error": f"Composio connection lookup failed: {e.reason}"})
        except Exception as e:  # noqa: BLE001
            return self._send_json(502, {"error": f"Composio connection lookup failed: {e}"})

    def handle_initiate_connection(self):
        if not self._authorized():
            return self._send_json(401, {"error": "Unauthorized"})
        if not COMPOSIO_API_KEY:
            return self._send_json(500, {"error": "COMPOSIO_API_KEY is not set on the server."})
        try:
            payload = json.loads(self._read_body() or b"{}")
        except json.JSONDecodeError:
            return self._send_json(400, {"error": "Invalid JSON body."})
        toolkit = payload.get("toolkit")
        if not toolkit:
            return self._send_json(400, {"error": "Missing toolkit slug."})
        try:
            res = initiate_connection(toolkit, payload.get("entityId"), payload.get("callbackUrl"))
            return self._send_json(200, res)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:500]
            return self._send_json(e.code, {"error": f"Composio connect failed: {e.reason}", "detail": detail})
        except Exception as e:  # noqa: BLE001
            return self._send_json(502, {"error": f"Composio connect failed: {e}"})

    # ---- transparent pass-through to the Hermes gateway (streams SSE) ----
    def proxy_pass(self):
        body = self._read_body()
        url = UPSTREAM + self.path
        req = urllib.request.Request(url, data=body if body else None, method=self.command)
        for k, v in self.headers.items():
            if k.lower() not in HOP_BY_HOP and k.lower() != "host":
                req.add_header(k, v)
        try:
            resp = urllib.request.urlopen(req, timeout=600)
        except urllib.error.HTTPError as e:
            resp = e  # HTTPError is a valid response object
        except Exception as e:  # noqa: BLE001
            return self._send_json(502, {"error": f"Upstream gateway unreachable: {e}"})

        self.send_response(resp.status)
        for k, v in resp.headers.items():
            lk = k.lower()
            if lk in HOP_BY_HOP or lk.startswith("access-control-"):
                continue
            self.send_header(k, v)
        self._send_cors()
        self.send_header("Connection", "close")
        self.end_headers()

        # Stream the body through in chunks so SSE flushes token-by-token.
        try:
            while True:
                chunk = resp.read(STREAM_CHUNK)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    def log_message(self, fmt, *args):
        sys.stderr.write("[proxy] " + (fmt % args) + "\n")


def main():
    print(f"[proxy] listening on 0.0.0.0:{PORT} → upstream {UPSTREAM}", file=sys.stderr)
    print(f"[proxy] composio base: {COMPOSIO_API_BASE} (key {'set' if COMPOSIO_API_KEY else 'MISSING'})", file=sys.stderr)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
