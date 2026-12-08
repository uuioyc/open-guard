FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# 安装 FFmpeg（启用视频抽帧与音轨剥离）和最小系统工具
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg curl && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 先拷贝依赖声明，充分利用 Docker 构建缓存层
COPY pyproject.toml ./
COPY app ./app
COPY configs ./configs

# 安装项目及生产驱动（aiokafka Kafka 驱动 + psycopg PostgreSQL 驱动）
RUN pip install ".[prod]"

# 创建非 root 用户运行服务（容器安全最佳实践）
RUN useradd -m appuser && mkdir -p /data/work && chown -R appuser:appuser /app /data
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

CMD ["uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
