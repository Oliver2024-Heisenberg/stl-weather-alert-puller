# Stage 3: hourly NWS pull -> HOLD/GO decisions -> /data/zone_decisions.duckdb
# Multi-arch base (linux/amd64 and linux/arm64). No settings or keys are baked in:
# pass NWS_USER_AGENT etc. at run time (e.g. --env-file .env).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY --chmod=0444 requirements.txt .
RUN pip install -r requirements.txt

COPY --chmod=0444 puller.py decide.py job.py board.py zone_code_lookup.csv ./

# Run as a non-root user. /data is owned by it, so the job can write DuckDB's
# .wal file next to the database even when only the two files are mounted
# (the Airflow DAG mounts the roster read-only and zone_decisions.duckdb).
# When the whole data/ folder is mounted instead, it must be writable by uid 10001
# (or run with --user "$(id -u):$(id -g)").
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin job \
    && mkdir /data && chown 10001:10001 /data
USER 10001
ENTRYPOINT ["python", "/app/job.py"]
