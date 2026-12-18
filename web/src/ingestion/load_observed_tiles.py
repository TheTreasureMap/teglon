import os
import sys
import csv
import time
import pickle
import tempfile

import numpy as np
from astropy import units as u
import astropy.coordinates as coord
import healpy as hp
import pprint
from astropy.table import Table
from astropy.io import ascii

from web.src.objects.Detector import *
from web.src.objects.Tile import *
from web.src.objects.Pixel_Element import *
from web.src.utilities.Database_Helpers import *
from web.src.utilities.tm_sources import TM_SOURCE, TM_SOURCE_PLANNED


isDEBUG = False

# Columns the tile-loading loop expects; NaN is used for anything TM doesn't provide.
TILE_COLUMNS = ["source", "field_name", "ra", "dec", "filter", "mjd", "exp_time", "mag_lim", "position_angle",
                "x0", "x0_err", "a", "a_err", "n", "n_err"]

UTILITIES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "utilities")


def tile_table(rows):
    return Table(rows=rows, names=TILE_COLUMNS) if rows else Table(names=TILE_COLUMNS)


# ----------------------------------------------------------------------------------------------------------------
# Loading
# ----------------------------------------------------------------------------------------------------------------
def _nan_to_none(val):
    try:
        val = float(val)
    except (TypeError, ValueError):
        return None
    return None if np.isnan(val) else val


def load_tables(gw_id, healpix_file, tile_dir, tables_by_detector):
    """Load tile tables for one or more detectors against the map (gw_id, healpix_file).
    Keys are Detector.Name, or Detector.id (int) to pick one of several detectors sharing a Name.

    The pickles, map pixels and band lookup are loaded once and shared by every detector.
    Returns (rc, {detector_name: number of tiles inserted})."""

    pickle_output_dir = "%s/pickles/" % UTILITIES_DIR
    inserted = {}

    tables_by_detector = {d: t for d, t in tables_by_detector.items() if len(t) > 0}
    if len(tables_by_detector) == 0:
        print("No tiles to load.")
        return 0, inserted

    print("\tLoading NSIDE 128 pixels...")
    with open(pickle_output_dir + 'N128_dict.pkl', 'rb') as handle:
        N128_dict = pickle.load(handle)

    print("\tLoading existing mwe...")
    if not os.path.exists(pickle_output_dir + "ebv.pkl"):
        print("`%sebv.pkl` does not exist; run `teglon bootstrap` first. Exiting..." % pickle_output_dir)
        return 1, inserted
    with open(pickle_output_dir + "ebv.pkl", 'rb') as handle:
        ebv = pickle.load(handle)

    # Get Map ID
    healpix_map_select = "SELECT id, RescaledNSIDE FROM HealpixMap WHERE GWID = %s and Filename = %s"
    healpix_map_query = query_db([healpix_map_select], params_list=[(gw_id, healpix_file)])[0]
    if len(healpix_map_query) == 0:
        print("Map (%s, %s) is not loaded in Teglon. Exiting..." % (gw_id, healpix_file))
        return 1, inserted
    healpix_map_id = int(healpix_map_query[0][0])
    healpix_map_nside = int(healpix_map_query[0][1])

    print("Get map pixel")
    map_pixel_select = "SELECT id, HealpixMap_id, Pixel_Index, Prob, Distmu, Distsigma, Distnorm, Mean, Stddev, Norm, N128_SkyPixel_id FROM HealpixPixel WHERE HealpixMap_id = %s;"
    map_pixels = query_db([map_pixel_select % healpix_map_id])[0]
    print("Retrieved %s map pixels..." % len(map_pixels))

    # Initialize map pix dict for later access
    map_pixel_dict = {}
    for p in map_pixels:
        map_pixel_dict[int(p[2])] = p

    filter_select = '''
        SELECT `Name`, id FROM Band;
    '''
    filter_result = query_db([filter_select])[0]
    filter_lookup = {br[0]: int(br[1]) for br in filter_result}

    os.makedirs(tile_dir, exist_ok=True)

    rc = 0
    for detector_key, input_table in tables_by_detector.items():
        # One detector failing shouldn't stop the others from loading.
        try:
            detector_rc, n = _load_detector_table(detector_key, input_table, tile_dir, healpix_map_id,
                                                  healpix_map_nside, map_pixel_dict, filter_lookup, N128_dict, ebv)
        except Exception as e:
            print("Loading tiles for detector `%s` failed: %s: %s" % (detector_key, type(e).__name__, e))
            detector_rc, n = 1, 0
        inserted[detector_key] = n
        rc = rc or detector_rc
    return rc, inserted


def _load_detector_table(input_detector_name, input_table, tile_dir, healpix_map_id, healpix_map_nside,
                         map_pixel_dict, filter_lookup, N128_dict, ebv):
    """Insert one detector's tiles + their tile-pixel relation. Returns (rc, number of tiles inserted)."""

    detector_select = "SELECT id, Name, Deg_width, Deg_height, Deg_radius, Area, MinDec, MaxDec, ST_AsText(Poly) FROM Detector WHERE "

    duplicate_tile_data = []
    unknown_filter_data = []
    obs_tile_insert_data = {}

    if isinstance(input_detector_name, int):  # Detector.id (several TM instruments can share a Name)
        detector_query = query_db([detector_select + "id = %s"], params_list=[(input_detector_name,)])[0]
    else:
        detector_query = query_db([detector_select + "Name = %s"], params_list=[(input_detector_name,)])[0]
    if len(detector_query) == 0:
        print("Detector `%s` not found in Teglon's Detector table. Skipping..." % input_detector_name)
        return 1, 0
    detector_result = detector_query[0]

    detector_name = detector_result[1]
    detector_poly = Detector.get_detector_vertices_from_teglon_db(detector_result[8])
    detector = Detector(detector_name, detector_poly, detector_id=int(detector_result[0]))

    print("Processing %s tiles for %s" % (len(input_table), detector.name))

    # Sanity checks:
    #   0. Check for duplication: What defines the tile being the same:
    #       (Detector_id, MJD, Filter, N128_SkyPixel_id, HealpixMap_id)
    #       While exp time, mag lim, etc might be different, there's no legitimate way for the same detector to
    #       take > 1 "r-band" image at the exact same.
    #       Treasure Map rows are keyed by TM pointing id (FieldName `TM_<id>`) per Source instead: dithers share
    #       MJD and N128 pixel.
    #   1. Check for duplication within the db. This preempts duplication within the payload.
    #   2. Check for duplication within the payload.
    #   3. Only upload tile-pixel relations for uploaded tiles (vs all tiles in the db)

    select_existing = '''
        SELECT
            COUNT(*)
        FROM ObservedTile
        WHERE
            Detector_id = %s AND
            MJD = %s AND
            Band_Id = %s AND
            N128_SkyPixel_id = %s AND
            HealpixMap_id = %s
    '''
    select_existing_tm = '''
        SELECT
            COUNT(*)
        FROM ObservedTile
        WHERE
            Detector_id = %s AND
            Source = %s AND
            FieldName = %s AND
            HealpixMap_id = %s
    '''

    for row in input_table:

        source = str(row['source'])
        field_name = str(row['field_name'])
        ra = float(row['ra'])
        dec = float(row['dec'])

        n128_pix_index = hp.ang2pix(128, ra, dec, lonlat=True)
        tile_ebv = float(ebv[n128_pix_index])
        n128_id = N128_dict[n128_pix_index]

        filter_name = str(row['filter'])
        if filter_name not in filter_lookup:
            print("\tUnknown filter `%s` for %s; skipping." % (filter_name, field_name))
            unknown_filter_data.append((field_name, filter_name))
            continue
        filter_id = filter_lookup[filter_name]

        mjd = float(row['mjd'])
        mag_lim = float(row['mag_lim'])
        position_angle = float(row['position_angle'])

        # 1. db check
        error_msg = "\tDuplicate Tile! (Detector: %s, MJD: %s, Filter_id: %s, N128_id: %s, HealpixMap_id: %s)" % \
                    (detector.id, mjd, filter_id, n128_id, healpix_map_id) + \
                    "\nSkipping! ***********\n"
        if source in (TM_SOURCE, TM_SOURCE_PLANNED):
            unique_key = (detector.id, source, field_name, healpix_map_id)
            already_exists = query_db([select_existing_tm], params_list=[unique_key])[0]
        else:
            unique_key = (detector.id, mjd, filter_id, n128_id, healpix_map_id)
            already_exists = query_db([select_existing], params_list=[unique_key])[0]
        if len(already_exists) > 0 and already_exists[0][0] >= 1:
            print("\n *********** Duplicated in DB: *********** ")
            print(error_msg)
            duplicate_tile_data.append(unique_key)
            continue

        # 2. payload check
        if unique_key not in obs_tile_insert_data:
            obs_tile_insert_data[unique_key] = None
        else:
            print("\n*********** Duplicate in Payload: *********** ")
            print(error_msg)
            duplicate_tile_data.append(unique_key)
            continue

        t = Tile(ra, dec, detector, int(healpix_map_nside), position_angle_deg=position_angle)

        obs_tile_insert_data[unique_key] = (
            source,
            detector.id,
            field_name,
            ra,
            dec,
            "POINT(%s %s)" % (dec, ra - 180.0),  # Dec, RA order due to MySQL convention for lat/lon
            t.query_polygon_string,
            tile_ebv,
            n128_id,
            filter_id,
            mjd,
            _nan_to_none(row['exp_time']),
            mag_lim,
            healpix_map_id,
            position_angle,
            _nan_to_none(row['x0']),
            _nan_to_none(row['x0_err']),
            _nan_to_none(row['a']),
            _nan_to_none(row['a_err']),
            _nan_to_none(row['n']),
            _nan_to_none(row['n_err'])
        )

    if len(unknown_filter_data) > 0:
        print("Tiles skipped due to unknown filters:")
        pprint.pprint(unknown_filter_data)

    # Convert dictionary to list for db insert
    insert_observed_tile_list = [value for key, value in obs_tile_insert_data.items()]

    # 3. Only link tiles just inserted.
    if len(insert_observed_tile_list) <= 0:
        print("No tiles inserted for %s!" % detector.name)
        print("Duplicates removed from input:")
        pprint.pprint(duplicate_tile_data)
        return 0, 0

    insert_observed_tile = '''
        INSERT INTO
            ObservedTile (Source, Detector_id, FieldName, RA, _Dec, Coord, Poly, EBV, N128_SkyPixel_id, Band_id,
            MJD, Exp_Time, Mag_Lim, HealpixMap_id, PositionAngle, x0, x0_err, a, a_err, n, n_err)
        VALUES (%s, %s, %s, %s, %s, ST_PointFromText(%s, 4326), ST_GEOMFROMTEXT(%s, 4326), %s, %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s, %s, %s, %s)
    '''

    # The new ids are read back by key, not as "the last N rows": the cron and the API can load at the same time.
    max_id_before = query_db(["SELECT COALESCE(MAX(id), 0) FROM ObservedTile;"], raise_on_error=True)[0][0][0]
    print("Inserting %s tiles..." % len(insert_observed_tile_list))
    batch_insert(insert_observed_tile, insert_observed_tile_list)
    print("Done...")

    sources = sorted({row[0] for row in insert_observed_tile_list})
    inserted_ids = query_db(["SELECT id FROM ObservedTile WHERE id > %%s AND HealpixMap_id = %%s AND Detector_id = %%s "
                             "AND Source IN (%s) ORDER BY id;" % ",".join(["%s"] * len(sources))],
                            params_list=[(max_id_before, healpix_map_id, detector.id, *sources)],
                            raise_on_error=True)[0]
    # generate id list
    id_list = ",".join([str(id[0]) for id in inserted_ids])

    # Link the new tiles to the map's pixels. If that fails, remove the tiles again: a later sync would
    # otherwise treat them as loaded and never build their links (so extract couldn't exclude them).
    linked = False
    try:
        linked = _link_tiles_to_map_pixels(detector, id_list, tile_dir, healpix_map_id, healpix_map_nside,
                                           map_pixel_dict)
    finally:
        if not linked:
            print("Removing the %s tiles just inserted for %s ..." % (len(inserted_ids), detector.name))
            delete_rows("DELETE FROM ObservedTile_HealpixPixel WHERE ObservedTile_id IN (%s)", inserted_ids,
                        raise_on_error=True)
            delete_rows("DELETE FROM ObservedTile WHERE id IN (%s)", inserted_ids, raise_on_error=True)
    if not linked:
        return 1, 0

    print("Duplicates removed from input:")
    pprint.pprint(duplicate_tile_data)
    return 0, len(insert_observed_tile_list)


def _link_tiles_to_map_pixels(detector, id_list, tile_dir, healpix_map_id, healpix_map_nside, map_pixel_dict):
    """Build ObservedTile_HealpixPixel rows for the tiles in `id_list`. Returns True on success."""
    print("Tiles inserted: Building observed tile-healpix map pixel relation...")

    obs_tile_select = '''
        SELECT `Source`, id, Detector_id, FieldName, RA, _Dec, Coord, Poly, EBV, N128_SkyPixel_id, Band_id, MJD, Exp_Time, Mag_Lim, HealpixMap_id, PositionAngle
        FROM ObservedTile
        WHERE id IN (%s)
    '''

    # Obtain the tile with id's so they can be used in later INSERTs
    tile_pixel_data = []
    obs_tiles_for_detector = query_db([obs_tile_select % id_list])[0]
    for otfd in obs_tiles_for_detector:

        ot_id = int(otfd[1])
        ra = float(otfd[4])
        dec = float(otfd[5])
        pa = float(otfd[15])

        t = Tile(ra, dec, detector, healpix_map_nside, position_angle_deg=pa)
        t.id = ot_id

        for p in t.enclosed_pixel_indices:
            # In search mode load_map only stores the ~90% credible region, so a pointing can cover pixels
            # the map doesn't have; those carry no probability to exclude (same as load_map's tile links).
            if p in map_pixel_dict:
                tile_pixel_data.append((t.id, map_pixel_dict[p][0], healpix_map_id))

    print("Length of tile_pixel_data: %s" % len(tile_pixel_data))
    if len(tile_pixel_data) == 0:
        print("None of these tiles overlap the map's stored pixels; nothing to link.")
        return True

    # Unique name: two loads into the same event directory can run at once.
    fd, tile_pixel_upload_csv = tempfile.mkstemp(dir=tile_dir, suffix="_tile_pixel_upload.csv")
    os.close(fd)

    # Create CSV
    try:
        t1 = time.time()
        print("Creating `%s`" % tile_pixel_upload_csv)
        with open(tile_pixel_upload_csv, 'w') as csvfile:
            csvwriter = csv.writer(csvfile)
            for data in tile_pixel_data:
                csvwriter.writerow(data)

        t2 = time.time()
        print("\n********* start DEBUG ***********")
        print("Tile-Pixel CSV creation execution time: %s" % (t2 - t1))
        print("********* end DEBUG ***********\n")
    except Exception as e:
        print("Error in creating Tile-Pixel CSV:\n")
        print(e)
        return False

    # clean up
    print("freeing `tile_pixel_data`...")
    del tile_pixel_data

    print("Bulk uploading `tile_pixel_data`...")
    ot_hp_upload_sql = """LOAD DATA LOCAL INFILE '%s'
                INTO TABLE ObservedTile_HealpixPixel
                FIELDS TERMINATED BY ','
                LINES TERMINATED BY '\n'
                (ObservedTile_id, HealpixPixel_id, HealpixMap_id);"""

    success = bulk_upload(ot_hp_upload_sql % tile_pixel_upload_csv)
    if not success:
        print("\nUnsuccessful bulk upload.")
        return False

    try:
        print("Removing `%s`..." % tile_pixel_upload_csv)
        os.remove(tile_pixel_upload_csv)
        print("... Done")
    except Exception as e:
        # The links are in; a leftover CSV isn't worth failing (and removing the tiles) over.
        print("Couldn't remove `%s`: %s" % (tile_pixel_upload_csv, e))
    return True


class Teglon:

    def add_options(self, parser=None, usage=None, config=None):
        import optparse
        if parser == None:
            parser = optparse.OptionParser(usage=usage, conflict_handler="resolve")

        parser.add_option('--gw_id', default="", type="str", help='LIGO superevent name, e.g. `S190425z`.')

        parser.add_option('--healpix_file', default="", type="str",
                          help='Healpix filename. Used with `gw_id` to identify unique map.')

        parser.add_option('--healpix_dir', default='./web/events/{GWID}', type="str",
                          help='Directory for where to look for the healpix file.')

        parser.add_option('--tile_dir', default="./web/events/{GWID}/observed_tiles", type="str",
                          help='Directory for where to look for observed tiles to import.')

        parser.add_option('--tile_file', default="", type="str", help='File that contains the tile observations.')

        return (parser)

    def main(self):

        is_error = False

        # Parameter checks
        if self.options.gw_id == "":
            is_error = True
            print("GWID is required.")

        if self.options.healpix_file == "":
            is_error = True
            print("Healpix file is required.")

        if self.options.tile_file == "":
            is_error = True
            print("Tile file is required.")

        if is_error:
            print("Exiting...")
            return 1

        formatted_healpix_dir = self.options.healpix_dir
        if "{GWID}" in formatted_healpix_dir:
            formatted_healpix_dir = formatted_healpix_dir.replace("{GWID}", self.options.gw_id)

        formatted_tile_dir = self.options.tile_dir
        if "{GWID}" in formatted_tile_dir:
            formatted_tile_dir = formatted_tile_dir.replace("{GWID}", self.options.gw_id)

        hpx_path = "%s/%s" % (formatted_healpix_dir, self.options.healpix_file)
        tile_path = "%s/%s" % (formatted_tile_dir, self.options.tile_file)

        # Check if the above files exist...
        if not os.path.exists(hpx_path):
            is_error = True
            print("Healpix file `%s` does not exist." % hpx_path)

        if not os.path.exists(tile_path):
            is_error = True
            print("Tile file `%s` does not exist." % tile_path)

        if is_error:
            print("Exiting...")
            return 1

        input_table = ascii.read(tile_path, delimiter=' ')
        input_detector_name = input_table.meta["comments"]["detector_name"]

        rc, _ = load_tables(self.options.gw_id, self.options.healpix_file, formatted_tile_dir,
                            {input_detector_name: input_table})
        return rc


if __name__ == "__main__":
    useagestring = """python load_observed_tiles.py [options]

python load_observed_tiles.py --gw_id <gwid> --healpix_file <filename> --tile_file <tile file>
"""

    start = time.time()

    teglon = Teglon()
    parser = teglon.add_options(usage=useagestring)
    options, args = parser.parse_args()
    teglon.options = options

    rc = teglon.main()

    end = time.time()
    duration = (end - start)
    print("\n********* start DEBUG ***********")
    print("Teglon `LoadObservedTiles` execution time: %s" % duration)
    print("********* end DEBUG ***********\n")
    sys.exit(rc or 0)
