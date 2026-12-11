"""Credential injection (#5): config, the proxy's request check, and the whole
intercepted path in-process (a fake upstream, no Docker)."""
import asyncio
import json
import os
import shutil
import ssl
import subprocess

import pytest

from hindfix import netproxy
from hindfix.agents import ShellAgent
from hindfix.models import AgentConfig, load_config
from hindfix.netproxy import ANTHROPIC_ENDPOINTS, Intercept, check_request, parse_endpoints, parse_head
from hindfix.sandbox import LocalSandbox, Workspace, placeholder_for

PH, REAL = "sk-ant-oat01-hindfix-placeholder-abc", "sk-ant-oat01-REAL-SECRET"
PH2, REAL2 = "sk-ant-api03-hindfix-placeholder-def", "sk-ant-api03-REAL-KEY"


def rule():
    return Intercept("api.anthropic.com", ANTHROPIC_ENDPOINTS, {PH: REAL, PH2: REAL2})


def req(method="POST", target="/v1/messages?beta=true", **extra):
    h = [("Host", "api.anthropic.com"), ("Content-Type", "application/json"), ("Content-Length", "2")]
    h += [(k.replace("_", "-"), v) for k, v in extra.items()]
    return check_request(method, target, h, rule())


# ---------------------------------------------------------------- the request check


def test_bearer_placeholder_is_swapped_for_the_real_token():
    out, framing = req(Authorization=f"Bearer {PH}", Connection="keep-alive", Cookie="a=b")
    assert out is not None and framing == ("length", 2)
    d = dict(out)
    assert d["Authorization"] == f"Bearer {REAL}" and d["Host"] == "api.anthropic.com"
    assert d["Connection"] == "close" and "Cookie" not in d
    assert PH not in json.dumps(out)


def test_api_key_placeholder_is_swapped():
    out, _ = req(x_api_key=PH2)
    assert dict(out)["x-api-key"] == REAL2


@pytest.mark.parametrize("headers, why", [
    ({"Authorization": "Bearer sk-ant-oat01-AGENTS-OWN"}, "authorization is not the key"),
    ({"x_api_key": "sk-ant-api03-AGENTS-OWN"}, "x-api-key is not the key"),
    ({"Authorization": f"Bearer {PH}", "x_api_key": "sk-ant-api03-AGENTS-OWN"}, "x-api-key is not the key"),
    ({"Authorization": f"Basic {PH}"}, "not a Bearer token"),
    ({}, "no credential"),
])
def test_any_other_key_is_refused(headers, why):
    out, reason = req(**headers)
    assert out is None and why in reason
    assert "AGENTS-OWN" not in reason and REAL not in reason  # never logged


def test_two_credential_headers_of_one_kind_are_refused():
    h = [("Host", "api.anthropic.com"), ("x-api-key", PH2), ("X-Api-Key", PH2)]
    out, reason = check_request("POST", "/v1/messages", h, rule())
    assert out is None and "more than one" in reason


@pytest.mark.parametrize("method, target", [
    ("GET", "/v1/messages"), ("POST", "/v1/files"), ("POST", "/v1/messages/batches"),
    ("GET", "/api/oauth/profile"), ("POST", "/v1/messages/../files"), ("POST", "/v1//messages"),
    ("POST", "https://api.anthropic.com/v1/messages"), ("POST", "/api/claude_code/settings"),
    ("GET", "/api/oauth/profile"), ("POST", "/v1/messages/count_tokens/x"),
])
def test_only_listed_endpoints_pass(method, target):
    out, reason = req(method, target, Authorization=f"Bearer {PH}")
    assert out is None


@pytest.mark.parametrize("method, target", [
    ("POST", "/v1/messages/count_tokens?beta=true"), ("GET", "/api/claude_code/policy_limits"),
    ("GET", "/api/claude_code/settings"),
])
def test_what_claude_code_needs_passes(method, target):
    assert req(method, target, Authorization=f"Bearer {PH}")[0] is not None


def test_host_header_must_name_the_intercepted_host():
    h = [("Host", "evil.example.com"), ("Authorization", f"Bearer {PH}")]
    out, reason = check_request("POST", "/v1/messages", h, rule())
    assert out is None and "Host header" in reason
    h = [("Authorization", f"Bearer {PH}")]
    assert check_request("POST", "/v1/messages", h, rule())[0] is None
    h = [("Host", "api.anthropic.com:443"), ("Authorization", f"Bearer {PH}")]
    assert check_request("POST", "/v1/messages", h, rule())[0] is not None


@pytest.mark.parametrize("extra, ok", [
    ({"Transfer-Encoding": "chunked"}, False),  # with Content-Length too: ambiguous
    ({"Content-Length": "3"}, False),
])
def test_ambiguous_body_length_is_refused(extra, ok):
    h = [("Host", "api.anthropic.com"), ("Authorization", f"Bearer {PH}"), ("Content-Length", "2"),
         *extra.items()]
    assert (check_request("POST", "/v1/messages", h, rule())[0] is not None) == ok


def test_chunked_body():
    h = [("Host", "api.anthropic.com"), ("Authorization", f"Bearer {PH}"), ("Transfer-Encoding", "chunked")]
    assert check_request("POST", "/v1/messages", h, rule())[1] == ("chunked", 0)
    h[-1] = ("Transfer-Encoding", "gzip, chunked")
    assert check_request("POST", "/v1/messages", h, rule())[0] is None


def test_head_parsing_rejects_folding_and_space_before_colon():
    assert parse_head(b"POST /v1/messages HTTP/1.1\r\nHost: x\r\nA: b")[1] == [("Host", "x"), ("A", "b")]
    assert parse_head(b"POST / HTTP/1.1\r\nHost : x") is None
    assert parse_head(b"POST / HTTP/1.1\r\n x-api-key: y") is None
    assert parse_head(b"garbage") is None


def test_endpoint_entries():
    assert parse_endpoints(["post /v1/messages"]) == {("POST", "/v1/messages")}
    for bad in ["/v1/messages", "POST v1/messages", "POST /v1/messages?x=1", "POST /v1/%2e%2e/files", 42]:
        with pytest.raises(ValueError):
            parse_endpoints([bad])


def test_intercept_repr_hides_credentials():
    assert REAL not in repr(rule()) and PH not in repr(rule())


def test_placeholder_keeps_only_the_key_prefix():
    p = placeholder_for(REAL)
    assert p.startswith("sk-ant-oat01-hindfix-placeholder-") and "REAL" not in p
    assert placeholder_for("plain-token").startswith("hindfix-placeholder-")
    assert placeholder_for(REAL) != p  # fresh every time


# ---------------------------------------------------------------- config


def test_injection_is_on_by_default_for_anthropic_credentials():
    a = AgentConfig(name="c", cmd="x", env=["CLAUDE_CODE_OAUTH_TOKEN", "DISABLE_AUTOUPDATER=1"])
    assert a.injected_names == ["CLAUDE_CODE_OAUTH_TOKEN"]
    assert a.inject_hosts == ["api.anthropic.com"] and a.inject_endpoints == list(ANTHROPIC_ENDPOINTS)
    agent = ShellAgent(a)
    assert agent.inject.names == ["CLAUDE_CODE_OAUTH_TOKEN"] and agent.inject.hosts == ["api.anthropic.com"]
    assert AgentConfig(name="o", cmd="x", env=["OPENAI_API_KEY"]).injected_names == []
    assert ShellAgent(AgentConfig(name="o", cmd="x", env=["OPENAI_API_KEY"])).inject is None


def test_inject_opt_out_and_explicit():
    assert AgentConfig(name="c", cmd="x", env=["ANTHROPIC_API_KEY"], inject=[]).injected_names == []
    a = AgentConfig(name="g", cmd="x", env=["OPENAI_API_KEY"], inject=["OPENAI_API_KEY"],
                    inject_hosts=["api.openai.com"], inject_endpoints=["POST /v1/responses"])
    assert a.injected_names == ["OPENAI_API_KEY"] and a.inject_endpoints == ["POST /v1/responses"]


@pytest.mark.parametrize("kw, match", [
    ({"inject": "ANTHROPIC_API_KEY"}, "list of environment variable names"),
    ({"inject": ["BAD-NAME"]}, "list of environment variable names"),
    ({"inject": ["K"], "env": ["K=v"]}, "set in env with a value"),
    ({"inject": ["K"], "inject_hosts": ["api.openai.com"]}, "inject_endpoints"),
    ({"inject_hosts": [".openai.com"]}, "no leading dot"),
    ({"inject_endpoints": ["/v1/messages"]}, "METHOD /path"),
    ({"inject_endpoints": "POST /v1/messages"}, "must be a list"),
])
def test_bad_inject_config(kw, match):
    with pytest.raises(ValueError, match=match):
        AgentConfig(name="x", cmd="x", **kw)


def test_unknown_agent_key_is_an_error(tmp_path):
    p = tmp_path / "hindfix.toml"
    p.write_text('[agents.c]\ncmd = "x"\ninjcet = []\n')
    with pytest.raises(ValueError, match=r"unknown \[agents.c\] key 'injcet'"):
        load_config(p)
    p.write_text('[agents.c]\ncmd = "x"\nenv = ["ANTHROPIC_API_KEY"]\ninject = []\n')
    assert load_config(p).agents["c"].injected_names == []


def test_env_gives_the_placeholder_not_the_real_value(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", REAL)
    ws = Workspace(tmp_path, tmp_path / "w", tmp_path / "v", tmp_path / "t", tmp_path / "h")
    sb = LocalSandbox()
    assert sb.env(ws, passthrough=["CLAUDE_CODE_OAUTH_TOKEN"])["CLAUDE_CODE_OAUTH_TOKEN"] == REAL
    ws.placeholders = {"CLAUDE_CODE_OAUTH_TOKEN": PH}
    assert sb.env(ws, passthrough=["CLAUDE_CODE_OAUTH_TOKEN"])["CLAUDE_CODE_OAUTH_TOKEN"] == PH
    sb.set_phase(ws, "tests")  # any phase switch forgets them
    assert ws.placeholders == {}


def test_local_backend_does_not_inject():
    assert not LocalSandbox().injects


# ---------------------------------------------------------------- the whole path, in-process


def _openssl_ok() -> bool:
    exe = shutil.which("openssl")
    if not exe:
        return False
    v = subprocess.run([exe, "version"], capture_output=True, text=True).stdout
    return v.startswith("OpenSSL 3") or v.startswith("OpenSSL 4")


needs_openssl = pytest.mark.skipif(not _openssl_ok(), reason="needs OpenSSL 3 (req -CA)")


@pytest.fixture
def proxy_state(tmp_path, monkeypatch):
    """A fresh proxy STATE with a CA in tmp_path, and an upstream stand-in."""
    keys = tmp_path / "keys"
    keys.mkdir(mode=0o700)
    monkeypatch.setattr(netproxy, "STATE", netproxy.State())
    pem = netproxy.make_ca(["api.anthropic.com"], keys=str(keys))
    netproxy.STATE.ca_hosts = ["api.anthropic.com"]
    netproxy.STATE.leaf["api.anthropic.com"] = netproxy.make_leaf("api.anthropic.com", keys=str(keys))
    with pytest.raises(RuntimeError, match="already has a CA"):
        netproxy.make_ca(["api.anthropic.com"], keys=str(keys))  # never reused or replaced
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text(pem)
    return keys, ca_file


async def _upstream_server(keys):
    """Answers every request with what it received (a stand-in for the API)."""
    ctx = netproxy.STATE.leaf["api.anthropic.com"]

    async def serve(r, w):
        head = await r.readuntil(b"\r\n\r\n")
        hdrs = {k.lower(): v for k, v in parse_head(head[:-4])[1]}
        if hdrs.get("transfer-encoding", "").lower() == "chunked":
            # read the whole chunked body before answering, as a real server does
            # (answering first and closing races the proxy still sending it)
            await r.readuntil(b"0\r\n\r\n")
            body = b""
        else:
            body = await r.readexactly(int(hdrs.get("content-length", "0")))
        echo = json.dumps({"head": head.decode(), "body": body.decode()}).encode()
        w.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: keep-alive\r\n"
                b"Content-Length: " + str(len(echo)).encode() + b"\r\n\r\n" + echo)
        await w.drain()
        w.close()

    return await asyncio.start_server(serve, "127.0.0.1", 0, ssl=ctx)


async def _client(port, ca_file, head: bytes, connect="api.anthropic.com:443"):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(f"CONNECT {connect} HTTP/1.1\r\nHost: {connect}\r\n\r\n".encode())
    reply = await r.readuntil(b"\r\n\r\n")
    if b" 200 " not in reply:
        return reply.decode()
    ctx = ssl.create_default_context(cafile=str(ca_file))
    await w.start_tls(ctx, server_hostname="api.anthropic.com")
    w.write(head)
    await w.drain()
    data = await asyncio.wait_for(r.read(), 20)
    w.close()
    return data.decode()


@needs_openssl
def test_intercepted_request_end_to_end(proxy_state, monkeypatch, capsys):
    keys, ca_file = proxy_state

    async def main():
        up = await _upstream_server(keys)
        up_port = up.sockets[0].getsockname()[1]
        up_ctx = ssl.create_default_context(cafile=str(ca_file))

        async def fake_upstream(host):
            assert host == "api.anthropic.com"
            return await asyncio.open_connection("127.0.0.1", up_port, ssl=up_ctx, server_hostname=host)

        monkeypatch.setattr(netproxy, "_open_upstream", fake_upstream)
        allow = ["api.anthropic.com", "pypi.org"]
        spec = {"intercept": {"api.anthropic.com": list(ANTHROPIC_ENDPOINTS)}, "creds": {PH: REAL}}
        netproxy.STATE.switch(1, "agent", allow, netproxy.parse_intercept(spec, allow))
        proxy = await asyncio.start_server(netproxy._handle, "127.0.0.1", 0)
        port = proxy.sockets[0].getsockname()[1]

        def msg(path="/v1/messages?beta=true", auth=f"Bearer {PH}", method="POST"):
            return (f"{method} {path} HTTP/1.1\r\nHost: api.anthropic.com\r\nAuthorization: {auth}\r\n"
                    "Content-Length: 2\r\nConnection: keep-alive\r\n\r\n{}").encode()

        ok = await _client(port, ca_file, msg())
        own_key = await _client(port, ca_file, msg(auth="Bearer sk-ant-oat01-AGENTS-OWN"))
        files = await _client(port, ca_file, msg("/v1/files"))
        chunked = await _client(port, ca_file, (
            f"POST /v1/messages HTTP/1.1\r\nHost: api.anthropic.com\r\nx-api-key: {PH}\r\n"
            "Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n").encode())
        proxy.close()
        up.close()
        return ok, own_key, files, chunked

    ok, own_key, files, chunked = asyncio.run(main())
    head, _, body = ok.partition("\r\n\r\n")
    assert head.startswith("HTTP/1.1 200") and "Connection: close" in head and "keep-alive" not in head
    seen = json.loads(body)
    assert f"Authorization: Bearer {REAL}" in seen["head"] and PH not in seen["head"]
    assert "Connection: close" in seen["head"] and seen["body"] == "{}"
    assert own_key.startswith("HTTP/1.1 403") and "not the key hindfix gave" in own_key
    assert files.startswith("HTTP/1.1 403") and "endpoint not allowed" in files
    # chunked bodies are relayed as they are; the fake upstream reads Content-Length only
    assert chunked.startswith("HTTP/1.1 200") and f"x-api-key: {REAL}" in json.loads(chunked.partition("\r\n\r\n")[2])["head"]
    log = capsys.readouterr().out
    assert "DENY agent api.anthropic.com POST /v1/messages (authorization is not the key" in log
    assert "DENY agent api.anthropic.com POST /v1/files (endpoint not allowed)" in log
    assert "PASS agent api.anthropic.com POST /v1/messages 200" in log
    assert REAL not in log and "AGENTS-OWN" not in log and PH not in log


@needs_openssl
def test_intercept_must_be_allowed_and_covered_by_the_ca(proxy_state):
    spec = {"intercept": {"api.anthropic.com": ["POST /v1/messages"]}, "creds": {PH: REAL}}
    with pytest.raises(ValueError, match="not allowed in this phase"):
        netproxy.parse_intercept(spec, ["pypi.org"])
    spec = {"intercept": {"api.openai.com": ["POST /v1/responses"]}, "creds": {}}
    with pytest.raises(ValueError, match="no CA for api.openai.com"):
        netproxy.parse_intercept(spec, ["api.openai.com"])


@needs_openssl
def test_ca_is_name_constrained(proxy_state, tmp_path):
    keys, ca_file = proxy_state
    text = subprocess.run(["openssl", "x509", "-in", str(ca_file), "-noout", "-text"],
                          capture_output=True, text=True).stdout
    assert "Name Constraints: critical" in text and "DNS:api.anthropic.com" in text
    assert "CA:TRUE, pathlen:0" in text
    assert oct(os.stat(keys / "ca.key").st_mode & 0o777) == "0o600"
