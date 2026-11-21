# syntax=docker/dockerfile:1
# agent-kanban hosted server image.
#
#   docker build -t agent-kanban:dev .
#   docker run --rm --read-only --user 10001:10001 --tmpfs /tmp \
#     -e KANBAN_DATABASE_URL=... -p 8080:8080 agent-kanban:dev
#
# Two stages: the builder installs the third-party dependencies (own layer, cached until
# pyproject.toml changes), then builds the wheel and installs it into a venv; the runtime
# stage copies only that venv. No pip cache, no compiler, no uv and no source tree end up
# in the final image.
#
# Bytecode is compiled at build time (UV_COMPILE_BYTECODE): the runtime has a read-only root
# filesystem and PYTHONDONTWRITEBYTECODE, so otherwise every start recompiles every module.
#
# Base is python:3.13-alpine, not -slim: slim is ~144 MB before any of our code (Debian
# userland), alpine ~49 MB. psycopg-binary ships musllinux wheels (libpq bundled), so
# nothing is compiled and no apk packages are needed.

# ---------------------------------------------------------------- builder
FROM python:3.13-alpine AS builder

ENV UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_NO_CACHE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

# uv is pinned; the dependency set comes from uv.lock (hash-verified, --frozen), so two
# builds of the same commit install the same packages.
ARG UV_VERSION=0.12.21
RUN pip install "uv==${UV_VERSION}"

ENV UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /src

# 1. Third-party dependencies only (the `server` extra, without the project itself):
#    this layer depends on pyproject.toml + uv.lock alone, so a source edit does not
#    re-download them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra server --no-install-project

# 2. The project, as a regular (non-editable) install: only what the wheel build reads
#    (see .dockerignore).
COPY README.md LICENSE ./
COPY src ./src
RUN uv sync --frozen --no-dev --extra server --no-editable

# ---------------------------------------------------------------- runtime
FROM python:3.13-alpine AS runtime

# uid/gid 10001 is a fixed non-root user, so a Kubernetes runAsUser can match it. HOME=/tmp because the
# root filesystem is expected to be read-only (mount a writable /tmp).
RUN addgroup -g 10001 kanban \
 && adduser -D -H -u 10001 -G kanban -h /tmp -s /sbin/nologin kanban

ARG VERSION=dev
ARG REVISION=unknown
ARG SOURCE=https://github.com/fluxvane/agent-kanban

LABEL org.opencontainers.image.title="agent-kanban" \
      org.opencontainers.image.description="Hosted multi-agent task board (web + MCP + API) on Postgres" \
      org.opencontainers.image.source="${SOURCE}" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.licenses="MIT"

COPY --from=builder /opt/venv /opt/venv

ENV PATH="/opt/venv/bin:${PATH}" \
    HOME=/tmp \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER 10001:10001
EXPOSE 8080

ENTRYPOINT ["agent-kanban"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8080"]
