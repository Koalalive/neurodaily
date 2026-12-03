"""Local control channel for a running NeuroDaily Web workspace."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from errno import EADDRINUSE
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
from secrets import token_hex
import socket
from tempfile import NamedTemporaryFile

from .config import DEFAULT_DIRS
from .file_lock import file_lock

SERVICE_HEADER = "X-NeuroDaily-Service"


class ListenerUnavailable(OSError):
    """The process could not reserve its configured TCP endpoint."""


@contextmanager
def reserve_listeners(host: str, port: int):
    """Pass the same exclusively owned sockets to the server after startup checks."""
    if not 0 <= port <= 65535:
        raise ListenerUnavailable(f"Invalid port {port}. Enter a port from 0 to 65535.")
    with ExitStack() as stack:
        listeners = []
        try:
            addresses = socket.getaddrinfo(host or None, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)
            seen = set()
            for family, kind, protocol, _, address in addresses:
                if address in seen:
                    continue
                seen.add(address)
                listener = stack.enter_context(socket.socket(family, kind, protocol))
                if os.name == "nt":
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                else:
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6:
                    listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                target = listeners[0].getsockname()[1] if listeners else port
                listener.bind((address[0], target, *address[2:]))
                listener.listen(socket.SOMAXCONN)
                listeners.append(listener)
        except OSError as exc:
            endpoint = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            if exc.errno == EADDRINUSE or getattr(exc, "winerror", None) in {10013, 10048}:
                raise ListenerUnavailable(f"{endpoint} is occupied or reserved. Choose a free port.") from None
            raise ListenerUnavailable(f"Could not reserve {endpoint}: {exc}") from None
        yield listeners


@dataclass(frozen=True)
class Workspace:
    pid: int
    config: str
    token: str


def record_path(port: int) -> Path:
    return Path(DEFAULT_DIRS["output"]) / ".services" / f"web-{port}.json"


def load_workspace(port: int) -> Workspace | None:
    try:
        data = json.loads(record_path(port).read_text(encoding="utf-8"))
        workspace = Workspace(**data)
    except (OSError, TypeError, ValueError):
        return None
    if (type(workspace.pid) is int and workspace.pid > 0
            and isinstance(workspace.config, str) and Path(workspace.config).is_absolute()
            and isinstance(workspace.token, str) and len(workspace.token) == 64):
        return workspace
    return None


@contextmanager
def register_workspace(port: int, config: Path):
    path = record_path(port)
    path.parent.mkdir(parents=True, exist_ok=True)
    workspace = Workspace(os.getpid(), str(config), token_hex(32))
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
            temporary = Path(f.name)
            json.dump(asdict(workspace), f)
        with file_lock(path.with_suffix(".service.lock")):
            temporary.replace(path)
        yield workspace
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        with file_lock(path.with_suffix(".service.lock")):
            if load_workspace(port) == workspace:
                path.unlink(missing_ok=True)


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.7):
            return True
    except OSError:
        return False


def request(port: int, workspace: Workspace, path: str, *, method: str = "GET") -> dict | None:
    """Use a direct loopback connection and leave redirects to the caller."""
    conn = HTTPConnection("127.0.0.1", port, timeout=2.5)
    try:
        conn.request(method, path, headers={SERVICE_HEADER: workspace.token})
        response = conn.getresponse()
        if response.status != 200:
            return None
        data = json.loads(response.read())
        return data if isinstance(data, dict) else None
    except (OSError, HTTPException, ValueError):
        return None
    finally:
        conn.close()


def active_workspace(port: int) -> Workspace | None:
    workspace = load_workspace(port)
    info = request(port, workspace, "/api/service/identity") if workspace else None
    return workspace if info and info.get("pid") == workspace.pid else None
