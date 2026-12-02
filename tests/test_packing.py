"""End-to-end tests for the packing-verification API.

Covers the brief's hard requirements:

* delivery-list registration and "only listed item numbers are accepted";
* open-box rescan replaces the whole record and bumps the scan version;
* same item in one box counts once;
* cross-open-box collisions are registered and reported truthfully;
* box query returns version + missing partners/locations + duplicated items;
* sealing carries the checked version and enforces set completeness,
  original-partner co-location and absence of cross-box scans;
* seal failures list every reason and preserve all box records;
* sealed boxes expose the actual packing list, refuse rescans and refuse
  sealed items being entered into other boxes;
* the packing manifest can be imported from a platform pairing delivery.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


PAIRS = [
    {"lid_id": "L1", "body_id": "B1"},
    {"lid_id": "L2", "body_id": "B2"},
    {"lid_id": "L3", "body_id": "B3"},
]


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "packing_test.db"))
    with TestClient(app) as c:
        yield c


def register_delivery(client: TestClient, no: str = "D1", pairs=None) -> dict:
    resp = client.post(
        "/packing/deliveries",
        json={"delivery_no": no, "pairs": pairs or PAIRS, "note": "测试交付单"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def scan(client: TestClient, no: str, box: str, lids=None, bodies=None, method: str = "put"):
    payload = {"lids": lids or [], "bodies": bodies or []}
    url = f"/packing/deliveries/{no}/boxes/{box}/scan"
    return getattr(client, method)(url, json=payload)


def seal(client: TestClient, no: str, box: str, version: int):
    return client.post(
        f"/packing/deliveries/{no}/boxes/{box}/seal", json={"version": version}
    )


# ---------------------------------------------------------------- registration

def test_register_and_get_delivery(client: TestClient):
    data = register_delivery(client)
    assert data["delivery_no"] == "D1"
    assert data["pair_count"] == 3
    assert [p["lid_id"] for p in data["pairs"]] == ["L1", "L2", "L3"]
    assert data["boxes"] == []

    resp = client.get("/packing/deliveries/D1")
    assert resp.status_code == 200
    assert resp.json()["note"] == "测试交付单"

    listing = client.get("/packing/deliveries").json()
    assert any(d["delivery_no"] == "D1" and d["pair_count"] == 3 for d in listing)


def test_duplicate_delivery_no_conflicts(client: TestClient):
    register_delivery(client, "DUP")
    resp = client.post("/packing/deliveries", json={"delivery_no": "DUP", "pairs": PAIRS})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "delivery_exists"


def test_manifest_rejects_duplicate_item_across_pairs(client: TestClient):
    bad = [{"lid_id": "L1", "body_id": "B1"}, {"lid_id": "L1", "body_id": "B2"}]
    resp = client.post("/packing/deliveries", json={"delivery_no": "BAD", "pairs": bad})
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "manifest_duplicate_item"


def test_manifest_requires_pairs(client: TestClient):
    resp = client.post("/packing/deliveries", json={"delivery_no": "EMPTY", "pairs": []})
    assert resp.status_code == 422


def test_unknown_delivery_404(client: TestClient):
    assert client.get("/packing/deliveries/NOPE").status_code == 404
    assert scan(client, "NOPE", "B1").status_code == 404


# ---------------------------------------------------------------------- scans

def test_scan_unknown_items_rejected_atomically_and_old_record_kept(client: TestClient):
    register_delivery(client)
    first = scan(client, "D1", "BOX-A", lids=["L1"], bodies=["B1"])
    assert first.status_code == 200
    assert first.json()["version"] == 1

    bad = scan(client, "D1", "BOX-A", lids=["L1", "GHOST"], bodies=["B1", "B-X"])
    assert bad.status_code == 422
    detail = bad.json()["detail"]
    assert detail["code"] == "unknown_items"
    assert detail["unknown_lids"] == ["GHOST"]
    assert detail["unknown_bodies"] == ["B-X"]

    # The rejected replacement must not have touched the previous record/version.
    got = client.get("/packing/deliveries/D1/boxes/BOX-A").json()
    assert got["version"] == 1
    assert got["scan"]["lids"] == ["L1"]
    assert got["scan"]["bodies"] == ["B1"]


def test_same_item_in_one_box_counts_once(client: TestClient):
    register_delivery(client)
    resp = scan(client, "D1", "BOX-A", lids=["L1", "L1", "L1"], bodies=["B1", "B1"])
    assert resp.status_code == 200
    body = resp.json()
    assert body["scan"]["lids"] == ["L1"]
    assert body["scan"]["bodies"] == ["B1"]
    assert body["scan"]["duplicate_entries_ignored"] == 3


def test_rescan_replaces_whole_open_box_record_and_bumps_version(client: TestClient):
    register_delivery(client)
    v1 = scan(client, "D1", "BOX-A", lids=["L1", "L2"], bodies=["B1"])
    assert v1.json()["version"] == 1
    assert v1.json()["scan"]["replaced"] is False

    v2 = scan(client, "D1", "BOX-A", lids=["L3"], bodies=["B3"])
    assert v2.status_code == 200
    data = v2.json()
    assert data["version"] == 2
    assert data["scan"]["previous_version"] == 1
    assert data["scan"]["replaced"] is True
    # Whole-record replacement: old items are gone from the live record.
    assert data["scan"]["lids"] == ["L3"]
    assert data["scan"]["bodies"] == ["B3"]


def test_post_scan_alias_and_body_based_aliases(client: TestClient):
    register_delivery(client)
    resp = scan(client, "D1", "BOX-A", lids=["L1"], bodies=["B1"], method="post")
    assert resp.status_code == 200
    assert resp.json()["version"] == 1

    alias = client.post(
        "/packing/scan",
        json={"delivery_no": "D1", "box_no": "BOX-Z", "lids": ["L2"], "bodies": ["B2"]},
    )
    assert alias.status_code == 200
    assert alias.json()["box_no"] == "BOX-Z"


# --------------------------------------------------------------------- checks

def test_box_check_reports_missing_partner_and_other_box_location(client: TestClient):
    register_delivery(client)
    # BOX-A scanned only the two lids; their original bodies are missing here.
    scan(client, "D1", "BOX-A", lids=["L1", "L2"], bodies=[])
    got_a = client.get("/packing/deliveries/D1/boxes/BOX-A").json()
    check_a = got_a["check"]
    assert check_a["complete_sets"] == 0
    missing = {m["missing_item"]["item_id"]: m for m in check_a["missing_partners"]}
    assert set(missing) == {"B1", "B2"}
    assert missing["B1"]["partner_scanned_anywhere"] is False
    assert missing["B1"]["partner_scanned_in_boxes"] == []

    # BOX-B scans B1 -> BOX-A's missing B1 is now located in BOX-B.
    scan(client, "D1", "BOX-B", lids=[], bodies=["B1"])
    got_a = client.get("/packing/deliveries/D1/boxes/BOX-A").json()
    b1_missing = next(
        m for m in got_a["check"]["missing_partners"] if m["missing_item"]["item_id"] == "B1"
    )
    assert [loc["box_no"] for loc in b1_missing["partner_scanned_in_boxes"]] == ["BOX-B"]
    assert b1_missing["partner_scanned_in_boxes"][0]["status"] == "open"

    # BOX-B symmetrically reports its missing partner L1 in BOX-A.
    got_b = client.get("/packing/deliveries/D1/boxes/BOX-B").json()
    l1_missing = next(
        m for m in got_b["check"]["missing_partners"] if m["missing_item"]["item_id"] == "L1"
    )
    assert [loc["box_no"] for loc in l1_missing["partner_scanned_in_boxes"]] == ["BOX-A"]


def test_cross_open_box_collision_registered_and_listed(client: TestClient):
    register_delivery(client)
    scan(client, "D1", "BOX-A", lids=["L1"], bodies=["B1"])
    scan(client, "D1", "BOX-B", lids=["L1"], bodies=[])

    got_a = client.get("/packing/deliveries/D1/boxes/BOX-A").json()
    dup = got_a["check"]["duplicated_items"]
    assert len(dup) == 1
    assert dup[0]["item"] == {"item_type": "lid", "item_id": "L1"}
    assert dup[0]["other_boxes"] == ["BOX-B"]
    assert {o["box_no"] for o in dup[0]["boxes"]} == {"BOX-A", "BOX-B"}

    collisions = client.get("/packing/deliveries/D1/collisions").json()
    assert collisions["collision_count"] == 1
    assert collisions["collisions"][0]["item_id"] == "L1"
    assert collisions["collisions"][0]["box_numbers"] == ["BOX-A", "BOX-B"]


# --------------------------------------------------------------------- sealing

def test_seal_requires_matching_version(client: TestClient):
    register_delivery(client)
    scan(client, "D1", "BOX-A", lids=["L1"], bodies=["B1"])
    # Missing version field -> request validation 422.
    resp = client.post("/packing/deliveries/D1/boxes/BOX-A/seal", json={})
    assert resp.status_code == 422

    # Stale version after a rescan -> version_mismatch 409 with current version.
    scan(client, "D1", "BOX-A", lids=["L1"], bodies=["B1"])  # v2, same content
    stale = seal(client, "D1", "BOX-A", version=1)
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "version_mismatch"
    assert stale.json()["detail"]["expected_version"] == 2
    assert stale.json()["detail"]["submitted_version"] == 1

    # Refresh and seal with the current version -> success.
    ok = seal(client, "D1", "BOX-A", version=2)
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "sealed"
    assert ok.json()["sealed_version"] == 2
    assert ok.json()["packing_list"]["pairs"] == [{"lid_id": "L1", "body_id": "B1"}]


def test_split_box_mis_scan_seal_fails_and_records_preserved(client: TestClient):
    """自测场景一：盖和器身扫进不同箱（分箱错扫），两箱封箱都必须失败。"""
    register_delivery(client)
    # BOX-A: only lids L1/L2 scanned (their bodies are elsewhere/missing).
    scan(client, "D1", "BOX-A", lids=["L1", "L2"], bodies=[])
    # BOX-B: only body B1 scanned (its lid is in BOX-A).
    scan(client, "D1", "BOX-B", lids=[], bodies=["B1"])

    fail_a = seal(client, "D1", "BOX-A", version=1)
    assert fail_a.status_code == 422
    detail_a = fail_a.json()["detail"]
    assert detail_a["code"] == "seal_rejected"
    codes_a = {r["code"] for r in detail_a["reasons"]}
    assert "partner_separated" in codes_a
    assert detail_a["box"]["status"] == "open"
    assert detail_a["box"]["version"] == 1

    fail_b = seal(client, "D1", "BOX-B", version=1)
    assert fail_b.status_code == 422
    codes_b = {r["code"] for r in fail_b.json()["detail"]["reasons"]}
    assert "partner_separated" in codes_b

    # All box records are preserved and still queryable after failed seals.
    got_a = client.get("/packing/deliveries/D1/boxes/BOX-A").json()
    got_b = client.get("/packing/deliveries/D1/boxes/BOX-B").json()
    assert got_a["status"] == "open" and got_a["scan"]["lids"] == ["L1", "L2"]
    assert got_b["status"] == "open" and got_b["scan"]["bodies"] == ["B1"]
    boxes = client.get("/packing/deliveries/D1/boxes").json()
    assert {b["box_no"] for b in boxes} == {"BOX-A", "BOX-B"}


def test_cross_box_rescan_blocks_seal(client: TestClient):
    """自测场景二：同一件被扫进两个敞口箱（别箱重扫），封箱必须被撞号拦下。"""
    register_delivery(client)
    # BOX-A is a perfectly complete kit L1+B1.
    scan(client, "D1", "BOX-A", lids=["L1"], bodies=["B1"])
    # BOX-B also scans L1 (duplicate/collision).
    scan(client, "D1", "BOX-B", lids=["L1"], bodies=[])

    fail_a = seal(client, "D1", "BOX-A", version=1)
    assert fail_a.status_code == 422
    detail = fail_a.json()["detail"]
    assert detail["code"] == "seal_rejected"
    dup_reasons = [r for r in detail["reasons"] if r["code"] == "cross_box_duplicate"]
    assert len(dup_reasons) == 1
    assert dup_reasons[0]["details"]["other_boxes"] == ["BOX-B"]
    # The complete-set condition alone is satisfied, but the duplicate blocks.
    assert detail["box"]["check"]["complete_sets"] == 1

    # BOX-B cannot seal either: it has no complete set and duplicates L1.
    fail_b = seal(client, "D1", "BOX-B", version=1)
    assert fail_b.status_code == 422
    codes = {r["code"] for r in fail_b.json()["detail"]["reasons"]}
    assert {"partner_separated", "cross_box_duplicate"} <= codes


def test_empty_box_cannot_seal(client: TestClient):
    register_delivery(client)
    scan(client, "D1", "BOX-E", lids=[], bodies=[])
    resp = seal(client, "D1", "BOX-E", version=1)
    assert resp.status_code == 422
    assert resp.json()["detail"]["reasons"][0]["code"] == "box_empty"


def test_correct_packing_seals_and_sealed_box_protections(client: TestClient):
    register_delivery(client)
    # Three kits packed two in BOX-A and one in BOX-B, no overlaps.
    scan(client, "D1", "BOX-A", lids=["L1", "L2"], bodies=["B1", "B2"])
    scan(client, "D1", "BOX-B", lids=["L3"], bodies=["B3"])

    ok_a = seal(client, "D1", "BOX-A", version=1)
    assert ok_a.status_code == 200, ok_a.text
    sealed_a = ok_a.json()
    assert sealed_a["status"] == "sealed"
    assert sealed_a["check"]["sealable"] is True
    assert sealed_a["check"]["complete_sets"] == 2
    assert sealed_a["packing_list"]["kit_count"] == 2
    assert sealed_a["packing_list"]["pairs"] == [
        {"lid_id": "L1", "body_id": "B1"},
        {"lid_id": "L2", "body_id": "B2"},
    ]

    ok_b = seal(client, "D1", "BOX-B", version=1)
    assert ok_b.status_code == 200

    # Sealed box exposes the actual packing list via the dedicated endpoint.
    pl = client.get("/packing/deliveries/D1/boxes/BOX-A/packing-list")
    assert pl.status_code == 200
    assert pl.json()["lids"] == ["L1", "L2"]
    assert pl.json()["version"] == 1

    # Re-scanning a sealed box is refused.
    rescan = scan(client, "D1", "BOX-A", lids=["L1"], bodies=["B1", "B2"])
    assert rescan.status_code == 409
    assert rescan.json()["detail"]["code"] == "box_sealed"

    # Entering a sealed item into another box is refused (both directions).
    into_b = scan(client, "D1", "BOX-C", lids=["L1"], bodies=[])
    assert into_b.status_code == 409
    assert into_b.json()["detail"]["code"] == "item_sealed_in_other_box"
    hit = into_b.json()["detail"]["items"][0]
    assert hit["item_id"] == "L1"
    assert hit["sealed_box_no"] == "BOX-A"

    into_bodies = scan(client, "D1", "BOX-C", lids=[], bodies=["B3"])
    assert into_bodies.status_code == 409
    assert into_bodies.json()["detail"]["code"] == "item_sealed_in_other_box"
    assert into_bodies.json()["detail"]["items"][0]["sealed_box_no"] == "BOX-B"

    # Re-sealing an already sealed box is a conflict.
    again = seal(client, "D1", "BOX-A", version=1)
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "box_already_sealed"

    # Packing-list endpoint on an open box is covered in
    # test_packing_list_on_open_box_409 with an independent delivery.


def test_packing_list_on_open_box_409(client: TestClient):
    register_delivery(client, "D2")
    scan(client, "D2", "BOX-O", lids=["L1"], bodies=["B1"])
    resp = client.get("/packing/deliveries/D2/boxes/BOX-O/packing-list")
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "box_not_sealed"


def test_recovery_flow_fix_collision_then_seal(client: TestClient):
    """The mandated cross-box mis-scan, corrected by replacing the open box."""
    register_delivery(client, "D3")
    scan(client, "D3", "BOX-A", lids=["L1"], bodies=["B1"])  # v1 complete
    scan(client, "D3", "BOX-B", lids=["L1", "L2"], bodies=[])  # v1 collision + split

    # Seal A fails on the collision (using the version A was checked at).
    assert seal(client, "D3", "BOX-A", version=1).status_code == 422

    # Correct BOX-B by a full replacement: drop L1, keep L2 and add its mate B2.
    fixed_b = scan(client, "D3", "BOX-B", lids=["L2"], bodies=["B2"])  # v2
    assert fixed_b.status_code == 200
    assert fixed_b.json()["version"] == 2
    assert fixed_b.json()["check"]["duplicated_items"] == []

    # A's own version did not change; its checked version still matches and the
    # fresh check no longer sees any cross-box duplicate.
    ok_a = seal(client, "D3", "BOX-A", version=1)
    assert ok_a.status_code == 200, ok_a.text
    # B is now a complete kit and seals with its current version 2.
    ok_b = seal(client, "D3", "BOX-B", version=2)
    assert ok_b.status_code == 200, ok_b.text


def test_body_based_seal_alias(client: TestClient):
    register_delivery(client, "D4")
    scan(client, "D4", "BOX-A", lids=["L1"], bodies=["B1"])
    resp = client.post(
        "/packing/seal",
        json={"delivery_no": "D4", "box_no": "BOX-A", "version": 1},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "sealed"


def test_get_missing_box_404(client: TestClient):
    register_delivery(client)
    resp = client.get("/packing/deliveries/D1/boxes/GHOST")
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "box_not_found"
    assert seal(client, "D1", "GHOST", version=1).status_code == 404


# ------------------------------------------------- integration with pairing flow

def test_import_platform_delivery_and_pack_it(client: TestClient):
    # Drive the existing lid/body pairing workflow to a delivered platform order.
    batch = client.post(
        "/batches",
        json={"pairs": [{"lid_id": "PL1", "body_id": "PB1"}, {"lid_id": "PL2", "body_id": "PB2"}]},
    )
    assert batch.status_code == 201, batch.text
    batch_data = batch.json()
    order_id = batch_data["trial_order"]["order_id"]

    for lid, body in [("PL1", "PB1"), ("PL2", "PB2")]:
        rep = client.post(
            f"/trial-orders/{order_id}/report",
            json={"lid_id": lid, "body_id": body, "result": "pass"},
        )
        assert rep.status_code == 200, rep.text

    claimed = client.post(f"/trial-orders/{order_id}/claim")
    assert claimed.status_code == 200, claimed.text
    claim_data = claimed.json()
    assert claim_data["outcome"] == "delivered"
    platform_delivery_id = claim_data["delivery"]["delivery_id"]

    # Import that platform delivery's manifest into the packing subsystem.
    imp = client.post(
        f"/packing/deliveries/from-platform/{platform_delivery_id}", json={}
    )
    assert imp.status_code == 201, imp.text
    packing_no = imp.json()["delivery_no"]
    assert packing_no == platform_delivery_id
    assert {p["lid_id"] for p in imp.json()["pairs"]} == {"PL1", "PL2"}

    # Pack both kits into one box and seal.
    sc = scan(client, packing_no, "PBOX", lids=["PL1", "PL2"], bodies=["PB1", "PB2"])
    assert sc.status_code == 200, sc.text
    assert sc.json()["check"]["complete_sets"] == 2
    sealed = seal(client, packing_no, "PBOX", version=1)
    assert sealed.status_code == 200, sealed.text
    assert sealed.json()["packing_list"]["kit_count"] == 2

    # Unknown platform delivery id -> 404.
    missing = client.post("/packing/deliveries/from-platform/does-not-exist", json={})
    assert missing.status_code == 404
