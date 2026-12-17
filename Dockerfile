# RubenBot 官方镜像：WebUI + bot 同进程。数据与配置走卷挂载，不进镜像。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    RUBENBOT_IN_DOCKER=1

WORKDIR /app

# 先装依赖再拷源码，改代码时复用依赖层
COPY pyproject.toml README.md LICENSE ./
COPY rubenbot ./rubenbot
RUN pip install ".[webui]" && useradd --create-home rubenbot \
    && mkdir -p /app/data /app/plugins && chown -R rubenbot:rubenbot /app

COPY plugins ./plugins
COPY config.example.yaml ./

USER rubenbot
EXPOSE 8765
# config.yaml 由 compose 挂载；WebUI 在容器内绑 0.0.0.0，宿主机侧只绑 127.0.0.1
CMD ["python", "-m", "rubenbot", "-c", "config.yaml"]
