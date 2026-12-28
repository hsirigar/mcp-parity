"""Real servers for the integration tests. Nothing between the toolkit and an app is mocked."""

import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx2
import pytest

ROOT = Path(__file__).parent.parent
CONTRACT = ROOT / "parity.yaml"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _serve(module: str) -> Iterator[str]:
    port = _free_port()
    command = [sys.executable, "-m", "uvicorn", module, "--host", "127.0.0.1"]
    process = subprocess.Popen(
        [*command, "--port", str(port), "--log-level", "critical"],
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                httpx2.get(f"{url}/healthz").raise_for_status()
                break
            except httpx2.HTTPError:
                if process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"{module} did not start") from None
                time.sleep(0.05)
        yield url
    finally:
        process.terminate()
        process.wait(timeout=10)


@pytest.fixture(scope="session")
def broken_url() -> Iterator[str]:
    yield from _serve("demo.broken:app")


@pytest.fixture(scope="session")
def fixed_url() -> Iterator[str]:
    yield from _serve("demo.fixed:app")


@pytest.fixture(scope="session")
def regressed_url() -> Iterator[str]:
    yield from _serve("demo.regressed:app")


@pytest.fixture(scope="session")
def extra_url() -> Iterator[str]:
    yield from _serve("tests.extra_app:app")


@pytest.fixture(scope="session")
def sdk_url() -> Iterator[str]:
    yield from _serve("tests.sdk_app:app")
