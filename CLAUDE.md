# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**Segments Manager** is a production-grade network VLAN allocation and management system. It provides an intelligent API layer and web UI for allocating VLAN segments to clusters across multiple sites, with comprehensive validation. Segments are stored in **MongoDB**.

**Type**: FastAPI Web Application + REST API
**Primary Language**: Python 3.11
**Architecture Pattern**: Clean Architecture with service-oriented design
**Storage Backend**: MongoDB (via Motor async driver)
**Deployment**: Containerized (Podman/Docker), Kubernetes/OpenShift ready (Helm chart)

> **Decentralized, per-site model.** There is **no VRF** and **no centralized IPAM**. VLAN IDs and EPG names are unique **per site**. The database enforces this with a unique compound index `{site, vlan_id}`.

> **The segment CIDR is the natural key.** The `segment` field is globally unique (unique index) and immutable, and it is how the API identifies individual segments — reads/deletes take `?segment=<cidr>` as a query parameter, writes carry `segment` in the request body. The Mongo `ObjectId` is internal only; there are no `/api/segments/{id}` routes.

> **Every segment route lives under the plural `/api/segments`** (layer 2 entries are a separate resource under `/api/layer2-segments` — see below). That includes the two allocation actions, which replaced the old top-level `/api/allocate-segment` and `/api/release-segment`: `POST /api/segments/allocate` `{cluster_name, site, type}` and `POST /api/segments/release` `{segment}`. Allocate acts on the collection — it picks a member out of the available pool, so it names no CIDR. Release is keyed by the CIDR, since the CIDR is globally unique; it accepts **no** site or type (`extra="forbid"` rejects them). Its one optional field, `cluster_name`, applies to shared `UPI` segments only (400 for any other type): it removes that one cluster, and the segment goes `Allocated → Available` when its last cluster leaves. Release only ever performs `Allocated → Available`, and an already-`Available` segment is an idempotent 200 — the lifecycle has exactly two states, so release is total. Do not add a singular `/api/segment` prefix.

> **Both are POST, and that is deliberate.** `allocate` and `release` are RPC-style actions whose body only *names the target* (`{segment}`) — the change itself is encoded in the URL verb, not the payload. PUT/PATCH would claim the body is (or patches) a representation of a resource at that URL, but `/api/segments/release` serves no representation and cannot be GET. Contrast `PATCH /api/segments` `{segment, dhcp}`, which is correctly PATCH because its body carries the new field value. Do not "fix" these to PUT/PATCH.

> **Layer 2 is a separate resource under `/api/layer2-segments`, in its own collection, and its entity is the STORAGE ARRAY.** One document per array — `{vendor, site, storage_name, networks: [{vlan_id, segment}], clusters: [{cluster_name, allocated_at, segments: [{vlan_id, segment}]}]}` — stored in `MONGODB_LAYER2_COLLECTION` (default `layer2_segments`), never in `segments`. `storage_name` is the key (unique). Routes: `GET /api/layer2-segments` (filters `site`, `status`, `vendor`, `storage_name`, `cluster_name`), `GET …/by-storage-name?storage_name=`, `POST` create `{vendor, site, storage_name, networks}`, `DELETE ?storage_name=` (refused while clusters are attached), `POST …/allocate {cluster_name, site, vendor, storage_name}`, `POST …/release {storage_name, cluster_name}`, and `GET /api/export/layer2-segments/csv` (one row per array × cluster × VLAN). Rules:
> - **An array exposes its vendor's networks; clusters are carved out of them.** A PowerFlex has exactly four VLAN → /16 networks. Many clusters attach to one array; each gets one /24 out of EACH /16, on the SAME four VLANs — so VLANs repeat across an array's clusters by design. Allocate carves the lowest /24 offset free in every network (a cluster's four subnets line up: `10.1.N.0/24, 10.2.N.0/24, …`) and attaches the cluster with a conditional `$push` (cluster absent and subnets untaken), retrying with jittered backoff when a concurrent attach wins. It is idempotent per `(storage_name, cluster_name)`; a full array is a 503. **There is no `owner`.** Clusters used to carry one (free-form, with a 409 on a mismatch and Any owner / OCP / Redbull tabs in the UI); it was retired from the API, the CSV and the UI. The request models forbid extra fields, so a caller still sending `owner` gets a 422, and `ensure_layer2_indexes()` unsets `clusters.$[].owner` from stored arrays on startup. Do not reintroduce it. A cluster attaches to at most ONE array per vendor (409 naming the array it is on) — enforced by the partial multikey unique index `{vendor, clusters.cluster_name}`, so concurrent attaches to two arrays can't both win. Release `$pull`s the cluster and frees its offset for reuse.
> - **The allocatable /24s are configured, not hardcoded.** `LAYER2_CLUSTER_OFFSETS` (env, inclusive `FIRST-LAST`, default `2-254`) is the range of offsets handed out — for a PowerFlex /16 the third octet, so `x.x.2.0/24` .. `x.x.254.0/24` and never `.0`, `.1` or `.255`. `LAYER2_EXCLUDED_SEGMENTS` (env, JSON `{"<storage_name>": ["<cidr>", ...]}`, default none) takes more subnets out of a particular array even though they are in range. A cluster holds the SAME offset in every network, so an excluded CIDR keeps every offset it overlaps out of ALL the array's networks (excluding `10.1.5.0/24` also keeps `10.2.5.0/24`, … free); a CIDR outside the array's networks, or a storage name with no array, excludes nothing. `_slots(array)` = range minus exclusions. Both are parsed in `settings.py` and checked at startup (`validate_layer2_config`, fail-fast: a bad range, a range not fitting a vendor profile, bad JSON, or a bad/non-strict/non-IPv4 CIDR). `capacity` is `len(_slots)`; `free` counts taken offsets, not clusters, so a cluster attached outside the allocatable offsets (before the config was set or changed) does not use up a slot. Changing either never moves attached clusters. The tests read the same variables; the exclusions test runs only when `LAYER2_EXCLUDED_SEGMENTS` names `it-excluded-array` (see `tests/README.md`).
> - **The network count and prefix lengths are the vendor's rule.** `LAYER2_VENDOR_PROFILES` in `config/constants.py` is the only place they live (PowerFlex: `network_count` 4, `network_prefix` 16, `cluster_prefix` 24); the `Layer2Vendor` Literal is derived from it. A new vendor is a new profile — nothing else (UI included) may assume 4, /16 or /24. VLANs and subnets are always stored as PAIRS so a VLAN can never drift from its subnet.
> - **Independent of layer 3.** Arrays are checked only against other arrays: an array VLAN is unique per site across arrays (unique multikey index `{site, networks.vlan_id}` + an in-array duplicate check the index cannot do), and networks may not overlap any other array's, at any site. **No site-pool containment** — only format (`validate_network_address`), mask, reserved-range and size checks. Cluster subnets are correct by construction.
> - **`clusters` is allocation state.** Rejected on create (`extra="forbid"`); there is no stored status — the API derives `status` (Allocated while any cluster is attached), `capacity` and `free`.
> - **No conversion of earlier layer 2 shapes.** Startup only drops the superseded indexes; it does not convert old documents. Clear any pre-array documents before deploying onto a database that has them.

---

## Development Commands

### Local Development Setup

```bash
# 1. Create and activate virtual environment
python -m venv .venv
source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Configure environment
cp .env.example .env
# Edit .env: set MONGODB_URL, SITE_NETWORKS

# 4. Run
python main.py            # serves http://localhost:8000
```

### Required Environment Variables

```bash
MONGODB_URL="mongodb://localhost:27017"          # or mongodb+srv://... for Atlas — REQUIRED (fail-fast if unset)
MONGODB_DB_NAME="segments-manager"                    # optional, default: segments-manager
SITE_NETWORKS='{"site1": {"pool": "192.10.0.0/16", "pool-exceptions": ["172.20.4.0/22"]}, "site2": {"pool": "193.51.0.0/16"}, "site3": {"pool": "194.52.0.0/16"}}'  # REQUIRED. JSON site topology; the single source of truth for
                                                    # configured sites; SITES is derived from its keys (no separate var)
API_TOKEN="<long-random-secret>"                   # REQUIRED (fail-fast) — Bearer token for write requests
MONGODB_LAYER2_COLLECTION="layer2_segments"        # optional, default: layer2_segments
LAYER2_CLUSTER_OFFSETS="2-254"                     # optional, default 2-254: the layer 2 /24 offsets (third octet
                                                    # of a PowerFlex /16) allocated to clusters, inclusive
LAYER2_EXCLUDED_SEGMENTS='{"pflex-s1-01": ["10.1.5.0/24"]}'  # optional: per-array subnets never allocated
APP_VERSION="v0.1.20"                              # optional (chart sets it to the image tag): served as the
                                                    # OpenAPI info.version and in /api/health; default "dev"
```

> **This service triggers nothing.** It used to fire a best-effort `POST {WORKFLOWS_API_URL}/...` after every segment creation, which left the creation itself outside Temporal — invisible in the Temporal UI, and silently skipped whenever that call failed. **The direction is now reversed:** an operator POSTs the segment definition to the Cluster Orchestrator's workflow API, and its initialize-segment workflow calls `POST /api/segments` here as a durable, retried step. So `WORKFLOWS_API_URL` and `src/services/workflow_client.py` are gone, and this service is a plain dependency of that workflow. `POST /api/segments` and `POST /api/segments/bulk` still work exactly as before for direct use.

> **API authentication.** `GET`/`HEAD` requests are open (the read-only web UI needs no auth). Every mutating request (`POST`/`PUT`/`PATCH`/`DELETE`) under `/api/*` must present the API token as `Authorization: Bearer <API_TOKEN>`. The token is the **only** credential — there is no username/password login, session, or cookie (all removed). Enforcement is centralized in one middleware in `src/app.py` (fail-closed — new write routes are protected automatically); there are no per-route auth dependencies. The token check (`verify_api_token`) uses a constant-time comparison.

### Testing

Integration tests in `tests/` run against a **live server** over HTTP (they skip
if it's unreachable, and clean up everything they create). See `tests/README.md`.

```bash
pip install pytest requests
pytest tests/ -v                                   # target http://127.0.0.1:8000
SEGMENTS_MANAGER_URL=http://host:8000 pytest tests/ -v # target elsewhere
```

The server under test must be configured with
`SITE_NETWORKS='{"site1": {"pool": "192.10.0.0/16", "pool-exceptions": ["172.20.4.0/22"]}, "site2": {"pool": "193.51.0.0/16"}, "site3": {"pool": "194.52.0.0/16"}}'`. To test the container image, run a
throwaway MongoDB + the image on a shared podman network (see `tests/README.md`).

### Dead-code check (CI gates the image build on it)

`.github/workflows/build.yml`'s `check` job runs these on every push, and `build` needs
it, so an unused import, variable, function or dependency never becomes an image. Run
them before pushing (Python 3.11; settings in `pyproject.toml`, which holds tool
settings only):

```bash
pip install -r requirements-dev.txt   # requirements.txt + ruff, vulture, deptry (exact pins)
ruff check && vulture && deptry .
```

Delete what they flag. Code a framework reaches by decorator or by name (routes and
middleware, Pydantic validators and fields, pytest fixtures) goes in `[tool.vulture]`'s
`ignore_decorators` / `ignore_names`, a dependency only another package loads in
`[tool.deptry.per_rule_ignores]`, each with a one-line reason.

### Container Deployment (Podman)

```bash
./run.sh deploy      # build + start
./run.sh build|start|stop|restart|logs|status|test|clean
```

The project uses **Podman**, not Docker (all scripts use `podman`).

### Helm / Kubernetes

Chart in `deploy/helm/`. Set `mongodb.url` (stored in a generated Secret) or point at an existing secret via `mongodb.existingSecret`/`mongodb.existingSecretKey`. Non-sensitive config (`SITE_NETWORKS`, `MONGODB_DB_NAME`, server/log settings, `config.workflowsApiUrl`) is in a ConfigMap.

---

## Architecture Overview

```
┌─────────────────────────────────────────────┐
│                Segments Manager                  │
│  API + Business Logic + Validation + Web UI  │
└───────────────────────┬──────────────────────┘
                        │ Motor (async)
                        ▼
┌─────────────────────────────────────────────┐
│                  MongoDB                     │
│      collection: segments (per-site)         │
└─────────────────────────────────────────────┘
```

### Key Architectural Decisions

1. **MongoDB backend** via Motor (`AsyncIOMotorClient`). No ORM — plain async collection calls.
2. **Clean Architecture** — distinct layers:
   - API (`src/api/routes.py`)
   - Services (`src/services/`)
   - Database utils (`src/utils/database/`) → Mongo layer (`src/database/`)
   - Models (`src/models/schemas.py`)
   - Validators (`src/utils/validators/`)
3. **Async throughout** — all I/O is `async`/`await` on Motor.
4. **Atomic allocation** — `allocate_segment()` uses `find_one_and_update(..., return_document=AFTER)` so concurrent callers can never receive the same segment.
5. **Short in-memory cache** — the full segments list is cached (60s TTL) with in-flight request de-duplication (`src/database/cache.py`); invalidated on every write.
6. **Fail-fast config** — missing `MONGODB_URL`, missing `API_TOKEN`, an invalid `LAYER2_CLUSTER_OFFSETS` or `LAYER2_EXCLUDED_SEGMENTS`, or an invalid `SITE_NETWORKS` crashes at startup. Invalid covers: unset, unparseable, a site with no `pool`, a non-strict or non-IPv4 CIDR, sites differing only by case, pools that overlap each other, and a `pool-exceptions` that is not a list, or one holding a bad, non-IPv4, non-strict or duplicated CIDR, a mask outside /16–/31, a reserved range, or an entry overlapping any pool or other exception. Setting the superseded `SITE_PREFIXES` while `SITE_NETWORKS` is unset also aborts — that combination means new code against a stale ConfigMap.
7. **No outbound calls** — this service talks to MongoDB and nothing else. The orchestrator calls *in* (create, allocate); it is never called *from* here.

---

## Directory Structure

```
segments_2/
├── main.py                 # Entry point (delegates to src/run.py)
├── requirements.txt        # fastapi, uvicorn, pydantic, motor, pymongo, pandas, openpyxl, python-dotenv
├── requirements-dev.txt    # requirements.txt + the dead-code check (ruff, vulture, deptry)
├── pyproject.toml          # settings of those three tools only (not a package)
├── Dockerfile
├── .env.example
├── run.sh                  # Podman deployment script
│
├── src/
│   ├── run.py              # uvicorn startup
│   ├── app.py              # FastAPI app, lifespan (init/close storage), middleware, static
│   │
│   ├── api/routes.py       # All REST endpoints
│   ├── config/
│   │   ├── settings.py     # Env vars, site-prefix parsing & validation, logging
│   │   └── constants.py    # Layer 2 vendor profiles, the UPI type, subnet/field constraints
│   │
│   ├── database/           # MongoDB layer
│   │   ├── __init__.py         # Public API: init/close_storage + segment ops
│   │   ├── mongo_client.py     # AsyncIOMotorClient init, get_db(), get_segments_collection()
│   │   ├── mongo_storage.py    # init_storage() (creates indexes) + close_storage()
│   │   ├── mongo_segments.py   # get/create/update/delete/allocate segment functions
│   │   ├── mongo_layer2.py     # layer 2 entries (own collection, own indexes, no cache)
│   │   ├── mongo_utils.py      # _doc_to_segment (ObjectId→str), _to_object_id (str→ObjectId, HTTP 400)
│   │   └── cache.py            # TTL cache + in-flight request coalescing
│   │
│   ├── models/schemas.py   # Pydantic models (extra="forbid" on request models)
│   │
│   ├── services/           # Business logic
│   │   ├── allocation_service.py   # allocate/release VLAN
│   │   ├── segment_service.py      # segment CRUD + bulk import
│   │   ├── layer2_service.py       # layer 2 entries: CRUD + allocate/release
│   │   ├── stats_service.py        # statistics + health check (pings MongoDB)
│   │   ├── export_service.py       # CSV/Excel export
│   │   └── logs_service.py
│   │
│   └── utils/
│       ├── validators/          # input, network, organization, layer2 validators
│       ├── database/            # DatabaseUtils facade over the Mongo layer
│       ├── error_handlers.py    # handle_db_errors, retry_on_network_error, db_operation
│       └── time_utils.py
│
├── static/                 # Web UI (html/css/js)
├── tests/                  # pytest integration tests
├── deploy/helm/            # Helm chart
└── deploy/scripts/         # Podman air-gap build/load scripts
```

---

## MongoDB Data Model

Collection: **`segments`**

```python
{
    "_id":          ObjectId,        # internal only — never part of the API surface
    "type":         str | None,      # "MCE" | "INVENTORY" | "HC" | "PXE" | "UPI" | "HUB" — ALLOCATION state:
                                     # None while Available, set by allocate, cleared by release
    "site":         str,             # e.g. "site1"
    "vlan_id":      int,             # 1–4094
    "epg_name":     str,
    "segment":      str,             # CIDR, e.g. "192.168.1.0/24" — the natural key (unique + immutable)
    "dhcp":         bool,            # defaults to True on creation; the only in-place-editable field (PATCH /api/segments)
    "cluster_name": str | list[str] | None,  # None = available; one cluster name — a LIST for type UPI
    "allocated_at": datetime | None, # set on allocation; returned by the allocation API
    "status":       str,             # "Available" | "Allocated" — server-managed lifecycle,
                                     # the SOLE record of allocation state (the legacy `released` /
                                     # `released_at` pair was derivable from it and has been dropped;
                                     # init_storage() unsets it from existing documents)
}
```

> **`type` is ALLOCATION state, like `cluster_name` — an Available segment has none.** It is one of `MCE`, `INVENTORY`, `HC`, `PXE`, `UPI`, `HUB`, enforced by a Pydantic `Literal` (422 on any other value), and it exists only on an Allocated segment. **Rejected on create** (`Segment` has no `type`; `extra="forbid"` answers 422): a segment is not born as any kind, it joins its site's one shared Available pool. **Required** on `POST /api/segments/allocate`: the allocator must never guess which kind of segment a caller wants — but the type does NOT narrow the search, it is stamped onto whichever Available segment is chosen, in the same atomic update that allocates it. Release clears it with the cluster (release takes no type — the CIDR identifies the allocation). `PUT /api/segments/clusters` is a manual allocation edit and follows the same rule: `type` is required with a `cluster_name` and refused without one. The invariant is **Available ⇔ `type` is None**; `init_storage()` enforces it on existing data by nulling the type of every non-Allocated segment. (Type used to be fixed at creation — defaulting to `HC` — with per-type pools and a `PUT /api/segments/type` conversion endpoint the orchestrator's convert-segment workflow used to re-type spare segments between them. With one shared pool there is nothing to convert, so the endpoint and the workflow are gone. Do not reintroduce a creation-time type.)

> **`UPI` is the one segment type several clusters may share, and its `cluster_name` is a list.** Shared segments were retired for every type (a comma-separated `cluster_name` string) and brought back for UPI alone, as a real JSON list — `["ocp4-upi-a", "ocp4-upi-b"]`; every other type's `cluster_name` stays a single string, and a list for them is a 422. The UPI segments are entered by hand: `PUT /api/segments/clusters` `{segment, type: "UPI", cluster_name: [...]}` **replaces** the list (to add a cluster, send the current list plus the new one; an empty list releases). `POST /api/segments/release` `{segment, cluster_name}` removes one cluster (`$pull`), and releases the segment when the list empties; without `cluster_name` it frees every cluster. `POST /api/segments/allocate` with type UPI still takes a fresh segment and stores `[cluster_name]` — it never joins an existing one. The cluster filter (`_segment_matches`, allocation idempotency, search) is a membership test, via `segment_clusters()`. `init_storage()` wraps a legacy string-form UPI `cluster_name` in a list; it selects with `$expr`/`$type`, because a query `{"$type": "string"}` also matches an array OF strings and would re-wrap every list on every startup. Consumers reading `cluster_name` must accept a list for UPI (cluster-navigator compares it to its own name).

> **There is ONE `INVENTORY` type, and a cluster's inventory network is identified by its cluster name.** It was briefly split into `INVENTORY_REDFISH` and `INVENTORY_IPMI`, on the reasoning that Ironic reaches a Redfish BMC on one network and a UCS-managed blade over IPMI on another, so an MCE would hold up to two inventory allocations. Reverted: the team keeps ONE inventory scope per cluster rather than two per MCE to allocate, track and keep in step. Consumers — `install-server` in the workflows monorepo is the only one — look the segment up by `(cluster_name, type=INVENTORY)`, which the allocation idempotency already makes unique per cluster and site. Any allocation still carrying a split value must be re-typed to `INVENTORY`: the `Literal` rejects the old values, so a stored `"INVENTORY_REDFISH"` fails response validation rather than being quietly served.

> **A new segment is born `Available`.** The lifecycle is two-way and has exactly two states: `Available → Allocated → Available`. `allocate_segment()` only considers segments with `status: "Available"`. (There used to be a third, `Locked`, which every new segment started in until the orchestrator's firewall workflow opened its rules and called `POST /api/segments/unlock`. Every firewall is open now, so that status, that endpoint, the two `segment-connectivity-*` endpoints and the `segment_connectivity_*` fields are all gone. Do not reintroduce a status that blocks allocation without a mechanism that clears it.)


**Indexes** (created in `init_storage()`):
- `unique({site: 1, vlan_id: 1})` — one VLAN ID per site
- `unique({segment: 1})` — globally unique CIDR
- `{cluster_name: 1}` — allocation lookups
- `{site: 1}` — site filtering
- `{site: 1, status: 1}` — the atomic allocator's selector (Available segments have no type to filter on; supersedes the per-type `{site, type, status}` index, which `init_storage()` drops)

Collection **`layer2_segments`** (see the layer 2 callout at the top) — indexes created by `ensure_layer2_indexes()`, called from `init_storage()`:
- `unique({storage_name: 1})` — `array_storage_name_unique`
- `unique({site: 1, "networks.vlan_id": 1})` — multikey; an array VLAN is unique per site across arrays
- `unique({"networks.segment": 1})` — exact-duplicate backstop (overlaps are checked in the service)
- `{"clusters.cluster_name": 1}` — the `cluster_name` list filter
- `unique({vendor: 1, "clusters.cluster_name": 1})`, partial on `clusters.cluster_name` existing — one array per vendor per cluster (partial, or every empty array would index as `(vendor, null)` and collide)
- Superseded, dropped on startup if present: every index of the earlier per-entry models (`_SUPERSEDED_INDEXES` in `mongo_layer2.py`)

**ObjectId rule**: `_id` is internal. Outbound segment dicts convert it via `str(...)` (`_doc_to_segment`), but the API never accepts an id — services resolve segments by their CIDR (`get_segment_by_segment`, 404 if unknown) and only then use the resolved `_id` for the Mongo write.

---

## Request Flow — Allocating a Segment

```
POST /api/segments/allocate  {cluster_name, site, type}
    ↓ routes.py → AllocationService.allocate_segment()
    ├─ validators: site, cluster_name
    ├─ DatabaseUtils.find_existing_allocation()  → idempotent per (cluster, site, type)
    └─ DatabaseUtils.find_and_allocate_segment() → allocate_segment() atomic find_one_and_update
         on {site, status: Available}, $set {status: Allocated, type, cluster_name, allocated_at}
    ↓
Return VLANAllocationResponse
```

---

## Validation Architecture

Defense-in-depth in `src/utils/validators/`:

- **input_validators.py** — site (must be in `SITES`), VLAN ID (1–4094), EPG name (≤64 chars, safe charset), cluster name.
- **network_validators.py** — CIDR format & strict network address, **site pool containment** (`get_site_pool(site)`, `network.subnet_of(pool)`) with the exact-match `pool-exceptions` escape hatch (`get_site_pool_exceptions(site)`, `network in exceptions`), subnet mask /16–/31, reserved-range rejection, overlap detection.
- **organization_validators.py** — allocation state (can't delete allocated), **EPG-name uniqueness per site**.

VLAN uniqueness is enforced both at the app level (`check_vlan_exists(site, vlan_id)`) and by the Mongo unique index.

---

## Adding New Features

1. **Models** (`schemas.py`) — add Pydantic schema (keep `extra="forbid"` on request bodies).
2. **Validators** (`utils/validators/`) — add rules.
3. **Mongo layer** (`database/mongo_segments.py`) — add DB operations.
4. **DatabaseUtils** (`utils/database/`) — expose via the facade.
5. **Service** (`services/`) — business logic.
6. **Routes** (`api/routes.py`) — endpoint.
7. **Frontend** (`static/`) — UI if needed.

---

## Notes for Claude

1. **Production application** — emphasize reliability, validation, error handling.
2. **MongoDB is the source of truth** — all data ops go through the Motor layer in `src/database/`.
3. **No VRF, no external/centralized IPAM** — the app is decentralized and per-site. Do not reintroduce either concept.
4. **Fail-fast config** — `MONGODB_URL`, `API_TOKEN`, and a valid `SITE_NETWORKS` are required at startup. `SITES` is not a separate env var — it's derived from `SITE_NETWORKS`' keys.
5. **Async throughout** — everything touching the DB is `async`.
6. **Invalidate cache on writes** — call `invalidate_cache(CACHE_KEY_SEGMENTS)` after modifications (the Mongo write functions already do this).
7. **Wrap service methods** with `@handle_db_errors` + `@retry_on_network_error` + `@log_operation_timing` (or the combined `@db_operation`).
8. **Site pool containment** is a core validation rule: every segment must be a subnet of its site's configured `pool` (e.g. site1 ⇒ inside `192.10.0.0/16`). A segment equal to the whole pool is permitted. The ONE documented exemption is `pool-exceptions`, an optional per-site list inside `SITE_NETWORKS` naming out-of-pool CIDRs to accept — the alternative being to widen the pool, which loosens containment for every future segment to admit one legacy network. It is **exact CIDR equality, never `subnet_of`**: listing `172.20.4.0/22` permits that `/22` and none of the `/24`s inside it. It bypasses containment ALONE — mask range, reserved ranges, broadcast, overlap and vlan/name uniqueness all still run. Because it is the only way a segment can now escape its pool, `settings._find_overlaps` rejects at startup any entry overlapping a pool or another entry; that check is what used to come free from containment.
9. **The segment CIDR is the API identifier** — single-segment endpoints are keyed by `segment` (query param for GET/DELETE, body field for writes), never by ObjectId. `_id` stays internal (str on the way out, resolved via CIDR lookup on the way in).
10. **Layer 2 is its own collection and resource** — never store layer 2 data in `segments` or validate it against layer 3 (see the layer 2 callout). The UI's Layer 2 view (header tab, at `/layer2` — the server returns the same page for `/` and `/layer2`, and the UI switches views with `history.pushState`) shows one standalone row per (array, cluster) — nothing merged across rows, an array with no clusters has no row, there is no Status column or status filter (every row is an allocation; the CSV button exports with `status=Allocated` to match), and the array's own /16 networks are not shown; pair lists render as fixed-width VLAN→subnet grids (sized for 3-digit VLANs and 3-digit octets) and must work for any pair count. Both tables share the per-table column tools (`createTableContext` / `bindTableTools` in `app.js`).

---

## Dependencies

**Python 3.11+**. Key packages (`requirements.txt`):
`fastapi`, `uvicorn[standard]`, `pydantic` (v2), `pandas`, `openpyxl`, `motor`, `pymongo`, `python-dotenv` (loads `.env` for local dev; real env vars take precedence).

No route takes a form or a file upload, so `python-multipart` is not installed: a route that declares `Form(...)` or `File(...)` must add it back to `requirements.txt` (FastAPI refuses to start without it).

`pytest` is used for tests (install separately if not present). `requirements-dev.txt` adds the dead-code check (see "Dead-code check" above).

> Note: the pinned `pydantic`/`pandas` versions build cleanly on Python 3.11 (the container base). They do **not** build on Python 3.14 — use the container or a 3.11 venv for a faithful environment.

---

**Maintainer**: Segments Manager Team
