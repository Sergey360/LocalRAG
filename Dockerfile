# syntax=docker/dockerfile:1.7
# Production-ready Dockerfile for LocalRAG (FastAPI + Uvicorn)
ARG LOCALRAG_RUNTIME_IMAGE=runtime
FROM python:3.13-slim AS server-bootstrap

WORKDIR /app
COPY docker/server-entrypoint.py /app/docker/server-entrypoint.py
RUN mkdir -p /run/secrets /run/localrag \
    && chmod 0700 /run/secrets /run/localrag
ENTRYPOINT ["python", "/app/docker/server-entrypoint.py"]

FROM server-bootstrap AS runtime

WORKDIR /app

# The CPU builds of Web and Server use binary wheels and Python health checks.
ARG LOCALRAG_TORCH=default
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    if [ "$LOCALRAG_TORCH" = default ]; then \
        apt-get update && apt-get install -y build-essential curl && rm -rf /var/lib/apt/lists/*; \
    fi

# CPU profiles request the CPU wheel. GPU profiles keep the default build.
COPY app/requirements.txt ./requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip \
    --mount=type=tmpfs,target=/torch \
    set -eu; \
    case "$LOCALRAG_TORCH" in \
        cpu) pip download --only-binary=:all: --no-deps --dest /torch \
                 --index-url https://download.pytorch.org/whl/cpu 'torch==2.16.0+cpu'; \
             set -- /torch/*.whl ;; \
        default) set -- ;; \
        *) echo "Use LOCALRAG_TORCH=cpu or default" >&2; exit 1 ;; \
    esac; \
    pip install -r requirements.txt "$@"

# OCR is an optional indexing feature. Reuse the same Python / Torch layers.
ARG LOCALRAG_PDF_OCR=0
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    case "$LOCALRAG_PDF_OCR" in \
        0) : ;; \
        1) sed -i 's|http://deb.debian.org/|https://deb.debian.org/|g' /etc/apt/sources.list.d/debian.sources \
               && apt-get update -o Acquire::Retries=3 \
               && apt-get install -y --no-install-recommends -o Acquire::Retries=3 \
                   poppler-utils tesseract-ocr tesseract-ocr-rus tesseract-ocr-eng ;; \
        *) echo "LOCALRAG_PDF_OCR must be 0 or 1" >&2; exit 1 ;; \
    esac

# Copy app, web, locales
COPY main.py ./main.py
COPY VERSION ./VERSION
COPY app/ ./app/
COPY web/ ./web/
COPY localrag/ ./localrag/
COPY pyproject.toml ./pyproject.toml
RUN pip install --no-deps . \
    && mkdir -p /data/profile \
    && ln -s /data/profile/server_profile.json /app/server_profile.json

# Copy entrypoint
COPY start_localrag.sh ./start_localrag.sh
RUN chmod +x ./start_localrag.sh

# Expose port
EXPOSE 7860

# One image retains the local Web health route and uses readiness in server modes.
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=5 \
    CMD python -c "import os,urllib.request; path='/health/ready' if os.environ.get('LOCALRAG_MODE','web') in ('server','api-only') else '/api/health'; urllib.request.urlopen('http://127.0.0.1:7860'+path,timeout=5)" || exit 1

# Entrypoint
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "7860", "--workers", "1"]

# Compare only shipped application inputs, without exposing the whole context
# to an externally supplied runtime or rebuilding its dependency layer.
FROM scratch AS server-source
COPY main.py VERSION pyproject.toml start_localrag.sh /
COPY app/ /app/
COPY web/ /web/
COPY localrag/ /localrag/
COPY docker/ /docker/

# The server target may reuse an exact locally verified runtime to avoid
# reinstalling ML dependencies. Default clean builds inherit runtime above.
FROM ${LOCALRAG_RUNTIME_IMAGE} AS server
# The launcher looks for main.py in the working directory, also on a reused base.
WORKDIR /app
COPY docker/server-nonroot-entrypoint.py /app/docker/server-nonroot-entrypoint.py
COPY localrag/cli.py /app/localrag/cli.py
RUN pip install --no-deps . \
    && groupadd --gid 10001 localrag \
    && useradd --uid 10001 --gid 10001 --home-dir /data/home --no-create-home localrag \
    && mkdir -p /data/vectorstore /data/hf_cache /data/profile /data/logs /data/home \
    && chown 10001:10001 /data/vectorstore /data/hf_cache /data/profile /data/logs /data/home \
    && chmod 0700 /data/vectorstore /data/hf_cache /data/profile /data/logs /data/home \
    && ln -sfn /data/logs/localrag.log /app/localrag.log \
    && ln -sfn /data/logs/app.log /app/app/localrag.log
RUN --mount=type=bind,from=server-source,target=/candidate \
    python -I -B /candidate/docker/verify_candidate.py --server
ENV LOCALRAG_MODE=server INDEX_PATH=/data/vectorstore HF_HOME=/data/hf_cache HOME=/data/home
ENTRYPOINT ["python", "/app/docker/server-nonroot-entrypoint.py"]
# ENTRYPOINT resets the inherited CMD. Respect LOCALRAG_MODE on direct runs.
CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "7860", "--workers", "1"]

# Keep plain `docker build .` and the legacy Compose image in Web mode.
FROM runtime AS web
