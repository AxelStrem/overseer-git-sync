FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git gosu tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY overseer_git_sync ./overseer_git_sync
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 755 /usr/local/bin/entrypoint.sh \
    && useradd --system --uid 1000 --user-group --home-dir /app gitsync

ENV PYTHONUNBUFFERED=1 \
    SYNC_DOCUMENTS=/data \
    RUN_AS=gitsync

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
