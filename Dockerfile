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

COPY --chmod=0444 puller.py decide.py job.py zone_code_lookup.csv ./

# Run as a non-root user. The mounted /data folder must be writable by this uid
# (or run with --user "$(id -u):$(id -g)").
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin job
USER 10001

VOLUME ["/data"]
ENTRYPOINT ["python", "/app/job.py"]
