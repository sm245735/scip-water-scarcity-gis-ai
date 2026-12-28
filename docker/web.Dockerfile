# -*- coding: utf-8 -*-
FROM python:3.10-slim

ARG INSTALL_TF=false

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    TZ=Asia/Taipei \
    WEB_BIND_HOST=0.0.0.0 \
    WEB_PORT=8000

RUN apt-get update && apt-get install -y --no-install-recommends \
      postgresql-client \
      tzdata \
      ca-certificates \
      curl \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 僅安裝網頁服務與快速重訓所需套件（完整 TF 可透過 --build-arg INSTALL_TF=true 啟用）
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir \
      "numpy>=1.24,<2.0" \
      "pandas>=1.5,<2.2" \
      "scikit-learn>=1.3,<1.5" \
      "joblib>=1.3" \
      "shapely>=2.0" \
      "psycopg2-binary>=2.9" \
      "requests>=2.31" \
    && if [ "$INSTALL_TF" = "true" ]; then pip install --no-cache-dir "tensorflow-cpu>=2.11,<2.16"; fi

# 建立非 root 執行身分（最低權限原則）
RUN groupadd -r appgroup && useradd -r -g appgroup -d /app -s /sbin/nologin appuser

COPY config /app/config
COPY database /app/database
COPY src /app/src
COPY tests /app/tests

RUN mkdir -p /app/data/dashboard /app/data/automation/admin_jobs /app/data/research/manual_runs \
    && chown -R appuser:appgroup /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=5 \
  CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/api/health',timeout=3); sys.exit(0 if r.status==200 else 1)"

CMD ["python", "src/dashboard/admin_server.py", "--host", "0.0.0.0", "--port", "8000", "--allow-remote"]
