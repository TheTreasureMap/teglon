"""Building blocks for serving suggested pointings to Treasure Map (gwtm)."""

import os
import time

from web.src.services.galaxy_mode import GALAXY_TARGETED_SQL, GRIDDED_SQL
from web.src.utilities.Database_Helpers import query_db
from web.src.utilities.filesystem_utilties import event_path, write_atomically
from web.src.utilities.tm_sources import NOT_PLANNED_SQL
from web.src.utilities.get_TM_pointings import (SKIP_TM_INSTRUMENT_IDS, latest_map,
                                                pointings_changed_at, sync_pointings, tm_get, treasuremap_settings)

CONTOUR_COLORS = {50: "#e6194B", 90: "#f58231"}


def detector_for_instrument(instrument_id):
    """(Detector.id, Name, gridded) of the Teglon telescope for a Treasure Map instrument id, if it is ready for
    suggestions: it has a tile grid, or is galaxy-targeted. Else None."""
    rows = query_db(["SELECT d.id, d.Name, {g} FROM Detector d WHERE d.TM_id = %s AND ({g} OR {t}) ORDER BY 3 DESC, d.id;"
                     .format(g=GRIDDED_SQL, t=GALAXY_TARGETED_SQL)], params_list=[(int(instrument_id),)])[0]
    return (int(rows[0][0]), rows[0][1], bool(rows[0][2])) if rows else None


def table_is_current(path, graceid):
    """True if this tile table exists and was written after the last sync that changed the event's pointings."""
    return os.path.exists(path) and os.path.getmtime(path) > (pointings_changed_at(graceid) or 0)


def ensure_telescope(instrument_id):
    """(Detector.id, Name, gridded) for a Treasure Map instrument, first adding it to Teglon if needed
    (`teglon add-telescope`, which builds a tile grid unless the field of view is below GALAXY_MODE_MAX_AREA;
    building one takes minutes). Raises RuntimeError for non-photometric instruments or if adding it fails."""
    from web.src.services.teglon_cli import build_parser

    detector = detector_for_instrument(instrument_id)
    if detector and detector[2]:
        return detector
    # Checked for known galaxy-targeted detectors too: add-telescope itself doesn't refuse spectrographs.
    token, endpoint = treasuremap_settings()
    info = tm_get(endpoint, "instruments", {"api_token": token, "id": instrument_id})
    # Older Treasure Map servers return the type name, newer ones its enum value (2 = spectroscopic).
    kind = str((info or [{}])[0].get("instrument_type", "")).lower()
    if instrument_id in SKIP_TM_INSTRUMENT_IDS or "spectro" in kind or kind == "2":
        raise RuntimeError("Teglon only tiles photometric (UV/optical/IR) instruments.")
    if detector:
        return detector
    args = build_parser().parse_args(["add-telescope", "--tm-detector-id", str(instrument_id)])
    detector = detector_for_instrument(instrument_id) if args.func(args) == 0 else None
    if detector is None:
        raise RuntimeError("Adding instrument %d to Teglon failed; see the Teglon log." % instrument_id)
    return detector


def write_suggested_pointings(graceid, instrument_id, exclude_planned=False):
    """Write this instrument's suggested-pointings table for the event's latest map. Sets the instrument up first if
    needed (ensure_telescope, then links its tiles to the map). With exclude_planned, first syncs every group's
    planned pointings for the event from Treasure Map and writes the `_exclplanned` table.
    Raises RuntimeError on failure."""
    from web.src.services.teglon import Teglon

    detector_id, detector_name, gridded = ensure_telescope(instrument_id)
    map_id, healpix_file = latest_map(graceid)
    if map_id is None:
        raise RuntimeError("Teglon hasn't processed this event yet")
    teglon = Teglon()
    if gridded:
        teglon.link_detector_to_map(map_id, detector_id)
    if exclude_planned and sync_pointings([graceid], status="planned") != 0:
        raise RuntimeError("Syncing planned pointings from Treasure Map failed; see the Teglon log.")
    if teglon.extract_tiles(gw_id=graceid, healpix_dir=event_path(graceid), healpix_file=healpix_file,
                            tele=detector_name, exclude_observed=True, exclude_planned=exclude_planned) == 1:
        raise RuntimeError("Extracting tiles for %s failed; see the Teglon log." % detector_name)


def coverage_contours(prob, covered):
    """[(level, polygons)] for each CONTOUR_COLORS level: credible-region outlines of a RING-ordered probability map
    after zeroing the `covered` pixel indices and renormalising. Each polygon is a list of [ra, dec] in degrees.
    Empty if all of the map is covered."""
    import numpy as np
    from ligo.skymap.postprocess import contour, find_greedy_credible_levels

    p = np.array(prob, dtype=float)
    p[np.asarray(covered, dtype=int)] = 0.0
    total = p.sum()
    if total <= 0:
        return []
    levels = list(CONTOUR_COLORS)
    credible = 100 * find_greedy_credible_levels(p / total)
    paths = contour(credible, levels, nest=False, degrees=True, simplify=True)
    return [(level, [[[float(ra), float(dec)] for ra, dec in poly] for poly in polys])
            for level, polys in zip(levels, paths)]


def event_contours(graceid, include_planned=False):
    """The event's 4D (galaxy-weighted) contours for its latest map with sky covered by Treasure Map pointings
    removed: completed pointings only, or completed and planned. Returns the `/contours` body
    ({"detection_overlays": [...]}, the shape gwtm's renormalize-skymap overlay uses). Cached next to the tile
    tables until a sync changes the event's pointings. Raises LookupError if Teglon hasn't loaded the event."""
    import json
    from web.src.services.teglon_cli import reconstruct_reweighted_map

    map_id, _ = latest_map(graceid)
    if map_id is None:
        raise LookupError("Teglon hasn't processed this event yet")
    path = event_path(graceid, "%s_contours_%d_%s.json" % (graceid, map_id,
                                                           "pandc" if include_planned else "completed"))
    if table_is_current(path, graceid):
        with open(path) as fh:
            return json.load(fh)

    data_read_at = time.time()

    nside = int(query_db(["SELECT RescaledNSIDE FROM HealpixMap WHERE id = %s;"], params_list=[(map_id,)])[0][0][0])
    rows = query_db(["SELECT hp.Pixel_Index, hpc.NetPixelProb FROM HealpixPixel hp "
                     "JOIN HealpixPixel_Completeness hpc ON hpc.HealpixPixel_id = hp.id "
                     "WHERE hp.HealpixMap_id = %s;"], params_list=[(map_id,)])[0]
    prob = reconstruct_reweighted_map(rows, nside, prob_index=1, pixindex_index=0)
    source_filter = "" if include_planned else "AND " + NOT_PLANNED_SQL
    covered = [int(r[0]) for r in query_db([
        "SELECT DISTINCT hp.Pixel_Index FROM ObservedTile_HealpixPixel ot_hp "
        "JOIN ObservedTile ot ON ot.id = ot_hp.ObservedTile_id "
        "JOIN HealpixPixel hp ON hp.id = ot_hp.HealpixPixel_id "
        "WHERE ot_hp.HealpixMap_id = %s " + source_filter + ";"], params_list=[(map_id,)])[0]]

    body = {"detection_overlays": [
        {"name": "%d%%" % level, "color": CONTOUR_COLORS[level],
         "contours": [{"polygon": polygon} for polygon in polygons]}
        for level, polygons in coverage_contours(prob, covered)]}
    os.makedirs(os.path.dirname(path), exist_ok=True)

    def write(tmp):
        with open(tmp, "w") as fh:
            json.dump(body, fh)
    write_atomically(path, write, data_read_at)
    return body
