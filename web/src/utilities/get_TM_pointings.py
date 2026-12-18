"""Load Treasure Map pointings into Teglon as ObservedTiles (`teglon sync-pointings`, and the `tm-ingest` cron).

Per event this makes one Treasure Map `pointings` query, maps each TM instrument to its Teglon Detector
(Detector.TM_id), and loads every detector's new pointings in a single pass against the event's latest map
(load_observed_tiles.load_tables).

    completed pointings -> ObservedTile.Source = 'TreasureMap'
    planned pointings   -> ObservedTile.Source = 'TreasureMap-planned'

Only pointings not already loaded are inserted. A planned sync also removes planned rows Treasure Map no longer
lists, and a completed sync removes planned rows whose pointing has been completed. `extract --exclude-planned`
also skips pixels covered by planned pointings.
"""

import json
import logging
import os
import re
from collections import defaultdict
from pathlib import Path

import requests
from astropy.time import Time

from web.src.utilities.Database_Helpers import config, delete_rows, query_db
from web.src.utilities.filesystem_utilties import event_path
from web.src.utilities.tm_bands import depth_to_ab_mag, teglon_band_name
from web.src.utilities.tm_sources import TM_SOURCE, TM_SOURCE_PLANNED

logger = logging.getLogger("tm_pointings")

# Treasure Map instruments Teglon can't tile (non-UVOIR), skipped even if a Detector row exists.
SKIP_TM_INSTRUMENT_IDS = {13}  # Swift/XRT

# GW ids become part of file paths, so only accept plain identifiers.
SAFE_ID = re.compile(r"^[A-Za-z0-9_]+\Z")


# --- Treasure Map --------------------------------------------------------------------------------
def treasuremap_settings():
    """(token, endpoint) from TM_API_TOKEN / TM_ENDPOINT, falling back to [treasuremap] in Settings.ini."""
    token = os.environ.get("TM_API_TOKEN") or config.get("treasuremap", "TM_API_TOKEN", fallback="")
    endpoint = os.environ.get("TM_ENDPOINT") or config.get("treasuremap", "TM_ENDPOINT", fallback="")
    return token, (endpoint or "https://treasuremap.space/api/v1").rstrip("/")


def tm_get(endpoint, path, params):
    """GET a Treasure Map endpoint and return a list of dicts (handles the old list-of-JSON-strings shape)."""
    try:
        r = requests.get("%s/%s" % (endpoint, path), params=params, timeout=120)
    except requests.RequestException as e:
        # requests' message includes the full URL, i.e. the api_token query param; don't propagate it.
        raise RuntimeError("Treasure Map `%s` request failed: %s" % (path, type(e).__name__)) from None
    if r.status_code != 200:
        raise RuntimeError("Treasure Map `%s` failed (HTTP %s): %s" % (path, r.status_code, r.text[:300]))
    data = r.json()
    if isinstance(data, str):
        data = json.loads(data)
    if isinstance(data, dict):
        data = [data]
    return [json.loads(d) if isinstance(d, str) else d for d in data]


NAN = float("nan")


def _parse_point(position):
    m = re.search(r'POINT\s*\(\s*([-+\d.eE]+)\s+([-+\d.eE]+)\s*\)', str(position))
    if m is None:
        raise ValueError("unparseable position")
    return float(m.group(1)) % 360.0, float(m.group(2))


def pointing_to_row(p, source):
    """A load_observed_tiles.TILE_COLUMNS row for a Treasure Map pointing dict. Raises ValueError saying why it
    can't be loaded."""
    ra, dec = _parse_point(p.get("position"))
    if p.get("time") is None:
        raise ValueError("no observation time")
    band = teglon_band_name(p.get("band"))
    mag_lim = depth_to_ab_mag(p.get("depth"), p.get("depth_unit"), band)
    if mag_lim is None:
        raise ValueError("depth %s %s in band %s" % (p.get("depth"), p.get("depth_unit"), band or "missing"))
    pa = p.get("pos_angle")
    return {
        "source": source,
        "field_name": "TM_%s" % p.get("id"),
        "ra": ra,
        "dec": dec,
        "filter": band,
        "mjd": Time(str(p["time"]).replace(" ", "T"), format="isot", scale="utc").mjd,
        "exp_time": NAN,  # TM pointings don't carry exposure time
        "mag_lim": float(mag_lim),
        "position_angle": 0.0 if pa is None else float(pa),
        "x0": NAN, "x0_err": NAN,
        "a": NAN, "a_err": NAN,
        "n": NAN, "n_err": NAN,
    }


# --- Teglon DB ---------------------------------------------------------------------------------------
def _rows(sql, params=None):
    return query_db([sql], params_list=[params], raise_on_error=True)[0]


def events_to_process(grace_ids, lookback_days):
    if grace_ids:
        return list(dict.fromkeys(grace_ids))
    if lookback_days <= 0:
        return sorted({r[0] for r in _rows("SELECT DISTINCT GWID FROM HealpixMap;")})
    # SubmissionTime holds the event time (t_0).
    return sorted({r[0] for r in _rows("SELECT DISTINCT GWID FROM HealpixMap "
                                       "WHERE SubmissionTime >= UTC_TIMESTAMP() - INTERVAL %s DAY;",
                                       (int(lookback_days),))})


def latest_map(gw_id):
    """(HealpixMap.id, Filename) of the most recently loaded map for an event, or (None, None)."""
    rows = _rows("SELECT id, Filename FROM HealpixMap WHERE GWID = %s ORDER BY id DESC LIMIT 1;", (gw_id,))
    return (int(rows[0][0]), rows[0][1]) if rows else (None, None)


def mark_pointings_changed(gw_id):
    """Record that a sync just changed this event's pointings (the API compares tables against this time)."""
    marker = Path(event_path(gw_id, "pointings_changed_at"))
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()


def pointings_changed_at(gw_id):
    """When a sync last changed this event's pointings (Unix time), or None."""
    path = event_path(gw_id, "pointings_changed_at")
    return os.path.getmtime(path) if os.path.exists(path) else None


def teglon_detectors_by_tm_id():
    """{TM instrument id: (Detector.id, Detector.Name)} for detectors registered from Treasure Map."""
    return {int(r[0]): (int(r[1]), r[2])
            for r in _rows("SELECT TM_id, id, Name FROM Detector WHERE TM_id IS NOT NULL;")}


def teglon_band_names():
    return {r[0] for r in _rows("SELECT `Name` FROM Band;")}


def loaded_field_names(map_id, source):
    """{Detector.id: FieldNames} already loaded against this map with this Source."""
    loaded = defaultdict(set)
    for r in _rows("SELECT Detector_id, FieldName FROM ObservedTile WHERE HealpixMap_id = %s AND Source = %s;",
                   (map_id, source)):
        loaded[int(r[0])].add(r[1])
    return loaded


def _delete_tiles(ids):
    if ids:
        # Pixel links first: they reference the tiles.
        delete_rows("DELETE FROM ObservedTile_HealpixPixel WHERE ObservedTile_id IN (%s)", ids, raise_on_error=True)
        delete_rows("DELETE FROM ObservedTile WHERE id IN (%s)", ids, raise_on_error=True)
    return len(ids)


def delete_cancelled_planned(map_id, listed_field_names):
    """Delete the map's planned ObservedTiles whose FieldName isn't in `listed_field_names` (the planned pointings
    Treasure Map still lists). Returns the number of tiles deleted."""
    return _delete_tiles([(r[0],) for r in _rows(
        "SELECT id, FieldName FROM ObservedTile WHERE Source = %s AND HealpixMap_id = %s;",
        (TM_SOURCE_PLANNED, map_id)) if r[1] not in listed_field_names])


def delete_superseded_planned(map_id):
    """Delete planned ObservedTiles whose pointing has since been loaded as completed (same TM pointing id, so the
    same FieldName). Returns the number of tiles deleted."""
    return _delete_tiles(_rows(
        "SELECT p.id FROM ObservedTile p JOIN ObservedTile c ON c.HealpixMap_id = p.HealpixMap_id "
        "AND c.FieldName = p.FieldName AND c.Source = %s WHERE p.Source = %s AND p.HealpixMap_id = %s;",
        (TM_SOURCE, TM_SOURCE_PLANNED, map_id)))


# --- loading -----------------------------------------------------------------------------------------
def sync_pointings(grace_ids=None, lookback_days=30, status="completed"):
    """Load Treasure Map pointings (`completed` or `planned`) for each event's latest map, and mark each event
    whose pointings changed (mark_pointings_changed). Returns 0 on success, 1 if anything failed."""
    # Heavy (healpy, shapely, ...); only needed when actually loading.
    from web.src.ingestion.load_observed_tiles import load_tables, tile_table

    planned = status == "planned"
    source = TM_SOURCE_PLANNED if planned else TM_SOURCE

    token, endpoint = treasuremap_settings()
    if not token:
        logger.error("No Treasure Map API token (TM_API_TOKEN env var or [treasuremap] in Settings.ini).")
        return 1

    detectors = teglon_detectors_by_tm_id()
    if not detectors:
        logger.error("No Detector rows have a TM_id; nothing to load pointings into.")
        return 1
    band_names = teglon_band_names()

    failures = 0
    events = events_to_process(grace_ids, lookback_days)
    logger.info("Syncing %s Treasure Map pointings for %d event(s).", status, len(events))

    for gw_id in events:
        if not SAFE_ID.match(gw_id):
            logger.warning("Skipping unexpected GW id %r", gw_id)
            continue

        map_id, healpix_file = latest_map(gw_id)
        if map_id is None:
            logger.warning("%s: no map loaded in Teglon yet; skipping pointings.", gw_id)
            continue

        try:
            pointings = tm_get(endpoint, "pointings", {"api_token": token, "graceid": gw_id, "status": status})
        except Exception as e:
            logger.error("%s: Treasure Map pointings query failed: %s", gw_id, e)
            failures += 1
            continue

        by_instrument = defaultdict(list)
        for p in pointings:
            if p.get("instrumentid") is not None:
                by_instrument[int(p["instrumentid"])].append(p)

        logger.info("%s: %d %s pointings across %d instrument(s) (map %s, %s).",
                    gw_id, len(pointings), status, len(by_instrument), map_id, healpix_file)

        changed = False
        if planned:
            cancelled = delete_cancelled_planned(map_id, {"TM_%s" % p.get("id") for p in pointings})
            if cancelled:
                logger.info("%s: removed %d planned pointing(s) no longer listed.", gw_id, cancelled)
                changed = True
        existing = loaded_field_names(map_id, source)

        # Keyed by Detector.id: several TM instruments can map to detectors that share a Name (e.g. MASTER).
        new_by_detector = defaultdict(list)
        for tm_id in sorted(by_instrument):
            pts = by_instrument[tm_id]
            if tm_id in SKIP_TM_INSTRUMENT_IDS:
                continue
            if tm_id not in detectors:
                logger.info("%s: TM instrument %s has %d pointings but no Teglon detector "
                            "(add it with `teglon add-telescope --tm-detector-id %s`).",
                            gw_id, tm_id, len(pts), tm_id)
                continue

            detector_id, detector_name = detectors[tm_id]
            label = "%s (TM %s)" % (detector_name, tm_id)
            loaded = existing.get(detector_id, ())
            reasons = defaultdict(int)
            new = []
            for p in pts:
                try:
                    row = pointing_to_row(p, source)
                except ValueError as e:
                    reasons[str(e)] += 1
                    continue
                if row["filter"] not in band_names:
                    reasons["band %s" % (row["filter"] or "missing")] += 1
                elif row["field_name"] not in loaded:
                    new.append(row)
            n_loaded = len(pts) - len(new) - sum(reasons.values())
            if reasons:
                logger.info("%s: %s: %d pointing(s) can't be loaded: %s.", gw_id, label, sum(reasons.values()),
                            ", ".join("%d %s" % (n, r) for r, n in sorted(reasons.items(), key=lambda x: -x[1])))
            if not new:
                logger.info("%s: %s: nothing new (%d already loaded).", gw_id, label, n_loaded)
                continue
            logger.info("%s: %s: %d new %s pointing(s) to load.", gw_id, label, len(new), status)
            new_by_detector[detector_id].extend(new)

        tables = {detector_id: tile_table(rows) for detector_id, rows in new_by_detector.items()}
        if tables:
            rc, inserted = load_tables(gw_id, healpix_file, event_path(gw_id, "observed_tiles"), tables)
            if rc != 0:
                logger.error("%s: loading pointings failed for at least one detector (%s).", gw_id, inserted)
                failures += 1
            if any(inserted.values()):
                changed = True

        if not planned:
            superseded = delete_superseded_planned(map_id)
            if superseded:
                logger.info("%s: removed %d planned pointing(s) now completed.", gw_id, superseded)
                changed = True

        if changed:
            mark_pointings_changed(gw_id)

    return 1 if failures else 0
