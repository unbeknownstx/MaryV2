"""Start Mary's browser, a private local Core and EverWork on one computer."""
from __future__ import annotations

import argparse
from http.client import HTTPConnection, HTTPException
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time

from mary.core.config import PathConfig


ROOT = Path(__file__).resolve().parents[1]
EVERWORK = ROOT / "integrations" / "everwork"
HOST = "127.0.0.1"


def check_ports(ports):
    if len(set(ports)) != len(ports) or not all(1024 <= port <= 65535 for port in ports):
        raise ValueError("Choose three different ports between 1024 and 65535.")
    for port in ports:
        with socket.socket() as probe:
            # An immediate restart may still have recently closed TCP connections.
            if os.name != "nt":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind((HOST, port))
            except OSError as error:
                raise RuntimeError(f"Port {port} is in use. Stop the other service or choose another port.") from error


def wait_until_ready(process, port, path):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"The service on port {port} exited during startup (code {process.returncode}).")
        connection = HTTPConnection(HOST, port, timeout=1)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            if response.status == 200:
                return
        except (OSError, HTTPException):
            pass
        finally:
            connection.close()
        time.sleep(0.2)
    raise RuntimeError(f"The service on port {port} did not become ready.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-port", type=int, default=8080)
    parser.add_argument("--core-port", type=int, default=8787)
    parser.add_argument("--everwork-port", type=int, default=3000)
    args = parser.parse_args(argv)
    check_ports((args.web_port, args.core_port, args.everwork_port))
    node = shutil.which("node")
    if not node or int(subprocess.check_output([node, "-p", "process.versions.node.split('.')[0]"], text=True)) < 24:
        raise RuntimeError("Install Node.js 24 or newer, then rerun this launcher.")
    if not (EVERWORK / "server.mjs").is_file():
        subprocess.run(["git", "submodule", "update", "--init", "--", "integrations/everwork"], cwd=ROOT, check=True)

    database = Path(os.environ.get("EVERWORK_DB") or PathConfig().data / "everwork" / "everwork.sqlite")
    password = os.environ.get("EVERWORK_ADMIN_PASSWORD") or secrets.token_urlsafe(32)
    core_url = f"http://{HOST}:{args.core_port}"
    core_token = os.getenv("MARY_LOCAL_CORE_TOKEN") or secrets.token_urlsafe(32)
    business = {"EVERWORK_ADMIN_PASSWORD": password, "MARY_EVERWORK_PORT": str(args.everwork_port)}
    node_env = {k: v for k, v in os.environ.items() if k.startswith(("EVERWORK_", "NODE_", "SSL_"))
                or k.upper() in {"PATH", "SYSTEMROOT", "TEMP", "TMP", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}}
    node_env.update(business, HOST=HOST, PORT=str(args.everwork_port), EVERWORK_DB=str(database.expanduser().resolve()))
    core_env = dict(os.environ, **business, MARY_CORE_URL="", MARY_CORE_HOST=HOST,
                    MARY_CORE_TOKEN=core_token, PORT=str(args.core_port))
    web_env = dict(os.environ, MARY_CORE_URL=core_url, MARY_CORE_TOKEN=core_token, MARY_MOBILE_HOST=HOST,
                   MARY_MOBILE_PORT=str(args.web_port), MARY_LOCAL_WEB_PORT=str(args.web_port),
                   MARY_DEVICE_ID="local-everwork-web", EVERWORK_ADMIN_PASSWORD="")
    services = [
        ([node, "server.mjs"], EVERWORK, node_env, args.everwork_port, "/api/catalog"),
        ([sys.executable, "-m", "mary.protocol.server"], ROOT, core_env, args.core_port, "/v1/health"),
        ([sys.executable, "-m", "mary.mobile.server"], ROOT, web_env, args.web_port, "/"),
    ]
    children = []

    def stop_on_signal(_signal, _frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, stop_on_signal)
    try:
        for command, cwd, env, port, path in services:
            child = subprocess.Popen(command, cwd=cwd, env=env)
            children.append(child)
            wait_until_ready(child, port, path)
        print(f"Mary is ready at http://{HOST}:{args.web_port}  |  More > EverWork", flush=True)
        print(f"EverWork database: {node_env['EVERWORK_DB']}", flush=True)
        while True:
            for child in children:
                if child.poll() is not None:
                    raise RuntimeError(f"A local service stopped (code {child.returncode}). See the service log above.")
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
