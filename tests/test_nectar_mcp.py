"""NectarVet MCP sign-in and tool listing against a stand-in server shaped like the real one's public metadata."""

from __future__ import annotations

import base64
import hashlib
import json
import stat
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from vetagent import __main__ as cli
from vetagent.config import NectarVetMcpSettings
from vetagent.pims import nectar_mcp
from vetagent.pims.nectar_mcp import McpError, NectarMcpAuth, NectarMcpClient, SignInRequired, describe_tools

HOST = "https://clinic.example"
URL = f"{HOST}/mcp"
CLIENT_ID = "https://pages.example/clawdia.json"
REDIRECT = "http://127.0.0.1:8765/callback"
TOKEN_URL = "https://login.example/oauth/token"
TOOLS = [
    {"name": "find_client", "description": "Find a client.\nMore.", "annotations": {"readOnlyHint": True},
     "inputSchema": {"properties": {"phone": {}, "name": {}}, "required": ["phone"]}},
    {"name": "book", "description": "Book a visit.", "annotations": {"readOnlyHint": False}, "inputSchema": {}},
    {"name": "mystery"},
]


class FakeServer:
    def __init__(self, sse=False):
        self.sse = sse
        self.meta = {"issuer": HOST, "authorization_endpoint": f"{HOST}/mcp/authorize", "token_endpoint": TOKEN_URL,
                     "code_challenge_methods_supported": ["S256"], "client_id_metadata_document_supported": True}
        self.resource = {"resource": URL, "authorization_servers": [HOST],
                         "scopes_supported": ["openid", "email", "offline_access"]}
        self.challenge = None
        self.refresh = None  # the only refresh token accepted right now (each is good for one use)
        self.valid = set()
        self.issued = 0
        self.token_error = None
        self.send_refresh = True
        self.methods = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(200, json=self.resource)
        if path == "/.well-known/oauth-authorization-server":
            return httpx.Response(200, json=self.meta)
        if str(req.url) == TOKEN_URL:
            return self.token({k: v[0] for k, v in parse_qs(req.content.decode()).items()})
        assert str(req.url) == URL
        return self.mcp(req)

    def token(self, form):
        if self.token_error:
            return self.token_error
        assert form["client_id"] == CLIENT_ID and form["resource"] == URL
        if form["grant_type"] == "authorization_code":
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == self.challenge
            assert form["code"] == "good" and form["redirect_uri"] == REDIRECT
        elif form["refresh_token"] != self.refresh:
            return httpx.Response(403, json={"error": "invalid_grant"})
        self.issued += 1
        self.valid = {f"access{self.issued}"}
        self.refresh = f"refresh{self.issued}"
        claims = base64.urlsafe_b64encode(json.dumps({"email": "clawdia@clinic.example"}).encode()).rstrip(b"=").decode()
        body = {"access_token": f"access{self.issued}", "expires_in": 3600, "id_token": f"h.{claims}.s"}
        if self.send_refresh:
            body["refresh_token"] = self.refresh
        return httpx.Response(200, json=body)

    def mcp(self, req):
        if req.headers["Authorization"].removeprefix("Bearer ") not in self.valid:
            return httpx.Response(401, json={"error": "invalid_token"})
        if req.method == "DELETE":
            self.methods.append("DELETE")
            return httpx.Response(200)
        msg = json.loads(req.content)
        self.methods.append(msg["method"])
        if msg["method"] == "initialize":
            return self.reply(msg, {"protocolVersion": "2025-06-18", "capabilities": {}}, {"Mcp-Session-Id": "s1"})
        assert req.headers["Mcp-Session-Id"] == "s1" and req.headers["MCP-Protocol-Version"] == "2025-06-18"
        if msg["method"] == "notifications/initialized":
            return httpx.Response(202)
        assert msg["method"] == "tools/list"  # anything else would be a mistake on the live system
        if msg["params"].get("cursor") == "p2":
            return self.reply(msg, {"tools": TOOLS[2:]})
        return self.reply(msg, {"tools": TOOLS[:2], "nextCursor": "p2"})

    def reply(self, msg, result, headers=None):
        body = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
        if not self.sse:
            return httpx.Response(200, json=body, headers=headers)
        note = {"jsonrpc": "2.0", "method": "notifications/message", "params": {}}
        text = f"id: 1\ndata:\n\nevent: message\ndata: {json.dumps(note)}\n\ndata: {json.dumps(body)}\n\n"
        return httpx.Response(200, text=text, headers={"content-type": "text/event-stream", **(headers or {})})


def make_auth(server, tmp_path) -> NectarMcpAuth:
    return NectarMcpAuth(URL, CLIENT_ID, REDIRECT, tmp_path / "auth" / "t.json", transport=httpx.MockTransport(server))


def answer(pending, server=None, **changes) -> str:
    q = {k: v[0] for k, v in parse_qs(urlsplit(pending.authorize_url).query).items()}
    if server:
        server.challenge = q["code_challenge"]
    params = {"code": "good", "state": q["state"], **changes}
    return f"{REDIRECT}?{urlencode({k: v for k, v in params.items() if v is not None})}"


def sign_in(server, tmp_path) -> NectarMcpAuth:
    auth = make_auth(server, tmp_path)
    pending = auth.start()
    auth.finish(pending, answer(pending, server))
    return auth


def expire(auth):
    auth.tokens.write({**auth.tokens.read(), "expires_at": 0})


def test_sign_in_saves_a_private_token_file(tmp_path):
    server = FakeServer()
    auth = make_auth(server, tmp_path)
    pending = auth.start()
    q = {k: v[0] for k, v in parse_qs(urlsplit(pending.authorize_url).query).items()}
    assert q["client_id"] == CLIENT_ID and q["resource"] == URL and q["prompt"] == "login"
    assert q["scope"] == "openid email offline_access" and q["code_challenge_method"] == "S256"
    saved = auth.finish(pending, "  " + answer(pending, server) + "\n")
    assert saved["account"] == "clawdia@clinic.example" and saved["refresh_token"] == "refresh1"
    assert stat.S_IMODE(auth.tokens.path.stat().st_mode) == 0o600
    assert pending.verifier not in repr(pending) and pending.state not in repr(pending).replace(pending.authorize_url, "")
    assert auth.access_token() == "access1" and server.issued == 1


@pytest.mark.parametrize("changes, message", [
    ({"state": "other"}, "isn't from this sign-in"),
    ({"state": None}, "isn't from this sign-in"),
    ({"iss": "https://evil.example"}, "answer came from"),
    ({"code": None, "error": "access_denied"}, "access_denied"),
    ({"code": None}, "no sign-in code"),
])
def test_bad_answers_are_refused_before_the_code_is_sent(tmp_path, changes, message):
    server = FakeServer()
    auth = make_auth(server, tmp_path)
    pending = auth.start()
    with pytest.raises(McpError, match=message):
        auth.finish(pending, answer(pending, server, **changes))
    assert server.issued == 0 and not auth.tokens.path.exists()


@pytest.mark.parametrize("where, change, message", [
    ("resource", {"resource": "https://other.example/mcp"}, "different address"),
    ("meta", {"issuer": "https://other.example"}, "different issuer"),
    ("meta", {"token_endpoint": "http://login.example/oauth/token"}, "not an https"),
    ("meta", {"code_challenge_methods_supported": []}, "PKCE"),
    ("meta", {"client_id_metadata_document_supported": False}, "ask NectarVet for a client ID"),
])
def test_unsafe_or_unsupported_servers_are_refused(tmp_path, where, change, message):
    server = FakeServer()
    getattr(server, where).update(change)
    with pytest.raises(McpError, match=message):
        make_auth(server, tmp_path).start()


def test_renewal_replaces_both_tokens_and_keeps_the_account(tmp_path):
    server = FakeServer()
    auth = sign_in(server, tmp_path)
    expire(auth)
    assert auth.access_token() == "access2"
    saved = auth.tokens.read()
    assert saved["refresh_token"] == "refresh2" and saved["account"] == "clawdia@clinic.example"
    assert saved["expires_at"] > time.time()


def test_two_processes_never_spend_the_same_refresh_token(tmp_path):
    server = FakeServer()
    first = sign_in(server, tmp_path)
    second = make_auth(server, tmp_path)  # like the portal, beside the agent
    expire(first)
    got = []
    threads = [threading.Thread(target=lambda a=a: got.append(a.access_token())) for a in (first, second) * 4]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert got == ["access2"] * 8 and server.issued == 2


def test_lost_sign_in_says_what_to_run_and_a_passing_fault_does_not(tmp_path):
    server = FakeServer()
    with pytest.raises(SignInRequired, match="nectarvet-mcp-login"):
        make_auth(server, tmp_path).access_token()
    auth = sign_in(server, tmp_path)
    expire(auth)
    server.token_error = httpx.Response(503, json={"error": "temporarily_unavailable"})
    with pytest.raises(McpError) as err:
        auth.access_token()
    assert not isinstance(err.value, SignInRequired) and auth.tokens.read()["refresh_token"] == "refresh1"
    server.token_error, server.refresh = None, "revoked"
    with pytest.raises(SignInRequired, match="no longer valid"):
        auth.access_token()


def test_saved_sign_in_is_not_used_for_another_server(tmp_path):
    auth = sign_in(FakeServer(), tmp_path)
    auth.url = "https://elsewhere.example/mcp"
    with pytest.raises(SignInRequired, match="other settings"):
        auth.access_token()


@pytest.mark.parametrize("sse", [False, True])
async def test_lists_every_page_of_tools_and_calls_none(tmp_path, sse):
    server = FakeServer(sse=sse)
    client = NectarMcpClient(sign_in(server, tmp_path), transport=httpx.MockTransport(server))
    await client.connect()
    assert [t["name"] for t in await client.list_tools()] == ["find_client", "book", "mystery"]
    await client.aclose()
    assert server.methods == ["initialize", "notifications/initialized", "tools/list", "tools/list", "DELETE"]


async def test_rejected_token_is_renewed_once(tmp_path):
    server = FakeServer()
    auth = sign_in(server, tmp_path)
    server.valid = set()  # revoked early, though our clock says it is still good
    client = NectarMcpClient(auth, transport=httpx.MockTransport(server))
    await client.connect()
    assert server.issued == 2
    await client.aclose()


def test_describe_tools():
    text = describe_tools(TOOLS)
    assert "find_client  [read-only]\n  Find a client.\n  arguments (* = required): phone*, name" in text
    assert "book  [can change records]" in text and "mystery  [not stated]" in text


def test_published_client_file_matches_the_default_settings():
    doc = json.loads((Path(__file__).parent.parent / "docs" / "mcp-client.json").read_text())
    cfg = NectarVetMcpSettings()
    assert doc["client_id"] == cfg.client_id and doc["redirect_uris"] == [cfg.redirect_uri]
    assert len(cfg.client_id) <= 120  # Auth0's limit
    assert doc["token_endpoint_auth_method"] == "none" and "refresh_token" in doc["grant_types"]


def test_commands(tmp_path, monkeypatch, capsys):
    server = FakeServer()
    real_auth, real_client = nectar_mcp.NectarMcpAuth, nectar_mcp.NectarMcpClient
    monkeypatch.setattr(nectar_mcp, "NectarMcpAuth",
                        lambda *a: real_auth(*a, transport=httpx.MockTransport(server)))
    monkeypatch.setattr(nectar_mcp, "NectarMcpClient",
                        lambda a: real_client(a, transport=httpx.MockTransport(server)))
    settings = tmp_path / "settings.yaml"
    settings.write_text(f"sip: {{registrar: x, domain: x, username: x, transfer_target: x}}\n"
                        f"pims: {{nectarvet_mcp: {{url: '{URL}', client_id: '{CLIENT_ID}'}}}}\n")

    def paste(_prompt):
        url = next(line for line in capsys.readouterr().out.splitlines() if line.startswith(f"{HOST}/mcp/authorize"))
        q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        server.challenge = q["code_challenge"]
        return f"{REDIRECT}?code=good&state={q['state']}"

    monkeypatch.setattr("builtins.input", paste)
    server.send_refresh = False
    assert cli.main(["--settings", str(settings), "nectarvet-mcp-login"]) == 0
    out = capsys.readouterr().out
    assert "Signed in as clawdia@clinic.example" in out and "WARNING" in out and "access1" not in out
    assert (tmp_path / "auth" / "nectarvet-mcp.json").exists()
    assert cli.main(["--settings", str(settings), "nectarvet-mcp-tools", "--json"]) == 0
    assert [t["name"] for t in json.loads(capsys.readouterr().out)] == ["find_client", "book", "mystery"]
    (tmp_path / "auth" / "nectarvet-mcp.json").unlink()
    assert cli.main(["--settings", str(settings), "nectarvet-mcp-tools"]) == 1
    assert "nectarvet-mcp-login" in capsys.readouterr().err
