"""Create two users and a few memos in an empty Memos instance, for examples/memos.yaml.

Prints the access tokens as shell commands. Use it only with an instance made for this test.
"""

import json
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

MEMOS = [
    ("alice", "alice-private", "PRIVATE", "Only for Alice"),
    ("alice", "alice-public", "PUBLIC", "For everyone #news"),
    ("bob", "bob-private", "PRIVATE", "Only for Bob"),
    ("bob", "bob-protected", "PROTECTED", "For everyone who signed in"),
]


def post(url: str, body: dict[str, object], token: str = "") -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, json.dumps(body).encode(), headers)  # noqa: S310
    try:
        with urlopen(request, timeout=10) as response:  # noqa: S310
            result: dict[str, str] = json.load(response)
            return result
    except HTTPError as exc:
        sys.exit(f"{url} answered {exc.code}: {exc.read().decode()}")


def main(base: str) -> None:
    tokens = {"": ""}
    # The first user becomes the administrator, who then creates the second one.
    for name, role, creator in (("alice", "ADMIN", ""), ("bob", "USER", "alice")):
        password = f"{name}-password"
        user = {"username": name, "password": password, "role": role, "state": "NORMAL"}
        post(f"{base}/api/users", user, tokens[creator])
        credentials = {"username": name, "password": password}
        session = post(f"{base}/api/auth/signin", {"passwordCredentials": credentials})
        url = f"{base}/api/users/{name}/personalAccessTokens"
        parent = {"parent": f"users/{name}", "description": "ToolParity"}
        tokens[name] = post(url, parent, session["accessToken"])["token"]
    for name, memo, visibility, content in MEMOS:
        body = {"content": content, "visibility": visibility, "state": "NORMAL"}
        post(f"{base}/api/memos?memoId={memo}", body, tokens[name])
    for name in ("alice", "bob"):
        print(f"export {name.upper()}_TOKEN={tokens[name]}")


if __name__ == "__main__":
    main(sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8081")
