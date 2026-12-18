"""The Treasure Map cron flow (`teglon tm-ingest`): pull GW events and their pointings from Treasure Map, then
plan tiles.

    1. Events:    each recent significant event not yet in Teglon -> `teglon load-map` (newest alert's skymap)
    2. Pointings: every recent event in Teglon -> new completed Treasure Map pointings loaded as ObservedTiles
    3. Plan:      recent events not planned since their pointings last changed -> `teglon extract` -> `teglon plot`

Extract runs after the pointings are loaded, so already-imaged pixels are excluded from the tiles. Each Teglon
stage runs as its own process, so the memory load_map and extract use is returned between events.
"""

import logging
import os
import time
from datetime import datetime, timedelta, timezone

from web.src.services.teglon_cli import _run_script
from web.src.utilities.filesystem_utilties import event_path
from web.src.utilities.get_TM_pointings import (SAFE_ID, events_to_process, latest_map, pointings_changed_at,
                                                sync_pointings, tm_get, treasuremap_settings)

logger = logging.getLogger("tm_events")

TEGLON_CLI = os.path.join("web", "src", "services", "teglon_cli.py")


def latest_alerts(endpoint, token, gw_id=None, lookback_days=30, role="observation"):
    """{graceid: newest alert} from Treasure Map's query_alerts.

    `role` is the alert role to ingest: "observation" (real events), "test" (LIGO mock events, MS... ids) or
    "all". Ignored with `gw_id`, which fetches that event whatever its role."""
    params = {"api_token": token}
    if gw_id:
        params["graceid"] = gw_id
    else:
        params["far"] = "Significant"
        if role != "all":
            params["role"] = role
        if lookback_days > 0:
            since = datetime.now(timezone.utc) - timedelta(days=lookback_days)
            params["timesent_after"] = since.strftime("%Y-%m-%dT%H:%M:%S")

    latest = {}
    for alert in tm_get(endpoint, "query_alerts", params):
        graceid = alert.get("graceid")
        if not graceid:
            continue
        sent = str(alert.get("timesent") or alert.get("datecreated") or "")  # ISO strings sort correctly
        if graceid not in latest or sent >= latest[graceid][0]:
            latest[graceid] = (sent, alert)
    return {g: a for g, (_, a) in latest.items()}


def ingest_event(gw_id, alert):
    """load-map for one event. Returns True on success."""
    argv = ["load-map", gw_id, "--no-clobber"]
    url = str(alert.get("skymap_fits_url") or "")
    if url.startswith("http"):   # Treasure Map stores a placeholder when GraceDB has no skymap
        # load-map downloads the file from GraceDB by name.
        argv += ["--healpix-file", url.rstrip("/").split("/")[-1]]
    if _run_script(TEGLON_CLI, argv) != 0:
        logger.error("%s: load-map failed.", gw_id)
        return False

    if latest_map(gw_id)[0] is None:
        logger.error("%s: load-map reported success but no HealpixMap row exists.", gw_id)
        return False
    return True


def needs_plan(gw_id):
    """True if the event hasn't been planned since its pointings last changed (or ever)."""
    planned = event_path(gw_id, "planned_at")
    return not os.path.exists(planned) or os.path.getmtime(planned) < (pointings_changed_at(gw_id) or 0)


def plan_event(gw_id):
    """extract -> plot for every telescope on the event's latest map, then record when the plan's inputs were read
    (needs_plan). Returns True on success."""
    started = time.time()
    # Use the filename load-map actually stored, so extract/plot find the right map.
    map_id, healpix_file = latest_map(gw_id)
    if map_id is None:
        logger.error("%s: no map loaded; can't extract tiles.", gw_id)
        return False

    for stage, extra in (("extract", ["--exclude-observed"]), ("plot", [])):
        rc = _run_script(TEGLON_CLI, [stage, gw_id, "--healpix-file", healpix_file, "--tele", "a"] + extra)
        if rc != 0:
            logger.error("%s: teglon %s failed (rc=%s).", gw_id, stage, rc)
            return False
    marker = event_path(gw_id, "planned_at")
    open(marker, "a").close()
    os.utime(marker, (started, started))
    return True


def run(gw_id="", lookback_days=30, role="observation"):
    """The whole flow, for one event or every recent one. Returns 0 on success, 1 if any step failed."""
    start = time.time()
    token, endpoint = treasuremap_settings()
    if not token:
        logger.error("No Treasure Map API token (TM_API_TOKEN env var or [treasuremap] in Settings.ini).")
        return 1

    rc = 0
    try:
        alerts = latest_alerts(endpoint, token, gw_id or None, lookback_days, role)
    except Exception as e:
        logger.error("Treasure Map query_alerts failed: %s", e)
        alerts, rc = {}, 1

    archived = set(events_to_process(None, 0))

    new, failed = [], []
    for graceid in sorted(alerts):
        alert = alerts[graceid]
        if not SAFE_ID.match(graceid):
            logger.warning("Skipping unexpected graceid %r", graceid)
            continue
        if str(alert.get("alert_type", "")).lower() == "retraction":
            logger.info("%s: retracted; skipping.", graceid)
            continue
        if graceid in archived:
            continue
        logger.info("%s: new event, ingesting.", graceid)
        (new if ingest_event(graceid, alert) else failed).append(graceid)

    logger.info("Events: %d alerts, %d new ingested %s, %d failed %s.",
                len(alerts), len(new), new, len(failed), failed)
    logger.info("Event ingestion took %.1fs.", time.time() - start)

    t = time.time()
    try:
        if sync_pointings([gw_id] if gw_id else None, lookback_days) != 0:
            rc = 1
    except Exception:
        logger.exception("Pointing sync failed; planning with the pointings already loaded.")
        rc = 1
    logger.info("Pointing sync took %.1fs.", time.time() - t)

    # Plan after the pointings are in, so the tiles skip what's already been imaged. Events whose plan failed
    # stay eligible until one succeeds.
    to_plan = [g for g in events_to_process([gw_id] if gw_id else None, lookback_days)
               if SAFE_ID.match(g) and needs_plan(g)]
    plan_failed = [g for g in to_plan if not plan_event(g)]
    logger.info("Planned %d event(s) %s, %d failed %s.", len(to_plan), to_plan, len(plan_failed), plan_failed)

    return 1 if (rc or failed or plan_failed) else 0
