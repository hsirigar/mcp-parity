# The toolkit plus the demo. The demo binds to loopback, so run it inside one container:
#   docker build -t toolparity .
#   docker run --rm --entrypoint scripts/demo.sh toolparity
# Check your own app by mounting its contract:
#   docker run --rm -v "$PWD:/work" -w /work toolparity check --config parity.yaml
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
WORKDIR /app
ENV UV_LINK_MODE=copy UV_NO_CACHE=1 PATH="/app/.venv/bin:$PATH"
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-default-groups --group demo --no-install-project
COPY src src
COPY demo demo
COPY scripts scripts
COPY parity.yaml ./
COPY recordings recordings
RUN uv sync --frozen --no-default-groups --group demo && useradd --create-home app && chown app /app
USER app
ENTRYPOINT ["toolparity"]
