"""Reading the OpenAPI document, which can fail and can be on another host."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import pytest
import yaml
from click.testing import CliRunner

from toolparity.cli import main

DOCUMENT = {
    "paths": {
        "/profile": {
            "get": {
                "responses": {
                    200: {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"id": {"type": "integer"}},
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}


class Files(BaseHTTPRequestHandler):
    seen: ClassVar[list[tuple[str, str | None]]] = []

    def do_GET(self) -> None:
        self.seen.append((self.path, self.headers["Authorization"]))
        path = self.path.partition("?")[0]
        answers = {"/openapi.yaml": (200, yaml.safe_dump(DOCUMENT)), "/text": (200, "a: b: c")}
        status, text = answers.get(path, (404, ""))
        if path == "/moved":
            status = 302
        if path == "/private":
            status = 401
        self.send_response(status)
        self.send_header("Location", "http://user:SECRET-1@127.0.0.1:1/?api_key=SECRET-2")
        self.end_headers()
        self.wfile.write(text.encode())

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def files() -> Iterator[str]:
    Files.seen.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Files)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def run(tmp_path, extra_url, openapi_url):
    config = tmp_path / "parity.yaml"
    config.write_text(
        json.dumps(
            {
                "version": 1,
                "name": "t",
                "target": {
                    "base_url": extra_url,
                    "mcp_url": "/assistant",
                    "openapi_url": openapi_url,
                },
                "identities": {"me": {"bearer_token": "SECRET-token"}},
                "discovery_identity": "me",
                "mappings": [
                    {"name": "profile", "rest": {"path": "/profile"}, "mcp": {"tool": "profile"}}
                ],
            }
        )
    )
    reports = [tmp_path / name for name in ("report.json", "report.html", "report.xml")]
    options = [f"--{kind}" for kind in ("json", "html", "junit")]
    arguments = [str(item) for pair in zip(options, reports, strict=True) for item in pair]
    result = CliRunner().invoke(main, ["check", "--config", str(config), *arguments])
    texts = [result.output, *(report.read_text() for report in reports)]
    return result.exit_code, texts


@pytest.mark.parametrize(
    ("path", "problem"),
    [
        ("/gone", "HTTP 404"),
        ("/moved", "HTTP 302"),
        ("/text", "neither JSON nor YAML"),
        ("/private", "HTTP 401. Credentials are sent only to"),
    ],
)
def test_a_failed_request_does_not_reveal_credentials(tmp_path, extra_url, files, path, problem):
    address = f"http://user:SECRET-1@{files}{path}?api_key=SECRET-2"
    code, texts = run(tmp_path, extra_url, address)
    assert code == 3
    for text in texts:
        assert "SECRET" not in text
    assert problem in " ".join(texts[1].split())
    assert f"{files}{path}" in texts[1]


def test_no_connection_does_not_reveal_credentials(tmp_path, extra_url):
    code, texts = run(tmp_path, extra_url, "http://user:SECRET-1@127.0.0.1:1/x?api_key=SECRET-2")
    assert code == 3
    assert not any("SECRET" in text for text in texts)


def test_a_yaml_document_on_another_host_is_read_without_credentials(tmp_path, extra_url, files):
    code, texts = run(tmp_path, extra_url, f"http://{files}/openapi.yaml")
    # The tool has no output schema, so there is nothing that could differ.
    assert (code, json.loads(texts[1])["results"][0]["status"]) == (0, "passed")
    for text in texts:
        assert "Output comparison skipped" in text
    assert Files.seen == [("/openapi.yaml", None)]
