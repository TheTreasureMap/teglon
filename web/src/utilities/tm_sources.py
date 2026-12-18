# ObservedTile.Source tags for Treasure Map pointings. Planned pointings are tagged separately so they can be
# excluded at extract time and replaced without touching completed observations. No imports, so core modules can
# use these without loading the Treasure Map client.
TM_SOURCE = "TreasureMap"
TM_SOURCE_PLANNED = "TreasureMap-planned"

# SQL over `ObservedTile ot`: every observed tile except other groups' planned pointings.
NOT_PLANNED_SQL = "(ot.Source IS NULL OR ot.Source <> '%s')" % TM_SOURCE_PLANNED
