"""End-to-end demo against a running server (docker compose or local).

Usage:
    python3 scripts/e2e.py http://127.0.0.1:8000 all

Scenarios (run on one fresh sample database, in this order):
  1. rollback  – undo batch 1 (the mistaken entry).  Batches 2 and 3 were
                 entered later and would drive the lamp negative, so the whole
                 undo must roll back; prices and ledger stay unchanged.
  2. success   – undo batch 2 while a new batch is submitted during the
                 recovery pause.  The mid-flight batch must be included in the
                 replay, batch 2 is skipped, and the undo succeeds.
  3. cache     – resubmit batch 2: returns the first success result unchanged.
  4. reject    – undo batch 3: rejected because the sample DB already let one
                 batch be undone successfully.

`rollback` does not consume the one-success allowance, so both scenarios fit in
a single fresh database.  The `closing` scenario performs its own successful
undo and therefore needs a fresh sample database on its own:

    python3 scripts/e2e.py http://127.0.0.1:8000 closing
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
SCENARIO = sys.argv[2] if len(sys.argv) > 2 else "all"


def call(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def yuan(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}¥{cents // 100}.{cents % 100:02d}"


def show(title: str, state: dict) -> None:
    print(f"\n== {title} ==")
    for p in state["products"]:
        print(f"  {p['name']:<14} {yuan(p['current_price_cents']):>9}")
    print("  流水：", ", ".join(f"#{b['id']}({b['status']})" for b in state["batches"]))


def scenario_rollback() -> None:
    _, state = call("GET", "/api/state")
    show("撤销前", state)
    before = {p["id"]: p["current_price_cents"] for p in state["products"]}

    code, body = call("POST", "/api/undo/1")
    print("\n== 撤销批次 #1（误提交；后续批次已依赖其涨价）==")
    print("HTTP", code, json.dumps(
        {k: body.get(k) for k in ("status", "message", "negative_prices")},
        ensure_ascii=False, indent=2))
    _, after = call("GET", "/api/state")
    unchanged = before == {p["id"]: p["current_price_cents"] for p in after["products"]}
    print("  现价未变：", unchanged)
    print("  流水状态：", [(b["id"], b["status"]) for b in after["batches"]])
    print("  undo_success_batch_id：", after.get("undo_success_batch_id"))


def scenario_success() -> None:
    _, state = call("GET", "/api/state")
    show("撤销前", state)
    if state.get("undo_success_batch_id") is not None:
        print("\n  跳过：本库已成功撤销过一批；请重建样例库后重跑。")
        return

    result: dict = {}

    def worker() -> None:
        code, body = call("POST", "/api/undo/2", {"pause_ms": 800})
        result["code"], result["body"] = code, body

    thread = threading.Thread(target=worker)
    thread.start()
    time.sleep(0.25)
    code, created = call("POST", "/api/batches", {
        "title": "撤销途中提交 · 音箱改价",
        "mode": "set",
        "product_ids": [3],
        "amount_cents": 20500,
    })
    print(f"\n[撤销计算中提交] HTTP {code} batch #{created.get('batch_id')}"
          + (f" 错误：{created['error']}" if "error" in created else ""))
    thread.join()

    code, body = result["code"], result["body"]
    print("\n== 撤销批次 #2（计算期间有后来调价） ==")
    print("HTTP", code, json.dumps(
        {k: body.get(k) for k in ("status", "batch_id", "snapshot_batch_id", "message")},
        ensure_ascii=False, indent=2))
    if body.get("status") in ("success", "cached"):
        for b, a in zip(body["before_products"], body["after_products"]):
            print(f"  {b['name']:<14} {b['price_cents']:>7} -> {a['price_cents']:>7} 分")
        print("  重算生效于批次 #", body["snapshot_batch_id"],
              "，撤销途中提交且已纳入重算：", [lb["id"] for lb in body["later_batches"]])
    _, state = call("GET", "/api/state")
    show("恢复后", state)

    code, cached = call("POST", "/api/undo/2")
    print("\n== 同批重交 ==")
    print("HTTP", code, cached.get("status"), cached.get("cache_note"))
    same = all(
        c["price_cents"] == f["price_cents"]
        for c, f in zip(cached.get("after_products", []), body.get("after_products", []))
    )
    print("  恢复后价格与首次成功结果一致：", same)

    code, rejected = call("POST", "/api/undo/3")
    print("\n== 再撤销另一批（样例库只允许成功一批）==")
    print("HTTP", code, rejected.get("error"))


def scenario_closing() -> None:
    """Close-of-books flow, meant to run on a FRESH sample database."""
    _, state = call("GET", "/api/state")
    show("关账前", state)

    # 1. Undo batch 2 first, then close at batch 3: the frozen table must
    #    reflect the successful undo (batch 2 skipped during replay).
    code, undo = call("POST", "/api/undo/2")
    print("\n== 先撤销批次 #2 ==")
    if undo.get("status") not in ("success", "cached"):
        print("HTTP", code, "（本库已无法再成功撤销；请用新库重跑 closing 场景）", undo.get("error"))
        return
    print("HTTP", code, undo.get("status"), "·", undo.get("message"))

    code, body = call("POST", "/api/closing", {"cutoff_batch_id": 3})
    print("\n== 以批次 #3 为截止点关账（撤销结果须反映到价目表） ==")
    print("HTTP", code, json.dumps(
        {k: body.get(k) for k in ("status", "cutoff_batch_id", "product_count", "message")},
        ensure_ascii=False, indent=2))
    for row in body.get("price_list", []):
        print(f"  {row['name']:<14} {yuan(row['price_cents']):>9}")

    # 2. Re-post the same cutoff: cached original table.
    code, cached = call("POST", "/api/closing", {"cutoff_batch_id": 3})
    print("\n== 同截止批次重交 ==")
    print("HTTP", code, cached.get("status"), cached.get("message"))
    same = cached.get("price_list") == body.get("price_list")
    print("  价目表与首次关账完全一致：", same)

    # 3. A smaller cutoff must be rejected; the close point never moves back.
    code, backward = call("POST", "/api/closing", {"cutoff_batch_id": 1})
    print("\n== 尝试把截止点回退到 #1 ==")
    print("HTTP", code, backward.get("error"))

    # 4. Undo a batch at or before the cutoff is now frozen out.
    code, frozen = call("POST", "/api/undo/1")
    print("\n== 关账后撤销截止点内的批次 #1 ==")
    print("HTTP", code, frozen.get("error"))

    # 5. Pricing continues; a post-cutoff batch is governed by the normal
    #    undo rules (here the sample DB's one-success allowance is already
    #    spent by batch 2, so it is rejected by that rule, not by the close).
    code, created = call("POST", "/api/batches", {
        "title": "关账后调价 · 键盘涨价",
        "mode": "increase", "product_ids": [4], "amount_cents": 1100,
    })
    new_id = created.get("batch_id")
    print(f"\n== 关账后继续调价（新批次 #{new_id}） ==")
    print("HTTP", code)
    code, undo2 = call("POST", f"/api/undo/{new_id}")
    print(f"撤销截止点之后的批次 #{new_id}：HTTP", code,
          undo2.get("status") or undo2.get("error"))
    print("  （该批次在截止点之后，按原撤销规则处理；本样例库成功额度已被 #2 用掉）")

    # 5b. The cutoff boundary itself is still the hard freeze line.
    code, at_cutoff = call("POST", "/api/undo/3")
    print(f"撤销恰在截止点上的批次 #3：HTTP", code, at_cutoff.get("error"))

    # 6. A new close advances the cutoff forward.
    code, advanced = call("POST", "/api/closing", {"cutoff_batch_id": new_id})
    print("\n== 再次关账，截止点推进到 #%s ==" % new_id)
    print("HTTP", code, advanced.get("status"), "cutoff =", advanced.get("cutoff_batch_id"))
    code, listing = call("GET", "/api/closings")
    print("  已保存关账：", [c["cutoff_batch_id"] for c in listing["closings"]])
    _, after = call("GET", "/api/state")
    show("最终状态", after)


def main() -> None:
    _, state = call("GET", "/api/state")
    print("server:", BASE)
    show("初始（恢复前）", state)

    if SCENARIO in ("all", "rollback"):
        scenario_rollback()
    if SCENARIO in ("all", "success"):
        scenario_success()
    if SCENARIO in ("all", "closing"):
        scenario_closing()

    _, attempts = call("GET", "/api/undo-attempts")
    print("\n== 恢复操作记录（独立审计表）==")
    for a in reversed(attempts["attempts"]):
        print(f"  #{a['id']} 批次#{a['batch_id']} {a['status']:<11} {a['message'][:52]}")


if __name__ == "__main__":
    main()
