FROM python:3.11-slim

ARG PIP_INDEX_URL=""

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# 1. 系统依赖层（极少变动，充分复用 Docker 缓存）
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg curl && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 2. 先单独安装第三方 Python 依赖（改业务代码时不会重新下载 fastapi/aiokafka/psycopg！）
COPY pyproject.toml ./
RUN mkdir -p app && touch app/__init__.py && \
    if [ -n "$PIP_INDEX_URL" ]; then \
        pip install --no-deps -e . || true; \
        pip install -i "$PIP_INDEX_URL" ".[prod]"; \
    else \
        pip install ".[prod]"; \
    fi

# 3. 最后拷贝业务代码与示例规则（以后改代码重新 build 只需 3~5 秒！）
COPY app ./app
COPY configs ./configs
RUN pip install --no-deps --no-build-isolation .

# 创建非 root 用户运行服务（容器安全最佳实践）
RUN useradd -m appuser && mkdir -p /data/work && chown -R appuser:appuser /app /data
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

CMD ["uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
