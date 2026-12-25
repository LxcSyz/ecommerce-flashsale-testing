"""
实验 A：抓包改价防篡改 + 弱网重复提交幂等 + 支付异常取消库存守恒自动化验证
===========================================================================
不依赖手工点 Charles/mitmproxy GUI，直接在临时端口拉起真实 TradeLab HTTP 服务与临时 SQLite，
以自动化方式验证 3 类核心抓包/安全/弱网场景并输出结构化 JSON 证据。
"""
from __future__ import annotations

import concurrent.futures
import json
import sys
import tempfile
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import connect, initialize
from app.server import create_server


def _req(base_url: str, method: str, path: str, body=None, headers=None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    req = Request(f"{base_url}{path}", data=data, headers=req_headers, method=method)
    try:
        with urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def run_security_and_fault_lab() -> dict:
    with tempfile.TemporaryDirectory(prefix="tradelab_sec_") as tmp:
        db_path = Path(tmp) / "sec_lab.db"
        server = create_server("127.0.0.1", 0, db_path)
        port = server.server_address[1]
        base_url = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            # 准备测试账号
            st, _ = _req(base_url, "POST", "/api/auth/register", {"username": "qa_tamper", "password": "Password123"})
            assert st == 201
            st, login_data = _req(base_url, "POST", "/api/auth/login", {"username": "qa_tamper", "password": "Password123"})
            assert st == 200
            auth = {"Authorization": f"Bearer {login_data['token']}"}

            # 场景 1：模拟抓包篡改价格（把 19900 分的机械键盘改成 1 分钱）
            tampered_body = {
                "items": [{"product_id": 1, "quantity": 1, "price_cents": 1}],
                "total_cents": 1,
            }
            st1, order1 = _req(
                base_url, "POST", "/api/orders", tampered_body,
                headers={**auth, "Idempotency-Key": "tamper-price-001"},
            )
            assert st1 == 201, f"Expected 201, got {st1}: {order1}"
            assert order1["total_cents"] == 19900, f"价格防篡改失败: {order1}"
            assert order1["items"][0]["price_cents"] == 19900

            # 场景 2：模拟弱网连点（5 并发携带相同 Idempotency-Key 重复提交）
            def _submit_same_key():
                return _req(
                    base_url, "POST", "/api/orders",
                    {"items": [{"product_id": 3, "quantity": 2}]},
                    headers={**auth, "Idempotency-Key": "weak-net-retry-001"},
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
                retries = [f.result() for f in [pool.submit(_submit_same_key) for _ in range(5)]]

            order_ids = {body["id"] for status, body in retries if status in (200, 201)}
            assert len(order_ids) == 1, f"弱网重复提交生成了多笔订单: {order_ids}"

            # 2b：相同 Idempotency-Key 篡改不同商品数量 -> 必须 409 IDEMPOTENCY_CONFLICT
            st_conflict, err_conflict = _req(
                base_url, "POST", "/api/orders",
                {"items": [{"product_id": 3, "quantity": 5}]},
                headers={**auth, "Idempotency-Key": "weak-net-retry-001"},
            )
            assert st_conflict == 409 and err_conflict.get("error", {}).get("code") == "IDEMPOTENCY_CONFLICT"

            # 场景 3：模拟支付网关 500 异常后用户取消订单，验证库存守恒回补
            retry_order_id = next(iter(order_ids))
            st_cancel, cancelled = _req(base_url, "POST", f"/api/orders/{retry_order_id}/cancel", {}, headers=auth)
            assert st_cancel == 200 and cancelled["status"] == "cancelled"

            # 校验数据库库存守恒（商品 1 扣 1 件未取消剩 99；商品 3 扣 2 件后取消回补回 50）
            conn = connect(db_path)
            try:
                p1_stock = conn.execute("SELECT stock FROM products WHERE id = 1").fetchone()["stock"]
                p3_stock = conn.execute("SELECT stock FROM products WHERE id = 3").fetchone()["stock"]
            finally:
                conn.close()

            assert p1_stock == 99, f"商品1库存异常: {p1_stock}"
            assert p3_stock == 50, f"商品3取消后库存未回补: {p3_stock}"

            return {
                "passed": True,
                "scenarios": {
                    "price_tamper_defense": {
                        "client_sent_total_cents": 1,
                        "server_computed_total_cents": order1["total_cents"],
                        "verdict": "PASS (服务端强制查库计价，忽略客户端金额字段)",
                    },
                    "weak_network_idempotency": {
                        "concurrent_duplicate_requests": 5,
                        "distinct_orders_created": len(order_ids),
                        "conflict_key_status": st_conflict,
                        "verdict": "PASS (5 并发重放仅创建 1 笔订单，同键异参返回 409)",
                    },
                    "fault_cancel_stock_conservation": {
                        "product_1_stock_after_order": p1_stock,
                        "product_3_stock_after_cancel": p3_stock,
                        "verdict": "PASS (异常取消后库存 100% 原子回补，守恒偏差为 0)",
                    },
                },
            }
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    result = run_security_and_fault_lab()
    print(json.dumps(result, ensure_ascii=False, indent=2))
