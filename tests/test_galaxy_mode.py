"""Instruments too small to tile the sky get galaxy-targeted suggestions instead of a tile grid."""
import importlib.util
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

from tests.test_tm_pipeline import _import_without_db

tm_tiling = _import_without_db("web.src.services.tm_tiling")


class TestEnsureTelescope(unittest.TestCase):
    def setUp(self):
        self.detector = None            # what detector_for_instrument returns
        self.added = 0
        self.add_result = (9, "SMALL", False)
        self.tm_get = mock.Mock(return_value=[{"instrument_type": "photometric"}])

        def parse_args(argv):
            def func(args):
                self.added += 1
                self.detector = self.add_result
                return 0
            return types.SimpleNamespace(func=func)

        cli_module = types.ModuleType("web.src.services.teglon_cli")
        cli_module.build_parser = lambda: types.SimpleNamespace(parse_args=parse_args)
        for patch in (
            mock.patch.dict(sys.modules, {"web.src.services.teglon_cli": cli_module}),
            mock.patch.object(tm_tiling, "detector_for_instrument", lambda i: self.detector),
            mock.patch.object(tm_tiling, "treasuremap_settings", lambda: ("token", "endpoint")),
            mock.patch.object(tm_tiling, "tm_get", self.tm_get),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_gridded_instrument_needs_no_lookup(self):
        self.detector = (9, "BIG", True)
        self.assertEqual(tm_tiling.ensure_telescope(10), (9, "BIG", True))
        self.tm_get.assert_not_called()

    def test_known_galaxy_targeted_instrument(self):
        self.detector = (9, "SMALL", False)
        self.assertEqual(tm_tiling.ensure_telescope(10), (9, "SMALL", False))
        self.assertEqual(self.added, 0)

    def test_galaxy_targeted_spectrograph_is_refused(self):
        self.detector = (9, "SMALL", False)
        self.tm_get.return_value = [{"instrument_type": "spectroscopic"}]
        with self.assertRaisesRegex(RuntimeError, "photometric"):
            tm_tiling.ensure_telescope(10)

    def test_new_instrument_is_added_once(self):
        self.assertEqual(tm_tiling.ensure_telescope(10), (9, "SMALL", False))
        self.assertEqual(self.added, 1)

    def test_instrument_that_is_neither_gridded_nor_small_fails(self):
        self.add_result = None   # a large instrument whose grid build failed
        with self.assertRaisesRegex(RuntimeError, "failed"):
            tm_tiling.ensure_telescope(10)


class TestDetectorForInstrument(unittest.TestCase):
    def test_rule_and_row(self):
        seen = []

        def query_db(queries, **kw):
            seen.append(queries[0])
            return [[(9, "SMALL", 0)]]
        with mock.patch.object(tm_tiling, "query_db", query_db):
            self.assertEqual(tm_tiling.detector_for_instrument(10), (9, "SMALL", False))
        self.assertIn(tm_tiling.GALAXY_TARGETED_SQL, seen[0])
        self.assertIn("d.TM_id = 10", seen[0])


HAS_TEGLON_DEPS = all(importlib.util.find_spec(m) is not None for m in ("healpy", "psutil", "billiard", "astroplan"))
teglon = _import_without_db("web.src.services.teglon") if HAS_TEGLON_DEPS else None


@unittest.skipUnless(HAS_TEGLON_DEPS, "teglon.py's dependencies not installed (run inside the Teglon Docker image)")
class TestExtractTiles(unittest.TestCase):
    """extract_tiles against a fake database: which query each detector gets, and what its table records."""

    def setUp(self):
        from astropy.io import fits
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.event_dir = os.path.join(self.tmp.name, "S1")
        os.makedirs(self.event_dir)
        fits.HDUList([fits.PrimaryHDU(), fits.BinTableHDU.from_columns(
            [fits.Column(name="PROB", format="D", array=[0.0])])]).writeto(os.path.join(self.event_dir, "map.fits"))
        # name -> galaxy_targeted
        self.detectors = {"BIG": False, "NICKEL": True, "SMALL": True}
        self.gridded = ["BIG"]
        self.galaxy_tm = ["SMALL"]

    def query_db(self, queries, params_list=None, **kw):
        q = queries[0]
        if "FROM HealpixMap WHERE GWID" in q:
            return [[(7,)]]
        if "FROM Band" in q:
            return [[(1, params_list[0][0], 2.0)]]
        if "FROM Detector d WHERE d.Name" in q:
            name = params_list[0][0]
            return [[(1, name, 0, 0, 0, 0.01, -90.0, 90.0, "POLYGON(())", int(self.detectors[name]))]]
        if "HealpixPixel_Galaxy_Weight" in q:
            return [[(1, "NGC 1", 10.0, -20.0, 0.3, 0.01, 0.02, 40.0, 12.0, 10.0)]]
        if "running_tile_prob" in q:
            return [[(1, "T0001", 10.0, -20.0, 0.2, 0.01, 0.02, 300.0, 0.2)]]
        if "d.TM_id IS NULL, d.id" in q:
            return [[(n,) for n in self.gridded]]
        if "d.TM_id IS NOT NULL AND" in q:
            return [[(n,) for n in self.galaxy_tm]]
        return [[(0, 0.0, 0.0)]]   # observed-pixel summary and map totals

    def extract(self, **kw):
        with mock.patch.object(teglon, "query_db", self.query_db):
            return teglon.Teglon().extract_tiles(gw_id="S1", healpix_dir=self.event_dir, healpix_file="map.fits",
                                                 exclude_observed=False, **kw)

    def table(self, name):
        from astropy.table import Table
        return Table.read(os.path.join(self.event_dir, "S1_%s_4D_0.9_map.fits.txt" % name), format="ascii.ecsv")

    def test_single_detector_modes(self):
        self.extract(tele="SMALL")
        small = self.table("SMALL")
        self.assertEqual(small.meta["comments"]["TARGETS"], "galaxies")
        self.assertEqual(list(small["Field_Name"]), ["NGC 1"])
        self.extract(tele="BIG")
        big = self.table("BIG")
        self.assertEqual(big.meta["comments"]["TARGETS"], "tiles")
        self.assertEqual(list(big["Field_Name"]), ["T0001"])

    def test_all_detectors_refresh_only_requested_galaxy_tables(self):
        self.extract(tele="a")
        self.assertEqual(sorted(f for f in os.listdir(self.event_dir) if f.endswith(".txt")),
                         ["S1_BIG_4D_0.9_map.fits.txt", "S1_NICKEL_4D_0.9_map.fits.txt"])
        # The API's first request for SMALL was a planned run, so only its planned-excluding table exists.
        open(os.path.join(self.event_dir, "S1_SMALL_4D_0.9_map.fits_exclplanned.txt"), "w").close()
        self.extract(tele="a")
        self.assertEqual(self.table("SMALL").meta["comments"]["TARGETS"], "galaxies")


class TestTargetsInJson(unittest.TestCase):
    def test_targets_from_file_settings(self):
        from astropy.table import Table
        from web.src.output import tiles_json

        with tempfile.TemporaryDirectory() as tmp:
            for targets, expected in (({"TARGETS": "galaxies"}, "galaxies"), ({}, "tiles")):
                table = Table(names=["Field_Name", "RA", "Dec", "Prob", "Percentile", "EBV", "A_lambda", "Lum_Dist"],
                              rows=[["NGC 1", 1.0, 2.0, 0.1, 0.1, 0.0, 0.0, 40.0]])
                table.meta["comments"] = {"TELESCOPE": "SMALL", **targets}
                path = os.path.join(tmp, "t.txt")
                table.write(path, format="ascii.ecsv", overwrite=True)
                self.assertEqual(tiles_json.tile_file_to_json(path)["targets"], expected)


if __name__ == "__main__":
    unittest.main()
