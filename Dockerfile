FROM python:3.14-slim

# tzdata-legacy has the older time zone names, such as US/Eastern, which Debian keeps apart.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git gosu tzdata tzdata-legacy \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY overseer_git_sync ./overseer_git_sync
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 755 /usr/local/bin/entrypoint.sh \
    && useradd --system --uid 1000 --user-group --home-dir /app gitsync

ENV PYTHONUNBUFFERED=1 \
    SYNC_DOCUMENTS=/data \
    RUN_AS=gitsync

# Asked once and believed: the record it reads already counts passes in a row. Docker only shows
# the answer; it restarts nothing for it.
HEALTHCHECK --interval=1m --timeout=10s --start-period=1m --retries=1 \
    CMD ["python", "-m", "overseer_git_sync", "health"]

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
