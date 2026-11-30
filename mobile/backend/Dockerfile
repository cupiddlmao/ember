FROM python:3.12-slim-bookworm

# The commit this image was built from, so a container can be traced back to a
# revision rather than only to a version tag. CI passes the dispatched SHA and
# fails the build if the recorded value does not match it.
ARG EMBER_GIT_COMMIT=unknown
LABEL org.opencontainers.image.revision=$EMBER_GIT_COMMIT

# ffmpeg is not serving audio: it runs loudnorm's analysis pass when a
# recording is imported, so every download arrives normalized without a
# separate scan of the collection.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg libatomic1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./requirements.txt
COPY mobile/backend/requirements.txt ./mobile/backend/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt -r mobile/backend/requirements.txt

COPY core ./core
COPY mobile ./mobile

RUN useradd --system --uid 10001 --home /var/lib/ember ember \
    && mkdir -p /var/lib/ember/library \
    && chown -R ember:ember /var/lib/ember

ENV EMBER_GIT_COMMIT=$EMBER_GIT_COMMIT \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    HOME=/var/lib/ember \
    EMBER_BIND=0.0.0.0 \
    EMBER_PORT=8080 \
    EMBER_LIBRARY_DIR=/var/lib/ember/library

USER ember
EXPOSE 8080

CMD ["python", "-m", "mobile.backend"]
