"""Unit tests for the Treasure Map -> Teglon pointing pipeline.

Covers:
  - tm_bands            (TM band -> Teglon Band.Name, depth -> AB mag)
  - get_TM_pointings    (sync logic, planned/completed handling, token scrubbing)
  - GetTreasureMapData  (newest alert per event, cron step order)
  - teglon_cli wiring   (extract, sync-pointings, add-telescope, list-telescopes)

Like test_new_functions.py, nothing here touches the real database or network: the DB helpers, the
Treasure Map API and the loader are replaced with in-memory fakes.
"""
import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

import web.src.services.teglon_cli as tc
from tests._helpers import import_without_db
from web.src.utilities.tm_bands import depth_to_ab_mag, teglon_band_name

g = import_without_db("web.src.utilities.get_TM_pointings")
gtm = import_without_db("web.src.integrations.GetTreasureMapData")


def pointing(pid, inst, band="r", unit="ab_mag", depth=21.0):
    return {"id": pid, "instrumentid": inst, "position": "POINT(10 20)", "time": "2025-02-06T10:00:00",
            "depth": depth, "depth_unit": unit, "band": band}


# --- tm_bands -------------------------------------------------------------------------------------
class TestTMBands(unittest.TestCase):
    def test_maps_known_bands(self):
        self.assertEqual(teglon_band_name("r"), "SDSS r")
        self.assertEqual(teglon_band_name("J"), "UKIRT J")
        self.assertEqual(teglon_band_name("open"), "Clear")

    def test_enum_repr_and_passthrough(self):
        self.assertEqual(teglon_band_name("bandpass.g"), "SDSS g")
        self.assertEqual(teglon_band_name("SDSS r"), "SDSS r")  # unknown -> used as-is
        self.assertEqual(teglon_band_name(None), "")

    def test_depth_to_ab_mag(self):
        self.assertEqual(depth_to_ab_mag(21.0, "ab_mag"), 21.0)
        self.assertAlmostEqual(depth_to_ab_mag(3631.0, "flux_jy"), 0.0)
        self.assertAlmostEqual(depth_to_ab_mag(18.0, "vega_mag", "Clear"), 18.21)
        self.assertIsNone(depth_to_ab_mag(21.0, "vega_mag", "w"))  # no offset for this band
        self.assertIsNone(depth_to_ab_mag(21.0, "vega_mag"))
        self.assertIsNone(depth_to_ab_mag(1e-17, "flux_erg"))
        self.assertIsNone(depth_to_ab_mag(0.0, "flux_jy"))


# --- get_TM_pointings: pure helpers -----------------------------------------------------------------
class TestPointingHelpers(unittest.TestCase):
    def test_explicit_events_deduplicated_in_order(self):
        self.assertEqual(g.events_to_process(["S2", "S1", "S2"], 30), ["S2", "S1"])

    def test_safe_id(self):
        self.assertTrue(g.SAFE_ID.match("S250206dm"))
        self.assertFalse(g.SAFE_ID.match("S1'; DROP TABLE Detector;--"))
        self.assertFalse(g.SAFE_ID.match("S1\n"))

    def test_pointing_to_row(self):
        row = g.pointing_to_row(dict(pointing(1, 47), position="POINT(-112.04 -69.5)"), g.TM_SOURCE_PLANNED)
        self.assertEqual((row["field_name"], row["filter"], row["source"]), ("TM_1", "SDSS r", "TreasureMap-planned"))
        self.assertAlmostEqual(row["ra"], 247.96)   # wrapped into [0, 360)
        self.assertAlmostEqual(row["mjd"], 60712.416667, places=4)
        self.assertAlmostEqual(g.pointing_to_row(pointing(1, 47, unit="vega_mag"), g.TM_SOURCE)["mag_lim"], 21.16)
        for bad, reason in ((dict(pointing(1, 47), position="nonsense"), "unparseable position"),
                            (dict(pointing(1, 47), time=None), "no observation time"),
                            (pointing(1, 47, unit="flux_erg"), "depth 21.0 flux_erg in band SDSS r")):
            with self.assertRaisesRegex(ValueError, reason):
                g.pointing_to_row(bad, g.TM_SOURCE)

    def test_latest_map_passes_gw_id_as_parameter(self):
        with mock.patch.object(g, "query_db", return_value=[[]]) as q:
            self.assertEqual(g.latest_map("S1' OR '1'='1"), (None, None))
        self.assertNotIn("S1'", q.call_args.args[0][0])
        self.assertEqual(q.call_args.kwargs["params_list"], [("S1' OR '1'='1",)])

    def test_tm_get_error_does_not_leak_token(self):
        import requests
        err = requests.ConnectionError("Max retries exceeded with url: /pointings?api_token=SECRETCANARY")
        with mock.patch.object(g.requests, "get", side_effect=err):
            with self.assertRaises(RuntimeError) as ctx:
                g.tm_get("https://example.invalid/api/v1", "pointings", {"api_token": "SECRETCANARY"})
        self.assertNotIn("SECRETCANARY", str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)

    def test_treasuremap_settings_prefers_env(self):
        with mock.patch.dict("os.environ", {"TM_API_TOKEN": "tok", "TM_ENDPOINT": "https://tm.example/api/v1/"}):
            self.assertEqual(g.treasuremap_settings(), ("tok", "https://tm.example/api/v1"))


# --- get_TM_pointings: sync / planned -------------------------------------------------------------
class FakeTeglonDB:
    """Just enough of the ObservedTile table for get_TM_pointings' DB helpers."""

    # (TM_id, Detector.id, Name); two TM instruments map to detectors that share the Name MASTER
    DETECTORS = [(47, 1, "ZTF"), (94, 2, "WINTER"), (11, 3, "Sinistro"), (102, 4, "MASTER"), (103, 5, "MASTER")]

    def __init__(self):
        self.tiles = []
        self.next_id = 1
        self.loads = []
        self.load_keys = []

    def detectors_by_tm_id(self):
        return {tm: (i, n) for tm, i, n in self.DETECTORS}

    def loaded_field_names(self, map_id, source):
        loaded = {}
        for t in self.tiles:
            if t["src"] == source:
                loaded.setdefault(t["det"], set()).add(t["fn"])
        return loaded

    def delete_cancelled_planned(self, map_id, listed):
        return self._delete(lambda t: t["src"] == g.TM_SOURCE_PLANNED and t["fn"] not in listed)

    def delete_superseded_planned(self, map_id):
        completed = {t["fn"] for t in self.tiles if t["src"] == g.TM_SOURCE}
        return self._delete(lambda t: t["src"] == g.TM_SOURCE_PLANNED and t["fn"] in completed)

    def _delete(self, match):
        n = len(self.tiles)
        self.tiles = [t for t in self.tiles if not match(t)]
        return n - len(self.tiles)

    # fake loader
    def load_tables(self, gw_id, healpix_file, tile_dir, tables):
        # sync passes Detector.id keys; record loads by name for readable assertions
        name = {i: n for _, i, n in self.DETECTORS}
        self.loads.append({name[d]: len(t) for d, t in tables.items()})
        self.load_keys.append(sorted(tables))
        for d, rows in tables.items():
            for r in rows:
                self.tiles.append({"id": self.next_id, "det": d, "fn": r["field_name"], "src": r["source"]})
                self.next_id += 1
        return 0, {d: len(t) for d, t in tables.items()}

    def fns(self, source):
        return sorted(t["fn"] for t in self.tiles if t["src"] == source)


class TestSyncPointings(unittest.TestCase):
    def setUp(self):
        self.db = FakeTeglonDB()
        self.tm = {"completed": [], "planned": []}
        self.tm_calls = []
        self.marked = []

        def tm_get(endpoint, path, params):
            self.tm_calls.append((path, params["status"]))
            return self.tm[params["status"]]

        loader = types.ModuleType("web.src.ingestion.load_observed_tiles")
        loader.load_tables = self.db.load_tables
        loader.tile_table = list
        for p in (mock.patch.object(g, "teglon_detectors_by_tm_id", self.db.detectors_by_tm_id),
                  mock.patch.object(g, "teglon_band_names", lambda: {"SDSS r", "SDSS g", "UKIRT J"}),
                  mock.patch.object(g, "latest_map", lambda gw_id: (9, "bayestar.fits.gz")),
                  mock.patch.object(g, "loaded_field_names", self.db.loaded_field_names),
                  mock.patch.object(g, "delete_cancelled_planned", self.db.delete_cancelled_planned),
                  mock.patch.object(g, "delete_superseded_planned", self.db.delete_superseded_planned),
                  mock.patch.object(g, "tm_get", tm_get),
                  mock.patch.object(g, "treasuremap_settings", lambda: ("tok", "https://tm.example/api/v1")),
                  mock.patch.object(g, "mark_pointings_changed", self.marked.append),
                  mock.patch.dict(sys.modules, {"web.src.ingestion.load_observed_tiles": loader})):
            p.start()
            self.addCleanup(p.stop)

    def sync(self, status="completed"):
        self.marked.clear()
        return g.sync_pointings(["S250206dm"], status=status)

    def test_one_query_and_one_load_for_all_detectors(self):
        self.tm["completed"] = [pointing(1, 47), pointing(2, 47, "g"), pointing(3, 94, "J"), pointing(4, 11),
                                pointing(5, 11, "w"),  # band Teglon doesn't know -> not loaded
                                pointing(6, 999),      # TM instrument with no Teglon detector
                                pointing(7, 13)]       # Swift/XRT, always skipped
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.tm_calls, [("pointings", "completed")])
        self.assertEqual(self.db.loads, [{"ZTF": 2, "WINTER": 1, "Sinistro": 1}])
        self.assertEqual(self.marked, ["S250206dm"])

    def test_detectors_sharing_a_name_load_separately(self):
        self.tm["completed"] = [pointing(1, 102), pointing(2, 103), pointing(3, 103)]
        self.sync()
        self.assertEqual(self.db.load_keys, [[4, 5]])  # by Detector.id, not merged/overwritten by Name
        self.assertEqual(sorted((t["det"], t["fn"]) for t in self.db.tiles), [(4, "TM_1"), (5, "TM_2"), (5, "TM_3")])

    def test_unloadable_pointings_are_explained(self):
        self.tm["completed"] = [pointing(1, 102, band="w"), pointing(2, 102, unit="flux_erg"), pointing(3, 102)]
        with self.assertLogs(g.logger, "INFO") as logs:
            self.sync()
        text = "\n".join(logs.output)
        self.assertIn("MASTER (TM 102): 2 pointing(s) can't be loaded: 1 band w, 1 depth 21.0 flux_erg in band SDSS r", text)
        self.assertEqual(self.db.loads, [{"MASTER": 1}])

    def test_rerun_loads_nothing(self):
        self.tm["completed"] = [pointing(1, 47), pointing(5, 11, "w")]
        self.sync()
        self.db.loads.clear()
        self.assertEqual((self.sync(), self.db.loads, self.marked), (0, [], []))

    def test_planned_tagged_and_cancelled_plans_removed(self):
        self.tm["planned"] = [pointing(10, 47), pointing(11, 94, "J")]
        self.sync("planned")
        self.assertEqual(self.db.fns(g.TM_SOURCE_PLANNED), ["TM_10", "TM_11"])
        self.assertEqual(self.db.fns(g.TM_SOURCE), [])

        self.db.loads.clear()
        self.sync("planned")   # same plans: nothing reloaded, nothing marked changed
        self.assertEqual((self.db.loads, self.marked), ([], []))

        self.tm["planned"] = [pointing(11, 94, "J")]  # TM_10 cancelled
        self.sync("planned")
        self.assertEqual(self.db.fns(g.TM_SOURCE_PLANNED), ["TM_11"])
        self.assertEqual(self.marked, ["S250206dm"])

    def test_completed_supersedes_planned(self):
        self.tm["planned"] = [pointing(11, 94, "J"), pointing(12, 47)]
        self.sync("planned")
        self.tm["completed"] = [pointing(11, 94, "J")]
        self.sync()
        self.assertEqual(self.db.fns(g.TM_SOURCE), ["TM_11"])
        self.assertEqual(self.db.fns(g.TM_SOURCE_PLANNED), ["TM_12"])
        self.assertEqual(self.marked, ["S250206dm"])

    def test_tm_failure_counts_as_failure(self):
        with mock.patch.object(g, "tm_get", side_effect=RuntimeError("Treasure Map `pointings` request failed")):
            self.assertEqual(self.sync(), 1)
        self.assertEqual(self.marked, [])

    def test_db_errors_are_raised(self):
        with mock.patch.object(g, "query_db", side_effect=RuntimeError("MySQL server has gone away")):
            with self.assertRaisesRegex(RuntimeError, "gone away"):
                g.events_to_process(None, 30)


# --- GetTreasureMapData -----------------------------------------------------------------------------
class TestGetTreasureMapData(unittest.TestCase):
    def test_latest_alert_per_event(self):
        alerts = [{"graceid": "S1", "timesent": "2025-01-01T00:00:00", "alert_type": "Preliminary"},
                  {"graceid": "S1", "timesent": "2025-01-01T01:00:00", "alert_type": "Initial"},
                  {"graceid": "S2", "timesent": "2025-01-02T00:00:00", "alert_type": "Preliminary"},
                  {"timesent": "2025-01-03T00:00:00"}]  # no graceid -> ignored
        with mock.patch.object(gtm, "tm_get", return_value=alerts):
            latest = gtm.latest_alerts("https://tm.example", "tok")
        self.assertEqual(sorted(latest), ["S1", "S2"])
        self.assertEqual(latest["S1"]["alert_type"], "Initial")

    def test_alert_role_filter(self):
        for role, expected in (("observation", "observation"), ("test", "test"), ("all", None)):
            with mock.patch.object(gtm, "tm_get", return_value=[]) as tm_get:
                gtm.latest_alerts("https://tm.example", "tok", lookback_days=1, role=role)
            params = tm_get.call_args[0][2]
            self.assertEqual(params.get("role"), expected)
            self.assertEqual(params["far"], "Significant")
        with mock.patch.object(gtm, "tm_get", return_value=[]) as tm_get:  # an explicit id: any role
            gtm.latest_alerts("https://tm.example", "tok", gw_id="MS250101a", role="observation")
        self.assertEqual(tm_get.call_args[0][2], {"api_token": "tok", "graceid": "MS250101a"})

    def run_cron(self, alerts, events, planned_already=(), sync=None):
        """gtm.run() with fakes; returns (rc, calls). `events` are the recent events in Teglon after ingestion."""
        calls = []

        def fake_run(script, argv):
            calls.append((argv[0], argv[1]))
            os.makedirs(os.path.join(tmp, argv[1]), exist_ok=True)
            return 0

        def fake_sync(grace_ids, lookback_days):
            calls.append(("sync",))
            return 0

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(gtm, "event_path", lambda gw_id, *parts: os.path.join(tmp, gw_id, *parts)), \
                mock.patch.object(gtm, "needs_plan", lambda gw_id: gw_id not in planned_already), \
                mock.patch.object(gtm, "treasuremap_settings", return_value=("tok", "https://tm.example")), \
                mock.patch.object(gtm, "latest_alerts", return_value=alerts), \
                mock.patch.object(gtm, "events_to_process",
                                  lambda ids, days: [e for e in events if e != "S2NEW"] if days == 0 else events), \
                mock.patch.object(gtm, "latest_map", return_value=(9, "bayestar.fits.gz")), \
                mock.patch.object(gtm, "sync_pointings", side_effect=sync or fake_sync), \
                mock.patch.object(gtm, "_run_script", side_effect=fake_run):
            return gtm.run(), calls

    def test_cron_order_events_then_pointings_then_plan(self):
        alerts = {"S2NEW": {"skymap_fits_url": "https://gracedb/files/bayestar.fits.gz,1"},
                  "S1OLD": {}, "S3RET": {"alert_type": "Retraction"}}
        rc, calls = self.run_cron(alerts, ["S1OLD", "S2NEW", "S4DONE"], planned_already={"S4DONE"})
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [
            ("load-map", "S2NEW"),                         # 1. new event only (old skipped, retraction skipped)
            ("sync",),                                     # 2. pointings
            ("extract", "S1OLD"), ("plot", "S1OLD"),       # 3. events not planned since their pointings changed
            ("extract", "S2NEW"), ("plot", "S2NEW"),
        ])

    def test_failed_sync_still_plans(self):
        rc, calls = self.run_cron({}, ["S1OLD"], sync=RuntimeError("MySQL server has gone away"))
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [("extract", "S1OLD"), ("plot", "S1OLD")])

    def test_needs_plan(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(gtm, "event_path", lambda gw_id, *parts: os.path.join(tmp, *parts)):
            marker = os.path.join(tmp, "planned_at")
            with mock.patch.object(gtm, "pointings_changed_at", return_value=None):
                self.assertTrue(gtm.needs_plan("S1"))             # never planned
                open(marker, "w").close()
                self.assertFalse(gtm.needs_plan("S1"))
            with mock.patch.object(gtm, "pointings_changed_at", return_value=os.path.getmtime(marker) + 1):
                self.assertTrue(gtm.needs_plan("S1"))             # pointings changed after the plan

    def test_load_map_gets_filename_not_url_option(self):
        argvs = []
        with mock.patch.object(gtm, "_run_script", side_effect=lambda script, a: argvs.append(a) or 0), \
                mock.patch.object(gtm, "latest_map", return_value=(9, "bayestar.fits.gz,1")):
            self.assertTrue(gtm.ingest_event("S1", {"skymap_fits_url": "https://g/files/bayestar.fits.gz,1"}))
            self.assertTrue(gtm.ingest_event("S2", {"skymap_fits_url": "Invalid.Sky.Map.URL"}))
        self.assertEqual(argvs, [["load-map", "S1", "--no-clobber", "--healpix-file", "bayestar.fits.gz,1"],
                                 ["load-map", "S2", "--no-clobber"]])


# --- teglon_cli wiring ------------------------------------------------------------------------------
class TestPointingCLI(unittest.TestCase):
    def setUp(self):
        self.parser = tc.build_parser()

    def test_extract_exclusion_is_opt_in(self):
        a = self.parser.parse_args(["extract", "S1"])
        self.assertFalse(a.exclude_observed)
        self.assertFalse(a.exclude_planned)
        self.assertTrue(self.parser.parse_args(["extract", "S1", "--exclude-observed"]).exclude_observed)
        self.assertTrue(self.parser.parse_args(["extract", "S1", "--exclude-planned"]).exclude_planned)

    def test_sync_pointings_command(self):
        a = self.parser.parse_args(["sync-pointings", "S1", "S2", "--status", "planned"])
        self.assertEqual((a.gw_ids, a.status, a.lookback_days), (["S1", "S2"], "planned", 30))
        with mock.patch.dict(sys.modules, {"web.src.utilities.get_TM_pointings": g}), \
                mock.patch.object(g, "sync_pointings", return_value=0) as sync:
            self.assertEqual(tc.cmd_sync_pointings(a), 0)
            sync.assert_called_once_with(["S1", "S2"], 30, "planned")

            a = self.parser.parse_args(["sync-pointings", "--lookback-days", "0"])
            tc.cmd_sync_pointings(a)
            sync.assert_called_with(None, 0, "completed")  # no ids -> every event in the DB

    def test_add_telescope_grid_decision(self):
        # (galaxy_targeted column, --no-grid) -> whether a grid is built
        for targeted, extra, builds in ((1, [], False), (0, [], True), (None, [], True), (None, ["--no-grid"], False)):
            dh = types.ModuleType("web.src.utilities.Database_Helpers")
            dh.query_db = lambda q, **k: [[(0,)]] if "COUNT(*)" in q[0] else \
                [[("D000001",)]] if "MIN(FieldName)" in q[0] else [[(5, "D", targeted)]]
            teglon = mock.Mock()
            with mock.patch.dict(sys.modules, {"web.src.utilities.Database_Helpers": dh}), \
                    mock.patch.object(tc, "_teglon", return_value=teglon), mock.patch.object(tc, "_banner"):
                a = self.parser.parse_args(["add-telescope", "--tm-detector-id", "47"] + extra)
                self.assertEqual(tc.cmd_add_telescope(a), 0)
            self.assertEqual(teglon.add_static_grid.called, builds, (targeted, extra))

    def test_add_telescope_rejects_prefix_ending_in_a_digit(self):
        dh = types.ModuleType("web.src.utilities.Database_Helpers")
        dh.query_db = lambda q, **k: [[(0,)]] if "COUNT(*)" in q[0] else \
            [[("D000001",)]] if "MIN(FieldName)" in q[0] else [[(5, "D", 0)]]
        teglon = mock.Mock()
        with mock.patch.dict(sys.modules, {"web.src.utilities.Database_Helpers": dh}), \
                mock.patch.object(tc, "_teglon", return_value=teglon), mock.patch.object(tc, "_banner"):
            a = self.parser.parse_args(["add-telescope", "--tm-detector-id", "47", "--prefix", "L2"])
            self.assertEqual(tc.cmd_add_telescope(a), 1)
        teglon.add_static_grid.assert_not_called()

    def test_list_telescopes_output(self):
        # The last column is GALAXY_TARGETED_SQL: NULL when the detector's Area is NULL.
        rows = [[(1, "SWOPE", None, -90.0, 30.0, 2061, 0), (12, "ZTF", 47, -30.0, 90.0, 0, 0),
                 (10, "DLT40", 10, -90.0, 90.0, 0, 1), (11, "NOAREA", 11, -90.0, 90.0, 0, None)]]
        dh = types.ModuleType("web.src.utilities.Database_Helpers")
        dh.query_db = lambda *a, **k: rows
        with mock.patch.dict(sys.modules, {"web.src.utilities.Database_Helpers": dh}):
            out = io.StringIO()
            with redirect_stdout(out):
                tc.cmd_list_telescopes(self.parser.parse_args(["list-telescopes"]))
            lines = out.getvalue().splitlines()
            self.assertIn("re-run add-telescope --tm-detector-id 47", lines[2])
            self.assertNotIn("re-run", lines[1])  # no TM id -> no add-telescope hint
            self.assertIn("(galaxy-targeted)", lines[3])  # too small for a grid -> no hint either
            self.assertIn("re-run add-telescope --tm-detector-id 11", lines[4])  # unknown area -> not galaxy-targeted

            out = io.StringIO()
            with redirect_stdout(out):
                tc.cmd_list_telescopes(self.parser.parse_args(["list-telescopes", "--json"]))
            data = json.loads(out.getvalue())
            self.assertEqual(data["detectors"][1], {"id": 12, "name": "ZTF", "tm_id": 47, "min_dec": -30.0,
                                                    "max_dec": 90.0, "static_tiles": 0, "galaxy_targeted": False})


if __name__ == "__main__":
    unittest.main()
