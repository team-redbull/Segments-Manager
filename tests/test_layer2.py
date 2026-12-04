"""Layer 2 storage arrays — integration tests (live server, see conftest.py).

A layer 2 entry is one STORAGE ARRAY (storage_name, unique) with its vendor's
networks — PowerFlex: four VLAN -> /16 pairs — and the clusters attached to it,
each holding one /24 carved out of every network, on the same VLANs. Covers:
  * the vendor decides the network count and prefix lengths
  * network validation, against the array itself and other arrays
  * independence from the layer 3 segments, and no site-pool containment
  * attach (allocate): carving, idempotency, many clusters per array, one
    array per vendor per cluster (also under concurrency), a full array,
    the configured offset range and per-array exclusions
  * release, delete, list filters, CSV export, auth
  * the served OpenAPI schema matches the API
"""

import csv
import io
import json
import ipaddress
import itertools
import os
import random
import uuid

import pytest
import requests

from conftest import API, BASE_URL, AUTH_HEADERS, TIMEOUT, next_vlan, cidr_for

L2 = f"{API}/layer2-segments"

# The /24 offsets the server hands to clusters — must match its
# LAYER2_CLUSTER_OFFSETS (same variable, same default).
FIRST_OFFSET, LAST_OFFSET = (
    int(x) for x in (os.getenv("LAYER2_CLUSTER_OFFSETS") or "2-254").split("-")
)
CAPACITY = LAST_OFFSET - FIRST_OFFSET + 1

# Per-array exclusions — must match the server's LAYER2_EXCLUDED_SEGMENTS. The
# exclusions test runs only when it names EXCLUDED_ARRAY (see tests/README.md).
EXCLUDED_ARRAY = "it-excluded-array"
EXCLUDED_NETWORKS = ["10.250.0.0/16", "10.251.0.0/16", "10.252.0.0/16", "10.253.0.0/16"]
EXCLUDED = json.loads(os.getenv("LAYER2_EXCLUDED_SEGMENTS") or "{}").get(EXCLUDED_ARRAY)

# Layer 2 has no site-pool rule. Each test /16 is unique to the run: a random
# start keeps a crashed run's leftovers from colliding with the next one.
_net_counter = itertools.count(random.randint(0, 20000))
_vlan_counter = itertools.count(random.randint(100, 2400))


def next_network() -> str:
    while True:
        n = next(_net_counter)
        first = 20 + (n // 256) % 180
        if first != 127:
            return f"{first}.{n % 256}.0.0/16"


def networks(n=4):
    return [{"vlan_id": next(_vlan_counter), "segment": next_network()} for _ in range(n)]


def _storage(prefix="it-pflex"):
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _cluster():
    return f"it-cluster-{uuid.uuid4().hex[:6]}"


def _get(storage):
    return requests.get(f"{L2}/by-storage-name", params={"storage_name": storage}, timeout=TIMEOUT)


def _allocate(cluster, storage, site="site1", vendor="PowerFlex"):
    return requests.post(
        f"{L2}/allocate",
        json={"cluster_name": cluster, "site": site, "vendor": vendor, "storage_name": storage},
        headers=AUTH_HEADERS, timeout=TIMEOUT,
    )


def _release(storage, cluster):
    return requests.post(f"{L2}/release", json={"storage_name": storage, "cluster_name": cluster},
                         headers=AUTH_HEADERS, timeout=TIMEOUT)


def _delete(storage):
    return requests.delete(L2, params={"storage_name": storage}, headers=AUTH_HEADERS, timeout=TIMEOUT)


def _offset(segment, network):
    """Which /24 of the /16 a cluster subnet is."""
    sub, net = ipaddress.ip_network(segment), ipaddress.ip_network(network)
    assert sub.subnet_of(net), (segment, network)
    return (int(sub.network_address) - int(net.network_address)) >> 8


@pytest.fixture
def array_factory():
    """Create arrays; detach every cluster and delete each array on teardown."""
    created = []

    def _create(**body):
        body.setdefault("vendor", "PowerFlex")
        body.setdefault("site", "site1")
        body.setdefault("storage_name", _storage())
        body.setdefault("networks", networks())
        r = requests.post(L2, json=body, headers=AUTH_HEADERS, timeout=TIMEOUT)
        if r.status_code == 200:
            created.append(body["storage_name"])
        return r

    yield _create

    for storage in created:
        try:
            got = _get(storage)
            if got.status_code == 200:
                for c in got.json()["clusters"]:
                    _release(storage, c["cluster_name"])
            _delete(storage)
        except requests.RequestException:
            pass


# ---------------------------------------------------------------------------
class TestArrayCreate:
    def test_create_get_list_delete(self, array_factory):
        storage = _storage()
        nets = networks()
        r = array_factory(storage_name=storage, networks=nets)
        assert r.status_code == 200, r.text

        a = _get(storage).json()
        assert a["vendor"] == "PowerFlex" and a["site"] == "site1"
        assert a["networks"] == nets  # order and pairing preserved
        assert a["clusters"] == []
        assert a["status"] == "Available"
        assert a["capacity"] == CAPACITY and a["free"] == CAPACITY

        listed = requests.get(L2, params={"storage_name": storage}, timeout=TIMEOUT).json()
        assert [x["storage_name"] for x in listed] == [storage]

        assert _delete(storage).status_code == 200
        assert _get(storage).status_code == 404

    def test_site_is_stored_canonical(self, array_factory):
        storage = _storage()
        assert array_factory(storage_name=storage, site="SITE2").status_code == 200
        assert _get(storage).json()["site"] == "site2"

    def test_powerflex_needs_exactly_four_networks(self, array_factory):
        for n in (3, 5):
            r = array_factory(networks=networks(n))
            assert r.status_code == 400, r.text
            assert "exactly 4 networks" in r.json()["detail"]

    def test_powerflex_networks_are_16s(self, array_factory):
        nets = networks()
        nets[2]["segment"] = nets[2]["segment"].replace(".0.0/16", ".7.0/24")
        r = array_factory(networks=nets)
        assert r.status_code == 400 and "/16" in r.json()["detail"]

    def test_duplicate_storage_name_rejected(self, array_factory):
        storage = _storage()
        assert array_factory(storage_name=storage).status_code == 200
        r = array_factory(storage_name=storage)
        assert r.status_code == 400 and "already exists" in r.json()["detail"]

    def test_unknown_vendor_rejected(self, array_factory):
        assert array_factory(vendor="NetApp").status_code == 422

    @pytest.mark.parametrize("field,value", [("clusters", []), ("owner", "OCP"), ("segments", [])])
    def test_unknown_fields_rejected(self, array_factory, field, value):
        assert array_factory(**{field: value}).status_code == 422

    def test_invalid_site(self, array_factory):
        assert array_factory(site="nowhere").status_code == 400

    def test_invalid_storage_name(self, array_factory):
        assert array_factory(storage_name="bad name!").status_code == 400

    def test_get_unknown_404(self):
        assert _get("no-such-array").status_code == 404


class TestArrayNetworkValidation:
    def test_duplicate_vlan_within_array(self, array_factory):
        nets = networks()
        nets[1]["vlan_id"] = nets[0]["vlan_id"]
        r = array_factory(networks=nets)
        assert r.status_code == 400 and "more than once" in r.json()["detail"]

    def test_duplicate_network_within_array(self, array_factory):
        nets = networks()
        nets[1]["segment"] = nets[0]["segment"]
        r = array_factory(networks=nets)
        assert r.status_code == 400 and "overlaps" in r.json()["detail"]

    def test_vlan_reuse_across_arrays_same_site_rejected(self, array_factory):
        first = networks()
        assert array_factory(networks=first).status_code == 200
        nets = networks()
        nets[2]["vlan_id"] = first[0]["vlan_id"]
        r = array_factory(networks=nets)
        assert r.status_code == 400 and "already used" in r.json()["detail"]

    def test_vlan_reuse_across_sites_allowed(self, array_factory):
        first = networks()
        assert array_factory(site="site1", networks=first).status_code == 200
        nets = networks()
        nets[0]["vlan_id"] = first[0]["vlan_id"]
        assert array_factory(site="site2", networks=nets).status_code == 200

    def test_network_overlap_across_arrays_rejected_any_site(self, array_factory):
        first = networks()
        assert array_factory(site="site1", networks=first).status_code == 200
        nets = networks()
        nets[3]["segment"] = first[0]["segment"]
        r = array_factory(site="site3", networks=nets)
        assert r.status_code == 400 and "overlaps" in r.json()["detail"]

    @pytest.mark.parametrize("bad", ["127.5.0.0/16", "10.1.1.0/16", "10.1.0.0", "fd00::/64"])
    def test_bad_network_rejected(self, array_factory, bad):
        nets = networks()
        nets[0]["segment"] = bad
        assert array_factory(networks=nets).status_code == 400

    def test_independent_of_layer3(self, array_factory, segment_factory):
        """A layer 3 segment's VLAN and subnet don't block an array."""
        v = next_vlan()
        cidr = cidr_for("site1", v)  # a /24 inside site1's 192.10.0.0/16 pool
        l3 = segment_factory(site="site1", vlan_id=v, epg_name=f"EPG_{uuid.uuid4().hex[:8]}", segment=cidr)
        assert l3.status_code == 200, l3.text
        nets = networks()
        nets[0] = {"vlan_id": v, "segment": str(ipaddress.ip_network(cidr).supernet(new_prefix=16))}
        storage = _storage()
        r = array_factory(storage_name=storage, site="site1", networks=nets)
        assert r.status_code in (200, 400), r.text
        # 400 only if another test run's array already holds 192.10.0.0/16
        if r.status_code == 400:
            assert "storage array" in r.json()["detail"]


class TestAttach:
    def test_attach_carves_one_24_per_network_on_the_array_vlans(self, array_factory):
        storage = _storage()
        nets = networks()
        assert array_factory(storage_name=storage, networks=nets).status_code == 200

        cluster = _cluster()
        r = _allocate(cluster, storage)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["cluster_name"] == cluster and "owner" not in data
        assert data["storage_name"] == storage and data["vendor"] == "PowerFlex" and data["allocated_at"]
        assert [p["vlan_id"] for p in data["segments"]] == [n["vlan_id"] for n in nets]
        assert [ipaddress.ip_network(p["segment"]).prefixlen for p in data["segments"]] == [24] * 4
        assert [_offset(p["segment"], n["segment"]) for p, n in zip(data["segments"], nets)] == [FIRST_OFFSET] * 4  # the bottom of the configured range

        a = _get(storage).json()
        assert a["status"] == "Allocated" and a["free"] == CAPACITY - 1
        assert a["clusters"][0]["segments"] == data["segments"]

    def test_many_clusters_share_an_array_vlans_repeat(self, array_factory):
        storage = _storage()
        nets = networks()
        assert array_factory(storage_name=storage, networks=nets).status_code == 200
        results = [_allocate(_cluster(), storage).json() for _ in range(3)]
        for i, data in enumerate(results):
            # same VLANs for every cluster, a different /24 each, aligned across networks
            assert [p["vlan_id"] for p in data["segments"]] == [n["vlan_id"] for n in nets]
            assert {_offset(p["segment"], n["segment"]) for p, n in zip(data["segments"], nets)} == {FIRST_OFFSET + i}
        assert len(_get(storage).json()["clusters"]) == 3

    def test_attach_is_idempotent(self, array_factory):
        storage = _storage()
        assert array_factory(storage_name=storage).status_code == 200
        cluster = _cluster()
        first = _allocate(cluster, storage).json()
        again = _allocate(cluster, storage)
        assert again.status_code == 200 and again.json()["segments"] == first["segments"]
        assert len(_get(storage).json()["clusters"]) == 1

    def test_one_array_per_vendor_per_cluster(self, array_factory):
        s1, s2 = _storage(), _storage()
        assert array_factory(storage_name=s1).status_code == 200
        assert array_factory(storage_name=s2).status_code == 200
        cluster = _cluster()
        assert _allocate(cluster, s1).status_code == 200
        r = _allocate(cluster, s2)
        assert r.status_code == 409 and s1 in r.json()["detail"]
        assert {a["storage_name"] for a in requests.get(L2, params={"cluster_name": cluster}, timeout=TIMEOUT).json()} == {s1}
        # once released from s1, it may move to s2
        assert _release(s1, cluster).status_code == 200
        assert _allocate(cluster, s2).status_code == 200

    def test_concurrent_attach_to_two_arrays_of_one_vendor(self, array_factory):
        """The unique index, not just the service check, holds the rule."""
        from concurrent.futures import ThreadPoolExecutor
        storages = [_storage() for _ in range(4)]
        for s in storages:
            assert array_factory(storage_name=s).status_code == 200
        cluster = _cluster()
        with ThreadPoolExecutor(8) as ex:
            codes = list(ex.map(lambda s: _allocate(cluster, s).status_code, storages * 2))
        listed = requests.get(L2, params={"cluster_name": cluster}, timeout=TIMEOUT).json()
        assert len(listed) == 1, codes
        assert set(codes) <= {200, 409}

    def test_release_frees_the_subnets_for_the_next_cluster(self, array_factory):
        storage = _storage()
        nets = networks()
        assert array_factory(storage_name=storage, networks=nets).status_code == 200
        a, b = _cluster(), _cluster()
        first = _allocate(a, storage).json()
        _allocate(b, storage)

        # cannot delete while clusters are attached
        assert _delete(storage).status_code == 400

        rel = _release(storage, a)
        assert rel.status_code == 200 and "released" in rel.text
        assert _release(storage, a).status_code == 200  # idempotent
        assert [c["cluster_name"] for c in _get(storage).json()["clusters"]] == [b]

        # the lowest free offset (a's) is reused
        c = _allocate(_cluster(), storage).json()
        assert c["segments"] == first["segments"]

    def test_full_array_is_503(self, array_factory):
        storage = _storage()
        assert array_factory(storage_name=storage).status_code == 200
        session = requests.Session()
        for i in range(CAPACITY):
            r = session.post(
                f"{L2}/allocate",
                json={"cluster_name": f"it-fill-{i}", "site": "site1", "vendor": "PowerFlex",
                      "storage_name": storage},
                headers=AUTH_HEADERS, timeout=TIMEOUT,
            )
            assert r.status_code == 200, (i, r.text)
        assert _get(storage).json()["free"] == 0
        assert _allocate(_cluster(), storage).status_code == 503

    @pytest.mark.skipif(not EXCLUDED, reason=f"LAYER2_EXCLUDED_SEGMENTS does not name {EXCLUDED_ARRAY}")
    def test_excluded_segments_are_skipped(self, array_factory):
        # a crashed run's leftover array would block the create
        got = _get(EXCLUDED_ARRAY)
        if got.status_code == 200:
            for c in got.json()["clusters"]:
                _release(EXCLUDED_ARRAY, c["cluster_name"])
            _delete(EXCLUDED_ARRAY)

        nets = [{"vlan_id": next(_vlan_counter), "segment": n} for n in EXCLUDED_NETWORKS]
        r = array_factory(storage_name=EXCLUDED_ARRAY, networks=nets)
        assert r.status_code == 200, r.text

        # an excluded CIDR keeps every offset it overlaps out of EVERY network
        excluded = set()
        for cidr in EXCLUDED:
            sub = ipaddress.ip_network(cidr)
            for n in EXCLUDED_NETWORKS:
                net = ipaddress.ip_network(n)
                if sub.overlaps(net):
                    base = int(net.network_address)
                    lo = max(int(sub.network_address), base) - base
                    hi = min(int(sub.broadcast_address), int(net.broadcast_address)) - base
                    excluded.update(range(lo >> 8, (hi >> 8) + 1))
        in_range = range(FIRST_OFFSET, LAST_OFFSET + 1)
        allowed = [o for o in in_range if o not in excluded]
        excluded_in_range = excluded.intersection(in_range)
        assert excluded_in_range, "configure an exclusion inside LAYER2_CLUSTER_OFFSETS"
        a = _get(EXCLUDED_ARRAY).json()
        assert a["capacity"] == len(allowed) and a["free"] == len(allowed)

        # allocate until past the highest excluded offset: none is handed out
        last = max(excluded_in_range)
        want = [o for o in allowed if o < last] + [o for o in allowed if o > last][:1]
        got = []
        for _ in want:
            data = _allocate(_cluster(), EXCLUDED_ARRAY).json()
            got.append({_offset(p["segment"], n["segment"]) for p, n in zip(data["segments"], nets)})
        assert got == [{o} for o in want]

    def test_site_or_vendor_mismatch_400(self, array_factory):
        storage = _storage()
        assert array_factory(storage_name=storage, site="site1").status_code == 200
        assert _allocate(_cluster(), storage, site="site2").status_code == 400

    def test_unknown_array_404(self):
        assert _allocate(_cluster(), "no-such-array").status_code == 404
        assert _release("no-such-array", "c").status_code == 404

    @pytest.mark.parametrize("body", [
        {"cluster_name": "c", "site": "site1", "vendor": "PowerFlex"},
        {"cluster_name": "c", "site": "site1", "storage_name": "s"},
        {"cluster_name": "c", "site": "site1", "vendor": "PowerFlex", "storage_name": "s", "type": "HC"},
        # owner was retired: a caller still sending it is told so, not ignored
        {"cluster_name": "c", "site": "site1", "vendor": "PowerFlex", "storage_name": "s", "owner": "OCP"},
    ])
    def test_allocate_bad_body_422(self, body):
        r = requests.post(f"{L2}/allocate", json=body, headers=AUTH_HEADERS, timeout=TIMEOUT)
        assert r.status_code == 422

    @pytest.mark.parametrize("body", [{"storage_name": "s"}, {"storage_name": "s", "cluster_name": "c", "site": "site1"}])
    def test_release_bad_body_422(self, body):
        r = requests.post(f"{L2}/release", json=body, headers=AUTH_HEADERS, timeout=TIMEOUT)
        assert r.status_code == 422


class TestListFilters:
    def test_status_and_cluster_filters(self, array_factory):
        empty, used = _storage(), _storage()
        assert array_factory(storage_name=empty).status_code == 200
        assert array_factory(storage_name=used).status_code == 200
        cluster = _cluster()
        _allocate(cluster, used)

        def names(**params):
            return {a["storage_name"] for a in requests.get(L2, params=params, timeout=TIMEOUT).json()}

        assert empty in names(status="available") and used not in names(status="available")
        assert used in names(status="Allocated") and empty not in names(status="Allocated")
        assert names(cluster_name=cluster) == {used}


class TestExportAuthAndSchema:
    def test_csv_one_row_per_cluster_vlan(self, array_factory):
        storage = _storage()
        nets = networks()
        assert array_factory(storage_name=storage, networks=nets).status_code == 200
        cluster = _cluster()
        data = _allocate(cluster, storage).json()
        r = requests.get(f"{API}/export/layer2-segments/csv", params={"site": "site1"}, timeout=TIMEOUT)
        assert r.status_code == 200
        rows = [row for row in csv.DictReader(io.StringIO(r.text)) if row["Storage Name"] == storage]
        assert [(row["Cluster Name"], int(row["VLAN ID"]), row["Segment"], row["Array Network"]) for row in rows] == [
            (cluster, p["vlan_id"], p["segment"], n["segment"]) for p, n in zip(data["segments"], nets)
        ]

    def test_writes_require_auth(self):
        assert requests.post(L2, json={}, timeout=TIMEOUT).status_code == 401
        assert requests.post(f"{L2}/allocate", json={}, timeout=TIMEOUT).status_code == 401
        assert requests.post(f"{L2}/release", json={}, timeout=TIMEOUT).status_code == 401
        assert requests.delete(L2, params={"storage_name": "x"}, timeout=TIMEOUT).status_code == 401

    def test_reads_are_open(self):
        assert requests.get(L2, timeout=TIMEOUT).status_code == 200

    def test_openapi_matches_the_api(self):
        r = requests.get(f"{BASE_URL}/openapi.json", timeout=TIMEOUT)
        assert r.status_code == 200
        assert r.headers.get("Cache-Control") == "no-cache"
        d = r.json()
        schemas = d["components"]["schemas"]
        assert set(schemas["Layer2AllocationRequest"]["required"]) == {
            "cluster_name", "site", "vendor", "storage_name"}
        assert "owner" not in schemas["Layer2AllocationRequest"]["properties"]
        assert "owner" not in schemas["Layer2AllocationResponse"]["properties"]
        assert set(schemas["Layer2Release"]["required"]) == {"storage_name", "cluster_name"}
        assert set(schemas["Layer2Array"]["required"]) == {"vendor", "site", "storage_name", "networks"}
        delete = d["paths"]["/api/layer2-segments"]["delete"]
        assert [(p["name"], p["in"], p["required"]) for p in delete["parameters"]] == [("storage_name", "query", True)]
        # the schema says which build it came from
        health = requests.get(f"{API}/health", timeout=TIMEOUT).json()
        assert d["info"]["version"] == health["version"]
