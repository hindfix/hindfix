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
"""

import asyncio
import socket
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


class State:
    """The current phase. Every open connection belongs to the generation it
    was accepted in, and is dropped when the generation changes."""

    def __init__(self) -> None:
        self.gen = 0
        self.phase = "start"
        self.allow: list[str] = []
        self.conns: set[asyncio.BaseTransport] = set()

    def switch(self, gen: int, phase: str, allow: list[str]) -> int:
        """Apply a new phase; returns how many connections were dropped."""
        self.gen, self.phase, self.allow = gen, phase, allow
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
    STATE.conns.add(writer.transport)
    up_w = None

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
        for w in (writer, up_w):
            if w is not None:
                STATE.conns.discard(w.transport)
                try:
                    w.close()
                except Exception:  # noqa: BLE001
                    pass


async def _control(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        msg = parse_control((await asyncio.wait_for(reader.readline(), 10)).decode("latin-1"))
        if msg is None:
            reply = "ERR malformed control line"
        elif msg[0] <= STATE.gen:
            reply = f"ERR stale generation {msg[0]} (now {STATE.gen})"
        else:
            gen, phase, allow = msg
            dropped = STATE.switch(gen, phase, allow)
            _log("PHASE", f"{phase} gen={gen} dropped={dropped} allow={','.join(allow) or '(nothing)'}")
            reply = f"OK {gen} {dropped}"
        writer.write((reply + "\n").encode())
        await writer.drain()
    except Exception:  # noqa: BLE001
        pass
    finally:
        writer.close()


def _control_client(args: list[str]) -> int:
    """`control <gen> <phase> <hosts|->`: switch the running proxy, print its reply."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(15)
    try:
        s.connect(CONTROL)
        s.sendall((" ".join(["PHASE", *args]) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
    except OSError as e:
        print(f"ERR {type(e).__name__}: {e}")
        return 1
    reply = data.decode("latin-1").strip()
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
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        sys.exit(0)
