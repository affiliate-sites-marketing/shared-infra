FROM python:3.12-slim

ARG TARGETARCH
ARG BLOOD_BROWSER_VERSION=v0.1.12

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*

# Install Blood Browser (~26 MB single binary, zero Chromium, multi-arch amd64/arm64)
RUN set -eux; \
    case "${TARGETARCH:-amd64}" in \
      amd64) BB_ARCH="x64" ;; \
      arm64) BB_ARCH="arm64" ;; \
      *) echo "Unsupported TARGETARCH: ${TARGETARCH}" && exit 1 ;; \
    esac; \
    curl -fsSL --retry 3 "https://github.com/context-dot-dev/blood-browser/releases/download/${BLOOD_BROWSER_VERSION}/blood-browser-linux-${BB_ARCH}.gz" \
      | gunzip > /usr/local/bin/blood-browser; \
    chmod 755 /usr/local/bin/blood-browser; \
    blood-browser --version || true

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN mkdir -p /app/.cache/fastembed && useradd -m -u 1001 worker && chown -R worker:worker /app
USER 1001

EXPOSE 8090
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8090", "--workers", "1"]
