ARG PYTHON_IMAGE=python:3.11-slim-bookworm

FROM debian:bookworm-slim AS whisper-builder

ARG WHISPER_CPP_VERSION=1.8.6
ARG WHISPER_CPP_SHA256=f8e632016ceae556f3132a16c7f704be1e7715595041f474fa81a2b64c1abf7c
ARG WHISPER_MODEL_SHA256=818710568da3ca15689e31a743197b520007872ff9576237bda97bd1b469c3d7

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       build-essential ca-certificates cmake curl \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /src/whisper.cpp /opt/whisper \
    && curl -fsSL --retry 3 \
       "https://github.com/ggml-org/whisper.cpp/archive/refs/tags/v${WHISPER_CPP_VERSION}.tar.gz" \
       -o /tmp/whisper.tar.gz \
    && echo "${WHISPER_CPP_SHA256}  /tmp/whisper.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/whisper.tar.gz --strip-components=1 -C /src/whisper.cpp \
    && cmake -S /src/whisper.cpp -B /src/whisper.cpp/build \
       -DCMAKE_BUILD_TYPE=Release \
       -DBUILD_SHARED_LIBS=OFF \
       -DGGML_NATIVE=OFF \
       -DWHISPER_BUILD_TESTS=OFF \
       -DWHISPER_BUILD_SERVER=OFF \
    && cmake --build /src/whisper.cpp/build --config Release --target whisper-cli -j"$(nproc)" \
    && curl -fsSL --retry 3 \
       https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-tiny-q5_1.bin \
       -o /opt/whisper/ggml-tiny-q5_1.bin \
    && echo "${WHISPER_MODEL_SHA256}  /opt/whisper/ggml-tiny-q5_1.bin" | sha256sum -c -

FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app/src

WORKDIR /app

ARG PIP_INDEX_URL=https://pypi.org/simple

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       fonts-wqy-microhei libgomp1 tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 qqbot \
    && useradd --system --uid 10001 --gid qqbot --home-dir /app qqbot

COPY --chown=qqbot:qqbot requirements.lock README.md LICENSE THIRD_PARTY_NOTICES.md bot.py ./
COPY --chown=qqbot:qqbot licenses ./licenses
COPY --chown=qqbot:qqbot src ./src
COPY --chown=qqbot:qqbot scripts/healthcheck.py ./scripts/healthcheck.py
COPY --from=whisper-builder /src/whisper.cpp/build/bin/whisper-cli /usr/local/bin/whisper-cli
COPY --from=whisper-builder /opt/whisper/ggml-tiny-q5_1.bin /opt/whisper/ggml-tiny-q5_1.bin

RUN pip install --no-cache-dir --index-url "$PIP_INDEX_URL" --require-hashes -r requirements.lock

RUN mkdir -p /app/data \
    && chown -R qqbot:qqbot /app/data

USER qqbot

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=20s --start-period=45s --retries=3 \
  CMD python /app/scripts/healthcheck.py

CMD ["python", "-m", "qqbot_app.app"]
