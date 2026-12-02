#!/usr/bin/env python3
"""Scripted packing-verification demo against a running service.

Usage:
    python scripts/demo_packing.py [BASE_URL]

Defaults to http://127.0.0.1:8000.  Start the service first, e.g.:

    docker compose up --build
    # or locally:
    DB_PATH=/tmp/packing-demo/demo.db \
      python -m uvicorn app.main:app --host 127.0.0.1 --port 8000

The script walks the exact scenarios from the delivery brief:

  1. 分箱错扫 (lid/body scanned into different boxes) -> both seals rejected;
  2. 别箱重扫 (same item scanned into two open boxes) -> seal rejected with the
     collision listed;
  3. correct the open-box records by full replacement -> seals succeed;
  4. sealed-box protections: rescan and cross-box entry of sealed items are
     refused; sealed packing lists are readable.

It exits non-zero if any expected behaviour is missing.
"""

from __future__ import annotations

import sys
import time

import httpx

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
NO = f"PACK-DEMO-{time.strftime('%Y%m%d%H%M%S')}"

PRESS = []


def check(name: str, cond: bool, detail: str = "") -> None:
    PRESS.append((name, cond))
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        raise SystemExit(f"self-test assertion failed: {name} {detail}")


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def main() -> int:
    with httpx.Client(base_url=BASE_URL, timeout=10.0) as cli:
        # Wait for the service.
        for _ in range(30):
            try:
                health = cli.get("/health")
                if health.status_code == 200:
                    break
            except httpx.TransportError:
                pass
            time.sleep(1)
        else:
            print(f"service not reachable at {BASE_URL}")
            return 2
        print(f"connected to {BASE_URL} — /docs is the Swagger UI")
        print(f"delivery number: {NO}")

        spec = cli.get("/openapi.json").json()
        check("openapi exposes /packing routes",
              any(p.startswith("/packing") for p in spec["paths"]),
              str([p for p in spec["paths"] if "packing" in p]))

        # Six original kits: (LID-i, BODY-i).
        pairs = [{"lid_id": f"LID-{i}", "body_id": f"BODY-{i}"} for i in range(1, 7)]
        r = cli.post("/packing/deliveries", json={"delivery_no": NO, "pairs": pairs,
                                                  "note": "演示交付清单（6 套原配件）"})
        check("register delivery 201", r.status_code == 201, r.text)

        def scan(box: str, lids=None, bodies=None):
            r = cli.put(f"/packing/deliveries/{NO}/boxes/{box}/scan",
                        json={"lids": lids or [], "bodies": bodies or []})
            print(f"  PUT scan {box}: lids={lids} bodies={bodies} -> HTTP {r.status_code}")
            return r

        def seal(box: str, version: int):
            r = cli.post(f"/packing/deliveries/{NO}/boxes/{box}/seal", json={"version": version})
            print(f"  POST seal {box} version={version} -> HTTP {r.status_code}")
            return r

        # ------------------------------------------------------- scenario 1
        section("场景一：分箱错扫 —— 盖和器身扫进不同箱，封箱必须失败")
        r = scan("BOX-A", lids=["LID-1", "LID-2"])
        check("BOX-A scan accepted v1", r.status_code == 200 and r.json()["version"] == 1)
        ma = r.json()["check"]["missing_partners"]
        print("  BOX-A 缺件报告:",
              [(m["missing_item"]["item_id"],
                [loc["box_no"] for loc in m["partner_scanned_in_boxes"]]) for m in ma])
        check("BOX-A 指出缺 BODY-1/BODY-2",
              {m["missing_item"]["item_id"] for m in ma} == {"BODY-1", "BODY-2"})

        r = scan("BOX-B", bodies=["BODY-1"])
        check("BOX-B scan accepted v1", r.status_code == 200)

        r = seal("BOX-A", 1)
        check("BOX-A 分箱错扫封箱被拒 422", r.status_code == 422, r.text)
        codes = {x["code"] for x in r.json()["detail"]["reasons"]}
        print("  BOX-A 封箱原因 codes:", sorted(codes))
        check("原因含 partner_separated", "partner_separated" in codes)

        r = seal("BOX-B", 1)
        check("BOX-B 分箱错扫封箱被拒 422", r.status_code == 422)
        codes_b = {x["code"] for x in r.json()["detail"]["reasons"]}
        check("BOX-B 原因含 partner_separated", "partner_separated" in codes_b)

        ga = cli.get(f"/packing/deliveries/{NO}/boxes/BOX-A").json()
        check("失败后 BOX-A 记录保留且仍为敞口 v1",
              ga["status"] == "open" and ga["version"] == 1
              and ga["scan"]["lids"] == ["LID-1", "LID-2"])
        print("  失败后查箱 BOX-A 仍为 open v1，记录完整保留")

        # ------------------------------------------------------- scenario 2
        section("场景二：别箱重扫 —— 同一件扫进两个敞口箱，撞号照实登记并拦截封箱")
        r = scan("BOX-C", lids=["LID-3"], bodies=["BODY-3"])
        check("BOX-C 成套扫描 v1", r.status_code == 200
              and r.json()["check"]["complete_sets"] == 1)
        r = scan("BOX-D", lids=["LID-3"])
        check("BOX-D 重复扫 LID-3 被登记（敞口撞号允许）", r.status_code == 200)

        gc = cli.get(f"/packing/deliveries/{NO}/boxes/BOX-C").json()
        dups = gc["check"]["duplicated_items"]
        print("  BOX-C 别箱重复件:",
              [(d["item"]["item_id"], d["other_boxes"]) for d in dups])
        check("BOX-C 查出 LID-3 在 BOX-D 重复",
              len(dups) == 1 and dups[0]["item"]["item_id"] == "LID-3"
              and dups[0]["other_boxes"] == ["BOX-D"])

        coll = cli.get(f"/packing/deliveries/{NO}/collisions").json()
        check("撞号登记端点列出 LID-3",
              any(c["item_id"] == "LID-3" and c["box_numbers"] == ["BOX-C", "BOX-D"]
                  for c in coll["collisions"]))

        r = seal("BOX-C", 1)
        check("BOX-C 带 v1 封箱因别箱重扫被拒 422", r.status_code == 422, r.text)
        codes_c = {x["code"] for x in r.json()["detail"]["reasons"]}
        print("  BOX-C 封箱原因 codes:", sorted(codes_c))
        check("原因含 cross_box_duplicate", "cross_box_duplicate" in codes_c)

        r = seal("BOX-D", 1)
        check("BOX-D 封箱同样被拒（缺原配 + 撞号）", r.status_code == 422)
        codes_d = {x["code"] for x in r.json()["detail"]["reasons"]}
        check("BOX-D 原因含 partner_separated 与 cross_box_duplicate",
              {"partner_separated", "cross_box_duplicate"} <= codes_d)

        # ------------------------------------------------------- recovery
        section("纠正：敞口箱整份重扫替换为正确装箱，重新查版本后封箱")
        # Scenario 1 fix: A takes kit 1, B takes kit 2 (full replacement).
        r = scan("BOX-A", lids=["LID-1"], bodies=["BODY-1"])  # v2
        check("BOX-A 整份重扫 v2", r.status_code == 200 and r.json()["version"] == 2)
        # B still holds BODY-1 at this instant -> transient collision is visible.
        r = scan("BOX-B", lids=["LID-2"], bodies=["BODY-2"])  # v2 replaces [BODY-1]
        check("BOX-B 整份重扫 v2", r.status_code == 200 and r.json()["version"] == 2)
        r = seal("BOX-A", 2)
        check("BOX-A 纠正后带 v2 封箱成功", r.status_code == 200, r.text)
        check("BOX-A 实装 1 套", r.json()["packing_list"]["kit_count"] == 1)
        r = seal("BOX-B", 2)
        check("BOX-B 纠正后带 v2 封箱成功", r.status_code == 200, r.text)

        # Scenario 2 fix: D replaced with kit 4; C seals at its unchanged v1.
        r = scan("BOX-D", lids=["LID-4"], bodies=["BODY-4"])  # v2
        check("BOX-D 整份重扫去掉重复件并配齐第 4 套",
              r.status_code == 200 and r.json()["check"]["duplicated_items"] == [])
        r = seal("BOX-C", 1)
        check("BOX-C 撞号消除后带原 v1 封箱成功", r.status_code == 200, r.text)
        r = seal("BOX-D", 2)
        check("BOX-D 带 v2 封箱成功", r.status_code == 200, r.text)

        # Kit 5/6 packed together in BOX-E.
        r = scan("BOX-E", lids=["LID-5", "LID-6"], bodies=["BODY-5", "BODY-6"])
        check("BOX-E 两成套扫描", r.status_code == 200
              and r.json()["check"]["complete_sets"] == 2)
        r = seal("BOX-E", 99)
        check("敞口箱带陈旧版本封箱 -> 409 version_mismatch",
              r.status_code == 409 and r.json()["detail"]["code"] == "version_mismatch",
              r.text)
        r = seal("BOX-E", 1)
        check("BOX-E 用当前 v1 封箱成功", r.status_code == 200, r.text)

        # ------------------------------------------------------- protections
        section("已封箱保护：拒绝重扫已封箱、拒绝往别箱录入已封件、可查实装清单")
        r = scan("BOX-A", lids=["LID-1"], bodies=["BODY-1"])
        check("重扫已封 BOX-A -> 409 box_sealed",
              r.status_code == 409 and r.json()["detail"]["code"] == "box_sealed")

        r = scan("BOX-F", lids=["LID-1"])
        check("往 BOX-F 录入已封盖 LID-1 -> 409 item_sealed_in_other_box",
              r.status_code == 409
              and r.json()["detail"]["code"] == "item_sealed_in_other_box"
              and r.json()["detail"]["items"][0]["sealed_box_no"] == "BOX-A")

        r = scan("BOX-F", bodies=["BODY-3"])
        check("往 BOX-F 录入已封器身 BODY-3 -> 409",
              r.status_code == 409
              and r.json()["detail"]["code"] == "item_sealed_in_other_box"
              and r.json()["detail"]["items"][0]["sealed_box_no"] == "BOX-C")

        r = cli.get(f"/packing/deliveries/{NO}/boxes/BOX-E/packing-list")
        check("已封 BOX-E 实装清单可查（2 套）",
              r.status_code == 200 and r.json()["kit_count"] == 2
              and r.json()["lids"] == ["LID-5", "LID-6"])

        r = cli.get(f"/packing/deliveries/{NO}/collisions")
        check("最终跨箱撞号清零", r.json()["collision_count"] == 0, r.text)

        boxes = cli.get(f"/packing/deliveries/{NO}/boxes").json()
        sealed = {b["box_no"]: b for b in boxes if b["status"] == "sealed"}
        check("5 个箱全部封好 (A/B/C/D/E)",
              set(sealed) == {"BOX-A", "BOX-B", "BOX-C", "BOX-D", "BOX-E"},
              str([(b["box_no"], b["status"]) for b in boxes]))

        section("演示结论")
        print(f"交付单 {NO}：6 套原配件，5 个箱全部核对封箱；"
              f"断言 {len(PRESS)} 项全部通过。")
        print(f"Swagger 演示：打开 {BASE_URL}/docs ，分组「装箱核对 packing」。")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
