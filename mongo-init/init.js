// Runs once, when the MongoDB container starts with an empty data volume.
// Creates the two collections and the indexes used by the data consumers.

db = db.getSiblingDB("bikeshare");

// trips: one document per trip. The validator checks only the shared fields.
// Format-specific fields live in "extra" and are not checked, so a new file
// format can be stored without a schema migration.
db.createCollection("trips", {
  validator: {
    $jsonSchema: {
      bsonType: "object",
      required: ["schema_version", "started_at", "ended_at", "duration_s",
                 "start_station", "rider_type", "source_file", "loaded_at"],
      properties: {
        schema_version: { bsonType: "int" },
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

// Trips per station and hour (dispatchers, rider app) and date-range reports (planners).
db.trips.createIndex({ "start_station.id": 1, started_at: 1 });
db.trips.createIndex({ started_at: 1 });

print("init.js: created collections trips and ingestion_runs with 2 indexes");
