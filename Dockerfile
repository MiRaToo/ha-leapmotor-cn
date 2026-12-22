FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    LEAPMORE_BIND=0.0.0.0 \
    LEAPMORE_SIMULATE=1 \
    LEAPMORE_DATA_DIR=/mnt/workspace/leapmore \
    PORT=7860
WORKDIR /opt/leapmore
COPY server/requirements.txt ./server/
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r server/requirements.txt \
    && groupadd --gid 1000 leapmore \
    && useradd --uid 1000 --gid 1000 --no-create-home --home-dir /var/lib/leapmore --shell /usr/sbin/nologin leapmore \
    && install -d -m 0700 -o 1000 -g 1000 /var/lib/leapmore /mnt/workspace
COPY LICENSE ./
COPY custom_components/leapmotor/ ./custom_components/leapmotor/
COPY server/ ./server/
USER 1000:1000
RUN python -c "from server.http import create_app; from server.storage import open_database; db=open_database(':memory:',bytes(32)); db.close()"
EXPOSE 7860
HEALTHCHECK --interval=60s --timeout=5s --start-period=45s --retries=3 \
  CMD ["python", "-c", "import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:7860/healthz',timeout=3); assert r.status == 200"]
ENTRYPOINT ["python", "-m", "server"]
