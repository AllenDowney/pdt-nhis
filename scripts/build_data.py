#!/usr/bin/env python3
"""Write the NHIS data in the common format (STANDARD.md §8).

Reads each release's CSV zips in data/raw/<year>/ (samadultcsv.zip, personsxcsv.zip
and familyxxcsv.zip for 2016-2018; adultYYcsv.zip from 2019) and writes
data/processed/nhis-<year>-<table>.parquet, holding the variables this repo has
records for. Each file is read back and every cell compared with the CSV, so the
conversion is lossless. Nothing here is shipped until the terms are decided
(dataset.yaml).
"""

import sys
from pathlib import Path

try:
    from pdt.readers import read_csv_zip, zip_member
    from pdt.release import data_source, write_release
except ImportError:
    sys.exit("Needs the PublicDataToolkit library: pip install -e ../PublicDataToolkit, "
             "or run through `make data`.")

ROOT = Path(__file__).resolve().parent.parent


def read(release, table, names):
    """The one CSV inside the table's zip."""
    source = data_source(ROOT, release, table, format="csv")
    path = ROOT / source["path"]
    if not path.exists():
        sys.exit(f"{path} is missing; run `make download`")
    return read_csv_zip(path, zip_member(path, r"\.csv$"), names), source["id"]


if __name__ == "__main__":
    write_release(ROOT, read)
