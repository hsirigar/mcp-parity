"""Record the terminal demo for the README. Every command really runs; only the typing is simulated.

    uv run scripts/record_demo.py demo.cast
    agg --idle-time-limit 60 --last-frame-duration 9 --theme dracula demo.cast docs/demo.gif

agg (https://github.com/asciinema/agg) turns the recording into a GIF. Ports 8001-8003 must be free.
"""

import fcntl
import json
import os
import pty
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).parent.parent
COLUMNS, ROWS = 86, 27
APPS = {"broken": 8001, "fixed": 8002, "regressed": 8003}
CLEAR = None
# What to type, and how many seconds to leave the result on the screen.
SCENES = [
    ("# An order API. Every endpoint is also an MCP tool.", 1.2),
    ("# A user of the company acme asks for an order of another company:", 0.8),
    ('curl -H "Authorization: Bearer $ACME_TOKEN" http://127.0.0.1:8001/orders/2001', 1.8),
    ("# REST hides it. Does the MCP tool hide it too?", 0.8),
    ('toolparity check --base-url http://127.0.0.1:8001 -k "order::another tenant"', 13),
    (CLEAR, 0),
    ("# It does not. This is the whole contract against the fixed app:", 0.8),
    ("toolparity check --base-url http://127.0.0.1:8002", 7),
    (CLEAR, 0),
    ("# Record the answers, then replay them against the next release:", 0.8),
    ("toolparity record --base-url http://127.0.0.1:8002", 1.8),
    ('toolparity replay --base-url http://127.0.0.1:8003 -k "volume discount"', 11),
]


class Cast:
    """An asciicast v2 file, which is a header and one line for each piece of output."""

    def __init__(self) -> None:
        self.now = 0.0
        header = {"version": 2, "width": COLUMNS, "height": ROWS, "title": "ToolParity"}
        self.lines = [json.dumps(header)]

    def show(self, text: str, then: float = 0) -> None:
        self.lines.append(json.dumps([round(self.now, 3), "o", text]))
        self.now += then


def run(command: str, folder: Path) -> str:
    """The output of a command in a terminal, so that it has colours and the right width."""
    ours, theirs = pty.openpty()
    fcntl.ioctl(theirs, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
    environ = os.environ | {"ACME_TOKEN": "demo-acme-admin", "TERM": "xterm-256color"}
    environ.pop("NO_COLOR", None)
    process = subprocess.Popen(
        ["bash", "-c", command.replace("curl ", "curl -s ")],
        cwd=folder,
        env=environ,
        stdin=subprocess.DEVNULL,
        stdout=theirs,
        stderr=theirs,
    )
    os.close(theirs)
    output = b""
    while True:
        try:
            chunk = os.read(ours, 65536)
        except OSError:  # Linux reports the end of the output this way.
            break
        if not chunk:
            break
        output += chunk
    os.close(ours)
    process.wait()
    text = output.decode().strip("\r\n")
    return text + "\r\n"


def record(folder: Path) -> Cast:
    cast = Cast()
    prompt = "\033[1;32m$\033[0m "
    cast.show(prompt, 0.6)
    for command, pause in SCENES:
        if command is CLEAR:
            cast.show("\033[2J\033[H" + prompt, 0.4)
            continue
        comment = command.startswith("#")
        cast.show("\033[2m" if comment else "")
        for character in command:
            cast.show(character, 0.028)
        cast.show("\033[0m", 0.3)
        cast.show("\r\n" + ("" if comment else run(command, folder)))
        cast.show(prompt, pause)
    return cast


def wait_for(port: int) -> None:
    for _ in range(300):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz")
            return
        except OSError:
            time.sleep(0.1)
    sys.exit(f"nothing answers on port {port}")


def main(output: str) -> None:
    servers = [
        subprocess.Popen([sys.executable, "-m", "demo", app], cwd=ROOT, stderr=subprocess.DEVNULL)
        for app in APPS
    ]
    try:
        for port in APPS.values():
            wait_for(port)
        if any(server.poll() is not None for server in servers):
            sys.exit("ports 8001-8003 must be free")
        with tempfile.TemporaryDirectory() as folder:
            shutil.copy(ROOT / "parity.yaml", folder)
            cast = record(Path(folder))
    finally:
        for server in servers:
            server.terminate()
    Path(output).write_text("\n".join(cast.lines) + "\n")
    print(f"{output}: {cast.now:.0f} seconds")


if __name__ == "__main__":
    main(sys.argv[1])
