"""Layer 2 entries — integration tests (live server, see conftest.py).

A layer 2 entry is one set of VLAN/subnet pairs on a storage system, stored in
its own collection. Covers:
  * a storage system (storage_name) appears on many entries; every subnet is
    unique, and any of an entry's subnets identifies it
  * the vendor decides the segment count (PowerFlex: exactly 4)
  * VLAN/subnet validation, against the entry itself and other layer 2 entries
  * independence from the layer 3 segments, and no site-pool containment
  * owner and cluster as ALLOCATION state: none while Available
  * allocate on a named storage system; idempotent per (cluster, site,
    storage); a cluster may hold entries on many storage systems of one vendor
  * CSV export (one row per pair), auth on writes
"""

import csv
import io
import itertools
import random
import uuid

import pytest
import requests

from conftest import API, AUTH_HEADERS, TIMEOUT, next_vlan, cidr_for

L2 = f"{API}/layer2-segments"

# Layer 2 has no site-pool rule, so test subnets live in 10.0.0.0/8, well away
# from the layer 3 pools. A random start keeps a crashed run's leftovers from
# colliding with the next run.
_subnet_counter = itertools.count(random.randint(0, 30000))
_l2_vlan_counter = itertools.count(random.randint(100, 2400))


def next_l2_subnet() -> str:
    n = next(_subnet_counter)
    return f"10.{100 + n // 256 % 150}.{n % 256}.0/24"


def next_l2_vlan() -> int:
    return next(_l2_vlan_counter)


def pairs(n=4):
    return [{"vlan_id": next_l2_vlan(), "segment": next_l2_subnet()} for _ in range(n)]


def _storage(prefix="it-pflex"):
    """A storage name unique to this test, so the allocator can only pick the
    entries the test created."""
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _cluster():
    return f"it-cluster-{uuid.uuid4().hex[:6]}"


def _get(segment):
    return requests.get(f"{L2}/by-segment", params={"segment": segment}, timeout=TIMEOUT)


def _allocate(cluster, storage, site="site1", owner="OCP", vendor="PowerFlex"):
    return requests.post(
        f"{L2}/allocate",
        json={"cluster_name": cluster, "site": site, "vendor": vendor, "storage_name": storage, "owner": owner},
        headers=AUTH_HEADERS, timeout=TIMEOUT,
    )


def _release(segment):
    return requests.post(f"{L2}/release", json={"segment": segment},
                         headers=AUTH_HEADERS, timeout=TIMEOUT)


def _delete(segment):
    return requests.delete(L2, params={"segment": segment}, headers=AUTH_HEADERS, timeout=TIMEOUT)


@pytest.fixture
def l2_factory():
    """Create layer 2 entries; release + delete every one created, on teardown
    (keyed by the entry's first subnet)."""
    created = []

    def _create(**body):
        body.setdefault("vendor", "PowerFlex")
        body.setdefault("site", "site1")
        body.setdefault("storage_name", _storage())
        body.setdefault("segments", pairs())
        r = requests.post(L2, json=body, headers=AUTH_HEADERS, timeout=TIMEOUT)
        if r.status_code == 200:
            created.append(r.json()["segments"][0])
        return r

    yield _create

    for segment in created:
        try:
            _release(segment)
            _delete(segment)
        except requests.RequestException:
            pass


# ---------------------------------------------------------------------------
class TestLayer2Create:
    def test_create_get_list_delete(self, l2_factory):
        storage = _storage()
        body_pairs = pairs()
        r = l2_factory(storage_name=storage, segments=body_pairs)
        assert r.status_code == 200, r.text
        assert r.json()["storage_name"] == storage
        assert r.json()["segments"] == [p["segment"] for p in body_pairs]

        # any one of the entry's subnets identifies it
        for p in body_pairs:
            got = _get(p["segment"])
            assert got.status_code == 200
            e = got.json()
            assert e["segments"] == body_pairs  # order and pairing preserved
        assert e["vendor"] == "PowerFlex" and e["site"] == "site1" and e["storage_name"] == storage
        assert e["status"] == "Available"
        assert e["cluster_name"] is None and e["owner"] is None

        listed = requests.get(L2, params={"storage_name": storage}, timeout=TIMEOUT).json()
        assert [x["segments"] for x in listed] == [body_pairs]

        # delete by a subnet other than the first
        assert _delete(body_pairs[2]["segment"]).status_code == 200
        assert _get(body_pairs[0]["segment"]).status_code == 404

    def test_storage_name_is_shared_by_many_entries(self, l2_factory):
        storage = _storage()
        for _ in range(3):
            assert l2_factory(storage_name=storage).status_code == 200
        listed = requests.get(L2, params={"storage_name": storage}, timeout=TIMEOUT).json()
        assert len(listed) == 3

    def test_site_is_stored_canonical(self, l2_factory):
        r = l2_factory(site="SITE2")
        assert r.status_code == 200
        assert _get(r.json()["segments"][0]).json()["site"] == "site2"

    def test_powerflex_needs_exactly_four(self, l2_factory):
        for n in (3, 5):
            r = l2_factory(segments=pairs(n))
            assert r.status_code == 400, r.text
            assert "exactly 4" in r.json()["detail"]

    def test_empty_segments_rejected(self, l2_factory):
        assert l2_factory(segments=[]).status_code == 422

    def test_unknown_vendor_rejected(self, l2_factory):
        assert l2_factory(vendor="NetApp").status_code == 422

    @pytest.mark.parametrize("field,value", [("owner", "OCP"), ("cluster_name", "c1"), ("status", "Allocated")])
    def test_allocation_state_rejected_on_create(self, l2_factory, field, value):
        assert l2_factory(**{field: value}).status_code == 422

    def test_invalid_site(self, l2_factory):
        assert l2_factory(site="nowhere").status_code == 400

    def test_invalid_storage_name(self, l2_factory):
        assert l2_factory(storage_name="bad name!").status_code == 400

    def test_get_unknown_404(self):
        assert _get("10.255.254.0/24").status_code == 404

    def test_storage_name_routes_gone(self):
        assert requests.get(f"{L2}/by-storage-name", params={"storage_name": "x"}, timeout=TIMEOUT).status_code in (404, 405, 422)


class TestLayer2PairValidation:
    def test_subnet_unique_across_entries(self, l2_factory):
        first = pairs()
        assert l2_factory(segments=first).status_code == 200
        p = pairs()
        p[3]["segment"] = first[1]["segment"]
        r = l2_factory(storage_name=_storage(), segments=p)
        assert r.status_code == 400 and "overlaps" in r.json()["detail"]

    def test_duplicate_vlan_within_entry(self, l2_factory):
        p = pairs()
        p[1]["vlan_id"] = p[0]["vlan_id"]
        r = l2_factory(segments=p)
        assert r.status_code == 400 and "more than once" in r.json()["detail"]

    def test_overlapping_subnets_within_entry(self, l2_factory):
        p = pairs()
        p[1]["segment"] = p[0]["segment"]
        r = l2_factory(segments=p)
        assert r.status_code == 400 and "overlaps" in r.json()["detail"]

    def test_vlan_reuse_same_site_rejected(self, l2_factory):
        first = pairs()
        assert l2_factory(segments=first).status_code == 200
        p = pairs()
        p[2]["vlan_id"] = first[0]["vlan_id"]
        r = l2_factory(segments=p)
        assert r.status_code == 400 and "already used" in r.json()["detail"]

    def test_vlan_reuse_other_site_allowed(self, l2_factory):
        first = pairs()
        assert l2_factory(site="site1", segments=first).status_code == 200
        p = pairs()
        p[0]["vlan_id"] = first[0]["vlan_id"]
        assert l2_factory(site="site2", segments=p).status_code == 200

    def test_subnet_overlap_with_other_entry_rejected_any_site(self, l2_factory):
        first = pairs()
        assert l2_factory(site="site1", segments=first).status_code == 200
        p = pairs()
        # a /25 inside another entry's /24, at a different site
        p[3]["segment"] = first[0]["segment"].replace(".0/24", ".128/25")
        r = l2_factory(site="site3", segments=p)
        assert r.status_code == 400 and "overlaps" in r.json()["detail"]

    @pytest.mark.parametrize("bad", ["127.0.5.0/24", "10.1.1.5/24", "10.1.1.0", "fd00::/64", "10.0.0.0/8"])
    def test_bad_subnet_rejected(self, l2_factory, bad):
        p = pairs()
        p[0]["segment"] = bad
        assert l2_factory(segments=p).status_code == 400

    def test_no_site_pool_containment(self, l2_factory):
        # 10.x is outside every configured pool; layer 3 would refuse it.
        assert l2_factory(site="site1", segments=pairs()).status_code == 200


class TestLayer2IndependentOfLayer3:
    def test_same_vlan_and_subnet_as_a_layer3_segment(self, l2_factory, segment_factory):
        v = next_vlan()
        cidr = cidr_for("site1", v)
        l3 = segment_factory(site="site1", vlan_id=v, epg_name=f"EPG_{uuid.uuid4().hex[:8]}", segment=cidr)
        assert l3.status_code == 200, l3.text

        p = pairs()
        p[0] = {"vlan_id": v, "segment": cidr}
        r = l2_factory(site="site1", segments=p)
        assert r.status_code == 200, r.text

        # ...and the layer 3 list does not contain layer 2 data
        l3_list = requests.get(f"{API}/segments", params={"site": "site1"}, timeout=TIMEOUT).json()
        assert all("storage_name" not in s for s in l3_list)


class TestLayer2Allocation:
    def test_allocate_idempotent_release(self, l2_factory):
        storage = _storage()
        assert l2_factory(storage_name=storage).status_code == 200
        cluster = _cluster()

        a1 = _allocate(cluster, storage, owner="Redbull")
        assert a1.status_code == 200, a1.text
        data = a1.json()
        assert data["cluster_name"] == cluster
        assert data["storage_name"] == storage
        assert data["owner"] == "Redbull"
        assert data["vendor"] == "PowerFlex"
        assert len(data["segments"]) == 4
        assert data["allocated_at"]
        seg = data["segments"][1]["segment"]

        got = _get(seg).json()
        assert got["status"] == "Allocated" and got["owner"] == "Redbull"

        # idempotent per (cluster, site, storage)
        a2 = _allocate(cluster, storage, owner="Redbull")
        assert a2.status_code == 200
        assert a2.json()["segments"] == data["segments"]

        # same cluster + storage, different owner: conflict, not an overwrite
        assert _allocate(cluster, storage, owner="OCP").status_code == 409

        # owner filter only sees allocated entries
        owned = requests.get(L2, params={"owner": "Redbull", "storage_name": storage}, timeout=TIMEOUT).json()
        assert [e["segments"] for e in owned] == [data["segments"]]

        # cannot delete while allocated
        assert _delete(seg).status_code == 400

        rel = _release(seg)
        assert rel.status_code == 200 and "released" in rel.text.lower()
        got = _get(seg).json()
        assert got["status"] == "Available"
        assert got["cluster_name"] is None and got["owner"] is None and got["allocated_at"] is None

        # release is idempotent
        assert _release(seg).status_code == 200

    def test_one_storage_serves_many_clusters(self, l2_factory):
        storage = _storage()
        for _ in range(2):
            assert l2_factory(storage_name=storage).status_code == 200
        a = _allocate(_cluster(), storage)
        b = _allocate(_cluster(), storage)
        assert a.status_code == 200 and b.status_code == 200
        assert a.json()["segments"] != b.json()["segments"]
        # the storage system has no free entry left
        assert _allocate(_cluster(), storage).status_code == 503

    def test_one_cluster_on_many_storages_of_one_vendor(self, l2_factory):
        s1, s2 = _storage(), _storage()
        assert l2_factory(storage_name=s1).status_code == 200
        assert l2_factory(storage_name=s2).status_code == 200
        cluster = _cluster()
        a = _allocate(cluster, s1)
        b = _allocate(cluster, s2)
        assert a.status_code == 200 and b.status_code == 200
        assert a.json()["storage_name"] == s1 and b.json()["storage_name"] == s2
        mine = [e for e in requests.get(L2, params={"status": "Allocated"}, timeout=TIMEOUT).json()
                if e["cluster_name"] == cluster]
        assert sorted(e["storage_name"] for e in mine) == sorted([s1, s2])

    def test_unknown_storage_503(self):
        assert _allocate(_cluster(), _storage("no-such")).status_code == 503

    def test_status_filter_is_case_insensitive(self, l2_factory):
        storage = _storage()
        assert l2_factory(storage_name=storage).status_code == 200
        listed = requests.get(L2, params={"status": "available", "storage_name": storage}, timeout=TIMEOUT).json()
        assert len(listed) == 1

    @pytest.mark.parametrize("body", [
        {"cluster_name": "c", "site": "site1", "vendor": "PowerFlex", "storage_name": "s", "owner": "ocp"},
        {"cluster_name": "c", "site": "site1", "vendor": "PowerFlex", "owner": "OCP"},
        {"cluster_name": "c", "site": "site1", "storage_name": "s", "owner": "OCP"},
        {"cluster_name": "c", "site": "site1", "vendor": "PowerFlex", "storage_name": "s"},
        {"cluster_name": "c", "site": "site1", "vendor": "PowerFlex", "storage_name": "s", "owner": "OCP", "type": "HC"},
    ])
    def test_allocate_bad_body_422(self, body):
        r = requests.post(f"{L2}/allocate", json=body, headers=AUTH_HEADERS, timeout=TIMEOUT)
        assert r.status_code == 422

    def test_release_rejects_extra_fields(self):
        r = requests.post(f"{L2}/release", json={"segment": "10.1.1.0/24", "storage_name": "x"},
                          headers=AUTH_HEADERS, timeout=TIMEOUT)
        assert r.status_code == 422

    def test_release_unknown_404(self):
        assert _release("10.255.254.0/24").status_code == 404


class TestLayer2ExportAndAuth:
    def test_csv_one_row_per_pair(self, l2_factory):
        storage = _storage()
        body_pairs = pairs()
        assert l2_factory(storage_name=storage, segments=body_pairs).status_code == 200
        r = requests.get(f"{API}/export/layer2-segments/csv", params={"site": "site1"}, timeout=TIMEOUT)
        assert r.status_code == 200
        rows = [row for row in csv.DictReader(io.StringIO(r.text)) if row["Storage Name"] == storage]
        assert [(int(row["VLAN ID"]), row["Segment"]) for row in rows] == [
            (p["vlan_id"], p["segment"]) for p in body_pairs
        ]

    def test_writes_require_auth(self):
        assert requests.post(L2, json={}, timeout=TIMEOUT).status_code == 401
        assert requests.post(f"{L2}/allocate", json={}, timeout=TIMEOUT).status_code == 401
        assert requests.post(f"{L2}/release", json={}, timeout=TIMEOUT).status_code == 401
        assert requests.delete(L2, params={"segment": "10.1.1.0/24"}, timeout=TIMEOUT).status_code == 401

    def test_reads_are_open(self):
        assert requests.get(L2, timeout=TIMEOUT).status_code == 200
