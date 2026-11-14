# Build with the same uv.lock and model-manifest.json for both architectures.
ARG PYTHON_BASE=python:3.11-slim-trixie
FROM ${PYTHON_BASE} AS dependencies
WORKDIR /app
RUN python -m pip install --no-cache-dir uv==0.9.11
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project --python /usr/local/bin/python

FROM ${PYTHON_BASE} AS runtime
RUN apt-get update && apt-get install --no-install-recommends -y \
    ca-certificates libgomp1 libglib2.0-0 fontconfig fonts-noto-cjk fonts-dejavu-core \
    && fc-cache -f && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=dependencies /app/.venv /app/.venv
COPY service /app/service
COPY scripts /app/scripts
COPY model-manifest.json /app/model-manifest.json
COPY models /app/models
RUN /app/.venv/bin/python scripts/prepare_models.py --verify \
    && useradd --uid 10001 --create-home docling \
    && mkdir -p /data && chown -R 10001:10001 /data
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 TOKENIZERS_PARALLELISM=false \
    CUDA_VISIBLE_DEVICES="" \
    DOCLING_MODEL_DIR=/app/models DOCLING_DATA_DIR=/data DOCLING_TEMP_DIR=/tmp/docling \
    DOCLING_PORT=8000 DOCLING_STORAGE=local
USER 10001:10001
EXPOSE 8000
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=20s --timeout=5s --start-period=240s --retries=3 \
    CMD python -m service.health
ENTRYPOINT ["python", "-m", "service"]
