import os, stat, tempfile

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


def event_path(gw_id, *parts):
    """A path in the event's directory, web/events/<gw_id>, independent of the working directory."""
    return os.path.join(REPO_ROOT, "web", "events", gw_id, *parts)


def table_suffix(box=False, exclude_observed=False, exclude_planned=False):
    """The suffix `extract` adds to a table's name for its options, so differently filtered tables don't overwrite
    each other. Excluding planned pointings implies excluding observed ones."""
    return ("_box" if box else "") + ("_exclplanned" if exclude_planned else "_exclobs" if exclude_observed else "")


def table_file_name(gw_id, detector_name, healpix_file, prob_type="4D", cum_prob=0.9, suffix=""):
    """The name `extract` gives a detector's table."""
    return "%s_%s_%s_%s_%s%s.txt" % (gw_id, detector_name, prob_type, cum_prob, healpix_file, suffix)


def chmod_outputfile(output_file_path):
    os.chmod(output_file_path, mode=stat.S_IRWXU|stat.S_IRWXG|stat.S_IROTH|stat.S_IXOTH)


def write_atomically(path, write, data_read_at):
    """Call write(tmp_path) on a temp file beside `path`, then rename it into place, so a reader never sees a
    partial file. The file is dated `data_read_at`, the time its inputs were read, so a pointings sync that lands
    while it is being built still makes it look stale to tm_tiling.table_is_current."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
    os.close(fd)
    try:
        write(tmp)
        chmod_outputfile(tmp)   # mkstemp makes it owner-only
        os.utime(tmp, (data_read_at, data_read_at))
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
