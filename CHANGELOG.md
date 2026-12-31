# Changelog

Notable changes to ToolParity. Before 1.0, a minor or patch release can make a check stricter. This file says
so when it does.

## Unreleased

**Added**

- `toolparity.testing.Parity` uses a contract from Python. It runs the checks of a contract as pytest tests, and
  calls mappings one by one, so that a test can log in, create a record, use its ID, and clean up.
- `check` adds a visible note to a passed security case that expects `not_found` if no other case shows that the
  record exists. Such a case also passes if the record was never created. The result and the exit code stay the
  same.

**Changed**

- **Stricter:** a `404` from an endpoint that the OpenAPI document does not describe no longer counts as
  `not_found`, unless another case of the mapping must succeed. With `check_schema: false`, a misspelled
  `rest.path` passed every case that expected `not_found`. Nothing changes if there is no OpenAPI document.
- **Stricter:** `timeout_seconds` limits a REST request as a whole, as it already did for MCP. It started again with
  every part of the answer, so an endpoint that never finished its answer kept `check` running forever. Increase
  it if an endpoint needs longer for a large answer. The same applies to the OpenAPI document.
- `check` refuses to run cases that can change data if the target is not on this computer, and ends with exit
  code 2 before it sends any case. Use `--allow-writes` if that is intended, for example for `http://app:8000`
  in CI. This concerns mappings with a method other than GET, unless they are marked `read_only: true`, and
  tools that the server declares as not read-only. It also concerns tools that the server shows neither to the
  `discovery_identity` nor to a caller in the selected cases, because nobody can tell what they do.

**Fixed**

- `record` no longer replaces a recording with one that lacks some of its calls. With an expired token it dropped
  every call of that identity and ended with exit code 0, and the next `replay` compared less. It now keeps the old
  file, names the missing calls and ends with exit code 2. Calls whose case is no longer in the contract do not
  count, and `--force` replaces the file anyway.
- One unusual value no longer ends the whole run with exit code 4 and without a report. Half of a surrogate pair,
  such as `"\ud800"`, is written out in reports and recordings. An answer with more than 100 levels fails its own
  check, because it cannot be compared. A token or header with a character that is not ASCII is an error in the
  configuration, found before anything is sent.
- Comparing lists inside lists no longer takes two to three times as long with every level if `ignore_order` is used
  with `float_tolerance` or an expected body. With 20 levels, `check` seemed to hang.
- `check --replay` keeps the results of `check` if the tools cannot be listed for the replay. It ended with exit code
  3 and without a report, even if `check` had found failures. The replayed calls are now listed as checks that could
  not run. `replay` alone does the same, so it also writes the reports that were asked for.

## 0.2.0 (2026-12-29)

**Added**

- `toolparity init --base-url URL` drafts a contract from the OpenAPI document and the tool list of a running
  application. `toolparity check` can compare the schemas of the pairs right away. Cases about who may see what
  are left to you, because an application cannot say which of its answers are correct.

**Security**

- Reports and recordings hide everything inside a credential field, also if it holds an object, as in
  `"api_keys": [{"name": "ci", "key": "..."}]` or `"credentials": {"user": "...", "value": "..."}`. Only plain
  values and lists of them were hidden, and the same was true of `redact_fields`. Numbers in a field such as
  `tokens` are counts and stay, as in `"tokens": {"input": 100}`. The same applies if `result_path` selects
  something in a credential field, for the data of both interfaces. If a report or recording contains such an
  object, make it again and replace the credentials.

## 0.1.5 (2026-12-29)

**Added**

- `replay` and `check --replay` list read-only cases and tool schemas that are not in the recording as skipped,
  for example because they are newer. They were not mentioned at all. With `--require-recorded` they fail,
  except for those that can never be recorded, because their arguments contain credentials or the server says
  that the tool is not read-only.
- `rest.openapi_path` compares a tool with an operation whose address has fixed parts, such as `/tables/orders`
  for `/tables/{table}`. Such mappings needed `check_schema: false`. If an address fits, the failed schema
  check suggests it.
- `normalize.compare_data: false` compares outcomes and arguments but not the data, for tools that answer in prose
  where REST answers in JSON. `must_not_contain` and `expect.body` still apply. A note on each affected check
  says that the data was not compared.

**Changed**

- Hints mention FastAPI only if the OpenAPI document shows that the application uses it.
- The schema check leaves out request fields that OpenAPI marks as `readOnly`, such as `created_at`. They were
  reported as missing from the tool. This can also make the check stricter: a tool that accepts such a field
  fails now, because it lets clients supply a value that REST leaves to the server.

**Fixed**

- If a server rejects a call with a protocol error, as the rate limiter of FastMCP does, the message decides the
  outcome, and `error_patterns` apply. ToolParity said that MCP did not answer, so such a case could never pass,
  and ended with exit code 3. A lost connection still never counts as an answer.
- The broken demo starts with FastMCP 4.2.12, which refuses to register a tool with a parameter that comes only
  from FastAPI's `Depends()`. Its tool now takes the caller as an ordinary argument, which is the same mistake.
- `error_patterns` apply if a server hides a tool by saying that it does not exist. The report recommended this,
  but it had no effect if the server answered with a protocol error, as the Go SDK does.
- A misspelled tool name can no longer pass as an expected rejection. With FastMCP, an entry in `error_patterns`
  that matches `Unknown tool` had this effect. Such an entry now applies only to tools that the
  `discovery_identity` can see.
- If a PATCH endpoint accepts a JSON Patch as well as a merge patch, the schema check compares the tool with the
  merge patch, whichever comes first. With the JSON Patch, every argument of the tool looked like an extra one.

**Security**

- More credentials are removed from reports and recordings: fields with several of them, such as `api_keys`,
  `passwords` and `tokens`, other keys, such as `secret_key`, private keys, and keys of OpenAI, Stripe, AWS,
  GitHub, GitLab, Slack and Google in any text. A number in a field such as `tokens` is a count and stays.
  Make a recording again if it contains any of these.
- `redact_fields` names further fields whose values are hidden.

## 0.1.4 (2026-12-29)

**Added**

- `toolparity validate` checks a contract offline. Add `--replay` to check the recording too.
- `check` and `replay` accept `--concurrency N` for independent read-only cases. The default is 1.
- Reports explain when the output schema comparison was skipped. Set `require_output_schema: true`
  on a mapping to treat this as a failure.

**Security**

- If a field such as `api_key` or `password` had different values in REST and MCP, or not the expected one, a
  report showed them. They were removed from the responses, but not from the finding about the difference. This
  affects the terminal, JSON and HTML reports of `check`, including results that start with an array.
  Recordings and `replay` were not affected by this finding display issue.
- The values of a list in such a field, such as `"api_key": ["a", "b"]`, are removed as well. They were in the
  reports and also in recordings. Make a recording again if it contains such a list: the old one holds the
  values, and `replay` reports them as changed.

**Stricter**

- `anonymous` is reserved. Rename any identity that used this name and select it explicitly with `as`.
- An error pattern cannot turn an MCP error into success or a transport error.
- Replay compares constraints on the whole argument object, including `additionalProperties` and
  `minProperties`. Overlapping `oneOf` alternatives retain their exclusive meaning.
- Removed and unsafe tools fail every selected replay call even when the schema check is filtered out.
- Every case about authentication, authorization or tenant isolation must state `expect.outcome`. With an
  `expect` that lacked it, such as `expect: {}`, the case silently expected success. ToolParity now stops with
  exit code 2 and names the case. Add `outcome: success` if that is what you meant.
- A key that is written twice in the same place of the configuration is an error. Only the last one was used
  before, so an earlier `must_not_contain`, for example, was silently dropped.
- `expect: { body: null }` means that both responses must be empty. It was treated as if nothing had been said
  about the body. In the JSON report, `expected` has a `body` only if the case has one.
- A case whose REST path argument is `.` or `..` is an error. HTTP clients resolve these, so
  `/orders/{order_id}` with `..` called another endpoint.
- A case with two arguments that get the same name in the REST request is an error. If `arg_names` maps
  `order_id` to `id`, and the case has an argument `id` as well, only one of the two values was sent.
- With `body_arg`, a case with another argument that REST would not receive is an error. If `payload` is the
  body, `dry_run: true` reached only the tool, so REST really wrote and the check still passed. List such an
  argument in `query_args` if REST needs it, or move it to `mcp_args` if only the tool does.
- One header written twice in the same block, such as `X-Key` and `x-key` in `headers`, is an error.
- Timestamps that differ by less than a microsecond are different. Everything after the sixth digit was
  ignored, also in recordings. **If the application sends nanoseconds, record again**, or `replay` reports
  every such timestamp as changed.
- The schema check reads JSON under every name that OpenAPI documents use for it, such as `*/*`,
  `application/json; charset=utf-8` and `application/hal+json`. Before, it only knew `application/json`. With
  any other name it passed without comparing the outputs, and reported the fields of a request body as
  arguments that REST does not accept.

**Fixed**

- For a whole body supplied with `body_arg`, explicit `null` now sends JSON null. Omit the argument
  to leave the body out.
- The schema comparison applies MCP field renames before selecting `result_path`, like live calls.
- An identity with a `bearer_token` and a header called `authorization` in lower case sent both, so a server
  could use the wrong one and a case could run as another user. Header names are now the same in upper and lower
  case. A header in `rest_headers` or `mcp_headers` replaces one in `headers`, and that replaces the token.
- A header whose value is also a word that ToolParity uses, such as `X-Test-Suite: contract`, no longer ends
  every command with exit code 4. Only the text and data of the application are searched for credentials.
- `rename_mcp_fields` no longer overwrites a value. If a tool returns both `order_id` and `id`, renaming
  `order_id` to `id` kept only the last of them, which could hide a wrong value. Such fields now keep their own
  names, so both are compared, and the report says why. The declared schema is treated the same way.
- An object in a query string or path is sent as JSON, such as `{"a":[1,true,null]}`. It was sent as Python
  text. In a path, `true` and `null` were written as `True` and `None`.
- Control codes in a response, for example in a field name, are written out in the terminal, such as `\x1b`.
  They were printed as they are, so a response could change colours or hide lines of the report.
- With a `float_tolerance`, a large id written as an integer by one interface and as a decimal number by the
  other could be equal to its neighbour. Integers are now compared exactly in that case too.
- The schema check understands a request body that can be null, such as `body: Order | None` in FastAPI. It
  reported every field of it as an argument that REST does not accept. No field of such a body has to be
  required by the tool, which can also accept null for a field that the body itself requires.
- A recording that is not UTF-8 text ends `replay` with exit code 2 and says so. It looked like a crash of
  ToolParity, with exit code 4.

## 0.1.3 (2026-12-28)

**Fixed**

- Comparing models that refer to each other no longer hangs. With 10 models that each refer to four others,
  the schema check took over 45 seconds, and with 12 over 90. Now 200 take about two seconds.
- `replay` notices when an allowed value changes from `0` to `false`, or from `1` to `true`, in a list that
  also has values of other types.
- An entry with a path in `ignore_fields`, such as `rows.updated_at`, also applies to fields inside lists of
  the declared output. Until now it only applied to the responses.

**Changed**

- Reports about schemas show only what differs, instead of everything around it.
- A type that is used in several places is compared once, so a difference in it is reported at the first
  place only.

## 0.1.2 (2026-12-28)

**Security**

- When the OpenAPI document could not be read, the whole address was shown in the terminal and saved in
  reports, including `user:password@` and `?api_key=...`. Only the address without them is shown now.
- The credentials of `discovery_identity` are sent only to the scheme, host and port of `base_url`. An
  `openapi_url` on another host received them too.
- Schema rules next to a recursive reference were ignored, so a difference in them could pass.

**Fixed**

- A case without body fields sends `{}` only if OpenAPI marks the body as required. Since 0.1.1 it was always
  sent, which made endpoints with an optional body answer 422.
- A union whose discriminator is required by only one interface is no longer reported.
- Recursive types are compared by what they contain, not by their names.
- Formats that Google's OpenAPI generator adds, such as `format: enum`, are no longer reported.

**Added**

- OpenAPI documents can be YAML.
- `examples/memos.yaml` tests [Memos](https://github.com/usememos/memos), a real application.

## 0.1.1 (2026-12-28)

**Security**

- A YAML error near a hardcoded token no longer prints part of that token.

**Fixed**

- Schema checks no longer ignore `additionalProperties`, tuples, and keywords they do not know.
- `replay` reports an output field that can now be missing.
- A case without body fields sends an empty JSON object, so POST endpoints whose fields are all optional no
  longer answer 422.

**Stricter**

- `check` reports an output field that only one interface always returns.

## 0.1.0 (2026-12-28)

First public release.
