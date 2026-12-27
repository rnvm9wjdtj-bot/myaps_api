# MyAPS API Dockerfile
# 多阶段构建，优化镜像体积

# 基础镜像源配置（可选使用国内镜像）
ARG PYTHON_IMAGE=python:3.12-slim

# 构建阶段
FROM ${PYTHON_IMAGE} AS builder

ARG USE_ALIYUN_MIRROR=false
ARG PIP_EXTRA_ARGS=""          # 传给 pip 的额外参数，如 -i https://mirrors.aliyun.com/pypi/simple/
RUN if [ "$USE_ALIYUN_MIRROR" = "true" ]; then \
    sed -i 's/deb.debian.org/mirrors.aliyun.com/g' /etc/apt/sources.list.d/debian.sources 2>/dev/null || \
    sed -i 's/deb.debian.org/mirrors.aliyun.com/g' /etc/apt/sources.list 2>/dev/null || true; \
fi

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    default-libmysqlclient-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .

# 按 requirements.txt 安装依赖（版本 pin 在 requirements.txt 中统一管理）
# PIP_EXTRA_ARGS 默认空，不改变原有行为；准备机无外网/PyPI 慢时用它切国内源
RUN pip install --no-cache-dir --user -r requirements.txt ${PIP_EXTRA_ARGS}

# 运行阶段
FROM ${PYTHON_IMAGE}

# ARG 不跨阶段继承，第二个阶段必须重新声明，否则下面的 apt 依旧走官方源
ARG USE_ALIYUN_MIRROR=false

WORKDIR /app

# === 改动 1: apt 链补 gnupg（docker GPG key 导入需要）===
RUN if [ "$USE_ALIYUN_MIRROR" = "true" ]; then \
    sed -i 's/deb.debian.org/mirrors.aliyun.com/g' /etc/apt/sources.list.d/debian.sources 2>/dev/null || \
    sed -i 's/deb.debian.org/mirrors.aliyun.com/g' /etc/apt/sources.list 2>/dev/null || true; \
fi \
&& apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    libmariadb3 \
    curl \
    gnupg \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /app/logs /app/storage /app/project_files

# === 改动 2: 新增 docker CLI 安装（om 部署链路用，容器内调宿主机 daemon）===
# 只装 cli + compose-plugin，不装 docker-ce daemon（daemon 在宿主机）
# 镜像基础是 Debian bookworm，Docker 源用 /debian/
RUN install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://mirrors.aliyun.com/docker-ce/linux/debian/gpg \
        | gpg --dearmor -o /etc/apt/keyrings/docker.gpg \
    && chmod a+r /etc/apt/keyrings/docker.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://mirrors.aliyun.com/docker-ce/linux/debian $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
        > /etc/apt/sources.list.d/docker.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends docker-ce-cli docker-compose-plugin \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /root/.local /root/.local

ENV PATH=/root/.local/bin:$PATH
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

COPY . .

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8000/docs || exit 1

CMD ["gunicorn", "-c", "scripts/deploy/gunicorn.conf.py", "main:app"]