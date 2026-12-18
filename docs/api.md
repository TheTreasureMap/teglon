# Treasure Map API

`web/api.py` is a small FastAPI app that Treasure Map (gwtm) calls for suggested pointings and
coverage-adjusted contours. It is optional: nothing else in Teglon uses it.

## Running it

```bash
pip install ".[api]"
TEGLON_API_TOKEN=... uvicorn web.api:app --host 0.0.0.0 --port 8000 --workers 1
```

Run a single worker. Slow work runs on one background thread and its run records live in that
process, so a second worker would neither see nor serialise the first one's runs.

The repository's `Dockerfile` builds this image with the code baked in; its default command starts
the API, and the same image runs `python -m web.src.services.teglon_cli tm-ingest` as a cron job.
Mount the event directory (`/app/web/events`), the pickles (`/app/web/src/utilities/pickles`) and
the dust maps (`/dustmaps`) from persistent storage.

## Configuration

| Variable | Purpose |
|----------|---------|
| `TEGLON_API_TOKEN` | Bearer token callers must send. Unset: every authenticated route returns 503. |
| `TM_API_TOKEN`, `TM_ENDPOINT` | Treasure Map API access, for adding instruments and syncing planned pointings. Fall back to `[treasuremap]` in `Settings.ini`. |
| `DATABASE_HOST`, `DATABASE_PORT`, `DATABASE_NAME`, `DATABASE_USER`, `DATABASE_PASSWORD` | Teglon's MySQL database. Fall back to `Settings.ini`. |

## Routes

Every route except `/health` and `/live` needs `Authorization: Bearer $TEGLON_API_TOKEN`. Every
reply is JSON; errors are `{"message": ...}`.

| Route | What it does |
|-------|--------------|
| `GET /health` | Readiness: 503 while the database is unreachable. |
| `GET /live` | Liveness: 503 once a run has been going over an hour, so a hung run gets the pod restarted. |
| `GET /suggested_pointings?graceid=&instrument_id=[&exclude_planned=true]` | The instrument's tile (or galaxy) table for the event's latest map, with observed sky excluded. If the instrument isn't set up for the event yet, a setup run starts (adding the instrument from Treasure Map and building its tile grid if needed) and the reply is a 404 carrying the run. |
| `POST /planned_runs?graceid=&instrument_id=` | Rebuilds the table that also avoids other groups' planned pointings, after syncing them from Treasure Map. Returns the run, or reuses the current table if no pointings changed since it was written. |
| `GET /planned_runs/{task_id}` | State of a setup or planned run: `PENDING`, `STARTED`, `SUCCESS` or `FAILURE`. |
| `GET /contours?graceid=[&include_planned=true]` | The event's 50% and 90% contours with sky already covered by Treasure Map pointings removed. |

A setup that fails is reported back for an hour before it is retried.
