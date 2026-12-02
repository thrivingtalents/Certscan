# CertQR on Cloud Run, behind Firebase Hosting.
# Built by `gcloud run deploy --source .` (Cloud Build), so Docker isn't needed on your computer.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/var/data \
    DB_PATH=/var/lib/certqr/certqr.db

# Litestream copies the SQLite database to Cloud Storage every second and restores it on start-up,
# because a Cloud Run container's own disk is wiped whenever the container stops.
ARG LITESTREAM_VERSION=0.3.13
ADD https://github.com/benbjohnson/litestream/releases/download/v${LITESTREAM_VERSION}/litestream-v${LITESTREAM_VERSION}-linux-amd64.tar.gz /tmp/litestream.tar.gz
RUN tar -C /usr/local/bin -xzf /tmp/litestream.tar.gz && rm /tmp/litestream.tar.gz

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
COPY litestream.yml /etc/litestream.yml
RUN sed -i 's/\r$//' start.sh && chmod +x start.sh

CMD ["./start.sh"]
