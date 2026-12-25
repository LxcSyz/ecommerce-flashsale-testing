"""
实验 B：高数据量慢查询 EXPLAIN 诊断 + 联合索引调优对比实验
=========================================================
模拟 50,000 条订单数据下的高频业务查询：
  SELECT id, status, total_cents, created_at
  FROM orders
  WHERE user_id = ? AND status = ?
  ORDER BY created_at DESC
  LIMIT 20

对比：
  1. 优化前（无联合索引）：EXPLAIN QUERY PLAN 显示 SCAN orders + USE TEMP B-TREE FOR ORDER BY
  2. 优化后（建立联合索引 idx_orders_user_status_created(user_id, status, created_at DESC)）：
     EXPLAIN QUERY PLAN 显示 SEARCH orders USING INDEX，消除全表扫描与临时排序，对比 P50/P95/P99 与 QPS。
"""
from __future__ import annotations

import json
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import connect, initialize

HOT_SQL = """
SELECT id, status, total_cents, created_at
FROM orders
WHERE user_id = ? AND status = ?
ORDER BY created_at DESC
LIMIT 20
""".strip()


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


def _benchmark_query(conn, rounds: int = 120) -> dict:
    plan_rows = conn.execute(f"EXPLAIN QUERY PLAN {HOT_SQL}", (42, "paid")).fetchall()
    plan = [dict(r).get("detail", str(tuple(r))) for r in plan_rows]

    latencies_ms: list[float] = []
    statuses = ("pending", "paid", "cancelled")
    t_total_start = time.perf_counter()
    for i in range(rounds):
        uid = (i % 500) + 1
        st = statuses[i % 3]
        t0 = time.perf_counter()
        conn.execute(HOT_SQL, (uid, st)).fetchall()
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
    total_s = max(time.perf_counter() - t_total_start, 1e-6)

    return {
        "explain_query_plan": plan,
        "rounds": rounds,
        "p50_ms": _percentile(latencies_ms, 50),
        "p95_ms": _percentile(latencies_ms, 95),
        "p99_ms": _percentile(latencies_ms, 99),
        "avg_ms": round(statistics.mean(latencies_ms), 3),
        "qps": round(rounds / total_s, 1),
    }


def run_perf_explain_lab(order_count: int = 50000, rounds: int = 120) -> dict:
    with tempfile.TemporaryDirectory(prefix="tradelab_perf_") as tmp:
        db_path = Path(tmp) / "perf_lab.db"
        initialize(db_path)
        conn = connect(db_path)
        try:
            # 1. 插入 500 个测试用户 + 50,000 条模拟订单
            conn.execute("BEGIN")
            conn.executemany(
                "INSERT INTO users(id, username, password_hash) VALUES (?, ?, ?)",
                [(uid, f"perf_user_{uid}", "salt:hash") for uid in range(1, 501)],
            )
            rng = random.Random(2026)
            statuses = ("pending", "paid", "cancelled")
            base_ts = time.time() - 86400 * 30
            orders_batch = [
                (
                    i,
                    rng.randint(1, 500),
                    statuses[i % 3],
                    rng.choice((8900, 9900, 19900, 28800)),
                    "flash" if i % 5 == 0 else "regular",
                    f"perf-key-{i}",
                    "fp",
                    base_ts + i * 1.5,
                )
                for i in range(1, order_count + 1)
            ]
            conn.executemany(
                "INSERT INTO orders(id, user_id, status, total_cents, kind, idempotency_key, fingerprint, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                orders_batch,
            )
            conn.commit()

            # 2. 优化前基准压测
            before = _benchmark_query(conn, rounds=rounds)

            # 3. 依据最左前缀 + 排序消除原则建立联合索引
            conn.execute(
                "CREATE INDEX idx_orders_user_status_created "
                "ON orders(user_id, status, created_at DESC)"
            )
            conn.execute("ANALYZE")

            # 4. 优化后复压对比
            after = _benchmark_query(conn, rounds=rounds)
            speedup = round(before["p95_ms"] / max(after["p95_ms"], 0.001), 1)

            return {
                "order_rows": order_count,
                "hot_sql": HOT_SQL,
                "index_ddl": "CREATE INDEX idx_orders_user_status_created ON orders(user_id, status, created_at DESC);",
                "before_index": before,
                "after_index": after,
                "p95_speedup_x": speedup,
            }
        finally:
            conn.close()


if __name__ == "__main__":
    result = run_perf_explain_lab()
    print(json.dumps(result, ensure_ascii=False, indent=2))
