"""Egress proxy for network = "allowlist" (docker backend).

The agent's container sits on an internal Docker network with no route out
and no DNS. Its only way out is this proxy, which runs in a container of its
own on both networks. It accepts HTTPS CONNECT to port 443 of the hosts the
current phase allows and refuses everything else: plain HTTP, other ports, IP
literals, unlisted names. It resolves names itself, so the agent never needs
DNS (no DNS tunnelling).

Phases. The allowlist changes with what runs in the workspace (install: the
package registries; agent: the model API; tests: nothing). It starts empty.
hindfix switches it with `docker exec <proxy> python3 -c <this file> control
<gen> <phase> <hosts>`, which talks to the proxy over an abstract Unix socket.
That socket lives in the proxy container's network namespace, so only a
process started inside the proxy container (by the Docker daemon, i.e. by the
host) can reach it; the agent's container has a namespace of its own. On a
switch the proxy first drops every open connection, tunnels included, then
answers "OK <gen>": no connection ever spans two phases.

Self-contained on purpose: hindfix starts it with `python3 -c <this file>`
inside the container, so it must not import anything from hindfix.

Allowlist entries: "pypi.org" matches that name only; ".anthropic.com"
matches the name and every subdomain.

Credential injection (#5). For the model API host(s) of an agent that injects
its credential, the proxy does not tunnel: it terminates TLS itself, with a
certificate from a CA made for this proxy alone (`ca` command: an EC key made
by openssl in /keys, a tmpfs only this container sees; name-constrained to the
hosts it intercepts; never reused, since the proxy lives as long as one
workspace). The agent's container trusts that CA. The agent only has a
placeholder key; on each request the proxy checks the endpoint against an
explicit list ("POST /v1/messages"), checks that every credential header
(Authorization, x-api-key) carries a placeholder it knows, swaps the real
credential in and forwards the request to the real host (verified TLS). Any
other endpoint, a missing or different key, or a Host header for another name
is refused and logged as DENY, like a blocked host. The real credentials come
over the control socket with the agent phase and are forgotten at the next
phase switch; they are never logged. Other hosts stay plain CONNECT tunnels.
"""

import asyncio
import base64
import json
import os
import socket
import ssl
import subprocess
import sys

PORT = 3128
CONTROL = "\0hindfix-netproxy"  # abstract socket: no file, scoped to the container's netns

# What each phase may reach by default. A leading dot allows every subdomain.
# Package registries, for the install step (pip, npm, pnpm, yarn, corepack).
DEFAULT_INSTALL_HOSTS = (
    "pypi.org", "files.pythonhosted.org",
    "registry.npmjs.org", "registry.yarnpkg.com", "repo.yarnpkg.com",
)
# The model API, for the agent. Other CLIs need their own: [agents.<name>] allow_hosts.
DEFAULT_AGENT_HOSTS = ("api.anthropic.com",)
# The old single allowlist ([sandbox] allow_hosts): both of the above.
DEFAULT_ALLOW_HOSTS = DEFAULT_AGENT_HOSTS + DEFAULT_INSTALL_HOSTS
IDLE_S = 600  # a tunnel with no traffic either way for this long is closed

# Credential injection. The endpoints of the Anthropic API an agent may use
# with the injected credential (exact paths; any query string passes): the
# model, token counting, and the two read-only lookups Claude Code makes at
# start (your organisation's policy limits and managed settings, which it then
# applies). Seen with claude 2.1.332 -p and an OAuth token; nothing else is needed.
DEFAULT_INJECT_HOSTS = ("api.anthropic.com",)
ANTHROPIC_ENDPOINTS = ("POST /v1/messages", "POST /v1/messages/count_tokens",
                       "GET /api/claude_code/policy_limits", "GET /api/claude_code/settings")
KEYS = "/keys"  # tmpfs of the proxy container: the CA and leaf keys, nowhere else
MAX_BODY = 64 << 20  # bytes of one request body
CRED_HEADERS = ("authorization", "x-api-key")
# Never forwarded: hop-by-hop headers, and cookies (no session but the injected key).
DROP_HEADERS = {"connection", "keep-alive", "proxy-connection", "proxy-authorization", "te",
                "upgrade", "expect", "cookie", "host"}


def parse_allow(raw: str) -> list[str]:
    return [h.strip().lower().rstrip(".") for h in raw.replace("\n", ",").split(",") if h.strip()]


def allowed(host: str, allow: list[str]) -> bool:
    host = host.strip().lower().rstrip(".")
    if not host or host.startswith("[") or host.replace(".", "").isdigit():
        return False  # IP literals never pass, even if listed
    for a in allow:
        if a.startswith("."):
            if host == a[1:] or host.endswith(a):
                return True
        elif host == a:
            return True
    return False


def target(request_line: str) -> tuple[str, str, int] | None:
    """(method, host, port) of a proxy request line, or None if malformed."""
    parts = request_line.split()
    if len(parts) != 3 or not parts[2].startswith("HTTP/"):
        return None
    method, dest = parts[0].upper(), parts[1]
    if method != "CONNECT":
        return (method, dest, 0)
    host, sep, port = dest.rpartition(":")
    if not sep or not port.isdigit():
        return None
    return (method, host.strip("[]"), int(port))


def parse_control(line: str) -> tuple[int, str, list[str]] | None:
    """(generation, phase, hosts) of a control line "PHASE <gen> <phase> <hosts|->",
    or None if malformed."""
    parts = line.split()
    if len(parts) != 4 or parts[0] != "PHASE" or not parts[1].isdigit() or not parts[2].isidentifier():
        return None
    return int(parts[1]), parts[2], [] if parts[3] == "-" else parse_allow(parts[3])


# ---------------------------------------------------------------- credential injection


def parse_endpoints(entries) -> set[tuple[str, str]]:
    """{(METHOD, /path)} from entries like "POST /v1/messages". Raises ValueError."""
    out = set()
    for e in entries:
        parts = e.split() if isinstance(e, str) else []
        if (len(parts) != 2 or not parts[0].isalpha() or not parts[1].startswith("/")
                or "?" in parts[1] or "#" in parts[1] or "%" in parts[1] or ".." in parts[1]):
            raise ValueError(f'endpoint {e!r}: write it as "METHOD /path", e.g. "POST /v1/messages"')
        out.add((parts[0].upper(), parts[1]))
    return out


class Intercept:
    """What the proxy does with one intercepted host in this phase."""

    def __init__(self, host: str, endpoints, creds: dict[str, str]) -> None:
        self.host = host
        self.endpoints = parse_endpoints(endpoints)
        self.creds = dict(creds)  # placeholder -> real credential

    def __repr__(self) -> str:  # never show the credentials
        return f"Intercept({self.host!r}, {len(self.endpoints)} endpoints, {len(self.creds)} credentials)"


def _safe(text: str, n: int = 120) -> str:
    """Printable, bounded text for a log line."""
    text = "".join(c if c.isprintable() and c != " " else "?" for c in text)
    return text[:n] + ("..." if len(text) > n else "")


def parse_head(head: bytes) -> tuple[list[str], list[tuple[str, str]]] | None:
    """(start line split in 3, [(name, value)]) of an HTTP/1.x message head, or None."""
    lines = head.decode("latin-1").split("\r\n")
    start = lines[0].split(" ", 2)
    if len(start) != 3:
        return None
    headers = []
    for ln in lines[1:]:
        if not ln:
            continue
        name, sep, value = ln.partition(":")
        if not sep or not name or name != name.strip() or any(c in name for c in " \t"):
            return None  # no obs-fold, no whitespace before the colon (request smuggling)
        headers.append((name, value.strip()))
    return start, headers


def check_request(method: str, target: str, headers: list[tuple[str, str]], rule: Intercept):
    """Decide one intercepted request. Returns (None, why) to refuse it, else
    (headers to forward, body framing): the credential swapped in, hop-by-hop
    headers and cookies dropped, Host set, `Connection: close` added. Framing is
    ("length", n) or ("chunked", 0). Never puts a credential in `why`."""
    if not target.startswith("/"):
        return None, "not an origin-form request"
    path = target.split("?", 1)[0]
    shown = f"{method} {_safe(path)}"
    if (method.upper(), path) not in rule.endpoints:
        return None, f"{shown} (endpoint not allowed)"
    lower = [(n.lower(), v) for n, v in headers]
    hosts = [v for n, v in lower if n == "host"]
    if len(hosts) != 1 or hosts[0].lower().rstrip(".") not in (rule.host, rule.host + ":443"):
        return None, f"{shown} (Host header is not {rule.host})"
    creds = [(n, v) for n, v in lower if n in CRED_HEADERS]
    if not creds:
        return None, f"{shown} (no credential)"
    out: list[tuple[str, str]] = [("Host", rule.host)]
    seen = set()
    for (n, v), (orig, _) in zip(lower, headers):
        if n in DROP_HEADERS:
            continue
        if n in CRED_HEADERS:
            if n in seen:
                return None, f"{shown} (more than one {n} header)"
            seen.add(n)
            scheme, token = "", v
            if n == "authorization":
                scheme, _, token = v.partition(" ")
                if scheme.lower() != "bearer":
                    return None, f"{shown} (authorization is not a Bearer token)"
                scheme += " "
            real = rule.creds.get(token.strip())
            if real is None:
                return None, f"{shown} ({n} is not the key hindfix gave the agent)"
            v = scheme + real
        out.append((orig, v))
    te = [v.lower() for n, v in lower if n == "transfer-encoding"]
    cl = [v for n, v in lower if n == "content-length"]
    if te and cl or len(te) > 1 or len(cl) > 1:
        return None, f"{shown} (ambiguous body length)"
    if te:
        if te[0] != "chunked":
            return None, f"{shown} (transfer-encoding {_safe(te[0], 20)})"
        framing = ("chunked", 0)
    else:
        n = cl[0] if cl else "0"
        if not n.isdigit() or int(n) > MAX_BODY:
            return None, f"{shown} (bad or too large content-length)"
        framing = ("length", int(n))
    out.append(("Connection", "close"))
    return out, framing


def serialize_head(start: str, headers: list[tuple[str, str]]) -> bytes:
    return (start + "\r\n" + "".join(f"{n}: {v}\r\n" for n, v in headers) + "\r\n").encode("latin-1")


def _openssl(*args: str) -> None:
    r = subprocess.run(["openssl", *args], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError("openssl " + args[0] + ": " + r.stderr.strip()[-300:])


def make_ca(hosts: list[str], keys: str = KEYS) -> str:
    """Create this proxy's CA (once: a second call fails) and return its
    certificate (PEM). Its key stays in `keys`; it may sign only `hosts`."""
    ca_key, ca_pem = os.path.join(keys, "ca.key"), os.path.join(keys, "ca.pem")
    if os.path.exists(ca_key):
        raise RuntimeError("this proxy already has a CA")
    permitted = ",".join(f"permitted;DNS:{h}" for h in hosts)
    _openssl("req", "-x509", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
             "-keyout", ca_key, "-out", ca_pem, "-days", "7",
             "-subj", f"/CN=hindfix workspace CA {os.urandom(6).hex()}",
             "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign",
             "-addext", f"nameConstraints=critical,{permitted}")
    with open(ca_pem) as f:
        return f.read()


def make_leaf(host: str, keys: str = KEYS) -> ssl.SSLContext:
    """A TLS server context for `host`, its certificate signed by the CA."""
    key, pem = os.path.join(keys, f"{host}.key"), os.path.join(keys, f"{host}.pem")
    _openssl("req", "-x509", "-new", "-CA", os.path.join(keys, "ca.pem"), "-CAkey", os.path.join(keys, "ca.key"),
             "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", key, "-out", pem,
             "-days", "7", "-subj", f"/CN={host}", "-addext", f"subjectAltName=DNS:{host}",
             "-addext", "basicConstraints=critical,CA:FALSE", "-addext", "keyUsage=critical,digitalSignature",
             "-addext", "extendedKeyUsage=serverAuth")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(pem, key)
    ctx.set_alpn_protocols(["http/1.1"])  # one request per connection, no HTTP/2
    return ctx


def parse_intercept(spec: dict, allow: list[str]) -> dict[str, Intercept]:
    """The intercept table of a PHASE spec {"intercept": {host: [endpoints]},
    "creds": {placeholder: real}}. Every host must be allowed in the phase and
    covered by the CA. Raises ValueError."""
    table = spec.get("intercept") or {}
    creds = spec.get("creds") or {}
    if not isinstance(table, dict) or not isinstance(creds, dict):
        raise ValueError("bad intercept spec")
    if not all(isinstance(k, str) and isinstance(v, str) and k and v for k, v in creds.items()):
        raise ValueError("bad credentials")
    out = {}
    for host, endpoints in table.items():
        host = host.lower().rstrip(".")
        if not allowed(host, allow) or host.startswith("."):
            raise ValueError(f"intercepted host {host} is not allowed in this phase")
        if STATE.ca_hosts is None or host not in STATE.ca_hosts:
            raise ValueError(f"no CA for {host}")
        out[host] = Intercept(host, endpoints, creds)
    return out


class State:
    """The current phase. Every open connection belongs to the generation it
    was accepted in, and is dropped when the generation changes."""

    def __init__(self) -> None:
        self.gen = 0
        self.phase = "start"
        self.allow: list[str] = []
        self.conns: set[asyncio.BaseTransport] = set()
        # host -> Intercept, for this phase only (the real credentials live here)
        self.intercept: dict[str, Intercept] = {}
        self.ca_hosts: list[str] | None = None  # set once the CA exists
        self.leaf: dict[str, ssl.SSLContext] = {}  # one server context per intercepted host

    def switch(self, gen: int, phase: str, allow: list[str], intercept: dict | None = None) -> int:
        """Apply a new phase; returns how many connections were dropped."""
        self.gen, self.phase, self.allow = gen, phase, allow
        self.intercept = intercept or {}
        dropped = list(self.conns)
        self.conns.clear()
        for t in dropped:
            try:
                t.abort()  # immediate: no flushing what a peer still has buffered
            except Exception:  # noqa: BLE001
                pass
        return len(dropped)


STATE = State()


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await asyncio.wait_for(reader.read(65536), IDLE_S)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception:  # noqa: BLE001 - any failure ends this direction of the tunnel
        pass
    finally:
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


def _log(verdict: str, what: str) -> None:
    print(f"{verdict} {what}", flush=True)


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    gen, phase = STATE.gen, STATE.phase
    raw = writer.transport
    STATE.conns.add(raw)
    up_w = None
    ups: list[asyncio.StreamWriter] = []  # upstream of an intercepted connection

    async def refuse(status: str, why: str) -> None:
        _log("DENY", f"{phase} {why}")
        writer.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
        try:
            await writer.drain()
        finally:
            writer.close()

    try:
        line = (await asyncio.wait_for(reader.readline(), 30)).decode("latin-1")
        for _ in range(100):  # skip the request headers
            h = await asyncio.wait_for(reader.readline(), 30)
            if h in (b"\r\n", b"\n", b""):
                break
        if STATE.gen != gen or not line:
            return  # dropped by a phase change while the request came in, or closed unasked
        t = target(line)
        if t is None:
            await refuse("400 Bad Request", "malformed request")
            return
        method, host, port = t
        if method != "CONNECT":
            await refuse("403 Forbidden", f"{method} {host} (only HTTPS is allowed)")
            return
        if port != 443 or not allowed(host, STATE.allow):
            await refuse("403 Forbidden", f"{host}:{port}")
            return
        rule = STATE.intercept.get(host.lower().rstrip("."))
        if rule is not None:
            _log("ALLOW", f"{phase} {host}:{port} (intercepted)")
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            await _intercept(reader, writer, rule, gen, phase, ups)
            return
        try:
            up_r, up_w = await asyncio.wait_for(asyncio.open_connection(host, port), 20)
        except Exception as e:  # noqa: BLE001
            await refuse("502 Bad Gateway", f"{host}:{port} unreachable ({type(e).__name__})")
            return
        if STATE.gen != gen:
            return  # the phase changed while connecting: the client is gone, so is this
        STATE.conns.add(up_w.transport)
        _log("ALLOW", f"{phase} {host}:{port}")
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(_pipe(reader, up_w), _pipe(up_r, writer))
    except Exception:  # noqa: BLE001 - a broken client must not take the proxy down
        pass
    finally:
        STATE.conns.discard(raw)
        for w in (writer, up_w, *ups):
            if w is not None:
                STATE.conns.discard(w.transport)
                try:
                    w.close()
                except Exception:  # noqa: BLE001
                    pass


async def _read_head(reader: asyncio.StreamReader) -> bytes:
    """One message head (up to the blank line), b"" at EOF. Raises if over the
    reader's limit (64 KiB) or slow."""
    try:
        return await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 60)
    except asyncio.IncompleteReadError as e:
        if e.partial:
            raise
        return b""


async def _relay_body(reader: asyncio.StreamReader, w: asyncio.StreamWriter, framing: tuple[str, int]) -> None:
    """Copy one request body, framed as the client sent it, at most MAX_BODY bytes."""
    async def copy(n: int) -> None:
        while n > 0:
            data = await asyncio.wait_for(reader.read(min(n, 65536)), IDLE_S)
            if not data:
                raise ConnectionError("client closed mid-body")
            w.write(data)
            await w.drain()
            n -= len(data)

    kind, n = framing
    if kind == "length":
        await copy(n)
        return
    total = 0
    while True:
        line = await asyncio.wait_for(reader.readline(), IDLE_S)
        if not line.endswith(b"\n"):
            raise ConnectionError("bad chunk")
        size = int(line.split(b";", 1)[0].strip(), 16)
        total += size
        if total > MAX_BODY:
            raise ConnectionError("body too large")
        w.write(line)
        if size == 0:
            while True:  # trailers, then the blank line
                t = await asyncio.wait_for(reader.readline(), IDLE_S)
                w.write(t)
                if t in (b"\r\n", b"\n", b""):
                    break
            await w.drain()
            return
        await copy(size + 2)


def _api_error(status: str, why: str) -> bytes:
    body = json.dumps({"type": "error", "error": {"type": "permission_error",
                                                   "message": f"hindfix sandbox refused this request: {why}"}}).encode()
    return (f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n").encode() + body


async def _open_upstream(host: str):
    """The real host, over TLS verified against the proxy image's CA store."""
    ctx = ssl.create_default_context()
    ctx.set_alpn_protocols(["http/1.1"])
    return await asyncio.open_connection(host, 443, ssl=ctx, server_hostname=host)


async def _intercept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, rule: Intercept,
                     gen: int, phase: str, ups: list) -> None:
    """Terminate TLS for rule.host, check one request, swap the credential in,
    forward it and stream the answer back. One request per connection: the
    answer carries Connection: close. The upstream writer goes into `ups`."""
    ctx = STATE.leaf[rule.host]
    await asyncio.wait_for(writer.start_tls(ctx), 30)
    STATE.conns.add(writer.transport)
    head = await _read_head(reader)
    if not head or STATE.gen != gen:
        return
    parsed = parse_head(head[:-4])
    if parsed is None or not parsed[0][2].startswith("HTTP/1."):
        _log("DENY", f"{phase} {rule.host} malformed request")
        writer.write(_api_error("400 Bad Request", "malformed request"))
        await writer.drain()
        return
    (method, target, version), headers = parsed
    fwd, framing = check_request(method, target, headers, rule)
    if fwd is None:
        _log("DENY", f"{phase} {rule.host} {framing}")
        writer.write(_api_error("403 Forbidden", f"{rule.host} {framing}"))
        await writer.drain()
        return
    if any(n.lower() == "expect" and v.lower() == "100-continue" for n, v in headers):
        writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
    try:
        up_r, up_w = await asyncio.wait_for(_open_upstream(rule.host), 20)
    except Exception as e:  # noqa: BLE001
        _log("DENY", f"{phase} {rule.host}:443 unreachable ({type(e).__name__})")
        writer.write(_api_error("502 Bad Gateway", f"{rule.host} unreachable"))
        await writer.drain()
        return
    ups.append(up_w)
    if STATE.gen != gen:
        return  # the phase changed while connecting
    STATE.conns.add(up_w.transport)
    path = target.split("?", 1)[0]
    up_w.write(serialize_head(f"{method} {target} HTTP/1.1", fwd))
    await _relay_body(reader, up_w, framing)
    while True:  # interim answers (100 Continue) go through as they are
        resp = await _read_head(up_r)
        if not resp:
            return
        rp = parse_head(resp[:-4])
        if rp is None:
            return
        (rver, status, reason), rheaders = rp
        if not (status.startswith("1") and status != "101"):
            break
        writer.write(resp)
    keep = [(n, v) for n, v in rheaders if n.lower() not in ("connection", "keep-alive", "proxy-connection")]
    writer.write(serialize_head(f"{rver} {status} {reason}", keep + [("Connection", "close")]))
    await writer.drain()
    _log("PASS", f"{phase} {rule.host} {method} {_safe(path)} {_safe(status, 3)}")
    await _pipe(up_r, writer)  # the rest, until upstream closes (we asked it to)


async def _control(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        line = (await asyncio.wait_for(reader.readline(), 10)).decode("latin-1")
        if line.startswith("CA "):
            reply = await _control_ca(line)
        else:
            msg = parse_control(line)
            # the second line: what to intercept in this phase, with the credentials (JSON)
            extra = (await asyncio.wait_for(reader.readline(), 10)).decode("utf-8") if msg else ""
            if msg is None:
                reply = "ERR malformed control line"
            elif msg[0] <= STATE.gen:
                reply = f"ERR stale generation {msg[0]} (now {STATE.gen})"
            else:
                gen, phase, allow = msg
                try:
                    spec = json.loads(extra) if extra.strip() else {}
                    intercept = parse_intercept(spec if isinstance(spec, dict) else {}, allow)
                    for host in intercept:
                        if host not in STATE.leaf:
                            STATE.leaf[host] = await asyncio.to_thread(make_leaf, host)
                except Exception as e:  # noqa: BLE001 - never echo the spec: it holds credentials
                    intercept, reply = None, f"ERR intercept: {type(e).__name__}: {_safe(str(e), 200)}"
                if intercept is not None:
                    dropped = STATE.switch(gen, phase, allow, intercept)
                    _log("PHASE", f"{phase} gen={gen} dropped={dropped} allow={','.join(allow) or '(nothing)'}"
                         + (f" intercept={','.join(intercept)}" if intercept else ""))
                    reply = f"OK {gen} {dropped}"
        writer.write((reply + "\n").encode())
        await writer.drain()
    except Exception:  # noqa: BLE001
        pass
    finally:
        writer.close()


async def _control_ca(line: str) -> str:
    """"CA <hosts>": make this proxy's CA, reply "CA <base64 PEM>"."""
    hosts = parse_allow(line[3:])
    if STATE.ca_hosts is not None:
        return "ERR this proxy already has a CA"
    if not hosts or any(h.startswith(".") or not allowed(h, [h]) for h in hosts):
        return "ERR CA needs host names"
    try:
        pem = await asyncio.to_thread(make_ca, hosts)
    except Exception as e:  # noqa: BLE001
        return f"ERR {type(e).__name__}: {_safe(str(e), 300)}"
    STATE.ca_hosts = hosts
    _log("CA", f"made for {','.join(hosts)}")
    return "CA " + base64.b64encode(pem.encode()).decode()


def _control_client(args: list[str]) -> int:
    """`control <gen> <phase> <hosts|->`: switch the running proxy, print its
    reply. An intercept spec (JSON, one line) is read from stdin, so
    credentials never appear on a command line. `ca <hosts>`: make the CA,
    print its certificate."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(60)
    if args and args[0] == "ca":
        msg = "CA " + ",".join(args[1:]) + "\n"
    else:
        spec = sys.stdin.readline().strip() if not sys.stdin.isatty() else ""
        msg = " ".join(["PHASE", *args]) + "\n" + (spec or "{}") + "\n"
    try:
        s.connect(CONTROL)
        s.sendall(msg.encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    except OSError as e:
        print(f"ERR {type(e).__name__}: {e}")
        return 1
    reply = data.decode("latin-1").strip()
    if reply.startswith("CA "):
        sys.stdout.write(base64.b64decode(reply[3:]).decode())
        return 0
    print(reply)
    return 0 if reply.startswith("OK ") else 1


async def _main() -> None:
    server = await asyncio.start_server(_handle, "0.0.0.0", PORT)
    control = await asyncio.start_unix_server(_control, path=CONTROL)
    _log("READY", "phase start, nothing allowed")
    async with server, control:
        await asyncio.gather(server.serve_forever(), control.serve_forever())


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "control":
        sys.exit(_control_client(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "ca":
        sys.exit(_control_client(sys.argv[1:]))
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        sys.exit(0)
