"""Which detectors are tiled and which are galaxy-targeted. No imports, so the CLI can use it without the DB stack."""

# Below this field of view (sq deg) a whole-sky tile grid is over ~200,000 tiles, more than the API's memory can
# build, so the instrument gets galaxy-targeted suggestions instead, as small-field telescopes observe anyway.
GALAXY_MODE_MAX_AREA = 0.2
# SQL over `Detector d`. A detector with a grid is tiled; a small one without is galaxy-targeted.
GRIDDED_SQL = "EXISTS (SELECT 1 FROM StaticTile st WHERE st.Detector_id = d.id)"
GALAXY_TARGETED_SQL = "(d.Area < %s AND NOT %s)" % (GALAXY_MODE_MAX_AREA, GRIDDED_SQL)
