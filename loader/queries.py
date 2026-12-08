"""The queries behind the four user stories, one function per user.

Each query runs three times and the median time is printed next to its
response-time target, which follows from how often and how the user asks.

Run after loading:  docker compose run --rm loader python queries.py
"""

import os
import statistics
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from pymongo import MongoClient

CHICAGO = ZoneInfo("America/Chicago")
Q1_2019 = (datetime(2019, 1, 1, tzinfo=CHICAGO), datetime(2019, 4, 1, tzinfo=CHICAGO))
Q1_2020 = (datetime(2020, 1, 1, tzinfo=CHICAGO), datetime(2020, 4, 1, tzinfo=CHICAGO))
LATEST_QUARTER = Q1_2020   # accepted assumption: the latest loaded quarter shows current demand
RUNS = 3                   # each query runs three times; the median time is reported
APP_CHECKS_PER_TRIP = 2    # accepted assumption: a rider opens the app twice per trip

client = MongoClient(os.environ.get("MONGO_URI", "mongodb://localhost:27017"), serverSelectionTimeoutMS=30_000)
db = client[os.environ.get("MONGO_DB", "bikeshare")]


def timed(query):
    """Run query() RUNS times. Return its result and the median time in milliseconds."""
    times = []
    for _ in range(RUNS):
        start = time.perf_counter()
        result = query()
        times.append((time.perf_counter() - start) * 1000)
    return result, statistics.median(times)


def print_story(number, user, story):
    print(f"\n{number}. {user}")
    print(f"   Story: {story}")


def print_time(ms, target_ms):
    verdict = "within target" if ms < target_ms else "SLOWER THAN TARGET"
    print(f"   Served in {ms:,.0f} ms (target: under {target_ms:,} ms) - {verdict}")


def local(operator, field):
    """MongoDB expression for the hour or weekday of a stored UTC time, in Chicago local time."""
    return {operator: {"date": field, "timezone": "America/Chicago"}}


def in_period(period):
    """MongoDB expression: 1 if the trip started in the period, else 0."""
    start, end = period
    return {"$cond": [{"$and": [{"$gte": ["$started_at", start]}, {"$lt": ["$started_at", end]}]}, 1, 0]}


def count_weekdays(start, end):
    """Number of Monday-Friday days in [start, end)."""
    return sum(1 for day in range((end - start).days) if (start + timedelta(days=day)).weekday() < 5)


def data_engineer():
    print_story(1, "Data engineer", "After each load I want to see, per file, how many rows were read, "
                "stored and rejected (and why), so that I can trust the data before others use it.")

    def query():
        runs = list(db.ingestion_runs.find().sort("started_at", 1))
        return runs, db.trips.count_documents({})

    (runs, stored), ms = timed(query)
    for run in runs:
        print(f"   {run['source_file']} (format {run['source_format']}): {run['rows_read']:,} read, "
              f"{run['inserted']:,} stored, {run['duplicates_skipped']:,} already stored, "
              f"{run['rejected']:,} rejected {run['rejected_by_reason']}")
    inserted = sum(run["inserted"] for run in runs)
    check = "OK" if stored == inserted else "MISMATCH"
    print(f"   Trips in the collection: {stored:,}; stored by all runs together: {inserted:,} ({check})")
    print_time(ms, 2_000)


def planner():
    print_story(2, "Planner", "Each quarter I want the busiest stations and how their demand changed "
                "since the same quarter a year before, so that I can decide where to add docks.")
    # One query over both source formats: it uses only normalized fields.
    pipeline = [
        {"$match": {"$or": [{"started_at": {"$gte": start, "$lt": end}} for start, end in (Q1_2019, Q1_2020)]}},
        {"$group": {"_id": "$start_station.id", "name": {"$first": "$start_station.name"},
                    "q1_2019": {"$sum": in_period(Q1_2019)}, "q1_2020": {"$sum": in_period(Q1_2020)}}},
        {"$sort": {"q1_2020": -1}},
        {"$limit": 10},
    ]
    stations, ms = timed(lambda: list(db.trips.aggregate(pipeline)))

    print("   Ten busiest start stations in Q1 2020, compared with Q1 2019:")
    for row in stations:
        change = f"{row['q1_2020'] / row['q1_2019'] - 1:+.0%}" if row["q1_2019"] else "new"
        print(f"     {row['name']} (id {row['_id']}): {row['q1_2019']:,} -> {row['q1_2020']:,} trips ({change})")
    print_time(ms, 30_000)
    return stations[0]["_id"], stations[0]["name"]


def weekday_morning_trips(station, time_field):
    """Trips per station on weekday mornings (07:00-10:00 local) in the latest quarter.

    station is "start_station" (departures) or "end_station" (arrivals),
    time_field is the matching "started_at" or "ended_at".
    """
    start, end = LATEST_QUARTER
    hour = local("$hour", f"${time_field}")
    pipeline = [
        {"$match": {time_field: {"$gte": start, "$lt": end}}},
        {"$match": {"$expr": {"$and": [
            {"$lte": [local("$isoDayOfWeek", f"${time_field}"), 5]},     # Monday to Friday
            {"$gte": [hour, 7]},
            {"$lt": [hour, 10]},
        ]}}},
        {"$group": {"_id": f"${station}.id", "name": {"$first": f"${station}.name"}, "trips": {"$sum": 1}}},
    ]
    return {row["_id"]: row for row in db.trips.aggregate(pipeline) if row["_id"] is not None}


def dispatcher():
    print_story(3, "Dispatcher", "Before the morning shift I want the stations that lose the most bikes "
                "between 07:00 and 10:00 on weekdays, so that I can refill them first.")
    days = count_weekdays(*LATEST_QUARTER)
    (departures, arrivals), ms = timed(lambda: (weekday_morning_trips("start_station", "started_at"),
                                                weekday_morning_trips("end_station", "ended_at")))
    net_loss = {station: row["trips"] - arrivals.get(station, {"trips": 0})["trips"]
                for station, row in departures.items()}
    top = sorted(net_loss, key=net_loss.get, reverse=True)[:5]

    print(f"   Stations losing the most bikes, average of the {days} weekdays in Q1 2020:")
    for station in top:
        left = departures[station]["trips"] / days
        came = arrivals.get(station, {"trips": 0})["trips"] / days
        print(f"     {departures[station]['name']} (id {station}): {left:.1f} departures, "
              f"{came:.1f} arrivals, net loss {left - came:.1f} bikes per morning")
    print_time(ms, 5_000)


def busiest_hour_trips():
    """Most trips started in any single hour of the latest quarter, over all stations."""
    start, end = LATEST_QUARTER
    pipeline = [
        {"$match": {"started_at": {"$gte": start, "$lt": end}}},
        {"$group": {"_id": {"$dateTrunc": {"date": "$started_at", "unit": "hour"}}, "trips": {"$sum": 1}}},
        {"$sort": {"trips": -1}},
        {"$limit": 1},
    ]
    return next(db.trips.aggregate(pipeline))["trips"]


def rider(station_id, station_name):
    print_story(4, "Rider (app)", "When I plan a trip I want to see how many bikes usually leave my "
                "station in each hour of a weekday, so that I know when it is likely to be empty.")
    start, end = LATEST_QUARTER
    days = count_weekdays(start, end)
    pipeline = [
        # Uses the {start_station.id, started_at} index: only this station's trips are read.
        {"$match": {"start_station.id": station_id, "started_at": {"$gte": start, "$lt": end}}},
        {"$match": {"$expr": {"$lte": [local("$isoDayOfWeek", "$started_at"), 5]}}},
        {"$group": {"_id": local("$hour", "$started_at"), "trips": {"$sum": 1}}},
    ]
    by_hour, ms = timed(lambda: {row["_id"]: row["trips"] for row in db.trips.aggregate(pipeline)})

    print(f"   Average weekday departures per hour at {station_name}, the busiest station "
          f"(the slowest case for this query), Q1 2020:")
    for hour in range(5, 24):
        average = by_hour.get(hour, 0) / days
        print(f"     {hour:02d}:00  {average:5.1f}  {'#' * round(average)}")
    print_time(ms, 100)

    # Reasonable usage: compare the busiest hour's app traffic with what the database can serve.
    peak_trips = busiest_hour_trips()
    peak_requests = peak_trips * APP_CHECKS_PER_TRIP / 3600
    print(f"   Load check: the busiest hour of Q1 2020 had {peak_trips:,} trips. With {APP_CHECKS_PER_TRIP} app "
          f"requests per trip that is {peak_requests:.1f} requests per second;")
    print(f"   answering one request after another, the database serves about {1000 / ms:,.0f} per second.")


if __name__ == "__main__":
    if db.trips.count_documents({}) == 0:
        sys.exit("No trips found. Load the data first: docker compose up --build --attach loader --exit-code-from loader")
    data_engineer()
    station_id, station_name = planner()
    dispatcher()
    rider(station_id, station_name)
