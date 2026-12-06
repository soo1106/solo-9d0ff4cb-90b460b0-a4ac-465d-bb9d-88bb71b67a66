"""Shift close-of-books engine.

At a shift handover the pricing clerk picks one ledger batch as the close
cutoff.  When the close takes effect, the *whole* price list is recalculated
from the price-adjustment instructions that are still effective at or before
that batch: every committed batch with ``id <= cutoff`` is replayed in ledger
order while revoked batches are skipped automatically, so an undo that
succeeded before the close is reflected in the frozen table.

The frozen table is stored together with its cutoff in the ``closings`` table.
A close never moves the cutoff backwards:

* re-posting an existing cutoff returns the original frozen table (cached
  receipt, nothing is rewritten);
* posting a smaller cutoff than the current one is rejected with 409;
* if the recalculation produces a negative price the close fails and any
  previously saved close is left untouched.
"""
from __future__ import annotations

import json
import os
from typing import Any

import db


def _price_list(
    conn, product_rows, prices: dict[int, int]
) -> list[dict[str, Any]]:
    return [
        {
            "product_id": row["id"],
            "sku": row["sku"],
            "name": row["name"],
            "base_price_cents": row["base_price_cents"],
            "price_cents": prices[row["id"]],
        }
        for row in product_rows
    ]


def _receipt(closing: dict[str, Any], *, cached: bool) -> dict[str, Any]:
    return {
        "status": "cached" if cached else "closed",
        "cutoff_batch_id": closing["cutoff_batch_id"],
        "created_at": closing["created_at"],
        "product_count": closing["product_count"],
        "price_list": closing["price_list"],
        "message": (
            "同截止批次重交：返回首次关账保存的价目表，未改动任何数据。"
            if cached
            else "关账成功：已按截至该批次仍有效的调价指令重算并保存整张价目表。"
        ),
    }


def close_books(
    db_path: str | os.PathLike[str], cutoff_batch_id: Any
) -> tuple[dict[str, Any], int]:
    """Close the books at ``cutoff_batch_id``.

    Returns ``(receipt, http_status)``.  A failed close raises
    :class:`db.ValidationError`; the write transaction is rolled back so an
    already-saved close (and the rest of the ledger) stays in place.
    """
    cutoff = db.parse_batch_id(cutoff_batch_id)

    # ---- Phase 1: read-only pre-checks -----------------------------------
    conn = db.connect(db_path)
    try:
        batch = db.batch_by_id(conn, cutoff)
        if batch is None:
            raise db.ValidationError(
                f"批次 #{cutoff} 不存在，不能作为关账截止批次。",
                details={"cutoff_batch_id": cutoff},
                http_status=404,
            )
        existing = db.closing_by_cutoff(conn, cutoff)
        if existing is not None:
            return _receipt(existing, cached=True), 200
        current = db.current_cutoff(conn)
        if current is not None and cutoff <= current:
            raise db.ValidationError(
                f"关账截止点只能往后推进：当前已关账至批次 #{current}，"
                f"不能再以批次 #{cutoff} 关账。",
                details={
                    "cutoff_batch_id": cutoff,
                    "current_cutoff_batch_id": current,
                },
                http_status=409,
            )
    finally:
        conn.close()

    # ---- Phase 2: effective transaction, serialized with all writers -----
    conn = db.connect(db_path)
    try:
        with db.write_transaction(conn):
            existing = db.closing_by_cutoff(conn, cutoff)
            if existing is not None:
                return _receipt(existing, cached=True), 200

            current = db.current_cutoff(conn)
            if current is not None and cutoff <= current:
                raise db.ValidationError(
                    f"关账截止点只能往后推进：当前已关账至批次 #{current}，"
                    f"不能再以批次 #{cutoff} 关账。",
                    details={
                        "cutoff_batch_id": cutoff,
                        "current_cutoff_batch_id": current,
                    },
                    http_status=409,
                )
            if db.batch_by_id(conn, cutoff) is None:
                raise db.ValidationError(
                    f"批次 #{cutoff} 在关账途中不存在。",
                    details={"cutoff_batch_id": cutoff},
                    http_status=404,
                )

            # Only instructions effective at or before the cutoff count.
            # replay_prices filters on committed batches, so batches revoked
            # by a prior successful undo are excluded automatically.
            product_rows = db.products(conn)
            prices = db.replay_prices(conn, max_batch_id=cutoff)
            negatives = db.negative_prices(prices, product_rows)
            if negatives:
                # Raising inside the write transaction rolls it back: the
                # previously saved close, prices and ledger are all preserved.
                raise db.ValidationError(
                    "关账失败：按截至批次 #"
                    + str(cutoff)
                    + " 仍有效的指令重算出现负价，已有关账结果继续沿用。",
                    details={
                        "cutoff_batch_id": cutoff,
                        "negative_prices": negatives,
                        "previous_close_preserved": current is not None,
                    },
                    http_status=422,
                )

            price_list = _price_list(conn, product_rows, prices)
            created_at = db.utc_now()
            conn.execute(
                "INSERT INTO closings (cutoff_batch_id, price_list_json, "
                "product_count, created_at) VALUES (?, ?, ?, ?)",
                (cutoff, json.dumps(price_list, ensure_ascii=False),
                 len(price_list), created_at),
            )
            saved = {
                "cutoff_batch_id": cutoff,
                "created_at": created_at,
                "product_count": len(price_list),
                "price_list": price_list,
            }
            return _receipt(saved, cached=False), 201
    finally:
        conn.close()
