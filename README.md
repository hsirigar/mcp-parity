# ToolParity

[![CI](https://github.com/hsirigar/toolparity/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/hsirigar/toolparity/actions/workflows/ci.yml)

**Contract tests that keep an application's REST API and its MCP tools consistent.**

FastAPI 0.169.0 added native MCP support with `app.mcp()`. The
[documentation](https://fastapi.tiangolo.com/tutorial/mcp/#dependencies-and-authentication) is clear
about the catch: FastAPI dependencies, including the ones that authenticate your users, **do not apply
to MCP tools**. An endpoint that answers `401` can have a tool next to it that answers with the data.

ToolParity sends equivalent requests through both interfaces, over real HTTP and the real MCP protocol,
and fails your build when they differ, or when they agree on something your contract says is wrong.

In [Memos](https://github.com/usememos/memos), an open-source note-taking application, it found a REST API that
accepts what the MCP tool next to it rejects, and saves a memo with a misspelled visibility as private.
[More about that below.](#tried-on-a-real-application)

![Terminal recording. REST answers "order 2001 not found", but ToolParity shows that the MCP tool returns the order of another company. The fixed app passes all 34 checks. A replay against a later release finds that a discount has disappeared.](https://raw.githubusercontent.com/hsirigar/toolparity/main/docs/demo.gif)

The recording takes a minute and shows real output of the [demo applications](#the-demo-applications), one of
which is [broken on purpose](https://github.com/hsirigar/toolparity/blob/main/demo/broken.py).

## Quickstart

You need [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/hsirigar/toolparity.git
cd toolparity
uv sync
uv run toolparity validate --replay
uv run scripts/demo.sh
```

The script takes a few seconds. It checks a broken and a fixed version of the same API against one
contract, then records the fixed version and replays it against a later release. To present it in about
60 seconds, run `PAUSE=12 uv run scripts/demo.sh`.

To take the steps yourself, start the demo apps in two terminals:

```bash
uv run python -m demo broken   # http://127.0.0.1:8001, intentionally vulnerable
uv run python -m demo fixed    # http://127.0.0.1:8002
```

and run the contract in a third:

```bash
uv run toolparity check --config parity.yaml --base-url http://127.0.0.1:8001   # exit code 1
uv run toolparity check --config parity.yaml --base-url http://127.0.0.1:8002   # exit code 0
```

## Tried on a real application

[Memos](https://github.com/usememos/memos) is a note-taking application, written in Go by other people, with
a REST API and a built-in MCP server. On 28 December 2026, ToolParity compared 9 of the 34 tools of version
26.11.3 with their endpoints. Of 43 checks, 41 passed:

| | Passed |
| --- | --- |
| Authentication, authorization, and other users' private memos | 16 of 16 |
| Same data, same errors, same schema | 22 of 22 |
| Same input rejected | 3 of 5 |

Both failures are the same kind of difference. The OpenAPI document of Memos requires `content` and lists
the allowed values of `visibility`. The MCP tool enforces both, and the REST API neither:

| Creating a memo | REST | MCP |
| --- | --- | --- |
| without `content` | `200`, an empty memo | `missing required argument "body.content"` |
| with `visibility: EVERYONE` | `200`, saved as `PRIVATE` | rejected, not an allowed value |

Neither exposes data. But an integration with a typing error in `visibility` gets an error from one
interface, and a memo that nobody else can see from the other. Both are reported to the project as
[usememos/memos#6950](https://github.com/usememos/memos/issues/6950).

The run also found mistakes in ToolParity itself, such as false alarms about the formats that Google's
OpenAPI generator adds. They are fixed. To repeat it, start an empty
[Memos 26.11.3](https://github.com/usememos/memos/releases/tag/26.11.3) with
`./memos --port 8081 --data "$(mktemp -d)"`, and in a checkout of this repository run:

```bash
eval "$(python3 examples/memos_setup.py)"        # creates two users and four memos
toolparity check --config examples/memos.yaml    # exit code 1
```

## What a report looks like

`toolparity check --html report.html` writes this page for the broken demo
([download the full file](https://github.com/hsirigar/toolparity/blob/main/docs/example-report.html)):

![HTML report with a matrix of passed and failed checks for each tool](https://raw.githubusercontent.com/hsirigar/toolparity/main/docs/report.png)

<details>
<summary>The same result in the terminal, shortened</summary>

```text
 Mapping               Resp  Authn  Authz  Tenant  Valid  Error  Schema  Logic
 ──────────────────────────────────────────────────────────────────────────────
 get_order             1/1    0/2    1/2    1/2     2/2    1/1    1/1     1/1
 list_customer_orders  0/1    1/1    1/1    1/1     0/2     -     0/1     0/1
 check_inventory       0/1    1/1    0/1    1/1     1/1    1/1    1/1     0/1
 get_order_status      1/1    0/1     -     0/1     1/1    0/1    0/1      -

╭─ FAIL get_order::another tenant's order is hidden ───────────────────────────╮
│ ✗ MCP answered 'success' instead of 'not_found'.                             │
│ ✗ The MCP response contains 'globex', which must not appear.                 │
│ ✗ REST answered 'not_found' but MCP answered 'success'.                      │
│ hint: Protecting a REST endpoint does not protect the MCP tool next to it.   │
│ Authenticate MCP requests too, and enforce roles and tenants in code that    │
│ both interfaces share. FastAPI dependencies do not apply to tools: pass a    │
│ FastMCP provider to app.mcp(auth=...).                                       │
╰─────────────────────────────────────────────────────────── tenant_isolation ─╯
```

</details>

## What it checks

| Dimension | Question |
| --- | --- |
| `response` | Do both interfaces return the same data, after normalization? |
| `authentication` | Do both reject anonymous and invalid callers? |
| `authorization` | Do both enforce the same role rules? |
| `tenant_isolation` | Do both hide other tenants' data? |
| `validation` | Do both reject the same input? |
| `error` | Do failures mean the same thing on both sides? |
| `business_logic` | Do both apply the same rules, such as discounts? |
| `schema` | Does the tool's schema match the OpenAPI operation? (generated for each mapping) |
| `regression` | Did a recorded answer or schema change? (generated by `replay`) |

Agreement is not enough. Security cases must declare the correct outcome, so two interfaces that share
the same authorization bug still fail.

## Test your own application

Install ToolParity from [PyPI](https://pypi.org/project/toolparity/):

```bash
uv tool install toolparity        # or: pip install toolparity
```

It does not depend on FastAPI: it needs a REST API and an MCP server that speaks Streamable HTTP. The
test suite runs it against FastMCP, which `app.mcp()` uses, and the official Python SDK. Error messages of
the official TypeScript SDK are recognised too. Other servers may need a few `error_patterns`.

The schema check reads `openapi_url`, which is `/openapi.json` unless you set it. The document can be JSON or
YAML, and can be on another host, which receives no credentials.

Start your application and let `init` draft the contract:

```bash
export API_TOKEN=...              # if the application needs a bearer token
toolparity init --base-url http://127.0.0.1:8000 --token-env API_TOKEN
toolparity check                  # compares the schemas of all pairs it found
```

`init` reads the OpenAPI document and the tool list, and writes the pairs whose names and arguments fit to
`parity.yaml`. It marks those it guessed and lists the tools it could not match. The file contains the name
of the variable, never the token. For reads that need no arguments, it also adds a case that compares the
answers.

It does not guess which answers are correct, because the application would then approve its own mistakes. Who
may see what is up to you. Add cases like these:

```yaml
version: 1
name: My API
target:
  base_url: http://127.0.0.1:8000
  mcp_url: /mcp

identities:
  alice: { bearer_token: "${ALICE_TOKEN}" }
  bob: { bearer_token: "${BOB_TOKEN}" }
discovery_identity: alice

mappings:
  - name: get_order
    rest: { method: GET, path: "/orders/{order_id}" }
    mcp: { tool: get_order }
    read_only: true
    cases:
      - name: alice reads her order
        as: alice
        args: { order_id: 1 }
        expect: { body: { id: 1 } }
      - name: another tenant's order is hidden
        dimension: tenant_isolation
        as: alice
        args: { order_id: 2 }
        expect: { outcome: not_found, must_not_contain: [other-tenant] }
      - name: its owner can read it
        dimension: tenant_isolation
        as: bob
        args: { order_id: 2 }
        expect: { outcome: success }
```

The last case matters. A record that was never created is hidden from everybody, so without it the case before
it would pass on an empty database, even if every tool were open. `check` says so if such a case is missing.

[examples/your-app.yaml](https://github.com/hsirigar/toolparity/blob/main/examples/your-app.yaml)
shows JSON bodies, renamed arguments and fields, response envelopes, ignored fields, tolerances, and
custom error patterns. See the [configuration and schema reference](https://github.com/hsirigar/toolparity/blob/main/docs/contracts.md)
for the comparison rules and their limits.

Run `toolparity validate -c parity.yaml` before starting the servers. It resolves environment
variables and checks the contract locally. The built-in `anonymous` identity sends no identity
headers and cannot be redefined. Give authenticated callers a name and select them with `as`.

A case without body fields sends an empty object if the OpenAPI document says that the body is required, and
no body otherwise. With `body_arg`, one argument is the whole body. Omitting it sends no body.
Setting it to `null` sends the four bytes `null` as JSON.
Any other argument then has to be in the path, in `query_args`, or in the `mcp_args` of the case.
In a query string, a list becomes one parameter per item, and an object is sent as JSON.

A case without `expect.outcome` means that both interfaces must succeed and agree. Two rejections, for example
of an expired token, are a failure unless the case declares them. Cases about authentication, authorization or
tenant isolation must always state the outcome. `expect: { body: null }` means that both answer without data.

For a write, let each interface use its own record. Otherwise the second call finds what the first one
left behind. If the application is not on this computer, `check` runs writes only with `--allow-writes`:

```yaml
      - name: an admin can cancel an order
        as: admin
        rest_args: { order_id: 1 }
        mcp_args: { order_id: 2 }
```

### Use it from pytest

`toolparity.testing` runs the checks of a contract as pytest tests, and calls its mappings one by one. Use it
if a test needs a login, setup, cleanup, or the ID of a record that it has just created:

```python
import pytest
from toolparity.testing import Parity

parity = Parity("parity.yaml")  # the application has to be running


@pytest.mark.parametrize("check_id", parity.ids())
def test_contract(check_id):
    parity.run(check_id)


@pytest.fixture
def order():
    created = parity.rest("create_order", {"sku": "A-1", "units": 2}, identity="alice")
    yield created
    parity.rest("cancel_order", {"order_id": created["id"]}, identity="alice")


def test_a_new_order_can_be_read(order):
    parity.check("get_order", {"order_id": order["id"]}, identity="alice", body={"units": 2})


def test_a_new_order_is_hidden_from_others(order):
    parity.check("get_order", {"order_id": order["id"]}, identity="bob", outcome="not_found")
```

- `check` calls both interfaces, compares them, and returns the data of each as `.rest` and `.mcp`. It takes
  the settings of a case: `rest_args`, `mcp_args`, `outcome`, `body`, `must_not_contain`, and `ignore_fields`.
- `rest` and `mcp` call one interface and return its data.
- A difference fails the test with the same explanation as a report, without credentials. The returned data is
  not redacted, so do not print it.
- For a login, get the token in Python and pass it on: `Parity("parity.yaml", environ={"ALICE_TOKEN": token})`.
- Writes to another computer need `Parity(..., allow_writes=True)`.

### How answers are compared

Both answers become an *outcome* (`success`, `unauthenticated`, `forbidden`, `not_found`,
`invalid_input`, `conflict`, `rate_limited`, `server_error`, or `unclassified_error`) plus data.

- **REST** outcomes come from the HTTP status. A `404` does not count as `not_found` if the address itself seems
  to be wrong: the OpenAPI document does not describe it, and no case of the mapping must succeed.
- **MCP** tool errors are plain text, so outcomes come from patterns. Argument errors of the common SDKs
  and messages such as `not_found: ...` or `forbidden: ...` are recognised. Add others to
  `error_patterns`. The same applies if a server rejects a call with a protocol error (JSON-RPC).
- **Data** is compared by meaning: key order, `5` and `5.0`, equal instants in different time zones, and
  null and missing fields are the same. `"5"` and `5` are not, and neither are two 64-bit ids that differ
  only in the last digit.
- **Forbidden content** (`must_not_contain`, case-sensitive) is searched in everything a client can read:
  the REST body, and the text, structured content, and embedded resources of the MCP result.
- **No answer** (a timeout, a refused connection, a wrong MCP URL) is always an error, never agreement.

### Commands

```bash
toolparity init --base-url URL [--mcp-url /mcp] [--openapi-url /openapi.json] [--token-env NAME] [--output parity.yaml]
toolparity validate --config parity.yaml [--replay]
toolparity check  --config parity.yaml [--replay]
toolparity record --config parity.yaml [--output recording.json] [--force]
toolparity replay --config parity.yaml [--recording recording.json]
```

| Option | Effect |
| --- | --- |
| `--base-url`, `--mcp-url` | Override the target |
| `--only TEXT`, `-k TEXT` | Run only checks whose id contains the text, such as `get_order::unknown order` |
| `--json`, `--html`, `--junit` | Write the report to a file. All formats show the same results |
| `--verbose`, `-v` | List every check, not just failures |
| `--require-recorded` | In a replay, fail if a read-only case is not in the recording. Otherwise it is listed as skipped |
| `--allow-writes` | Run cases that can change data even if the target is not on this computer. `check` refuses to otherwise |
| `--concurrency N` | Run up to N independent read-only cases at once during `check` or `replay`. Defaults to 1 |

`validate --replay` additionally checks the local recording against the contract. Tool availability
and current server annotations are checked at replay time. `record` accepts the target options,
`--output` and `--force`.

For independent reads, try `toolparity check --concurrency 4`. A check can overlap with another
only for a GET marked `read_only: true` whose tool is discoverable and whose server annotations
allow it. All earlier reads finish before a write starts. Later cases wait for the write to finish.
Reports keep contract order, and each call has its own client session.

| Exit code | Meaning |
| --- | --- |
| 0 | Every check passed |
| 1 | At least one check failed |
| 2 | The configuration, recording, or usage is invalid |
| 3 | The application could not be reached, and nothing else failed |
| 4 | ToolParity itself crashed. Please report it |

In CI, start your application and run `toolparity check --junit parity.xml --html report.html`.

## MCP Time Machine

`check` cannot see a change that affects both interfaces equally. `record` saves the MCP side of your
contract as a JSON file you can commit, and `replay` repeats those calls against a newer version:

```bash
toolparity record --config parity.yaml
toolparity replay --config parity.yaml --base-url https://staging.example.com
```

It reports changed values, changed outcomes, removed tools, and breaking schema changes, such as an output
field that can now be missing. Compatible changes, such as a new optional argument or a wider limit, are
notes. An answer with an outcome that the contract does not allow is not recorded, but values are recorded
as they are, so run `check` first.

A case that was added after the recording has nothing to be compared with. It is listed as skipped, or fails
with `--require-recorded`, which is a good choice for CI. Record again to include it.

If a new recording lacks a call that the old one has, for example because a token has expired, `record` keeps the old
file and ends with exit code 2. Cases that you have removed from the contract do not count. `--force` replaces it
anyway.

A new optional field inside an argument is compatible too, even if it has a type. Strictly speaking, a caller
could already have sent a field of that name with another value, which the earlier version ignored. ToolParity
assumes that nobody does, because otherwise almost every new field would count as breaking.

- **Read-only.** Only mappings marked `read_only: true` are recorded or replayed. A tool whose own
  annotations say otherwise is refused, and editing a recording cannot get around either rule.
  Every selected call to a missing or unsafe tool fails, even if `--only` excludes the schema check.
- **No credentials.** Recordings store the *name* of an identity, never its headers. If a tool returns the
  value of a configured header, it is redacted, unless the header is listed in `public_headers` or the
  value is shorter than six characters. The values of fields such as `password` and `api_keys` are redacted
  too, and so are bearer tokens, JWTs, private keys and the keys of some well-known services. Add the names
  of other fields to `redact_fields`. Everything else a tool returns is stored, so record against synthetic
  data.

## Architecture

```mermaid
flowchart LR
    yaml[parity.yaml] --> config[config]
    config --> runner[runner]
    runner --> rest[rest_client] -->|HTTP| app[(Your app)]
    runner --> mcp[mcp_client] -->|MCP over Streamable HTTP| app
    rest --> normalize[normalize]
    mcp --> normalize
    normalize --> compare[compare and schema]
    compare --> report[Report]
    tm[timemachine] <--> rec[recording.json]
    config --> tm --> mcp
    normalize --> tm --> report
    report --> redact[redact] --> out[Terminal, JSON, HTML, JUnit]
```

| Module | Responsibility |
| --- | --- |
| `config` | YAML models, validation, environment variables |
| `draft` | Pairs endpoints with tools for `init` |
| `rest_client`, `mcp_client` | One real request each, with timeouts |
| `normalize` | Raw answers to outcomes and comparable data |
| `compare`, `schema` | Differences between values and between JSON Schemas |
| `schema_graph` | Reads JSON Schemas, following each reference once |
| `runner` | Runs cases and judges them against the contract and each other |
| `timemachine` | Record and replay |
| `testing` | The Python API for pytest |
| `redact`, `reporting` | Credential removal and the output formats |

## The demo applications

A multi-tenant order API on SQLite with synthetic data, using native `app.mcp()`.

- [`demo/fixed.py`](https://github.com/hsirigar/toolparity/blob/main/demo/fixed.py) shows how to do it right: one service layer and one set of
  constrained types, `app.mcp(auth=...)`, FastMCP's own `Depends` for the caller, and domain errors
  translated to `ToolError`.
- [`demo/broken.py`](https://github.com/hsirigar/toolparity/blob/main/demo/broken.py) has mistakes that are easy to make, each labelled `DEFECT`. Two are
  worth knowing about. A tool that takes the caller as an argument lets clients forge it. FastMCP before
  4.2.12 silently made such an argument out of a FastAPI `Depends()` parameter; newer versions refuse to
  register the tool. An `HTTPException` raised in a tool is masked, so agents see `Error calling tool`
  instead of a 404.
- [`demo/regressed.py`](https://github.com/hsirigar/toolparity/blob/main/demo/regressed.py) is a later release of the fixed app, for `replay`.

The broken app refuses requests that do not come from the loopback interface. Do not deploy it.

## Limitations

- Only Streamable HTTP is supported, not stdio or SSE. Only tools are tested, not resources or prompts.
- The cases of a contract are independent: there is no setup, teardown, or passing of values between them. Use
  [pytest](#use-it-from-pytest) for that. `check` runs every case it is given on **both** interfaces, so a
  write happens twice. Use a disposable database, and `rest_args` and `mcp_args` where a write only works once.
- Credentials are static headers. There is no OAuth flow. Put a valid token in an environment variable, or get
  one in Python and pass it to `Parity`.
- MCP error outcomes depend on message text, because the protocol has no error categories for tools.
- The schema check needs an OpenAPI document. Set `check_schema: false` without one.
  A missing output schema produces a note by default. Set `require_output_schema: true` on a
  mapping to fail the check in that case. The comparison covers a
  [subset of JSON Schema](https://github.com/hsirigar/toolparity/blob/main/docs/contracts.md#schema-comparison).
- A passing contract covers the cases you wrote. It is not a security audit.

## Related tools

If you only need to notice when an MCP server changes, tools such as
[mcp-contract](https://github.com/gulmezeren2-byte/mcp-contract),
[mcpact](https://github.com/jacquesbagui/mcpact), and
[trip-test](https://github.com/arjav1528/MCP-Tester) compare a server with its own earlier version.
ToolParity is for applications that offer the same operations over REST and MCP: it checks that both give
the same answers and enforce the same rules.

## Development

```bash
uv sync
uv run pytest              # starts real servers on free ports
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv audit --locked
uv run coverage run -m pytest && uv run coverage combine && uv run coverage report -m
```

`uv.lock` pins every dependency; FastAPI is pinned to 0.169.0. The `Dockerfile` contains the toolkit and
the demo:

```bash
docker build -t toolparity .
docker run --rm --entrypoint scripts/demo.sh toolparity
```

To record the demo at the top again, run `scripts/record_demo.py`, which explains how.

### Contributing

Issues and pull requests are welcome.

1. Open an issue first for anything larger than a fix, so the scope can be agreed.
2. Add a test. Integration tests use real servers; please do not mock REST or MCP.
3. For a new kind of defect, add it to `demo/broken.py` with a `DEFECT` comment, extend `parity.yaml`,
   and list the check in `tests/test_check.py`, which requires the exact set of failures.
4. Run the tests, `ruff` and `mypy` as shown above.

### Security

Please report vulnerabilities privately, as described in [SECURITY.md](https://github.com/hsirigar/toolparity/blob/main/SECURITY.md).

## License

[MIT](https://github.com/hsirigar/toolparity/blob/main/LICENSE)
