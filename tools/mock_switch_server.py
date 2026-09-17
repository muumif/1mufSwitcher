#!/usr/bin/env python3
"""Mock antenna switch server for testing the client without real hardware.

Re-implements the TCP control protocol and UDP discovery responder from
firmware/antenna_switch.ino closely enough to exercise every client feature
against it: connecting/reconnecting, antenna selection, active-flag
enforcement, labels, device name/serial, admin login/password, and discovery. See
README.md for the full protocol reference this mirrors.

State is in-memory only and resets on restart -- this is a protocol
stand-in for exercising the client, not a persistence-accurate device
emulator (the real firmware persists everything to flash; this doesn't).

No third-party dependencies (stdlib asyncio only), unlike the GUI client.

Usage:
    python3 tools/mock_switch_server.py
    python3 tools/mock_switch_server.py --port 5050 --password letmein -v
    python3 tools/mock_switch_server.py --no-discovery
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import sys
from dataclasses import dataclass, field

DISCOVERY_MAGIC = "ANTSWITCH_DISCOVER"
MAX_LABEL_LEN = 24
MAX_NAME_LEN = 24
MAX_PASSWORD_LEN = 32


def _truncate(text: str, max_len: int) -> str:
    """Mirrors the firmware's strncpy-into-a-fixed-buffer truncation."""
    return text[:max_len]


def _sanitize(text: str) -> str:
    """'|' is the wire delimiter for LABELS/ACTIVE/etc; the firmware
    silently replaces it with '-' rather than rejecting the command."""
    return text.replace("|", "-")


@dataclass
class SwitchState:
    name: str = "Antenna Switch"
    password: str = "admin"
    serial: str = "AA-BB-CC"
    firmware: str = "1.1.0-mock"
    current: int = 1
    labels: dict[int, str] = field(default_factory=lambda: {n: f"Antenna {n}" for n in range(1, 7)})
    active: dict[int, bool] = field(default_factory=lambda: {n: True for n in range(1, 7)})

    def __post_init__(self) -> None:
        # Mirrors setup()'s boot-antenna fallback: if the default is
        # inactive, boot onto the first active antenna instead.
        if not self.active[self.current]:
            for n in range(1, 7):
                if self.active[n]:
                    self.current = n
                    break


def log(verbose: bool, msg: str) -> None:
    if verbose:
        print(msg, file=sys.stderr)


class ClientConnection:
    """One TCP client, mirroring a firmware client slot: its own auth state,
    line-buffered command parsing, and the same replies/broadcasts."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        state: SwitchState,
        clients: set["ClientConnection"],
        verbose: bool,
    ) -> None:
        self.reader = reader
        self.writer = writer
        self.state = state
        self.clients = clients
        self.verbose = verbose
        self.authed = False
        self.peer = writer.get_extra_info("peername")

    async def send(self, msg: str) -> None:
        log(self.verbose, f"  -> {self.peer}: {msg}")
        try:
            self.writer.write((msg + "\n").encode("ascii"))
            await self.writer.drain()
        except (ConnectionError, OSError):
            pass

    async def broadcast(self, msg: str) -> None:
        for client in list(self.clients):
            await client.send(msg)

    def labels_message(self) -> str:
        return "LABELS " + "|".join(self.state.labels[n] for n in range(1, 7))

    def active_message(self) -> str:
        return "ACTIVE " + "|".join("1" if self.state.active[n] else "0" for n in range(1, 7))

    async def send_initial(self) -> None:
        await self.send(f"STATE {self.state.current}")
        await self.send(self.labels_message())
        await self.send(self.active_message())
        await self.send(f"NAME {self.state.name}")
        await self.send(f"SERIAL {self.state.serial}")
        await self.send(f"VERSION {self.state.firmware}")

    async def run(self) -> None:
        self.clients.add(self)
        log(self.verbose, f"Client connected: {self.peer} ({len(self.clients)} total)")
        await self.send_initial()
        try:
            buf = b""
            while True:
                chunk = await self.reader.read(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    text = line.replace(b"\r", b"").decode("ascii", errors="replace").strip()
                    if text:
                        log(self.verbose, f"  <- {self.peer}: {text}")
                        await self.handle_line(text)
        except (ConnectionError, OSError):
            pass
        finally:
            self.clients.discard(self)
            self.writer.close()
            log(self.verbose, f"Client disconnected: {self.peer} ({len(self.clients)} total)")

    # --- Command handling, mirroring parseAndEnqueue/executeCommand -----------

    async def handle_line(self, line: str) -> None:
        parts = line.split(None, 1)
        verb = parts[0].upper()
        rest = parts[1] if len(parts) > 1 else ""

        if verb == "SET":
            await self._cmd_set(rest)
        elif verb == "GET":
            await self.send(f"STATE {self.state.current}")
        elif verb == "LABELS":
            await self.send(self.labels_message())
            await self.send(self.active_message())
        elif verb == "NAME" and not rest:
            await self.send(f"NAME {self.state.name}")
        elif verb == "SERIAL":
            await self.send(f"SERIAL {self.state.serial}")
        elif verb == "VERSION":
            await self.send(f"VERSION {self.state.firmware}")
        elif verb == "AUTH":
            await self._cmd_auth(rest)
        elif verb == "SETLABEL":
            await self._cmd_setlabel(rest)
        elif verb == "SETACTIVE":
            await self._cmd_setactive(rest)
        elif verb == "SETNAME" and rest:
            await self._cmd_setname(rest)
        elif verb == "SETPASSWORD":
            await self._cmd_setpassword(rest)
        elif verb == "PING":
            await self.send("PONG")
        else:
            await self.send("ERR unknown command")

    async def _cmd_set(self, rest: str) -> None:
        arg = rest.split(None, 1)[0] if rest else ""
        if not arg.isdigit() or not (1 <= int(arg) <= 6):
            await self.send("ERR SET requires arg 1-6")
            return
        n = int(arg)
        if not self.state.active[n]:
            await self.send("ERR antenna not active")
            return
        if n != self.state.current:
            self.state.current = n
        await self.broadcast(f"STATE {self.state.current}")

    async def _cmd_auth(self, rest: str) -> None:
        password = rest.split(None, 1)[0] if rest else ""
        if not password:
            await self.send("ERR AUTH requires password")
            return
        if password == self.state.password:
            self.authed = True
            await self.send("AUTHOK")
        else:
            self.authed = False
            await self.send("AUTHERR bad password")

    async def _cmd_setlabel(self, rest: str) -> None:
        parts = rest.split(None, 1)
        arg = parts[0] if parts else ""
        text = parts[1] if len(parts) > 1 else ""
        if not arg.isdigit() or not (1 <= int(arg) <= 6):
            await self.send("ERR SETLABEL needs n 1-6")
            return
        if not text:
            await self.send("ERR text required")
            return
        if not self.authed:
            await self.send("ERR not authorized")
            return
        self.state.labels[int(arg)] = _truncate(_sanitize(text), MAX_LABEL_LEN)
        await self.broadcast(self.labels_message())

    async def _cmd_setactive(self, rest: str) -> None:
        parts = rest.split(None, 1)
        arg = parts[0] if parts else ""
        flag = parts[1].split(None, 1)[0] if len(parts) > 1 else ""
        if not arg.isdigit() or not (1 <= int(arg) <= 6):
            await self.send("ERR SETACTIVE needs n 1-6")
            return
        if flag not in ("0", "1"):
            await self.send("ERR SETACTIVE needs 0 or 1")
            return
        if not self.authed:
            await self.send("ERR not authorized")
            return
        self.state.active[int(arg)] = flag == "1"
        await self.broadcast(self.active_message())

    async def _cmd_setname(self, rest: str) -> None:
        if not self.authed:
            await self.send("ERR not authorized")
            return
        self.state.name = _truncate(_sanitize(rest), MAX_NAME_LEN)
        await self.broadcast(f"NAME {self.state.name}")

    async def _cmd_setpassword(self, rest: str) -> None:
        password = rest.split(None, 1)[0] if rest else ""
        if not password:
            await self.send("ERR SETPASSWORD needs text")
            return
        if not self.authed:
            await self.send("ERR not authorized")
            return
        self.state.password = _truncate(password, MAX_PASSWORD_LEN)
        await self.send("PWOK")


class DiscoveryProtocol(asyncio.DatagramProtocol):
    """Answers UDP broadcast discovery requests, mirroring
    serviceDiscovery() in the firmware."""

    def __init__(self, state: SwitchState, tcp_port: int, verbose: bool) -> None:
        self.state = state
        self.tcp_port = tcp_port
        self.verbose = verbose
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr) -> None:
        if data.decode("ascii", errors="replace").strip() != DISCOVERY_MAGIC:
            return
        reply = f"ANTSWITCH {self.state.name}|{self.state.serial}|{self.state.firmware}|{self.tcp_port}"
        log(self.verbose, f"[discovery] {addr} -> {reply}")
        assert self.transport is not None
        self.transport.sendto(reply.encode("ascii"), addr)


def _die_on_bind_failure(error: OSError, proto: str, host: str, port: int) -> None:
    """Replaces the raw asyncio traceback for a bind failure with a message
    that actually says what to do -- EADDRINUSE on port 5000 is almost
    always macOS AirPlay Receiver, which claims that port by default."""
    if error.errno != errno.EADDRINUSE:
        raise error
    hint = ""
    if port == 5000:
        hint = (
            "\n  Port 5000 is macOS AirPlay Receiver's default port. Either turn "
            "that off (System Settings -> General -> AirDrop & Handoff -> AirPlay "
            "Receiver) or run with a different --port."
        )
    print(f"error: {proto} port {host}:{port} is already in use.{hint}", file=sys.stderr)
    raise SystemExit(1)


async def run_server(args: argparse.Namespace) -> None:
    state = SwitchState(
        name=args.name, password=args.password, serial=args.serial, firmware=args.firmware
    )
    clients: set[ClientConnection] = set()

    async def on_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Matches the W5500's hard socket limit: a client beyond max_clients
        # is refused immediately rather than queued.
        if len(clients) >= args.max_clients:
            log(args.verbose, f"Rejecting client: at max_clients ({args.max_clients})")
            writer.close()
            return
        await ClientConnection(reader, writer, state, clients, args.verbose).run()

    try:
        server = await asyncio.start_server(on_connect, args.host, args.port)
    except OSError as e:
        _die_on_bind_failure(e, "TCP", args.host, args.port)
    print(f"Mock antenna switch listening on {args.host}:{args.port}")
    print(f"  name={state.name!r} serial={state.serial} firmware={state.firmware}")
    print(f"  admin password={state.password!r} (send: AUTH {state.password})")

    transport = None
    if not args.no_discovery:
        loop = asyncio.get_running_loop()
        try:
            transport, _ = await loop.create_datagram_endpoint(
                lambda: DiscoveryProtocol(state, args.port, args.verbose),
                local_addr=(args.host, args.discovery_port),
                allow_broadcast=True,
            )
        except OSError as e:
            _die_on_bind_failure(e, "UDP", args.host, args.discovery_port)
        print(f"  UDP discovery on {args.host}:{args.discovery_port}")

    try:
        async with server:
            await server.serve_forever()
    finally:
        if transport is not None:
            transport.close()


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="0.0.0.0", help="bind address (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=5000, help="TCP control port (default: 5000)")
    parser.add_argument(
        "--discovery-port", type=int, default=5001, help="UDP discovery port (default: 5001)"
    )
    parser.add_argument("--no-discovery", action="store_true", help="disable the UDP discovery responder")
    parser.add_argument("--max-clients", type=int, default=6, help="matches the real W5500 socket budget")
    parser.add_argument("--name", default="Antenna Switch", help="initial device name")
    parser.add_argument("--password", default="admin", help="initial admin password")
    parser.add_argument("--serial", default="AA-BB-CC", help="fake serial number reported by discovery")
    parser.add_argument("--firmware", default="1.1.0-mock", help="fake firmware version reported by discovery")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every command/reply/discovery")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    try:
        asyncio.run(run_server(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
