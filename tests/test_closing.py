"""Tests for shift close-of-books and its interplay with undo.

Run with:  PYTHONPATH=. python3 -m pytest tests/test_closing.py -q
"""
from __future__ import annotations

import threading
import time

import pytest

import db
import recovery
import closing
from app import create_app


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "prices.db"
    db.init_db(path)
    return str(path)


@pytest.fixture()
def client(tmp_path):
    path = tmp_path / "web.db"
    db.init_db(path)
    app = create_app({"TESTING": True, "DATABASE": str(path)})
    return app.test_client()


def prices(path):
    return {row["id"]: row["current_price_cents"] for row in db.state_snapshot(path)["products"]}


SEED_PRICES = {1: 2700, 2: 9200, 3: 16900, 4: 12900, 5: 3500}


def closing_map(receipt):
    return {row["product_id"]: row["price_cents"] for row in receipt["price_list"]}


# ---- basic close -----------------------------------------------------------
def test_close_freezes_whole_price_list_at_cutoff(db_path):
    receipt, status = closing.close_books(db_path, 2)
    assert status == 201 and receipt["status"] == "closed"
    assert receipt["cutoff_batch_id"] == 2
    assert receipt["product_count"] == 5
    # Batches 1 and 2 replayed; batch 3 (id 3) is after the cutoff.
    expected = {1: 3200, 2: 8900, 3: 16900, 4: 12900, 5: 3500}
    assert closing_map(receipt) == expected
    snap = db.state_snapshot(db_path)
    assert snap["current_cutoff_batch_id"] == 2
    assert len(snap["closings"]) == 1
    # Closing must not change the live prices.
    assert prices(db_path) == SEED_PRICES


def test_close_at_last_batch_matches_current_prices(db_path):
    receipt, _ = closing.close_books(db_path, 3)
    assert closing_map(receipt) == SEED_PRICES


def test_close_nonexistent_batch_is_404(db_path):
    with pytest.raises(db.ValidationError) as exc:
        closing.close_books(db_path, 999)
    assert exc.value.http_status == 404
    assert db.state_snapshot(db_path)["current_cutoff_batch_id"] is None


def test_close_rejects_bad_batch_id(db_path):
    with pytest.raises(db.ValidationError):
        closing.close_books(db_path, "abc")
    with pytest.raises(db.ValidationError):
        closing.close_books(db_path, 0)


# ---- only moves forward, cached receipts -----------------------------------
def test_repost_same_cutoff_returns_original_table(db_path):
    first, s1 = closing.close_books(db_path, 2)
    assert s1 == 201
    second, s2 = closing.close_books(db_path, 2)
    assert s2 == 200 and second["status"] == "cached"
    assert second["price_list"] == first["price_list"]
    assert second["created_at"] == first["created_at"]
    # Only one row is ever stored for a cutoff.
    assert len(db.state_snapshot(db_path)["closings"]) == 1


def test_close_cannot_move_backward_and_keeps_previous_result(db_path):
    closing.close_books(db_path, 3)
    with pytest.raises(db.ValidationError) as exc:
        closing.close_books(db_path, 1)
    assert exc.value.http_status == 409
    assert exc.value.details["current_cutoff_batch_id"] == 3
    snap = db.state_snapshot(db_path)
    assert snap["current_cutoff_batch_id"] == 3
    assert [c["cutoff_batch_id"] for c in snap["closings"]] == [3]


def test_new_close_advances_forward(db_path):
    closing.close_books(db_path, 1)
    receipt, status = closing.close_books(db_path, 3)
    assert status == 201 and receipt["cutoff_batch_id"] == 3
    snap = db.state_snapshot(db_path)
    assert [c["cutoff_batch_id"] for c in snap["closings"]] == [1, 3]
    assert snap["current_cutoff_batch_id"] == 3


def test_query_old_cutoff_returns_saved_table(db_path):
    first, _ = closing.close_books(db_path, 2)
    closing.close_books(db_path, 3)  # advance the cutoff
    old, status = closing.close_books(db_path, 2)  # re-post / query old cutoff
    assert status == 200 and old["status"] == "cached"
    assert old["price_list"] == first["price_list"]


# ---- failed close keeps the existing close ---------------------------------
# A bounded replay can go negative *after* an earlier batch was revoked: the
# successful undo validated the full replay, but an earlier cutoff excludes the
# later batches that were keeping a price non-negative.
def _build_lamp_undo_then_negative_prefix(db_path):
    # Seeded batches are 1..3. Lamp (product 5) base = 4500; seeded batches
    # 1 (+5000) and 2 (-6000) leave it at 3500 before the new batches.
    b1 = db.create_batch(
        db_path, title="台灯先涨", mode="increase", product_ids=[5], amount_cents=5000
    )["batch_id"]  # -> 8500
    b2 = db.create_batch(
        db_path, title="台灯回调", mode="decrease", product_ids=[5], amount_cents=6000
    )["batch_id"]  # -> 2500, valid at submit time
    b3 = db.create_batch(
        db_path, title="台灯再涨", mode="increase", product_ids=[5], amount_cents=7000
    )["batch_id"]  # -> 9500
    # Undo b1: full replay without b1 = 3500 - 6000 + 7000 = 4500 >= 0, succeeds.
    undo, status = recovery.undo_batch(db_path, b1)
    assert status == 200 and undo["status"] == "success"
    return b1, b2, b3


def test_close_negative_replay_fails_and_saves_nothing(db_path):
    _b1, b2, _b3 = _build_lamp_undo_then_negative_prefix(db_path)
    # Close at b2: committed batches <= b2 exclude revoked b1, so the lamp
    # replays as 4500(base) +5000(seed1) -6000(seed2) -6000(b2) = -2500.
    with pytest.raises(db.ValidationError) as exc:
        closing.close_books(db_path, b2)
    assert exc.value.http_status == 422
    assert exc.value.details["cutoff_batch_id"] == b2
    assert exc.value.details["negative_prices"][0]["product_id"] == 5
    assert exc.value.details["negative_prices"][0]["price_cents"] == -2500
    # Nothing was saved: no close row, no cutoff.
    snap = db.state_snapshot(db_path)
    assert snap["current_cutoff_batch_id"] is None
    assert snap["closings"] == []
    # Live ledger and prices untouched (full replay still non-negative).
    assert prices(db_path)[5] == 4500


def test_failed_close_preserves_previous_close(db_path):
    _b1, b2, _b3 = _build_lamp_undo_then_negative_prefix(db_path)
    # A valid earlier close exists (cutoff 3 covers only seeded batches).
    ok, status = closing.close_books(db_path, 3)
    assert status == 201
    # The later close fails on the negative prefix.
    with pytest.raises(db.ValidationError) as exc:
        closing.close_books(db_path, b2)
    assert exc.value.http_status == 422
    assert exc.value.details["previous_close_preserved"] is True
    # Previous close survives, re-posting its cutoff returns the same table.
    cached, cstatus = closing.close_books(db_path, 3)
    assert cstatus == 200 and cached["status"] == "cached"
    assert cached["price_list"] == ok["price_list"]
    snap = db.state_snapshot(db_path)
    assert snap["current_cutoff_batch_id"] == 3
    assert [c["cutoff_batch_id"] for c in snap["closings"]] == [3]


# ---- undo / close interleaving ---------------------------------------------
def test_undo_before_close_is_reflected_in_frozen_table(db_path):
    # Undo batch 2 first (allowed: no close yet), then close at batch 3.
    result, status = recovery.undo_batch(db_path, 2)
    assert status == 200 and result["status"] == "success"
    receipt, _ = closing.close_books(db_path, 3)
    # Batch 2 is revoked, so the frozen table replays 1 and 3 only.
    assert closing_map(receipt) == {1: 2700, 2: 9200, 3: 19900, 4: 12900, 5: 9500}
    # Live prices match the frozen table at this cutoff.
    assert prices(db_path)[3] == 19900 and prices(db_path)[5] == 9500


def test_close_blocks_undo_at_and_before_cutoff(db_path):
    closing.close_books(db_path, 2)
    for bid in (1, 2):
        with pytest.raises(db.ValidationError) as exc:
            recovery.undo_batch(db_path, bid)
        assert exc.value.http_status == 409
        assert exc.value.details["current_cutoff_batch_id"] == 2
    # Ledger untouched.
    assert all(b["status"] == "committed" for b in db.state_snapshot(db_path)["batches"])


def test_undo_after_cutoff_still_allowed_by_original_rules(db_path):
    closing.close_books(db_path, 2)
    # Batch 3 is after the cutoff: undo still works under the normal rules.
    result, status = recovery.undo_batch(db_path, 3)
    assert status == 200 and result["status"] == "success"
    batches = {b["id"]: b for b in db.state_snapshot(db_path)["batches"]}
    assert batches[3]["status"] == "revoked"
    # The frozen close table for cutoff 2 is unchanged.
    saved = db.state_snapshot(db_path)["closings"][0]["price_list"]
    assert {r["product_id"]: r["price_cents"] for r in saved} == {
        1: 3200, 2: 8900, 3: 16900, 4: 12900, 5: 3500
    }


def test_cached_undo_receipt_survives_later_close(db_path):
    first, _ = recovery.undo_batch(db_path, 3)
    closing.close_books(db_path, 3)  # batch 3 is now inside the cutoff
    again, status = recovery.undo_batch(db_path, 3)  # re-submit same batch
    assert status == 200 and again["status"] == "cached"
    assert again["after_products"] == first["after_products"]


def test_undo_started_before_close_is_judged_at_effective_moment(db_path):
    """An undo whose provisional phase ran before a close must be rejected at
    its effective transaction if the close cutoff now covers the batch."""
    outcome = {}

    def pause(_phase):
        # The close lands while the undo is "calculating".
        receipt, status = closing.close_books(db_path, 2)
        outcome["close"] = (receipt["status"], status)

    with pytest.raises(db.ValidationError) as exc:
        recovery.undo_batch(db_path, 1, pause_hook=pause)
    assert exc.value.http_status == 409
    assert outcome["close"][0] == "closed"
    # Nothing revoked; the close is the only write that survived.
    snap = db.state_snapshot(db_path)
    assert all(b["status"] == "committed" for b in snap["batches"])
    assert snap["current_cutoff_batch_id"] == 2


def test_close_during_undo_then_undo_takes_effect_for_later_batch(db_path):
    """Close at cutoff 2 during an undo of batch 3 (past the cutoff): the undo
    still succeeds because batch 3 is beyond the close point."""
    def pause(_phase):
        closing.close_books(db_path, 2)

    result, status = recovery.undo_batch(db_path, 3, pause_hook=pause)
    assert status == 200 and result["status"] == "success"
    snap = db.state_snapshot(db_path)
    assert snap["current_cutoff_batch_id"] == 2
    assert {b["id"]: b["status"] for b in snap["batches"]}[3] == "revoked"


# ---- pricing continues after a close ---------------------------------------
def test_pricing_continues_after_close_and_later_close_advances(db_path):
    closing.close_books(db_path, 3)
    created = db.create_batch(
        db_path, title="关账后调价", mode="increase",
        product_ids=[1], amount_cents=800,
    )
    new_id = created["batch_id"]
    assert new_id > 3
    # Live prices move on; the saved close does not.
    assert prices(db_path)[1] == SEED_PRICES[1] + 800
    old_table = db.state_snapshot(db_path)["closings"][0]["price_list"]
    assert next(r for r in old_table if r["product_id"] == 1)["price_cents"] == 2700

    # Undo of a post-cutoff batch follows the normal rules and succeeds.
    undo, ustatus = recovery.undo_batch(db_path, new_id)
    assert ustatus == 200 and undo["status"] == "success"
    assert prices(db_path)[1] == SEED_PRICES[1]

    # A new close advances the cutoff forward.
    receipt, status = closing.close_books(db_path, new_id)
    assert status == 201 and receipt["cutoff_batch_id"] == new_id
    assert closing_map(receipt)[1] == SEED_PRICES[1]


def test_concurrent_close_and_submission_serialize(db_path):
    outcome = {}

    def submitter():
        time.sleep(0.05)
        try:
            r = db.create_batch(
                db_path, title="并发调价", mode="increase",
                product_ids=[4], amount_cents=250,
            )
            outcome["created"] = r["batch_id"]
        except db.ValidationError as exc:
            outcome["error"] = exc.message

    thread = threading.Thread(target=submitter)
    thread.start()
    receipt, status = closing.close_books(db_path, 3)
    thread.join()
    assert status == 201 and receipt["cutoff_batch_id"] == 3
    snap = db.state_snapshot(db_path)
    # Either the concurrent batch landed after the cutoff (still committed,
    # price applied live) or it was queued; the close itself is always intact.
    assert snap["current_cutoff_batch_id"] == 3
    assert all(p["current_price_cents"] >= 0 for p in snap["products"])


# ---- web / API routes ------------------------------------------------------
def test_web_close_form_renders_and_blocks_frozen_undo(client):
    resp = client.post("/closing", data={"cutoff_batch_id": "2"})
    assert resp.status_code == 200
    html = resp.data.decode()
    assert "关账结果" in html and "截止批次 #2" in html and "已关账冻结" in html

    # Undo button for a frozen batch is no longer rendered.
    page = client.get("/").data.decode()
    assert "不能再撤销" in page

    # Posting an undo anyway is rejected by the engine.
    denied = client.post("/undo/1")
    assert denied.status_code == 200
    assert "关账" in denied.data.decode()


def test_web_close_backward_is_flash_error(client):
    client.post("/closing", data={"cutoff_batch_id": "3"})
    resp = client.post("/closing", data={"cutoff_batch_id": "2"})
    html = resp.data.decode()
    assert "只能往后推进" in html
    state = client.get("/api/state").get_json()
    assert state["current_cutoff_batch_id"] == 3


def test_api_closing_and_closings(client):
    resp = client.post("/api/closing", json={"cutoff_batch_id": 2})
    assert resp.status_code == 201
    body = resp.get_json()
    assert body["status"] == "closed" and len(body["price_list"]) == 5

    # Same cutoff again -> cached original table.
    again = client.post("/api/closing", json={"cutoff_batch_id": 2})
    assert again.status_code == 200 and again.get_json()["status"] == "cached"

    listing = client.get("/api/closings").get_json()
    assert [c["cutoff_batch_id"] for c in listing["closings"]] == [2]

    # Backward close is a 409.
    backward = client.post("/api/closing", json={"cutoff_batch_id": 1})
    assert backward.status_code == 409

    # Undo at/under the cutoff is a 409.
    assert client.post("/api/undo/2").status_code == 409
    # Undo beyond the cutoff still follows normal rules (batch 3 -> success).
    ok = client.post("/api/undo/3")
    assert ok.status_code == 200 and ok.get_json()["status"] == "success"


def test_api_state_includes_closing_fields(client):
    client.post("/api/closing", json={"cutoff_batch_id": 1})
    state = client.get("/api/state").get_json()
    assert state["current_cutoff_batch_id"] == 1
    assert state["closings"][0]["cutoff_batch_id"] == 1
    assert "price_list" in state["closings"][0]
