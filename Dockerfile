FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git git-lfs openssh-client poppler-utils \
    && rm -rf /var/lib/apt/lists/* \
    && git lfs install --system \
    && git config --system --add safe.directory "*"

COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH" \
    DATA_DIR=/data

WORKDIR /app

# dependencies first, so source edits don't invalidate this layer
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev

RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin ocrwiki \
    && mkdir /data && chown ocrwiki:ocrwiki /data
USER ocrwiki

VOLUME /data
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).read().strip()==b'ok' else 1)"]

CMD ["ocrwiki", "serve"]
