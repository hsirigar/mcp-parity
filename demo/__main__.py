"""Run a demo app on the loopback interface: `python -m demo fixed --port 8002`."""

import argparse

import uvicorn

DEFAULT_PORTS = {"broken": 8001, "fixed": 8002, "regressed": 8003}


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m demo", description=__doc__)
    parser.add_argument("app", choices=DEFAULT_PORTS)
    parser.add_argument("--port", type=int)
    parser.add_argument("--log-level", default="warning")
    args = parser.parse_args()
    port = args.port or DEFAULT_PORTS[args.app]
    print(f"{args.app} demo: http://127.0.0.1:{port}/docs, MCP at /mcp", flush=True)
    # The host is deliberately not configurable: these apps are for local use only.
    uvicorn.run(f"demo.{args.app}:app", host="127.0.0.1", port=port, log_level=args.log_level)


if __name__ == "__main__":
    main()
