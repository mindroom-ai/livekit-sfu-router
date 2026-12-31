FROM python:3.12.16-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS python-base

FROM python-base AS build
WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never
COPY docker-build-requirements.txt ./
RUN pip install --no-cache-dir --only-binary=:all: --require-hashes -r docker-build-requirements.txt
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/ ./src/
RUN uv sync --frozen --no-dev --no-build --no-install-project \
    && uv build --wheel --no-build-isolation --python /usr/local/bin/python \
    && uv pip install --python .venv/bin/python --no-deps dist/*.whl

FROM python-base
COPY --from=build /app/.venv /app/.venv
ENV PYTHONDONTWRITEBYTECODE=1
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["/app/.venv/bin/livekit-local-issuer"]
