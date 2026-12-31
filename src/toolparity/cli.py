"""Command line interface.

Exit codes: 0 all checks passed, 1 at least one check failed, 2 the configuration or usage is
invalid, 3 the application under test could not be reached, 4 the toolkit itself crashed.
"""

import asyncio
import logging
import time
import traceback
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import click
from rich.console import Console

from toolparity import __version__
from toolparity.config import load_config
from toolparity.draft import draft
from toolparity.errors import ConfigError, ParityError, TargetError
from toolparity.models import CheckResult
from toolparity.reporting import html, junit, terminal
from toolparity.reporting.terminal import escape
from toolparity.runner import Session, listed, run_checks
from toolparity.timemachine import (
    load_recording,
    lost_calls,
    record,
    replay,
    save_recording,
    validate_recording,
)

_FILE = click.Path(dir_okay=False, path_type=Path)


def _target_options(command: Callable[..., Any]) -> Callable[..., Any]:
    for option in (
        click.option("--mcp-url", help="Override target.mcp_url."),
        click.option("--base-url", help="Override target.base_url."),
        click.option(
            "--config", "-c", "config_path", type=_FILE, default="parity.yaml", show_default=True
        ),
    ):
        command = option(command)
    return command


def _report_options(command: Callable[..., Any]) -> Callable[..., Any]:
    for option in (
        click.option("--verbose", "-v", is_flag=True, help="List every check, not just failures."),
        click.option(
            "--concurrency",
            type=click.IntRange(min=1),
            default=1,
            show_default=True,
            help="Maximum concurrent independent read-only cases. Writes stay sequential.",
        ),
        click.option(
            "--require-recorded",
            is_flag=True,
            help="In a replay, fail if a read-only case is not in the recording.",
        ),
        click.option("--junit", "junit_path", type=_FILE, help="Write a JUnit XML report."),
        click.option("--html", "html_path", type=_FILE, help="Write a standalone HTML report."),
        click.option("--json", "json_path", type=_FILE, help="Write a JSON report."),
        click.option(
            "--only",
            "-k",
            multiple=True,
            metavar="TEXT",
            help="Run only checks whose id, such as 'get_order::unknown order', contains TEXT. "
            "Can be repeated.",
        ),
    ):
        command = option(command)
    return command


class _Group(click.Group):
    """Show expected errors as one message with a meaningful exit code."""

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except ParityError as exc:
            Console(stderr=True).print(f"[bold red]error:[/] {escape(str(exc))}")
            ctx.exit(3 if isinstance(exc, TargetError) else 2)
        except (click.ClickException, click.exceptions.Exit, click.Abort):
            raise
        except Exception:
            # Python would exit with 1, which means that a check failed.
            traceback.print_exc()
            Console(stderr=True).print("[bold red]error:[/] this is a bug in toolparity")
            ctx.exit(4)


@click.group(cls=_Group)
@click.version_option(__version__, prog_name="toolparity")
def main() -> None:
    """Contract tests that keep a REST API and its MCP tools consistent."""
    # Client libraries log failed requests, which are expected here and reported as results.
    for name in ("fastmcp", "mcp", "httpx2"):
        logging.getLogger(name).setLevel(logging.CRITICAL)


@main.command()
@click.option("--base-url", required=True, help="Address of the REST API.")
@click.option(
    "--mcp-url", default="/mcp", show_default=True, help="A path below the base URL, or a URL."
)
@click.option("--openapi-url", default="/openapi.json", show_default=True, help="The same.")
@click.option(
    "--token-env",
    metavar="NAME",
    help="Environment variable with a bearer token. The contract contains only its name.",
)
@click.option("--output", "-o", type=_FILE, default="parity.yaml", show_default=True)
@click.option("--force", is_flag=True, help="Replace the file if it exists.")
def init(
    base_url: str,
    mcp_url: str,
    openapi_url: str,
    token_env: str | None,
    output: Path,
    force: bool,
) -> None:
    """Draft a contract from the endpoints and tools of a running application."""
    if output.exists() and not force:
        raise ConfigError(f"{output} already exists. Use --force to replace it")
    result = asyncio.run(draft(base_url, mcp_url, openapi_url, token_env))
    console = Console()
    _write(output, result.text, console)
    total = len(result.pairs) + len(result.unmatched)
    console.print(f"Matched {len(result.pairs)} of {total} tools with an endpoint:")
    for pair in result.pairs:
        note = " [yellow](guessed, please check)[/]" if pair.guessed else ""
        console.print(f"  {escape(pair.tool.name)}  {escape(str(pair.operation))}{note}")
    for name in result.unmatched:
        console.print(f"  [yellow]{escape(name)}  no endpoint found[/]")
    console.print(
        f"Next, run [bold]toolparity check -c {escape(str(output))}[/] to compare their schemas. "
        "Then add cases: only you know who may see what."
    )


@main.command()
@_target_options
@click.option("--replay", "with_replay", is_flag=True, help="Also validate the recording.")
def validate(
    config_path: Path, base_url: str | None, mcp_url: str | None, with_replay: bool
) -> None:
    """Validate a contract locally without contacting either interface."""
    config = load_config(config_path, base_url=base_url, mcp_url=mcp_url)
    cases = sum(len(mapping.cases) for mapping in config.mappings)
    schemas = sum(mapping.check_schema for mapping in config.mappings)
    if not cases and not schemas and not with_replay:
        raise ConfigError("there is nothing to run: no mapping has cases or schema checks")
    summary = f"{len(config.mappings)} mappings, {cases} cases, {schemas} schema checks"
    if with_replay:
        recording = load_recording(config.recording)
        validate_recording(config, recording)
        summary += f", {len(recording.calls)} recorded calls"
    click.echo(f"Valid contract ({summary})")


@main.command()
@_target_options
@_report_options
@click.option("--replay", "with_replay", is_flag=True, help="Also replay the recording.")
@click.option(
    "--allow-writes",
    is_flag=True,
    help="Run cases that can change data even if the target is not on this computer. Each is sent "
    "twice, once to REST and once to MCP.",
)
def check(
    config_path: Path,
    base_url: str | None,
    mcp_url: str | None,
    json_path: Path | None,
    html_path: Path | None,
    junit_path: Path | None,
    only: tuple[str, ...],
    concurrency: int,
    require_recorded: bool,
    verbose: bool,
    with_replay: bool,
    allow_writes: bool,
) -> None:
    """Run the contract against both interfaces."""
    if require_recorded and not with_replay:
        raise click.UsageError("--require-recorded needs --replay")
    config = load_config(config_path, base_url=base_url, mcp_url=mcp_url)
    session = Session(config, only, concurrency=concurrency, allow_writes=allow_writes)
    recording = load_recording(session.config.recording) if with_replay else None
    if recording:
        validate_recording(config, recording)

    async def run() -> list[CheckResult]:
        results = await run_checks(session)
        if recording:
            results += await replay(session, recording, require_recorded=require_recorded)
        return results

    _finish(session, "check", run, json_path, html_path, junit_path, verbose)


@main.command(name="record")
@_target_options
@click.option("--output", "-o", type=_FILE, help="Override the recording path.")
@click.option("--force", is_flag=True, help="Replace a recording even if calls get lost.")
def record_command(
    config_path: Path,
    base_url: str | None,
    mcp_url: str | None,
    output: Path | None,
    force: bool,
) -> None:
    """Record read-only MCP calls and tool schemas as a regression baseline."""
    session = Session(load_config(config_path, base_url=base_url, mcp_url=mcp_url))
    recording, skipped = asyncio.run(record(session))
    path = output or session.config.recording
    lost = [] if force else lost_calls(session.config, path, recording)
    console = Console()
    if not lost:
        save_recording(recording, path)
        calls, tools = len(recording.calls), len(recording.tools)
        console.print(f"Recorded {calls} calls to {tools} tools in {escape(str(path))}")
    for reason in skipped:
        console.print(f"[yellow]skipped[/] {escape(reason)}")
    if lost:
        raise ConfigError(
            f"{path} was not replaced, because the new recording lacks calls that it has:"
            f"{listed(lost)}\nCheck the credentials and the application. If these calls are no "
            "longer wanted, use --force"
        )


@main.command(name="replay")
@_target_options
@_report_options
@click.option("--recording", "-r", type=_FILE, help="Override the recording path.")
def replay_command(
    config_path: Path,
    base_url: str | None,
    mcp_url: str | None,
    json_path: Path | None,
    html_path: Path | None,
    junit_path: Path | None,
    only: tuple[str, ...],
    concurrency: int,
    require_recorded: bool,
    verbose: bool,
    recording: Path | None,
) -> None:
    """Replay recorded MCP calls and report what changed."""
    config = load_config(config_path, base_url=base_url, mcp_url=mcp_url)
    session = Session(config, only, concurrency=concurrency)
    loaded = load_recording(recording or session.config.recording)
    run = partial(replay, session, loaded, require_recorded=require_recorded)
    _finish(session, "replay", run, json_path, html_path, junit_path, verbose)


def _finish(
    session: Session,
    command: str,
    run: Callable[[], Any],
    json_path: Path | None,
    html_path: Path | None,
    junit_path: Path | None,
    verbose: bool,
) -> None:
    started = time.perf_counter()
    report = session.report(command, started, asyncio.run(run()))
    console = Console()
    terminal.render(report, console, verbose=verbose)
    if json_path:
        _write(json_path, report.model_dump_json(indent=2) + "\n", console)
    if html_path:
        _write(html_path, html.render(report), console)
    if junit_path:
        _write(junit_path, junit.render(report), console)
    raise SystemExit(report.exit_code)


def _write(path: Path, text: str, console: Console) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot write {path}: {exc.strerror}") from exc
    console.print(f"[dim]wrote {escape(str(path))}[/dim]")
