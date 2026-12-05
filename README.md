# 🌐 Segments Manager

![License](https://img.shields.io/badge/license-MIT-blue.svg)

A modern, containerized VLAN segment management system built with **FastAPI** and a **MongoDB** backend. Features a responsive web UI with dark mode, a RESTful API, comprehensive validation, health monitoring, and deployment options for Podman and Kubernetes/OpenShift.

Segments Manager is **decentralized and per-site**: VLAN IDs and EPG names are unique per site, enforced by a MongoDB unique index. There is no VRF and no external IPAM dependency.

---

## ✨ Features

- **Multi-site VLAN management** — manage segments across sites (site1, site2, …)
- **Automatic allocation** — atomically find and allocate an available segment for a cluster
  (a segment belongs to one cluster — except a `UPI` segment, which several clusters may share;
  one cluster may hold several segments)
- **Comprehensive validation** — site IP-prefix enforcement, CIDR/subnet rules, overlap detection, per-site VLAN & EPG uniqueness
- **MongoDB backend** — async (Motor) with atomic allocation and a short in-memory cache
- **CSV/Excel export** and real-time search
- **Responsive web UI** with light/dark themes
- **Health monitoring** — `/api/health` pings MongoDB

---

## 🏗️ Architecture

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

Clean architecture: **API** (`src/api`) → **Services** (`src/services`) → **DatabaseUtils** (`src/utils/database`) → **Mongo layer** (`src/database`), with **Pydantic models** and layered **validators**.

---

## 🚀 Quick Start

### Option 1: Direct Python

```bash
# Install dependencies
pip install -r requirements.txt

# Configure environment
cp .env.example .env
# Edit .env: MONGODB_URL, SITE_NETWORKS

# Run
python main.py           # http://localhost:8000
```

### Option 2: Container (Podman)

```bash
# Build + run
./run.sh deploy

# Or manually
podman build -t segments-manager:latest .
podman run -d --name segments-manager -p 8000:8000 --env-file .env segments-manager:latest
```

### Option 3: Kubernetes / OpenShift (Helm)

```bash
helm install segments-manager deploy/helm \
  --set mongodb.url="mongodb+srv://user:pass@cluster/..." \
  --set-json siteNetworks='{"site1": {"pool": "192.10.0.0/16"}}'
```

In a cluster, prefer defining `siteNetworks` once per environment rather than
per service, so nothing can disagree about the site list. The `--set-json` form
above is for standalone installs.

Use `--set mongodb.existingSecret=<name>` to source `MONGODB_URL` from an existing Secret instead.

---

## ⚙️ Configuration

### Environment Variables

```bash
# MongoDB (Required)
MONGODB_URL=mongodb://localhost:27017        # or mongodb+srv://... for Atlas
MONGODB_DB_NAME=segments-manager                 # optional (default: segments-manager)
MONGODB_LAYER2_COLLECTION=layer2_segments        # optional (default: layer2_segments)
APP_VERSION=v0.1.20                              # optional: reported in /openapi.json and /api/health (default: dev)

# Sites (Required) — the single source of truth for configured sites. JSON
# keyed by site name; the list of sites is derived from its keys.
#   pool  the CIDR every segment at that site must fall INSIDE
#   pool-exceptions  optional list of CIDRs accepted at that site DESPITE being
#         outside `pool` — the escape hatch for a legacy network, so one does
#         not have to widen the pool for every future segment. Exact CIDR match:
#         listing a /22 permits that /22, not the /24s inside it. Bypasses the
#         containment check only.
# Sub-keys this service does not recognise are ignored — another consumer may
# own them.
SITE_NETWORKS={"site1": {"pool": "192.10.0.0/16"}, "site2": {"pool": "193.51.0.0/16"}, "site3": {"pool": "194.52.0.0/16"}}

# Server (Optional)
SERVER_PORT=8000

# Auth
API_TOKEN=change-me-to-a-long-random-secret   # REQUIRED — the only credential for write requests
```

**Fail-fast validation**: the app crashes at startup if `MONGODB_URL` or `API_TOKEN` is unset, or if `SITE_NETWORKS` is missing, malformed, has a site without a `pool`, or defines pools that overlap each other. Invalid also covers a `pool-exceptions` that is not a list, or one holding a bad, non-IPv4, non-strict or duplicated CIDR, a mask outside /16–/31, a reserved range, or an entry overlapping any pool or other exception — every one of those would be an entry no segment could ever match. It also refuses to start if the superseded `SITE_PREFIXES` is set while `SITE_NETWORKS` is not — that combination means new code against a stale config.

---

## 📊 API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET  | `/api/segments` | List segments (filter by `site`, `allocated`) |
| GET  | `/api/segments/search?q=` | Search by cluster, EPG, VLAN, segment |
| POST | `/api/segments` | Create a segment *(auth)* |
| GET  | `/api/segments/by-segment?segment=` | Get one segment by CIDR |
| PATCH | `/api/segments` | Update a segment's DHCP flag *(auth)* |
| PUT  | `/api/segments/clusters` | Update cluster assignment — `type` required with a cluster, cleared on release; for `UPI`, `cluster_name` may be a list that replaces the current one *(auth)* |
| DELETE | `/api/segments?segment=` | Delete a segment by CIDR *(auth)* |
| POST | `/api/segments/bulk` | Bulk create *(auth)* |
| POST | `/api/segments/allocate` | Allocate any Available segment at a site to a cluster, as the given `type` *(auth)* |
| POST | `/api/segments/release` | Release a segment by CIDR (Allocated → Available, type cleared; idempotent). Optional `cluster_name` (UPI only) releases just that cluster *(auth)* |
| GET  | `/api/sites` | Configured sites |
| GET  | `/api/stats` | Per-site `total_segments` and `allocated` count |
| GET  | `/api/health` | Health check (MongoDB connectivity) |
| GET  | `/api/export/segments/{csv,excel}` | Export segments |
| GET  | `/api/layer2-segments` | List storage arrays with their attached clusters (filter by `site`, `status`, `vendor`, `storage_name`, `cluster_name`) |
| GET  | `/api/layer2-segments/by-storage-name?storage_name=` | Get one storage array |
| POST | `/api/layer2-segments` | Create a storage array `{vendor, site, storage_name, networks: [{vlan_id, segment}]}` — PowerFlex: exactly four VLAN → /16 networks *(auth)* |
| DELETE | `/api/layer2-segments?storage_name=` | Delete a storage array with no clusters attached *(auth)* |
| POST | `/api/layer2-segments/allocate` | Attach a cluster `{cluster_name, site, vendor, storage_name}` — carves a /24 out of each of the array's /16s, on the same VLANs; idempotent per (array, cluster); a cluster is on one array per vendor (409 otherwise), 503 when full *(auth)* |
| POST | `/api/layer2-segments/release` | Detach a cluster `{storage_name, cluster_name}`; its /24s become free (idempotent) *(auth)* |
| GET  | `/api/export/layer2-segments/csv` | Export layer 2, one row per array × cluster × VLAN |

Single-segment operations are keyed by the segment **CIDR** (the natural key — unique and immutable), never by a database id: reads and deletes take it as a `?segment=` query parameter, writes carry it in the request body.

**Read (`GET`) endpoints are open; every write (`POST`/`PUT`/`PATCH`/`DELETE`) requires the API token** as a `Authorization: Bearer <API_TOKEN>` header. The token is the only credential — there is no username/password login. Example:

```bash
# Create a segment
curl -X POST http://localhost:8000/api/segments \
  -H "Authorization: Bearer $API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"site":"site1","vlan_id":100,"epg_name":"EPG_PROD_01","segment":"192.168.1.0/24","dhcp":true}'

# Allocate for a cluster — segments are created typeless; the type is given here (required)
curl -X POST http://localhost:8000/api/segments/allocate \
  -H "Authorization: Bearer $API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"cluster_name":"web-cluster","site":"site1","type":"HC"}'

# Release it again — keyed by the segment CIDR
curl -X POST http://localhost:8000/api/segments/release \
  -H "Authorization: Bearer $API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"segment":"192.168.1.0/24"}'
```

---

## 🧪 Testing

Integration tests run against a **live server** (see [`tests/README.md`](tests/README.md)).

```bash
pip install pytest requests

# Against a locally running server (http://127.0.0.1:8000)
pytest tests/ -v

# Against a different target
SEGMENTS_MANAGER_URL=http://host:8000 pytest tests/ -v
```

The suite skips (rather than fails) if the server is unreachable, and cleans up
every segment and allocation it creates. To run against the container image with
a throwaway MongoDB, see [`tests/README.md`](tests/README.md).

### Dead-code check

CI's `check` job fails a push that adds an unused import, variable, function or
dependency, and the image is built only when it passes. Run the same commands
locally (Python 3.11; settings in `pyproject.toml`):

```bash
pip install -r requirements-dev.txt   # requirements.txt + ruff, vulture, deptry
ruff check      # unused imports (F401) and local variables (F841)
vulture         # unused functions, classes, attributes and variables
deptry .        # unused or undeclared dependencies in requirements.txt
```

Code a framework reaches by decorator or by name (a FastAPI route or middleware,
a Pydantic validator, a pytest fixture) is not flagged. When vulture flags such a
name, add it to `ignore_names` or `ignore_decorators` under `[tool.vulture]` in
`pyproject.toml` with a one-line reason; a dependency only another package loads
goes under `[tool.deptry.per_rule_ignores]`, likewise with a reason.

---

## 📦 Data Model

Collection `segments`:

```json
{
  "site": "site1",
  "vlan_id": 100,
  "epg_name": "EPG_PROD_01",
  "segment": "192.168.1.0/24",
  "dhcp": true,
  "cluster_name": null,
  "allocated_at": null
}
```

A `UPI` segment may be shared by several clusters, so its `cluster_name` is a list,
e.g. `["ocp4-upi-a", "ocp4-upi-b"]`; every other type's is a single string.

Indexes: unique `{site, vlan_id}`, unique `{segment}`, `{cluster_name}`, `{site}`.

Collection `layer2_segments` — one document per storage array, keyed by `storage_name`. The array's
`networks` are its vendor's VLAN → /16 pairs; each attached cluster holds one /24 carved out of every
network, on the same VLANs:

```json
{
  "vendor": "PowerFlex",
  "site": "site1",
  "storage_name": "pflex-s1-01",
  "networks": [
    {"vlan_id": 7,   "segment": "10.1.0.0/16"},
    {"vlan_id": 42,  "segment": "10.2.0.0/16"},
    {"vlan_id": 108, "segment": "10.3.0.0/16"},
    {"vlan_id": 215, "segment": "10.4.0.0/16"}
  ],
  "clusters": [
    {
      "cluster_name": "ocp4-prod-a",
      "allocated_at": "2026-11-30T18:00:00Z",
      "segments": [
        {"vlan_id": 7,   "segment": "10.1.2.0/24"},
        {"vlan_id": 42,  "segment": "10.2.2.0/24"},
        {"vlan_id": 108, "segment": "10.3.2.0/24"},
        {"vlan_id": 215, "segment": "10.4.2.0/24"}
      ]
    }
  ]
}
```

Array VLANs are unique per site and array networks never overlap; both are validated only against
other arrays (not the `segments` collection), with no site-pool rule. The API also serves `status`
(Allocated while any cluster is attached), `capacity` and `free`. Cluster /24s are carved only from
the offsets in `LAYER2_CLUSTER_OFFSETS` (default `2-254`: `10.1.2.0/24` .. `10.1.254.0/24`), so by default
a PowerFlex array holds 253 clusters. `LAYER2_EXCLUDED_SEGMENTS` (JSON, storage name → CIDRs) keeps more
subnets of a particular array out of allocation. A cluster takes the same /24 offset in every network,
so excluding `10.1.5.0/24` keeps offset 5 out of all four networks of that array.

---

## 📄 License

MIT
