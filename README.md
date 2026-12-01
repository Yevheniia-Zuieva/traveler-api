# Travel Planner REST API (Sharded Architecture)

Travel Planner REST API built with FastAPI, PostgreSQL 16, and `asyncpg`, fully containerized with Docker and Docker Compose. The system implements a horizontally partitioned (sharded) storage architecture across 16 logical databases and 4 PostgreSQL nodes, combining ACID transactions, optimistic locking, distributed Two-Phase Commit (2PC) migrations, and zero-downtime shard rebalancing.

---

## System Overview

The API manages travel itineraries and their associated locations while ensuring strict data integrity and linear horizontal scalability under concurrent access. All operations are asynchronous, routed dynamically via a replicated shard registry (`shard_registry`), deployable as isolated multi-container services, and covered by automated functional, integration, and performance test suites.

---

## Sharding & Distributed Storage Architecture

### 16-Shard Cluster Topology

Data is partitioned across **16 logical shard databases (`db_0` through `db_f`)** distributed evenly across **4 PostgreSQL 16 instances (`postgres_00` – `postgres_03`)**:

| Service Node | Host Port | Default Assigned Shards | Role in Registry (`shard_registry`) |
| :--- | :--- | :--- | :--- |
| `postgres_00` | `5430` | `db_0`, `db_1`, `db_2`, `db_3` | Primary (Read/Write) |
| `postgres_01` | `5431` | `db_4`, `db_5`, `db_6`, `db_7` | Logical Replica (Read-Only) |
| `postgres_02` | `5432` | `db_8`, `db_9`, `db_a`, `db_b` | Logical Replica (Read-Only) |
| `postgres_03` | `15433` | `db_c`, `db_d`, `db_e`, `db_f` | Logical Replica (Read-Only) |

### Routing & Co-location Strategy

- **Application-Side UUID Generation:** Primary keys for `travel_plans` are generated in FastAPI via `uuid.uuid4()` prior to database insertion.
- **Hex-Based Shard Key:** The last hexadecimal character (`0`–`f`) of `travel_plan.id` determines the target shard (`db_<hex>`).
- **Entity Co-location:** Child `locations` are routed using their parent `travel_plan_id`, guaranteeing that a travel plan and all its locations reside on the same physical shard to preserve local ACID transactions and foreign key integrity.
- **Scatter-Gather Queries:** Global list endpoints (`GET /api/travel-plans`) and reverse location lookups execute concurrently across all 16 shard pools via `asyncio.gather`.

### Replicated Shard Registry (`shard_registry`)

To enable stateless horizontal scaling of multiple API instances without local configuration files, shard routing metadata (`shard_map`) is stored in a dedicated **`shard_registry`** database replicated across all 4 PostgreSQL nodes via PostgreSQL Logical Replication (`wal_level = logical`):

- `ShardManager` discovers and loads shard routes from any available registry node on startup.
- If a shard is migrated to another host, the API catches connection/privilege errors (`ObjectNotInPrerequisiteStateError`, `InsufficientPrivilegeError`), automatically refreshes routing from `shard_registry`, rebuilds the affected connection pool, and retries the request with zero downtime.

---

## CLI Administration Tooling

### 1. Distributed 2PC Migration Tool (`migrate_cli.py`)

Applies DDL and DML scripts atomically across all 16 shards using PostgreSQL's **Two-Phase Commit** protocol (`max_prepared_transactions = 100`):

- **Phase 1 (`PREPARE TRANSACTION`):** Opens connections to all 16 shards (throttled via `asyncio.Semaphore`), executes the SQL script, and prepares each transaction with a unique shard-scoped transaction identifier.
- **Phase 2 (`COMMIT PREPARED` / `ROLLBACK PREPARED`):** Commits across all 16 databases only if every shard succeeds; otherwise, performs an atomic global rollback across all prepared nodes.

```powershell
# Apply a DDL/DML migration atomically across all 16 shards
python migrate_cli.py db/migrations/add_rating_test.sql
```

### 2. Zero-Downtime Shard Rebalancing Tool (`rebalance_cli.py`)

Automates live migration of any shard (`db_0`–`db_f`) between PostgreSQL nodes (`postgres_00`–`postgres_03`) without interrupting API availability:

- **Logical Replication Setup:** Provisions target DB schema (`docs/schema.sql`), creates a `PUBLICATION` on the source node, and establishes a `SUBSCRIPTION` on the target node.
- **Synchronization Monitoring:** Polls `pg_subscription_rel` until all tables reach steady-state replication (`srsubstate = 'r'`).
- **Exclusive Write Lock:** Acquires `LOCK TABLE travel_plans, locations IN EXCLUSIVE MODE` on the source, drains final WAL changes, and synchronizes sequences.
- **Switchover (Replica → Master):** Drops the subscription on the target node, promoting it to an independent master.
- **Registry Update:** Updates the shard's target host in the central `shard_registry` database.
- **Source Decommissioning:** Revokes access and disables connections (`ALLOW_CONNECTIONS false`) on the old database, signaling running API instances to reload routing dynamically.

```powershell
# Migrate shard db_f from postgres_03 to postgres_01 with zero downtime
python rebalance_cli.py db_f postgres_01
```

---

## Core Entities

### TravelPlan

```typescript
{
  id: UUID // Generated on backend; last hex char selects shard (db_0..db_f)
  title: string
  description?: string
  start_date?: date
  end_date?: date
  budget?: decimal
  currency: string = 'USD'
  is_public: boolean = false
  version: integer = 1 // Optimistic locking
  created_at: timestamp
  updated_at: timestamp
}
```

### Location

```typescript
{
  id: UUID
  travel_plan_id: UUID // Co-location routing key & FK
  name: string
  address?: string
  latitude?: decimal
  longitude?: decimal
  visit_order: integer // Auto-incremented sequence
  arrival_date?: timestamp
  departure_date?: timestamp
  budget?: decimal
  notes?: text
  created_at: timestamp
}
```

---

## Implemented API Endpoints

### Travel Plans

- `GET /api/travel-plans` — Scatter-gather retrieval of all travel plans across all 16 shards with location counts.
- `POST /api/travel-plans` — Create a new travel plan routed to its target shard by UUID suffix.
- `GET /api/travel-plans/{id}` — Get full plan details including sorted locations (backed by `@alru_cache`).
- `PUT /api/travel-plans/{id}` — Update travel plan with optimistic locking version check (HTTP 409 on conflict).
- `DELETE /api/travel-plans/{id}` — Delete travel plan with cascade deletion of locations.

### Locations

- `POST /api/travel-plans/{id}/locations` — Add a location to a plan with automatic sequential ordering (`visit_order`).
- `PUT /api/locations/{id}` — Update single location details with parent plan locking.
- `DELETE /api/locations/{id}` — Remove a location from a travel plan.

### System & Health

- `GET /health` — Cluster-wide health check reporting active/total shards (16/16), database response latency, uptime, and overall service status (200 healthy / 503 degraded).

---

## Containerization & Deployment (Docker)

The application and 4-node PostgreSQL cluster are orchestrated using `Dockerfile` and `docker-compose.yml`:

- **Multi-Stage Build & Minimal Image:** Built via a multi-stage Dockerfile (target: runtime) running as non-root user `1000:1000` with `no-new-privileges:true` and tmpfs mounts (`/tmp`, `/var/run/postgresql`).
- **4-Node PostgreSQL Cluster:** Services `postgres_00` through `postgres_03` run `postgres:16-alpine` configured with `wal_level=logical`, `max_replication_slots=16`, `max_wal_senders=16`, and `max_prepared_transactions=100`.
- **Automated Shard Initialization:** `db/init-shards.sh` automatically provisions each node's assigned shard databases (`db_0`..`db_f`) and applies `docs/schema.sql` on first startup.
- **Persistent Storage:** Separate named volumes (`postgres_00_data` – `postgres_03_data`, `app_logs`) isolate storage per database node.
- **Resource Quotas & Health Checks:** Explicit CPU and memory limits (0.75 CPU / 768MB RAM per PostgreSQL node; 0.75 CPU / 512MB RAM for FastAPI) with `pg_isready` and `/health` probes.

### Quick Start with Docker Compose

#### 1. Configure Environment Variables

Copy `.env.example` to `.env` and set your database credentials:

```bash
cp .env.example .env
```

**Key environment variables:**

- `DB_USER`, `DB_PASSWORD` — PostgreSQL cluster credentials.
- `APP_PORT` — Host port mapped to the FastAPI container (default: 4567).

#### 2. Build and Start the Cluster

```bash
docker compose up -d --build
```

#### 3. Verify Cluster Health

```bash
curl http://localhost:4567/health
```

### Container Monitoring & Operations

```bash
docker compose ps

docker compose logs -f app

docker stats
```

---

## Concurrency & Distributed Data Patterns

- **Optimistic Locking:** Implemented on `travel_plans` via the `version` column to reject stale concurrent updates with HTTP 409 Conflict.
- **Parent-Level Versioning:** Location mutations increment the parent plan's version and `updated_at` within a single local shard transaction.
- **Two-Phase Commit (2PC):** Guarantees all-or-nothing schema and data migrations across all 16 databases.
- **Zero-Downtime Live Migration:** Combines PostgreSQL logical replication, table-level `EXCLUSIVE MODE` locks, and exception-driven routing refresh in `ShardManager`.

---

## Testing & Quality Assurance

### 1. Integration Tests (Hurl)

End-to-end functional, validation, cascade, and optimistic locking tests executed via Hurl (`tests/`):

```powershell
hurl --test --variables-file tests/variables.properties --variable host=http://localhost:4567 tests/crud.hurl tests/management.hurl tests/validation.hurl tests/race-conditions.hurl
```

### 2. Performance & Load Testing (Grafana k6)

Benchmarked under `tests/performance-tests/` against the 16-shard cluster at `http://localhost:4567` (100 VUs):

- **Point Operations (`GET /api/travel-plans/{id}`, `POST /api/travel-plans`):** Direct single-shard routing maintains 54.17 RPS and ~9.4 ms median latency.
- **Scatter-Gather & Tail Latency:** Multi-shard aggregation across 16 databases on a single host yields p(95) latency of 112 ms under 100 VUs.
- **Available Profiles:** `smoke-test.js`, `ci-performance-test.js`, `crud-load-test.js`, `read-heavy-load-test.js`, `write-heavy-load-test.js`, `location-management-load-test.js`, `realistic-user-journey-test.js`, `stress-test.js`, `spike-test.js`, `endurance-test.js`, and `validation-load-test.js`.

```bash
k6 run tests/performance-tests/smoke-test.js
```

---

## CI/CD Automation (GitHub Actions)

Continuous Integration is automated via `.github/workflows/performance-tests.yml`:

- **Cluster Provisioning:** Spins up the multi-container sharded environment.
- **Schema & Registry Initialization:** Instantiates all 16 shard databases and the replicated `shard_registry`.
- **Automated k6 Performance Verification:** Executes `ci-performance-test.js` against the live sharded API and enforces SLA thresholds (p(95) read < 600ms, write < 1200ms, error rate < 5%).