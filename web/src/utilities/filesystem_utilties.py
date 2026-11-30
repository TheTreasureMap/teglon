import os, stat, tempfile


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
