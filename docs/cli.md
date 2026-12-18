# CLI reference

All functionality is exposed through the single `teglon` command. With Docker,
prefix any subcommand with the wrapper: `./teglon <subcommand> ...`. With the pip
install, call `teglon <subcommand> ...` directly.

Run `teglon --help` or `teglon <subcommand> --help` at any time.

## Global options & output

Place these *before* the subcommand:

| Option | Effect |
| --- | --- |
| `--version` | Print the Teglon version and exit |
| `-q`, `--quiet` | Only log warnings/errors (results still print) |
| `-v`, `--verbose` | Also log per-query debug detail |

**stdout vs stderr.** Progress and debug messages go to **stderr** (controlled by
`--quiet`/`--verbose`); machine-readable **results** (the `KEY=value` blocks and
`--json`) go to **stdout**. So a scheduler can parse stdout cleanly:

```bash
teglon -q compare S240413p --json   # stdout: one JSON line; logs silenced
```

## `teglon doctor`

Preflight checks before a run: database connectivity + content, the pickle caches,
the SFD dust maps, the GLADE catalog, and Treasure Map token validity. Exits
non-zero on a hard failure. `--json` emits the checks as JSON.

```bash
teglon doctor
# [OK  ] database            gw_db:3306/teglon
# [OK  ] database content    maps=5 galaxies=1614264 statictiles=396825
# [OK  ] dust map (SFD)      /dustmaps/sfd/SFD_dust_4096_ngp.fits
# [OK  ] Treasure Map token  79 instruments
```

## `teglon run <GWID>`

Full pipeline for one event: **load-map → extract → plot**.

| Option | Default | Description |
| --- | --- | --- |
| `--healpix-file` | `bayestar.fits.gz` | Map filename to download/use |
| `--healpix-dir` | `./web/events/{GWID}` | Event working directory |
| `--tele` | `a` | Telescope: `s`,`t`,`n`,`t80`,`nf`,`a`(ll), or an exact detector Name |
| `--extinct` | `0.5` | Max extinction (mag) |
| `--prob-type` | `4D` | `4D` (galaxy-weighted) or `2D` |
| `--cum-prob` | `0.9` | Cumulative probability to cover (0.2–0.95) |
| `--num-tiles` | `1000` | Top N tiles per telescope |
| `--analysis-mode` | off | Ingest at native resolution (no rescale) |
| `--no-clobber` | off | Fail if the map already exists instead of replacing it |
| `--no-plot` | off | Skip the plot stage |
| `--skip-swope/--skip-thacher/--skip-t80/--skip-newfirm` | off | Don't register those tiles |

```bash
teglon run S240413p --tele a --cum-prob 0.9 --num-tiles 500
```

## Individual stages

These let you re-run one step without repeating the others.

### `teglon load-map <GWID>`
Download + ingest a map (same `--skip-*`, `--analysis-mode`, `--no-clobber` flags as `run`).

**Non-superevents & the GWOSC fallback.** GraceDB's superevent API only covers O3+
superevents. When GraceDB has no match for a GW id, `load_map` automatically falls
back to the **GWOSC event API** (`https://gwosc.org/eventapi/json/event/<NAME>/`) to
get the event GPS time (and a HEALPix FITS, for catalogs that publish one).

- **Event GWOSC publishes a skymap for** (newer catalogs): everything is automatic —
  `teglon trigger <GWID>` downloads the FITS and uses the GWOSC GPS time.
- **GWTC-1 events (e.g. GW170817):** GWOSC publishes posterior samples only, not a
  HEALPix FITS. Place the FITS yourself at `web/events/<GWID>/<healpix_file>` and run
  normally — GWOSC still supplies the GPS time, so **no `--t0` is needed**:

```bash
# GW170817 bayestar map saved to web/events/GW170817/bayestar.fits.gz
teglon trigger GW170817        # GraceDB 404 -> GWOSC supplies GPS=1187008882.4
```

You can still pass `--t0 <gps>` explicitly (on `run`/`load-map`/`trigger`) to skip
all lookups for a fully-offline ingest.

### `teglon extract <GWID>`
Produce ranked tile lists from an already-ingested map. Selection options `--tele`,
`--band`, `--extinct`, `--prob-type`, `--cum-prob`, `--num-tiles` work as in `run`.
`--tele` accepts a short flag (`s`,`t`,`n`,`t80`,`nf`,`a`) **or an exact detector Name**
(e.g. a telescope you registered with `add-telescope`). An optional box filter restricts
the region: `--min-ra`, `--max-ra`, `--min-dec`, `--max-dec` (all four required together).
`--json` emits a per-telescope tile-file summary (filename + tile count) to stdout.

`--exclude-observed` leaves out map pixels already covered by ingested pointings
(`ObservedTile`, e.g. from `sync-pointings`), and `--cum-prob` then applies to the probability
still uncovered. `--exclude-planned` implies it and also leaves out pixels covered by other
groups' planned Treasure Map pointings. Each writes its own tables (`*_exclobs.txt`,
`*_exclplanned.txt`), so the plain ones are kept. `plot --tele a` uses whichever of a
detector's plain or `_exclobs` table was written last.

### `teglon trigger <GWID>`
Ingest + galaxy-reweight a skymap and export the updated 4D HEALPix map in one step —
the common per-event entry point. Options: `--no-ingest` (skip load-map; export from an
already-ingested event), `--no-clobber`, `--analysis-mode`, `--t0 <gps>` (event GPS time;
use with a pre-placed local skymap to skip the GraceDB/GWOSC lookup).

### `teglon plot <GWID>`
Render the plan. Options: `--tele`, `--band`, `--extinct`, `--tile-file`, `--num-tiles`,
`--cum-prob-outer`, `--cum-prob-inner`.

## `teglon compare <GWID>`
Save a side-by-side PDF of the original LIGO localization (2D) versus the Teglon
galaxy-reweighted map (4D), and print the 50\%/90\% credible-region areas plus how
much the localization shrank. The **2D area is read from the original FITS at full
resolution** (so it equals the published localization area); the 4D area is the
galaxy-reweighted product. `--out` overrides the PDF path; `--json` emits the area
metrics as one JSON line on stdout.

```bash
teglon compare GW170817
```

## `teglon skymap-info <FITS | GWID>`
Print the 50\%, 90\% and 99\% credible-region areas (deg²) of a HEALPix skymap,
computed **directly from the file with `healpy`**. The argument is either:

- a **FITS path** — report that one map; or
- a **GW id** — report the original *and* the Teglon-reweighted map in the event
  directory, plus the shrink factor (use `--healpix-file` if the original isn't
  `bayestar.fits.gz`).

`--json` emits JSON instead of `KEY=value`.

```bash
teglon skymap-info web/events/S240413p/bayestar.fits.gz   # single file
teglon skymap-info S240413p                               # original + reweighted + shrink
teglon skymap-info GW170817 --healpix-file MCMC_TF2_LowSpin_AllSky.fits --json
```

Use it to cross-check the credible areas against the published localisation: on the
reweighted map the result reproduces `compare`'s 4D areas exactly, and on the
original map it returns the full-resolution credible areas (e.g. GW170817 90% =
16.2 deg², matching the GWOSC `sky_area`).

## `teglon load-obs <GWID> --tile-file FILE`
Ingest community / observed tiles into the `ObservedTile` tables. `--tile-dir`
defaults to `./web/events/{GWID}/observed_tiles`.

## `teglon sync-pointings [GWID ...]`
Load Treasure Map pointings into `ObservedTile` against each event's latest map, for each
instrument with a Teglon detector (`Detector.TM_id`). Only pointings not already loaded are
added. Options: `--status completed|planned` (default `completed`; a planned sync also removes
planned pointings Treasure Map no longer lists, and a completed sync removes those since observed), `--lookback-days N` (with no GW
ids: events from the last N days, `0` = all; default 30). Reads the token from `TM_API_TOKEN`
or `[treasuremap]` in `Settings.ini`.

## `teglon tm-ingest`
The Treasure Map cron flow: load each recent significant event not yet in Teglon, sync
completed pointings, then `extract --exclude-observed` and `plot` every recent event not planned
since its pointings last changed (so a failed plan is retried on the next run). Only an event's
first skymap is loaded; later alert updates don't replace it. Options: `--gw-id` (one event), `--lookback-days` (default 30), `--role
observation|test|all` (real events, LIGO mock `MS...` events, or both; ignored with `--gw-id`).

## `teglon list-telescopes`
List registered detectors with their Treasure Map id, declination range and static-grid size,
and whether `extract` gives them galaxy-targeted output. `--json` for machine-readable output.

## `teglon efficiency <GWID>`
Model transient detection efficiency against a library of light curves.
Options: `--model-type` (`kne`, `grb`, …), `--num-cpu`, `--clobber`, `--json`
(emit a JSON summary of the output files).

## `teglon bootstrap`
Build a fresh database (dust + GLADE + optional detectors/grids). See
[Fresh DB bootstrap](bootstrap.md). Options: `--instruments-config FILE`,
`--skip-dust`, `--skip-galaxies`.

## Management commands

### `teglon setup`
One-time complete initialization: dust + GLADE upload → `initialize_teglon` → build
pickles. **Dry-run unless `--run`** (otherwise prints the plan). Options: `--run`,
`--force` (re-run stages even if their tables/pickles already exist), `--skip-glade`,
`--skip-init`, `--skip-pickles`, `--no-debug`.

### `teglon add-telescope`
Register a new telescope/detector (e.g. LSST / Vera Rubin) from its Treasure Map id and build
its static tile grid. A detector already in the database under the same name is linked to the
Treasure Map id instead. Instruments with a field of view under 0.2 sq deg get no grid: `extract`
ranks catalogue galaxies for them instead.

| Option | Default | Description |
| --- | --- | --- |
| `--tm-detector-id` | *(required)* | Treasure Map instrument id |
| `--geometry` | `polygon` | `rectangle`, `circle`, or `polygon` (use the TM footprint) |
| `--width` / `--height` | — | FOV size (deg); rectangle only |
| `--radius` | — | FOV radius (deg); circle only |
| `--min-dec` / `--max-dec` | `-90` / `90` | Declination limits |
| `--teglon-detector-id` | — | DB `Detector.id` to build the grid for (default: looked up by Treasure Map id) |
| `--prefix` | automatic | Field-name prefix for the static grid (e.g. `L`); by default the shortest unused prefix of the name |
| `--no-grid` | off | Only register the detector |

Once a telescope is registered **and** gridded, `extract` tiles it automatically and it
is selectable via `--tele <Name>`.

### `teglon delete-event <GWID>`
Clean a GW event from the DB and/or the filesystem. **Dry-run unless `--yes`.** Options:
`--yes` (perform the deletion), `--db-only` (DB records only), `--files-only` (files
only). The DB deletion removes only the target map's rows (a targeted transactional
delete).

## Docker wrapper-only commands

These are provided by the `./teglon` script (not the Python CLI):

| Command | Description |
| --- | --- |
| `./teglon up` | Start the database container (detached) |
| `./teglon down` | Stop the stack |
| `./teglon logs` | Follow database logs |
| `./teglon dbshell` | Open a MySQL shell inside the network (no host port) |
| `./teglon test` | Run the unit tests inside the image (extra args go to `unittest`) |
