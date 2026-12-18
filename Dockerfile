# Teglon with the code baked in, for Kubernetes. The default command serves the gwtm-facing API; the same image
# runs the CLI (`python -m web.src.services.teglon_cli ...`) for the tm-ingest CronJob.
# Mount persistent data over:
#   /app/web/events                   per-event maps, tile tables, contour caches
#   /app/web/src/utilities/pickles    composed_completeness_dict.pkl and friends
#   /dustmaps                         SFD maps (DUSTMAPS_CONFIG_FNAME points at its config)
# docker/teglon_worker/Dockerfile is the local dev image, which mounts the repo instead.
FROM python:3.11-slim-bookworm

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app \
    DUSTMAPS_CONFIG_FNAME=/dustmaps/dustmaps_config.json

# Dependencies only (the code runs from /app via PYTHONPATH), so code changes don't reinstall them. The compilers
# only build mysqlclient, so they're removed in the same layer.
COPY pyproject.toml README.md LICENSE ./
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential pkg-config default-libmysqlclient-dev \
 && pip install --no-cache-dir ".[api]" \
 && apt-get purge -y --auto-remove build-essential pkg-config \
 && rm -rf /var/lib/apt/lists/* build *.egg-info

RUN useradd --uid 1000 --create-home teglon
COPY --chown=teglon . .
USER teglon

EXPOSE 8000
# One worker: the API keeps its run records in memory (see web/api.py).
CMD ["uvicorn", "web.api:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
