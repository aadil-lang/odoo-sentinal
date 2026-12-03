FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN groupadd --gid 10001 sentinel \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin sentinel

COPY pyproject.toml README.md ./
COPY sentinel ./sentinel
COPY mcp_odoo ./mcp_odoo

RUN pip install --no-cache-dir "uvicorn>=0.30,<1.0" . \
    && mkdir -p /app/data \
    && chown -R sentinel:sentinel /app

USER 10001:10001

EXPOSE 8080

HEALTHCHECK --interval=15s --timeout=5s --retries=5 --start-period=15s \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"

CMD ["python", "-m", "sentinel.ops.service"]
