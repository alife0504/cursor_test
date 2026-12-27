# ============================================================================
# TradingAgents-TW Backend Dockerfile (v0.4.0 - Phase 11)
# ============================================================================
# Phase 升級時程：
#   P3：app 程式碼 + uvicorn + healthcheck
#   P11：加 chromium + fonts-noto-cjk（Playwright PDF 匯出用）— 本檔
#   P19：prod-ready（read_only fs、cap_drop ALL、最小 image）
# ============================================================================

FROM python:3.11-slim AS base

# 系統依賴（含 P11 Playwright + 中文字型）
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl \
        ca-certificates \
        # asyncpg / cryptography 編譯偶爾需要
        gcc \
        libpq-dev \
        # postgresql-client 給 wait-for-services.sh 的 pg_isready 用
        postgresql-client \
        # redis-cli + nc 給 wait-for-services.sh 用
        redis-tools \
        netcat-openbsd \
        # P11：Playwright + chromium 需要的 system libs
        fonts-noto-cjk \
        fonts-noto-cjk-extra \
        fontconfig \
    && rm -rf /var/lib/apt/lists/*

# 非 root user（uid 1000，依 PLAN 第 19.5 章安全規範）
RUN groupadd -g 1000 app && useradd -u 1000 -g app -m -s /bin/bash app

# 安裝 uv（從 Astral 官方 image 複製 binary，避免 pip install）
COPY --from=ghcr.io/astral-sh/uv:0.7.3 /uv /usr/local/bin/uv

WORKDIR /app

# 複製 pyproject.toml + uv.lock（先複製這兩個 → 利用 layer cache）
COPY backend/pyproject.toml backend/uv.lock /app/

# 同步依賴（frozen，依 uv.lock 嚴格）
ENV UV_PROJECT_ENVIRONMENT=/app/.venv
RUN uv sync --frozen --no-dev
# `uv run` 預設會重新同步（含 dev 群組）：建置時會把 pytest 等工具裝進映像，
# 啟動時則可能連網。環境已由上一步固定，之後一律不再同步。
ENV UV_NO_SYNC=1

# P11：安裝 Playwright chromium + 其系統 deps（必須在 uv sync 後跑、USER app 之前）
# 將 browser binary 放在 /ms-playwright（app user 可讀），避免 root /root/.cache 權限問題。
# runtime 啟 chromium 時必須帶 --no-sandbox（docker root 限制）。
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN mkdir -p $PLAYWRIGHT_BROWSERS_PATH \
    && uv run playwright install-deps chromium \
    && uv run playwright install chromium \
    && chmod -R o+rx $PLAYWRIGHT_BROWSERS_PATH

# 複製應用程式碼 + scripts（會 invalidate cache，故放在 deps 之後）
COPY backend/app /app/app
COPY backend/scripts /app/scripts

# app user 只需讀取程式與套件（執行期不寫 /app，見 PYTHONDONTWRITEBYTECODE 與 prod read_only），
# 故不逐檔 chown -R（實測需 7 分鐘以上並使映像倍增）
RUN chown app:app /app && chmod +x /app/scripts/wait-for-services.sh

# celery_beat 的 schedule 持久化目錄：建成 app-owned，讓 fresh named volume 掛載時繼承此擁有權
# （否則 Docker 預設建 root-owned → beat 以 uid 1000 寫不了 schedule 而 crash-loop）。
RUN mkdir -p /var/lib/celerybeat && chown -R app:app /var/lib/celerybeat

USER app

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    APP_ENV=prod \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -fsS http://localhost:8000/health/live > /dev/null || exit 1

# wait-for-services.sh 會等 timescaledb / redis / qdrant ready 才啟動 uvicorn
CMD ["./scripts/wait-for-services.sh", \
     "uv", "run", "uvicorn", "app.main:app", \
     "--host", "0.0.0.0", "--port", "8000", \
     "--no-access-log"]
