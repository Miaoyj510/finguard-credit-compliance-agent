# FinGuard · 只读 API 镜像（本地演示形态）
#
# 设计取舍（PRD 7.6.3 / 7.7.1）：
# · 基础镜像 python:3.11-slim——本项目**只用标准库**，不需要 pip install 任何东西；
# · 非 root 运行（USER finguard）——容器内默认无特权；
# · 数据落在卷里（/app/data），镜像里不带任何数据；
# · 健康检查用标准库 urllib 打 /api/health，不引入 curl；
# · 密钥**不进镜像、不进构建参数**——只从运行环境注入（docker compose 的 env_file）。

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src \
    FINGUARD_DB_PATH=/app/data/finguard.db \
    FINGUARD_API_HOST=0.0.0.0 \
    FINGUARD_API_PORT=8765

WORKDIR /app

RUN useradd --system --uid 10001 --create-home --home-dir /home/finguard finguard \
    && mkdir -p /app/data \
    && chown -R finguard:finguard /app

COPY --chown=finguard:finguard src /app/src

USER finguard
EXPOSE 8765

# 健康检查：启动 5 秒后开始，每 30 秒一次，失败 3 次判不健康
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import sys,urllib.request;\
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/api/health', timeout=2).status==200 else 1)"

ENTRYPOINT ["python", "-m", "finguard.api"]
