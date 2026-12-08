// Runs once, when the MongoDB container starts with an empty data volume.
// Creates the two collections and the indexes used by the users' queries.

db = db.getSiblingDB("bikeshare");

// trips: one normalized document per trip, whatever the format of the source
// file. The loader maps every format to these fields at the entrance, so the
// queries never need to know which format a trip came from. The validator
// enforces the normalized fields. Columns that exist in only one source format
// are kept in "source_fields" for traceability and are not used by any query.
db.createCollection("trips", {
  validator: {
    $jsonSchema: {
      bsonType: "object",
      required: ["source_format", "started_at", "ended_at", "duration_s",
                 "start_station", "rider_type", "source_file", "loaded_at"],
      properties: {
        source_format: { bsonType: "int" },
        started_at: { bsonType: "date" },
        ended_at: { bsonType: "date" },
        duration_s: { bsonType: "number" },
        start_station: { bsonType: "object", required: ["id"] },
        rider_type: { enum: ["member", "casual"] },
        source_file: { bsonType: "string" }
      }
    }
  }
});

// ingestion_runs: one summary per loaded file (counts, rejected rows, timing).
db.createCollection("ingestion_runs");

// Departures per station and hour (rider app, dispatcher) and date-range reports (planner, dispatcher).
db.trips.createIndex({ "start_station.id": 1, started_at: 1 });
db.trips.createIndex({ started_at: 1 });

print("init.js: created collections trips and ingestion_runs with 2 indexes");
