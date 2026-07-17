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
UPSTREAM_PORT = int(os.environ.get("UPSTREAM_PORT", "8770"))
UPSTREAM = f"http://{UPSTREAM_HOST}:{UPSTREAM_PORT}"

API_SERVER_KEY = os.environ.get("API_SERVER_KEY", "")
COMPOSIO_API_KEY = os.environ.get("COMPOSIO_API_KEY", "")
COMPOSIO_API_BASE = os.environ.get("COMPOSIO_API_BASE", "https://backend.composio.dev/api/v3").rstrip("/")
CORS_ORIGINS = [o.strip() for o in os.environ.get("API_SERVER_CORS_ORIGINS", "").split(",") if o.strip()]

# --- OpenRouter fallback: if the primary model (via the gateway → NVIDIA) fails,
#     the proxy transparently retries the SAME chat request against OpenRouter so
#     the business never goes offline on a credit/quota/5xx failure. ---
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
OPENROUTER_BASE = os.environ.get("OPENROUTER_BASE", "https://openrouter.ai/api/v1").rstrip("/")
OPENROUTER_MODEL = os.environ.get("OPENROUTER_MODEL", "openai/gpt-4o-mini")
# HTTP statuses that mean "primary provider failed → fall back".
FALLBACK_STATUSES = {401, 402, 403, 408, 409, 429, 500, 502, 503, 504}

# Hop-by-hop headers must not be forwarded (RFC 7230 §6.1).
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-length",
}
STREAM_CHUNK = 8192


def _looks_like_error_chunk(chunk):
    """Best-effort: does the first chunk of a 200 response look like a masked
    provider error (e.g. NVIDIA returned an error object with HTTP 200) rather
    than a normal chat completion / SSE token?"""
    if not chunk:
        return False
    low = chunk.lower()
    return (b'"error"' in low) and (b'"choices"' not in low) and (b'"content"' not in low) and (b'"delta"' not in low)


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


def fetch_toolkits(search=None, cursor=None, limit=30):
    """List/search the Composio app catalog (1,000+ apps). Returns a compact
    shape for the frontend catalog plus the pagination cursor."""
    query = {"limit": limit}
    if search:
        query["search"] = search
    if cursor:
        query["cursor"] = cursor
    data = _composio_request("GET", "/toolkits", query=query)
    items = data.get("items") or data.get("data") or []
    apps = []
    for it in items:
        meta = it.get("meta") or {}
        cats = meta.get("categories") or []
        apps.append({
            "slug": (it.get("slug") or "").lower(),
            "name": it.get("name") or it.get("slug"),
            "description": meta.get("description") or "",
            "logo": meta.get("logo") or "",
            "categories": [c.get("name") if isinstance(c, dict) else c for c in cats],
            "tools_count": meta.get("tools_count"),
            "no_auth": bool(it.get("no_auth")),
            "auth_schemes": it.get("auth_schemes") or [],
        })
    return {"toolkits": apps, "next_cursor": data.get("next_cursor")}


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
    def do_HEAD(self):
        # Render's port probe / health check sends HEAD /. Answer fast.
        self.send_response(200)
        self._send_cors()
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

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
        if path == "/v1/toolkits":
            return self.handle_list_toolkits()
        if path == "/v1/connections":
            return self.handle_list_connections()
        return self.proxy_pass()

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/v1/tools/execute":
            return self.handle_execute()
        if path == "/v1/connections/initiate":
            return self.handle_initiate_connection()
        if path == "/v1/chat/completions" and OPENROUTER_API_KEY:
            return self.handle_chat_completions()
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

    def handle_list_toolkits(self):
        if not self._authorized():
            return self._send_json(401, {"error": "Unauthorized"})
        if not COMPOSIO_API_KEY:
            return self._send_json(500, {"error": "COMPOSIO_API_KEY is not set on the server."})
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        search = (qs.get("search", [""]) or [""])[0].strip()
        cursor = (qs.get("cursor", [""]) or [""])[0].strip()
        try:
            limit = int((qs.get("limit", ["30"]) or ["30"])[0])
        except ValueError:
            limit = 30
        limit = max(1, min(limit, 100))
        try:
            return self._send_json(200, fetch_toolkits(search or None, cursor or None, limit))
        except urllib.error.HTTPError as e:
            return self._send_json(e.code, {"error": f"Composio catalog lookup failed: {e.reason}"})
        except Exception as e:  # noqa: BLE001
            return self._send_json(502, {"error": f"Composio catalog lookup failed: {e}"})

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

    # ---- chat completions with automatic OpenRouter fallback ----
    def handle_chat_completions(self):
        """Try the primary path (gateway → NVIDIA). If it fails with a
        credit/quota/5xx error (or the gateway is down, or the 200 body is a
        masked error), transparently retry the SAME request on OpenRouter with a
        fast fallback model so the business stays online."""
        body = self._read_body()
        try:
            payload = json.loads(body or b"{}")
        except json.JSONDecodeError:
            payload = None

        primary_status, primary_detail = None, b""

        # --- primary attempt: the Hermes gateway ---
        try:
            req = urllib.request.Request(UPSTREAM + self.path, data=body or None, method="POST")
            for k, v in self.headers.items():
                if k.lower() not in HOP_BY_HOP and k.lower() != "host":
                    req.add_header(k, v)
            resp = urllib.request.urlopen(req, timeout=600)
            if resp.status == 200:
                first = resp.read(STREAM_CHUNK)
                if _looks_like_error_chunk(first):
                    primary_status, primary_detail = "masked", first[:500]
                    resp.close()
                else:
                    return self._relay(resp, prefetched=first, upstream="gateway")
            else:
                primary_status = resp.status
                primary_detail = resp.read()[:500]
                resp.close()
        except urllib.error.HTTPError as e:
            primary_status = e.code
            primary_detail = e.read()[:500]
        except Exception as e:  # noqa: BLE001
            primary_status = "conn"
            primary_detail = str(e).encode("utf-8", "replace")

        # --- decide whether to fall back ---
        should_fallback = primary_status in ("masked", "conn") or (
            isinstance(primary_status, int) and primary_status in FALLBACK_STATUSES
        )
        if not should_fallback:
            code = primary_status if isinstance(primary_status, int) else 502
            return self._send_json(code, {
                "error": "Primary model request failed and was not eligible for fallback.",
                "status": primary_status,
                "detail": primary_detail.decode("utf-8", "replace")[:500],
            })
        if not isinstance(payload, dict):
            return self._send_json(502, {
                "error": "Primary model failed and the request body could not be parsed for fallback.",
            })

        # --- fallback attempt: OpenRouter, same request, swapped model ---
        fb = dict(payload)
        fb["model"] = OPENROUTER_MODEL
        fb_body = json.dumps(fb).encode("utf-8")
        try:
            req = urllib.request.Request(
                OPENROUTER_BASE + "/chat/completions", data=fb_body, method="POST"
            )
            req.add_header("Authorization", f"Bearer {OPENROUTER_API_KEY}")
            req.add_header("Content-Type", "application/json")
            req.add_header("Accept", "text/event-stream" if fb.get("stream") else "application/json")
            # OpenRouter attribution headers (optional but recommended).
            req.add_header("HTTP-Referer", "https://mavadokuti1.github.io/hermes-inbox-ui/")
            req.add_header("X-Title", "Hermes Agent OS")
            resp = urllib.request.urlopen(req, timeout=600)
            sys.stderr.write(
                f"[proxy] primary failed ({primary_status}); served via OpenRouter ({OPENROUTER_MODEL})\n"
            )
            return self._relay(resp, upstream="openrouter")
        except urllib.error.HTTPError as e:
            return self._send_json(e.code, {
                "error": "Both primary and OpenRouter fallback failed.",
                "primary_status": primary_status,
                "openrouter_status": e.code,
                "detail": e.read().decode("utf-8", "replace")[:500],
            })
        except Exception as e:  # noqa: BLE001
            return self._send_json(502, {
                "error": f"OpenRouter fallback unreachable: {e}",
                "primary_status": primary_status,
            })

    def _relay(self, resp, prefetched=None, upstream=""):
        """Stream an upstream response through to the client (headers + body),
        optionally writing an already-read first chunk before the rest."""
        self.send_response(resp.status)
        for k, v in resp.headers.items():
            lk = k.lower()
            if lk in HOP_BY_HOP or lk.startswith("access-control-"):
                continue
            self.send_header(k, v)
        if upstream:
            self.send_header("X-Hermes-Upstream", upstream)
        self._send_cors()
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            if prefetched:
                self.wfile.write(prefetched)
                self.wfile.flush()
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
