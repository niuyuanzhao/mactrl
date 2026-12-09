# Slim Graphiti MCP image: FalkorDB, Redis, FalkorDB Browser and the Graphiti MCP server in one
# container, package-for-package identical to the upstream knowledge-graph-mcp image
# (MCP server 1.1.3, graphiti-core 0.31.2, FalkorDB 4.22.2) with two differences: the
# torch/CUDA/triton/transformers stack is not installed, and anthropic is pinned below 1.
#
# The heavy stack comes only from sentence-transformers in the MCP server's `providers` extra,
# which the server imports solely as a local reranker fallback when no provider reranker is
# configured. An OpenAI-compatible embedder always selects the provider reranker, so that branch
# is unreachable here; containers on this host also have no GPU.
#
# Pinned sources:
#   - Base falkordb/falkordb:v4.22.2 (Redis, the FalkorDB module, FalkorDB Browser and Node).
#     The on-disk data format matches existing FalkorDB 4.22 data directories.
#   - MCP server sources: getzep/graphiti tag mcp-v1.1.3, commit verified below.
#   - Python dependencies: pyproject.toml and uv.lock taken from the upstream image; the export
#     prunes only the sentence-transformers subtree, every other version and hash is unchanged.
#
# To upgrade: change the tag, commit and graphiti-core version together and regenerate the lock
# the way upstream does (take the tag's mcp_server/pyproject.toml, drop [tool.uv.sources], pin
# graphiti-core, run `uv lock`). The cmp step below rejects a tag change without a matching lock.

FROM falkordb/falkordb:v4.22.2 AS builder

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Same uv release that generated uv.lock.
COPY --from=ghcr.io/astral-sh/uv:0.13.4 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_NO_CACHE=1

WORKDIR /app/mcp
COPY pyproject.toml uv.lock ./

# Upstream runs `uv sync --no-group dev --extra providers --extra azure`; this uses the same extras
# plus --prune. Hash-checked install, then a dependency closure check and a guard that none of the
# heavy packages leaked in.
RUN uv export --frozen --no-dev --extra providers --extra azure \
        --prune sentence-transformers --no-emit-project -o /tmp/requirements.txt \
    && uv venv --python /usr/bin/python3 /app/mcp/.venv \
    && uv pip sync --python /app/mcp/.venv/bin/python --require-hashes /tmp/requirements.txt \
    && uv pip check --python /app/mcp/.venv/bin/python \
    && /app/mcp/.venv/bin/python -c "import importlib.util as u, sys; bad = [m for m in ('torch', 'sentence_transformers', 'transformers', 'triton', 'nvidia', 'scipy', 'sklearn') if u.find_spec(m)]; sys.exit('heavy stack leaked in: %s' % bad if bad else 0)" \
    && rm /tmp/requirements.txt

# anthropic stays below 1: graphiti-core 0.31.2 always passes `temperature`, which anthropic 1.x
# rejects in messages.create, so every add_memory call would fail before the LLM request.
# Upstream fixed this in graphiti-core 0.32. The sources are fetched by tag, the commit is
# verified, and the vendored pyproject.toml must equal the tag's pyproject after upstream's edits.
RUN git clone -q --depth 1 --branch mcp-v1.1.3 https://github.com/getzep/graphiti.git /src \
    && test "$(git -C /src rev-parse HEAD)" = "9276d2582283212c0a0608f9fa218aa237146ed0" \
    && sed -e '/\[tool\.uv\.sources\]/,/graphiti-core/d' \
           -e 's/graphiti-core\[falkordb\][>=]\+[0-9]\+\.[0-9]\+\.[0-9]\+/graphiti-core[falkordb]==0.31.2/' \
           -e 's/"anthropic>=0.107.1",/"anthropic>=0.107.1,<1",/' \
           /src/mcp_server/pyproject.toml | cmp - /app/mcp/pyproject.toml \
    && cp -a /src/mcp_server/main.py /src/mcp_server/src /src/mcp_server/config /app/mcp/ \
    && cp /src/mcp_server/config/config-docker-falkordb-combined.yaml /app/mcp/config/config.yaml \
    && echo "0.31.2" > /app/mcp/.graphiti-core-version \
    && rm -rf /src

FROM falkordb/falkordb:v4.22.2

# The base image purges its interpreter; the venv points at /usr/bin/python3.
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/*

ENV SERVER__HOST=0.0.0.0 \
    PYTHONUNBUFFERED=1

WORKDIR /app/mcp
COPY --from=builder /app/mcp /app/mcp
COPY --chmod=755 start-services.sh /start-services.sh
RUN mkdir -p /var/log/graphiti /var/lib/falkordb/data

EXPOSE 3000 6379 8000
HEALTHCHECK --interval=10s --timeout=5s --start-period=15s --retries=3 \
    CMD redis-cli -p 6379 ping > /dev/null || exit 1

LABEL org.opencontainers.image.title="FalkorDB + Graphiti MCP Server (slim, no torch/CUDA)" \
      org.opencontainers.image.version="1.1.3" \
      org.opencontainers.image.revision="9276d2582283212c0a0608f9fa218aa237146ed0" \
      org.opencontainers.image.source="https://github.com/getzep/graphiti" \
      org.opencontainers.image.licenses="Apache-2.0" \
      graphiti.core.version="0.31.2"

# Replace the base run.sh/redis-server entrypoint, as upstream does.
ENTRYPOINT ["/start-services.sh"]
CMD []
