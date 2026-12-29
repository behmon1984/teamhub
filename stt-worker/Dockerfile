# tinyasr-cli is GPL-3.0-or-later and separate from the worker, which only starts it as a program.
FROM rust:1-slim-bookworm AS tinyasr
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates
WORKDIR /src
COPY tinyasr-cli ./
RUN ./fetch-source.sh && cargo build --release --locked
# The persian-lombalo model (GPL-3.0), Silero VAD and the language detector, all pinned.
ADD --checksum=sha256:ab1d1a7c78eab2c372800789cb4a2e45f0b74564e860d392cd15bc345f839731 https://huggingface.co/lombalo/persian-lombalo/resolve/9c1657431fe71192a6e04d017cd11fd3cd75a010/en-fa.tzf /model/model.tzf
ADD --checksum=sha256:f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31 https://huggingface.co/lombalo/persian-lombalo/resolve/9c1657431fe71192a6e04d017cd11fd3cd75a010/silero_vad.onnx /model/silero_vad.onnx
ADD --checksum=sha256:3c5a84e8ef21c8245f07a9fe1f3ea2c0bf1366b2a2db7ecc26668d491ecf8e79 https://raw.githubusercontent.com/dkaraush/tinyasr/8bdecc4d2bdd3eb53f3c7961372f8b102ea86dd0/models/tinylid.bin.gz /model/tinylid.bin.gz
RUN gunzip /model/tinylid.bin.gz && chmod 0644 /model/*

FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
# `local` = PyAV, audio decoding for the local fallback engine.
RUN uv sync --frozen --no-dev --group local --no-install-project
COPY teamhub_stt ./teamhub_stt

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PATH="/app/.venv/bin:/usr/local/bin:/usr/bin:/bin"
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    && /usr/sbin/useradd --uid 10001 --user-group --no-create-home --shell /usr/sbin/nologin app
WORKDIR /app
COPY --from=tinyasr /src/target/release/tinyasr-cli /usr/local/bin/tinyasr-cli
COPY --from=tinyasr /model /opt/tinyasr
COPY --from=builder --chown=10001:10001 /app /app
USER 10001:10001
CMD ["python", "-m", "teamhub_stt"]
