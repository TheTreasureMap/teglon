"""Download the SFD dust maps from Harvard Dataverse. Dataverse rejects dustmaps.sfd.fetch()'s requests (no
User-Agent), so this sends its own and checks each file's MD5."""

import os
import time

import requests
from dustmaps.fetch_utils import check_md5sum, get_md5sum

from web.src.utilities.filesystem_utilties import write_atomically


DATAVERSE_URL = "https://dataverse.harvard.edu"
SFD_DOI = "10.7910/DVN/EWCNL5"
USER_AGENT = "Teglon/0.2 (https://github.com/gw-commons/teglon)"
CHUNK = 1024 * 1024


def _download_file(url, destination, expected_md5):
    if check_md5sum(destination, expected_md5, chunk_size=CHUNK):
        print("File exists. Not overwriting.")
        return

    def write(path):
        with requests.get(url, headers={"User-Agent": USER_AGENT}, stream=True, timeout=60) as response:
            response.raise_for_status()
            with open(path, "wb") as fh:
                for chunk in response.iter_content(chunk_size=CHUNK):
                    fh.write(chunk)
        digest = get_md5sum(path, chunk_size=CHUNK)
        if digest != expected_md5:
            raise RuntimeError("Downloaded SFD file has an unexpected MD5 checksum: %s (expected %s)"
                               % (digest, expected_md5))

    os.makedirs(os.path.dirname(destination), exist_ok=True)
    write_atomically(destination, write, time.time())


def fetch_sfd(data_dir):
    metadata_url = "{}/api/datasets/:persistentId".format(DATAVERSE_URL)
    response = requests.get(
        metadata_url,
        params={"persistentId": "doi:" + SFD_DOI},
        headers={"User-Agent": USER_AGENT},
        timeout=30,
    )
    response.raise_for_status()
    metadata = response.json()
    files = metadata["data"]["latestVersion"]["files"]
    files_by_name = {entry["dataFile"]["filename"]: entry["dataFile"] for entry in files}

    sfd_dir = os.path.join(data_dir, "sfd")
    for pole in ("ngp", "sgp"):
        filename = "SFD_dust_4096_{}.fits".format(pole)
        file_metadata = files_by_name[filename]
        destination = os.path.join(sfd_dir, filename)
        print("Downloading SFD data file to {}".format(destination))
        _download_file(
            "{}/api/access/datafile/{}".format(DATAVERSE_URL, file_metadata["id"]),
            destination,
            file_metadata["md5"],
        )
