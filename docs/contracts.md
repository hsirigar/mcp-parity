# Writing a ToolParity contract

Run `toolparity init --base-url URL` against the running application to draft one, or start with
[a complete example](../examples/your-app.yaml) or the [order demo](../parity.yaml). `init` pairs a tool with
an endpoint if their names fit, and its arguments decide between several. Check the pairs marked as guessed,
replace each `FILL_IN`, and add the cases that only you can know. It never replaces a file without `--force`.
Use `toolparity validate -c parity.yaml` to catch mistakes before a request reaches the application.
Add `--replay` to check that the recording parses and every recorded call has a matching read-only
mapping, tool schema and identity. Only a live run can verify the server's current tools and permissions.

## Top-level settings

| Setting | Meaning |
| --- | --- |
| `version`, `name` | Required. Use version 1 and a display name for reports. |
| `target.base_url` | Required absolute HTTP or HTTPS URL of the REST service. |
| `target.mcp_url`, `target.openapi_url` | Absolute URLs or paths appended to the base URL. Defaults are `/mcp` and `/openapi.json`. |
| `timeout_seconds` | Positive limit for each complete answer in seconds, default 10. A REST or MCP call that takes longer counts as not answered. |
| `identities` | Named callers. Each can specify `bearer_token`, `headers`, `rest_headers`, `mcp_headers` and `public_headers`. |
| `discovery_identity` | Caller for OpenAPI and MCP discovery. Defaults to `anonymous`. Cross-origin OpenAPI requests omit identity headers. |
| `error_patterns` | Ordered regular expressions and error outcomes for MCP tool errors, and for protocol errors with which a server rejects a call. Custom rules precede built-in rules. They also apply if a server hides a tool from a caller by saying that it does not exist, provided that `discovery_identity` can see the tool. |
| `normalize` | Comparison options shared by mappings. |
| `redact_fields` | Names of response fields to hide in reports and recordings, in addition to names such as `password` and `api_keys`. Everything inside such a field is hidden, also in objects and lists. Case is ignored. |
| `recording` | Recording path relative to the contract file. Defaults to `recordings/baseline.json`. |
| `mappings` | Required nonempty list of named REST and MCP pairs. |

Use `${NAME}` in string values for environment variables or `${NAME:-default}` for a fallback.
Tokens and headers can contain only ASCII characters. Header names are case-insensitive. An interface-specific header overrides a common header,
which overrides the bearer token. Leave `as` out for an anonymous request. The reserved
`anonymous` identity cannot be configured. Keep real credentials out of names, URLs and case arguments.
Only list headers with non-sensitive values in `public_headers`. Use synthetic data for recordings.

## Mappings and cases

Each mapping has a unique `name`, a `rest.path`, and an `mcp.tool`. The default REST method is GET.
Path placeholders consume arguments first. `rest.arg_names` maps MCP argument names to REST names.
GET and DELETE put remaining arguments in the query. POST, PUT and PATCH use a JSON object
unless you name a whole-body argument with `rest.body_arg`. List any query parameters under
`rest.query_args` using the original argument names.

For a PATCH endpoint that distinguishes omission from null, the following cases send different bodies.

```yaml
- name: update_preferences
  rest: {method: PATCH, path: /preferences, body_arg: preferences}
  mcp: {tool: update_preferences}
  cases:
    - name: leave unchanged
    - name: clear
      args: {preferences: null}
    - name: replace
      args: {preferences: {language: en}}
```

Use a disposable target. Each case calls both interfaces. Unless the target is on this computer, `check` refuses
cases that can change data without `--allow-writes`: those of a method other than GET that are not marked
`read_only: true`, and those of a tool that the server declares as not read-only. If the `discovery_identity`
cannot see a tool, the callers of the cases are asked what the server declares about it. If none of them can see
it either, the case is refused as well. For writes, use `rest_args` and
`mcp_args` to override shared `args` with different record IDs. Only mark a mapping `read_only: true`
when all its calls are safe to repeat. With `--concurrency N`, independent GET cases on these mappings
can overlap when tool discovery succeeds and the tool allows it. All other contract cases run
sequentially. Replay can run independent recorded calls concurrently. Recording stays sequential.

A case needs a unique name within its mapping. `dimension` defaults to `response`.
Authentication, authorization and tenant isolation cases must specify `expect.outcome`.
Other cases default to success. A list of allowed outcomes still requires both interfaces to
agree. `expect.body` checks a subset of successful responses. Arrays must have equal length.
An explicit `body: null` requires no data. `must_not_contain` checks case-sensitive text before
the result is selected or fields are ignored.

A case that expects a record to be hidden also passes if the record was never created. For each security case
that expects `not_found`, add one in which somebody who may see the record must succeed. `check` adds a visible
note to a passed case if the contract has none: no case that must succeed is about the same address or one below
it, such as `/orders/2` for `/orders/{order_id}/status`, and none expects a body with a field such
as `order_id` that has this value. A field that is only called `id` does not count, because it does not say what it
identifies. Cases whose address has no parameter are not examined.

## Response comparison

- Set `rest.result_path` or `mcp.result_path` to select a field inside an envelope, such as
  `data.items`. MCP field renaming happens before selection.
- `mcp.blocks_are_items: true` treats text-only MCP replies as lists, including zero or one block.
- `normalize.rename_mcp_fields` maps field names at any depth. A collision keeps both original
  fields. `ignore_fields` matches a name or dotted suffix through arrays. Explicit body
  expectations still check ignored fields.
- `ignore_order` defaults to false. Enabling it compares arrays without dropping duplicates.
  `float_tolerance` is absolute and defaults to zero. `null_equals_missing` defaults to true.
- `compare_data: false` is for tools that answer in prose where REST answers in JSON. Outcomes,
  arguments, `must_not_contain` and `expect.body` are still checked, and a note says that the data
  was not. An error that a tool returns as ordinary text, without `isError`, counts as a success and
  would go unnoticed. If a tool does that, add its wording to `must_not_contain`, such as `"Error:"`.
  `replay` still compares the data, because both sides come from the tool.
- Mapping-level options extend global ignored fields and renames. Other mapping options override
  the corresponding global setting.

## Schema comparison

`check` compares the operation's path and query parameters and JSON body fields to the tool's
named arguments. Headers and cookies are outside this comparison. Body fields marked `readOnly` are
for the server to set, so a tool should not accept them. Use `schema_ignore` for
intentionally different arguments. For a whole-body argument, the comparison includes the body
schema as a single argument. When flattening fields into separate arguments, use explicit
validation cases for constraints spanning multiple fields.

Some APIs describe an address for every table or type, such as `/tables/orders`, while one tool
serves all of them. Name one of these addresses to compare the tool with it:

```yaml
rest: {path: "/tables/{table}", openapi_path: /tables/orders}
mcp: {tool: query_table}
```

Requests still use `path`. Arguments that are a fixed part of `openapi_path`, here `table`, must
exist and be required in the tool. Their type is not compared, because OpenAPI does not describe it.

The first successful response with a JSON schema in status-code order supplies the REST output.
The output comparison covers field names, types, required fields, formats, enumerations and
nested containers. It ignores output defaults and numeric bounds. Missing output schemas and
unresolved result paths produce a note. Set `require_output_schema: true` to fail in that case.
Set `check_schema: false` to disable schema checks for one mapping.

`replay` compares the recorded and current MCP schemas directly. It checks the entire input object,
including limits on property counts and restrictions on additional arguments. Narrower input
constraints, removed arguments, newly required arguments and removed output fields fail the check.
Wider input limits and new optional arguments usually produce notes. An existing type restriction
on unnamed arguments still applies when one gains a name.

Local references can be recursive. ToolParity preserves overlapping `oneOf` choices because a value
must match exactly one alternative. For example, 7 matches both `integer` and `number`, so it
satisfies their `anyOf` but fails their `oneOf`. Reordering alternatives alone is harmless.
Models that differ in a field such as `kind` exclude each other. For them, `oneOf` and `anyOf` mean the
same, and accepting one more model is a compatible change.

ToolParity compares declarations and observed cases. It cannot prove equivalence for arbitrary
JSON Schemas, resolve external schema files, or verify behavior for every possible input.
Pair schema checks with explicit boundary cases for your application's rules.
