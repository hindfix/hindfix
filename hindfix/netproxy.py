"""Egress proxy for network = "allowlist" (docker backend).

The agent's container sits on an internal Docker network with no route out
and no DNS. Its only way out is this proxy, which runs in a container of its
own on both networks. It accepts HTTPS CONNECT to port 443 of the hosts in
HINDFIX_ALLOW_HOSTS and refuses everything else: plain HTTP, other ports, IP
literals, unlisted names. It resolves names itself, so the agent never needs
DNS (no DNS tunnelling).

Self-contained on purpose: hindfix starts it with `python3 -c <this file>`
inside the container, so it must not import anything from hindfix.

Allowlist entries: "pypi.org" matches that name only; ".anthropic.com"
matches the name and every subdomain.
"""

import asyncio
import os
import sys

PORT = 3128

# The model API and the package registries installs need. A leading dot
# allows every subdomain. Add your agent's API host (e.g. api.openai.com).
DEFAULT_ALLOW_HOSTS = (
    "api.anthropic.com",
    "pypi.org", "files.pythonhosted.org",
    "registry.npmjs.org", "registry.yarnpkg.com", "repo.yarnpkg.com",
)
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


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, allow: list[str]) -> None:
    async def refuse(status: str, why: str) -> None:
        _log("DENY", why)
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
        t = target(line)
        if t is None:
            await refuse("400 Bad Request", "malformed request")
            return
        method, host, port = t
        if method != "CONNECT":
            await refuse("403 Forbidden", f"{method} {host} (only HTTPS is allowed)")
            return
        if port != 443 or not allowed(host, allow):
            await refuse("403 Forbidden", f"{host}:{port}")
            return
        try:
            up_r, up_w = await asyncio.wait_for(asyncio.open_connection(host, port), 20)
        except Exception as e:  # noqa: BLE001
            await refuse("502 Bad Gateway", f"{host}:{port} unreachable ({type(e).__name__})")
            return
        _log("ALLOW", f"{host}:{port}")
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(_pipe(reader, up_w), _pipe(up_r, writer))
    except Exception:  # noqa: BLE001 - a broken client must not take the proxy down
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


async def _main() -> None:
    allow = parse_allow(os.environ.get("HINDFIX_ALLOW_HOSTS", ""))
    server = await asyncio.start_server(lambda r, w: _handle(r, w, allow), "0.0.0.0", PORT)
    _log("READY", ",".join(allow) or "(nothing allowed)")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        sys.exit(0)
