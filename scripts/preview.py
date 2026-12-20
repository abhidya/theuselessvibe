"""Upgrade the bundled preview in a staging directory without running discovery."""

import json
import sys
from pathlib import Path

from export_catalog import export_catalog


def upgrade(directory):
    manifest = json.loads((directory / "manifest.json").read_text())
    if manifest["generation"] != "local-20261107":
        raise ValueError("Expected the bundled preview")
    sites = json.loads((directory / "local-20261107/0000.json").read_text())
    if len(sites) != manifest["eligibleSites"]:
        raise ValueError("Incomplete preview")
    export_catalog(sites, manifest, directory)


if __name__ == "__main__":
    upgrade(Path(sys.argv[1]))
