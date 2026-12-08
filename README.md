# Bike-Share Trip Data Store

A small, containerised data system that loads bike-share trip records into MongoDB in batches.
Built for the IU course *Data Engineering* (DLBDSEDE02), portfolio Task 1: *Choose a suitable database and store the data in batches*.

## Purpose

A bike-share operator loses rentals when stations run empty or full. Its data team needs a reliable trip history for:

- **dispatchers**, who plan where to move bikes (rebalancing),
- **planners**, who study demand per station,
- **the rider app**, which warns riders about stations that are likely to be empty,
- **the data engineer**, who must be able to trust every load before the others use it.

The dataset has no dock-status data, so trips starting and ending at a station per hour serve as the accepted proxy for bike availability.

The system uses the public trip files of [Divvy](https://divvybikes.com/system-data), Chicago's bike-share service. Two quarters are loaded as two batches:

| Batch | File | Format | Rows |
|---|---|---|---:|
| 1 | `Divvy_Trips_2019_Q1` | v1 (12 columns) | 365,069 |
| 2 | `Divvy_Trips_2020_Q1` | v2 (13 columns) | 426,887 |

Divvy changed its file format between the two files: columns were renamed, gender and birth year were dropped, and bike type and coordinates were added. The loader therefore **normalizes the data at the entrance**: it maps every file format to one trip document before storing it. All queries use only these normalized fields, so they never need to know which format a trip came from, and a future format change needs only a new column mapping in the loader, not new queries.

## Users and queries

The data model and the indexes follow from four users of the trip store. Each user story ends with the query that answers it and the response time that query needs. `loader/queries.py` contains one function per user; it runs each query three times and prints the median time next to the target.

| User | User story | Query | Expected usage | Target | Measured |
|---|---|---|---|---:|---:|
| Data engineer | After each load I want to see, per file, how many rows were read, stored and rejected (and why), so that I can trust the data before others use it. | All documents in `ingestion_runs`, plus a check that the trips in the collection equal the trips stored by all runs | After each load | < 2 s | 0.24 s |
| Planner | Each quarter I want the busiest stations and how their demand changed since the same quarter a year before, so that I can decide where to add docks. | Trips per start station in Q1 2019 and Q1 2020; the ten busiest | A few reports per quarter | < 30 s | 2.3 s |
| Dispatcher | Before the morning shift I want the stations that lose the most bikes between 07:00 and 10:00 on weekdays, so that I can refill them first. | Weekday departures minus arrivals per station, 07:00–10:00 Chicago time, latest quarter | Once per morning shift | < 5 s | 3.8 s |
| Rider (app) | When I plan a trip I want to see how many bikes usually leave my station in each hour of a weekday, so that I know when it is likely to be empty. | Average weekday departures per hour at one station, latest quarter | Every app request | < 100 ms | 42 ms |

Measured with `queries.py` on a Windows PC with Docker Desktop and `mongo:8.0`, 784,280 trips stored; median of three runs. Load check for the rider app: the busiest hour of Q1 2020 had 1,476 trips, which means about 0.8 app requests per second, while the database answers about 24 rider queries per second one after another, about 30 times the peak load.

How the users shape the data:

- **One normalized shape.** Every query uses only the normalized fields. The planner query compares 2019 (format 1) and 2020 (format 2) in a single pass without any format-specific logic.
- **The rider query is the critical one.** It runs for every app request while a person waits, so it gets the strictest target: 0.1 s is the limit for a response to feel instant (Nielsen, 1993). The index `{start_station.id, started_at}` lets it read only one station's trips. `queries.py` measures it at the busiest station, its slowest case.
- **Reports may take seconds.** The dispatcher and planner queries read every trip of the quarters they cover. They run a few times per day or per quarter, so a few seconds are acceptable.
- **The data engineer reads a summary, not the trips.** The loader writes one summary per file to `ingestion_runs` at load time, so this check reads a handful of small documents and one count.

Accepted assumptions:

- Without dock-status data, departures and arrivals per station and hour stand in for bike availability.
- The latest loaded quarter (Q1 2020) represents current demand.
- A rider opens the app about twice per trip. `queries.py` uses this to compare the app traffic in the busiest hour of the data with the number of rider queries the database answers per second.

Limits:

- Response times depend mainly on the number of trips in the period a query reads, not on the total size of the store. Most of the time goes into converting each trip's UTC time to the Chicago hour and weekday. In a test with three times as many trips stored (copies shifted to older years), the arrivals half of the dispatcher query took 1.6 s instead of 1.3 s on a test machine.
- A busier quarter therefore makes the dispatcher and planner reports slower in proportion. If they ever exceed their targets, the next step is to compute the station-by-hour counts once at load time, so the reports read a few thousand summary documents instead of every trip.

Nielsen, J. (1993). *Usability engineering*. Academic Press.

## How it works

Two Docker containers are started with Docker Compose:

1. **mongodb** — the official `mongo:8.0` image. On its first start, `mongo-init/init.js` creates the `trips` and `ingestion_runs` collections, a validator for the normalized fields and two indexes.
2. **loader** — a Python image built from `loader/Dockerfile`. It waits until MongoDB is healthy, then runs `load_trips.py` once and exits:
   - uses the Divvy file in `data/` if present, otherwise downloads it from Divvy's public bucket;
   - detects the format (v1 or v2) from the column names;
   - reads the CSV in batches of 10,000 rows;
   - normalizes each row: converts Chicago local times to UTC, rejects invalid trips and maps the row to the one trip document used by all queries;
   - inserts each batch with `insert_many`; trips already stored are skipped, so running the loader again adds nothing;
   - writes one summary per file to `ingestion_runs`.

## Repository layout

```
docker-compose.yml       Starts MongoDB and the loader
mongo-init/init.js       Creates collections, validator and indexes (first start only)
loader/Dockerfile        Python 3.13 image for the loader
loader/requirements.txt  pandas, pymongo (pinned versions)
loader/load_trips.py     Batch loader
loader/queries.py        The query of each user story, with response times
data/                    Downloaded Divvy files (not committed, see "Data licence")
```

## Requirements

- Docker Desktop (Windows or macOS) or Docker Engine with the Compose plugin (Linux)
- Internet access on the first run, to download the two Divvy files
- A 64-bit CPU with AVX support (required by MongoDB 5.0 and later) and a few gigabytes of free disk space

## Run it

```bash
git clone <repository URL>
cd <repository folder>
docker compose up --build --attach loader --exit-code-from loader
```

The command builds the loader image, starts MongoDB, loads both files and stops when the loader has finished. `--attach loader` shows only the loader's messages; MongoDB's own log is available with `docker compose logs mongodb`. It takes a few minutes on the first run. The last lines of the log should read:

```
... INFO trips stored from source format 1: 365,069
... INFO trips stored from source format 2: 419,211
... INFO Done: 784,280 trips in the trips collection
```

The command ends with exit code 0 when the load succeeded.

### Run the users' queries

```bash
docker compose run --rm loader python queries.py
```

This prints one short report per user story (see [Users and queries](#users-and-queries)), each ending with its response time and target:

1. **Data engineer:** the summary of every load per file, and a check that the stored trips match what the loads reported.
2. **Planner:** the ten busiest start stations in Q1 2020, compared with Q1 2019.
3. **Dispatcher:** the stations that lose the most bikes on weekday mornings (07:00–10:00, departures minus arrivals).
4. **Rider app:** the average weekday departures per hour at the busiest station, followed by a load check for the busiest hour.

Times are stored in UTC and converted back to Chicago time inside the queries. The script takes about half a minute because each query runs three times.

### Run the loader again

```bash
docker compose up --attach loader --exit-code-from loader
```

The second run uses the files already in `data/`, inserts 0 trips and reports all valid trips as "already stored". Each run adds a record to `ingestion_runs`.

### Look at the data directly

```bash
docker compose up -d mongodb
docker compose exec mongodb mongosh -u admin -p bikeshare --authenticationDatabase admin bikeshare
```

Then, for example: `db.trips.findOne({source_format: 2})` or `db.ingestion_runs.find()`.
MongoDB is also reachable from this computer at `mongodb://admin:bikeshare@localhost:27017/?authSource=admin` (for example with MongoDB Compass).

### Stop and reset

```bash
docker compose down      # stop the containers, keep the database
docker compose down -v   # stop and delete the database volume (next start runs init.js again)
```

Delete the files in `data/` to force a new download.

## Data model

One normalized document per trip in the `trips` collection, whatever the source format. The loader fills the normalized fields from each format's columns; the queries use only these fields. Columns that exist in only one source format are kept in `source_fields` for traceability and are not queried.

| Field | Meaning | v1 (2019) source | v2 (2020) source |
|---|---|---|---|
| `_id` | Trip ID (text) | `trip_id` | `ride_id` |
| `source_format` | Format of the source file | 1 | 2 |
| `started_at`, `ended_at` | Start and end time, UTC | `start_time`, `end_time` | `started_at`, `ended_at` |
| `duration_s` | Trip length in seconds, computed from the UTC times | computed | computed |
| `start_station`, `end_station` | `{id, name}`; `end_station` is `null` if unknown | `from_station_*`, `to_station_*` | `start_station_*`, `end_station_*` |
| `rider_type` | `member` or `casual` | `usertype` (Subscriber → member, Customer → casual) | `member_casual` |
| `source_fields` | Columns found only in this format (not queried) | `bikeid`, `tripduration`, `gender`, `birthyear`, `usertype` | `rideable_type`, `start_lat`, `start_lng`, `end_lat`, `end_lng` |
| `source_file`, `loaded_at` | Origin of the record and load time | file name | file name |

Example document (v2 format):

```json
{
  "_id": "EACB19130B0CDA4A",
  "source_format": 2,
  "started_at": "2020-01-22T02:06:59Z",
  "ended_at": "2020-01-22T02:14:30Z",
  "duration_s": 451,
  "start_station": {"id": "239", "name": "Western Ave & Leland Ave"},
  "end_station": {"id": "326", "name": "Clark St & Leland Ave"},
  "rider_type": "member",
  "source_fields": {"rideable_type": "docked_bike", "start_lat": 41.9665, "start_lng": -87.6884,
                    "end_lat": 41.9671, "end_lng": -87.6674},
  "source_file": "Divvy_Trips_2020_Q1",
  "loaded_at": "..."
}
```

The collection validator enforces the normalized fields. A new file format therefore needs a new entry in `FORMATS` in `load_trips.py` that maps its columns to these fields, but no change to the database or the queries.

**Indexes:** `{start_station.id, started_at}` for one station's trips (rider app) and `{started_at}` for a date range (dispatcher departures, planner). See [Users and queries](#users-and-queries).

**`ingestion_runs`:** one document per loaded file and run, with rows read, inserted, already stored, rejected (per reason), trips kept with warnings, and start and end time.

## Data validation

The rules come from profiling both files before development:

| Rule | Reason | Effect |
|---|---|---|
| Reject trips with a missing trip ID, time, start station or rider type | Cannot be stored meaningfully | None expected in these two files |
| Reject trips shorter than 60 seconds, including negative durations | Divvy's own rule; the 2020 file still contains 7,554 such trips and 117 negative ones | Rejected as `too_short` |
| Reject trips that start or end at "HQ QR" | Internal test location, not customer trips | Rejected as `test_station` |
| Keep trips longer than 24 hours and trips without an end station | Real but unusual trips | Counted under `kept_with_warnings` |
| Convert Chicago local time to UTC | Durations stay correct across clock changes | All times stored in UTC |

A rejected trip is counted under the first rule it breaks. Result: all 365,069 trips from 2019 and 419,211 of 426,887 trips from 2020 are stored, 784,280 in total. The 7,676 rejected 2020 trips are 7,671 too short and 5 at "HQ QR".

## Configuration

| Variable | Default | Used for |
|---|---|---|
| `MONGO_USER`, `MONGO_PASSWORD` | `admin`, `bikeshare` | MongoDB root user (set in your shell or an `.env` file) |
| `DIVVY_FILES` | `Divvy_Trips_2019_Q1,Divvy_Trips_2020_Q1` | Files to load, comma-separated |
| `MONGO_URI`, `MONGO_DB` | set in `docker-compose.yml` | Connection used by the loader and the queries |

The default password is for local use only. Change it before running the system anywhere else.

**Without internet access:** download `Divvy_Trips_2019_Q1.zip` and `Divvy_Trips_2020_Q1.zip` from <https://divvy-tripdata.s3.amazonaws.com/index.html> and put them in `data/`. The loader uses local files first.

## Scaling and deployment

This prototype runs a single MongoDB node. The same code works with:

- a **replica set** (three nodes) for reliability: copies of the data on several machines and automatic failover;
- a **sharded cluster** for horizontal scaling, for example with a hashed shard key on `_id`;
- **MongoDB Atlas** in the cloud.

Only `MONGO_URI` changes. On a new cluster, run `mongo-init/init.js` once with `mongosh` to create the collections and indexes.

## Data licence

The trip data is published by Divvy under the [Divvy Data License Agreement](https://divvybikes.com/data-license-agreement). The licence does not allow the raw data to be republished as a stand-alone dataset, so the files are not part of this repository; the loader downloads them at run time.

The MongoDB server in the official Docker image is licensed under the Server Side Public License (SSPL).
