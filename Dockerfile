FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    CONFIG_FILE=/config/config.yaml \
    STATE_DIR=/state \
    WEB_HOST=0.0.0.0 \
    WEB_PORT=8080 \
    TZ=Asia/Shanghai

WORKDIR /app

ARG DLR_REPO=https://github.com/ihmily/DouyinLiveRecorder.git
ARG DLR_REF=main

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tini ca-certificates tzdata git nodejs \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

RUN git clone --depth 1 --branch ${DLR_REF} ${DLR_REPO} /opt/DouyinLiveRecorder \
    && pip install --no-cache-dir -r /opt/DouyinLiveRecorder/requirements.txt

ENV PYTHONPATH=/opt/DouyinLiveRecorder

COPY app/ /app/

HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
    CMD python /app/healthcheck.py

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "/app/recorder.py"]
