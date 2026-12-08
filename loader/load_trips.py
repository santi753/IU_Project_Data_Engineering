"""Batch loader for Divvy bike-share trip files.

For each file the loader:
  1. uses the copy in DATA_DIR or downloads it from Divvy,
  2. detects the file format (v1 = 2019 columns, v2 = 2020 columns),
  3. reads the CSV in batches of 10,000 rows,
  4. normalizes every row at the entrance: converts times to UTC, rejects
     invalid trips and maps the row to the one trip document that all queries
     use, whatever the file format,
  5. inserts the batch into the "trips" collection (trips already stored are
     skipped, so running the loader again adds nothing),
  6. writes a summary of the file to the "ingestion_runs" collection.
"""

import logging
import os
import shutil
import sys
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from pymongo import MongoClient
from pymongo.errors import BulkWriteError, PyMongoError

MONGO_URI = os.environ.get("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB = os.environ.get("MONGO_DB", "bikeshare")
DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
DIVVY_FILES = os.environ.get("DIVVY_FILES", "Divvy_Trips_2019_Q1,Divvy_Trips_2020_Q1").split(",")
DOWNLOAD_URL = "https://divvy-tripdata.s3.amazonaws.com/{name}.zip"

BATCH_SIZE = 10_000
LOCAL_TIMEZONE = "America/Chicago"   # Divvy timestamps are Chicago local time
MIN_DURATION_S = 60                  # Divvy's own rule: shorter trips are not real trips
TEST_STATION = "HQ QR"               # internal test location, not customer trips

# The two Divvy file formats. "columns" maps the file's columns to the
# normalized fields used by the queries. "source_fields" lists the columns that
# exist only in this format; they are kept in the document's "source_fields"
# for traceability (with the type given here) and are not queried.
# A new file format needs only a new entry here; the queries stay unchanged.
FORMATS = {
    1: {  # files up to 2019
        "columns": {
            "trip_id": "trip_id",
            "start_time": "started_at",
            "end_time": "ended_at",
            "from_station_id": "start_station_id",
            "from_station_name": "start_station_name",
            "to_station_id": "end_station_id",
            "to_station_name": "end_station_name",
            "usertype": "rider_type",
        },
        "source_fields": {"bikeid": "integer", "tripduration": "number", "gender": "text",
                  "birthyear": "integer", "usertype": "text"},
    },
    2: {  # files from 2020
        "columns": {
            "ride_id": "trip_id",
            "started_at": "started_at",
            "ended_at": "ended_at",
            "start_station_id": "start_station_id",
            "start_station_name": "start_station_name",
            "end_station_id": "end_station_id",
            "end_station_name": "end_station_name",
            "member_casual": "rider_type",
        },
        "source_fields": {"rideable_type": "text", "start_lat": "number", "start_lng": "number",
                  "end_lat": "number", "end_lng": "number"},
    },
}

# 2019 "Subscriber" and "Customer" mean the 2020 "member" and "casual".
RIDER_TYPES = {"Subscriber": "member", "Customer": "casual", "member": "member", "casual": "casual"}

log = logging.getLogger("loader")


def get_csv(name):
    """Return the path of the file's CSV, downloading and unzipping it if needed."""
    csv_path = DATA_DIR / f"{name}.csv"
    zip_path = DATA_DIR / f"{name}.zip"
    if csv_path.exists():
        log.info("%s: using local file %s", name, csv_path)
        return csv_path

    if zip_path.exists():
        log.info("%s: using local file %s", name, zip_path)
    else:
        url = DOWNLOAD_URL.format(name=name)
        log.info("%s: downloading %s", name, url)
        partial_path = zip_path.with_suffix(".part")
        urllib.request.urlretrieve(url, partial_path)
        partial_path.rename(zip_path)   # only complete downloads get the final name

    with zipfile.ZipFile(zip_path) as archive:
        # Divvy zips also hold a "__MACOSX" metadata folder; take the data file.
        member = next(m for m in archive.namelist()
                      if not m.startswith("__MACOSX") and not m.endswith("/"))
        with archive.open(member) as source, open(csv_path, "wb") as target:
            shutil.copyfileobj(source, target)
    log.info("%s: extracted %s", name, csv_path)
    return csv_path


def detect_format(columns):
    """Return the format version whose columns are all present in the file."""
    for version, fmt in FORMATS.items():
        if set(fmt["columns"]) | set(fmt["source_fields"]) <= set(columns):
            return version
    raise ValueError(f"Unknown file format with columns {list(columns)}")


def to_utc(text):
    """Parse Chicago local times and convert them to UTC.

    UTC keeps durations correct across clock changes. Times that do not exist
    (spring clock change) move forward; ambiguous times (autumn) become missing.
    """
    local = pd.to_datetime(text, format="ISO8601", errors="coerce")
    local = local.dt.tz_localize(LOCAL_TIMEZONE, ambiguous="NaT", nonexistent="shift_forward")
    return local.dt.tz_convert("UTC")


def to_type(text, kind):
    """Convert a text column to the given kind; "1,783.0" becomes 1783.0."""
    if kind == "text":
        return text
    numbers = pd.to_numeric(text.str.replace(",", "", regex=False), errors="coerce")
    return numbers.astype("Int64") if kind == "integer" else numbers


def normalize(rows, version):
    """Map one batch of raw text rows to the normalized fields and the source-only fields."""
    fmt = FORMATS[version]
    trips = pd.DataFrame({field: rows[column] for column, field in fmt["columns"].items()})
    trips["started_at"] = to_utc(trips["started_at"])
    trips["ended_at"] = to_utc(trips["ended_at"])
    trips["duration_s"] = (trips["ended_at"] - trips["started_at"]).dt.total_seconds()
    trips["rider_type"] = trips["rider_type"].map(RIDER_TYPES)
    source_fields = pd.DataFrame({column: to_type(rows[column], kind)
                                  for column, kind in fmt["source_fields"].items()})
    return trips, source_fields


def rejection_reasons(trips):
    """Return the reason each trip is rejected, or "" for valid trips.

    The first matching rule is reported.
    """
    required = ["trip_id", "started_at", "ended_at", "start_station_id", "rider_type"]
    incomplete = trips[required].isna().any(axis=1)
    too_short = trips["duration_s"] < MIN_DURATION_S          # includes negative durations
    test_station = (trips["start_station_name"] == TEST_STATION) | (trips["end_station_name"] == TEST_STATION)
    reasons = np.select([incomplete, too_short, test_station],
                        ["incomplete", "too_short", "test_station"], default="")
    return pd.Series(reasons, index=trips.index)


def clean(value):
    """Store missing values (NaN, NA, NaT) as null."""
    return None if pd.isna(value) else value


def to_documents(trips, source_fields, version, source_file, loaded_at):
    """Build one MongoDB document per trip."""
    documents = []
    for trip, kept_fields in zip(trips.to_dict("records"), source_fields.to_dict("records")):
        end_station = None
        if not pd.isna(trip["end_station_id"]):
            end_station = {"id": trip["end_station_id"], "name": clean(trip["end_station_name"])}
        documents.append({
            "_id": trip["trip_id"],
            "source_format": version,
            "started_at": trip["started_at"].to_pydatetime(),
            "ended_at": trip["ended_at"].to_pydatetime(),
            "duration_s": int(trip["duration_s"]),
            "start_station": {"id": trip["start_station_id"], "name": clean(trip["start_station_name"])},
            "end_station": end_station,
            "rider_type": trip["rider_type"],
            "source_fields": {field: clean(value) for field, value in kept_fields.items()},
            "source_file": source_file,
            "loaded_at": loaded_at,
        })
    return documents


def insert_batch(collection, documents):
    """Insert one batch. Returns (inserted, duplicates); duplicates are trips loaded before."""
    if not documents:
        return 0, 0
    try:
        result = collection.insert_many(documents, ordered=False)
        return len(result.inserted_ids), 0
    except BulkWriteError as error:
        errors = error.details["writeErrors"]
        duplicates = sum(1 for e in errors if e["code"] == 11000)   # 11000 = duplicate _id
        if duplicates < len(errors):
            raise   # a real write error, not only trips that already exist
        return error.details["nInserted"], duplicates


def load_file(db, name):
    """Load one Divvy file in batches and record the run in ingestion_runs."""
    csv_path = get_csv(name)
    version = detect_format(pd.read_csv(csv_path, nrows=0).columns)
    log.info("%s: format v%d detected, loading in batches of %s rows", name, version, f"{BATCH_SIZE:,}")

    run = {
        "source_file": name,
        "source_format": version,
        "started_at": datetime.now(timezone.utc),
        "rows_read": 0,
        "inserted": 0,
        "duplicates_skipped": 0,
        "rejected": 0,
        "rejected_by_reason": {},
        "kept_with_warnings": {"over_24h": 0, "missing_end_station": 0},
    }

    # dtype=str: read every value as text and convert types explicitly.
    batches = pd.read_csv(csv_path, dtype=str, chunksize=BATCH_SIZE)
    for number, rows in enumerate(batches, start=1):
        trips, source_fields = normalize(rows, version)
        reasons = rejection_reasons(trips)
        valid = reasons == ""
        for reason, count in reasons[~valid].value_counts().items():
            run["rejected_by_reason"][reason] = run["rejected_by_reason"].get(reason, 0) + int(count)

        kept = trips[valid]
        run["kept_with_warnings"]["over_24h"] += int((kept["duration_s"] > 24 * 3600).sum())
        run["kept_with_warnings"]["missing_end_station"] += int(kept["end_station_id"].isna().sum())

        documents = to_documents(kept, source_fields[valid], version, name, run["started_at"])
        inserted, duplicates = insert_batch(db.trips, documents)

        run["rows_read"] += len(rows)
        run["inserted"] += inserted
        run["duplicates_skipped"] += duplicates
        run["rejected"] += int((~valid).sum())
        log.info("%s batch %d: %s rows, %s inserted, %s already stored, %s rejected",
                 name, number, f"{len(rows):,}", f"{inserted:,}", f"{duplicates:,}", f"{int((~valid).sum()):,}")

    run["finished_at"] = datetime.now(timezone.utc)
    db.ingestion_runs.insert_one(run)
    log.info("%s finished: %s rows read, %s inserted, %s already stored, %s rejected %s, kept with warnings %s",
             name, f"{run['rows_read']:,}", f"{run['inserted']:,}", f"{run['duplicates_skipped']:,}",
             f"{run['rejected']:,}", run["rejected_by_reason"], run["kept_with_warnings"])


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S", stream=sys.stdout)
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=30_000)
        client.admin.command("ping")
        db = client[MONGO_DB]
        log.info("Connected to MongoDB, database '%s'", MONGO_DB)

        for name in DIVVY_FILES:
            load_file(db, name.strip())

        for version in FORMATS:
            count = db.trips.count_documents({"source_format": version})
            log.info("trips stored from source format %d: %s", version, f"{count:,}")
        log.info("Done: %s trips in the trips collection", f"{db.trips.count_documents({}):,}")
    except (PyMongoError, OSError, ValueError, zipfile.BadZipFile) as error:
        log.error("Loading failed: %s", error)
        sys.exit(1)


if __name__ == "__main__":
    main()
