"""Example queries: how the data consumers named in the concept read the trip store.

Run after loading:  docker compose run --rm loader python queries.py
"""

import os
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from pymongo import MongoClient

CHICAGO = ZoneInfo("America/Chicago")
Q1_2019 = (datetime(2019, 1, 1, tzinfo=CHICAGO), datetime(2019, 4, 1, tzinfo=CHICAGO))
Q1_2020 = (datetime(2020, 1, 1, tzinfo=CHICAGO), datetime(2020, 4, 1, tzinfo=CHICAGO))

client = MongoClient(os.environ.get("MONGO_URI", "mongodb://localhost:27017"), serverSelectionTimeoutMS=30_000)
db = client[os.environ.get("MONGO_DB", "bikeshare")]


def local(operator, field):
    """MongoDB expression for the hour or weekday of a stored UTC time, in Chicago local time."""
    return {operator: {"date": field, "timezone": "America/Chicago"}}


def count_weekdays(start, end):
    """Number of Monday-Friday days in [start, end)."""
    return sum(1 for day in range((end - start).days) if (start + timedelta(days=day)).weekday() < 5)


def data_team():
    print("\n1. Data team: what was loaded")
    for run in db.ingestion_runs.find().sort("started_at", 1):
        print(f"   {run['source_file']} (v{run['schema_version']}): {run['rows_read']:,} read, "
              f"{run['inserted']:,} inserted, {run['duplicates_skipped']:,} already stored, "
              f"{run['rejected']:,} rejected {run['rejected_by_reason']}")

    pipeline = [
        {"$group": {"_id": {"version": "$schema_version", "rider": "$rider_type"}, "trips": {"$sum": 1}}},
        {"$sort": {"_id.version": 1, "_id.rider": 1}},
    ]
    for row in db.trips.aggregate(pipeline):
        print(f"   schema v{row['_id']['version']}, {row['_id']['rider']}: {row['trips']:,} trips")

    stations = {}
    for version in (1, 2):
        query = {"schema_version": version}
        stations[version] = set(db.trips.distinct("start_station.id", query)) | \
            set(db.trips.distinct("end_station.id", query))
    print(f"   station IDs used in both formats: {len(stations[1] & stations[2])}")


def planners():
    print("\n2. Planners: busiest start stations per quarter")
    for label, (start, end) in {"Q1 2019": Q1_2019, "Q1 2020": Q1_2020}.items():
        pipeline = [
            {"$match": {"started_at": {"$gte": start, "$lt": end}}},     # uses the started_at index
            {"$group": {"_id": "$start_station.id", "name": {"$first": "$start_station.name"},
                        "trips": {"$sum": 1}}},
            {"$sort": {"trips": -1}},
            {"$limit": 5},
        ]
        print(f"   {label}:")
        for row in db.trips.aggregate(pipeline):
            print(f"     {row['name']} (id {row['_id']}): {row['trips']:,} trips")


def weekday_morning_trips(station, time):
    """Trips per station on weekday mornings (07:00-10:00 local) in Q1 2020.

    station is "start_station" (departures) or "end_station" (arrivals),
    time is the matching "started_at" or "ended_at" field.
    """
    start, end = Q1_2020
    hour = local("$hour", f"${time}")
    pipeline = [
        {"$match": {time: {"$gte": start, "$lt": end}}},
        {"$match": {"$expr": {"$and": [
            {"$lte": [local("$isoDayOfWeek", f"${time}"), 5]},          # Monday to Friday
            {"$gte": [hour, 7]},
            {"$lt": [hour, 10]},
        ]}}},
        {"$group": {"_id": f"${station}.id", "name": {"$first": f"${station}.name"}, "trips": {"$sum": 1}}},
    ]
    return {row["_id"]: row for row in db.trips.aggregate(pipeline) if row["_id"] is not None}


def dispatchers():
    """Print the stations that empty fastest in the morning; return the first one."""
    days = count_weekdays(*Q1_2020)
    departures = weekday_morning_trips("start_station", "started_at")
    arrivals = weekday_morning_trips("end_station", "ended_at")
    net_loss = {station: row["trips"] - arrivals.get(station, {"trips": 0})["trips"]
                for station, row in departures.items()}
    top = sorted(net_loss, key=net_loss.get, reverse=True)[:5]

    print(f"\n3. Dispatchers: stations losing most bikes on weekday mornings "
          f"(07:00-10:00, Q1 2020, average of {days} weekdays)")
    for station in top:
        left = departures[station]["trips"] / days
        came = arrivals.get(station, {"trips": 0})["trips"] / days
        print(f"   {departures[station]['name']} (id {station}): {left:.1f} departures, "
              f"{came:.1f} arrivals, net loss {left - came:.1f} bikes per morning")
    return top[0], departures[top[0]]["name"]


def rider_app(station_id, station_name):
    start, end = Q1_2020
    days = count_weekdays(start, end)
    pipeline = [
        # Uses the {start_station.id, started_at} index
        {"$match": {"start_station.id": station_id, "started_at": {"$gte": start, "$lt": end}}},
        {"$match": {"$expr": {"$lte": [local("$isoDayOfWeek", "$started_at"), 5]}}},
        {"$group": {"_id": local("$hour", "$started_at"), "trips": {"$sum": 1}}},
    ]
    by_hour = {row["_id"]: row["trips"] for row in db.trips.aggregate(pipeline)}

    print(f"\n4. Rider app: average weekday departures per hour at {station_name} (Q1 2020)")
    for hour in range(5, 24):
        average = by_hour.get(hour, 0) / days
        print(f"   {hour:02d}:00  {average:5.1f}  {'#' * round(average)}")


if __name__ == "__main__":
    if db.trips.count_documents({}) == 0:
        sys.exit("No trips found. Load the data first: docker compose up --build --attach loader --exit-code-from loader")
    data_team()
    planners()
    station_id, station_name = dispatchers()
    rider_app(station_id, station_name)
