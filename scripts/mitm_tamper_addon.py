"""
mitmproxy / mitmdump 抓包篡改、故障注入与弱网重放脚本
====================================================
演示 3 个中大厂软件测试/测开高频抓包专项场景：
  1. price_tamper       : 拦截下单请求，篡改商品单价/总价为 1 分钱，验证服务端价格防篡改
  2. fault_500          : 拦截支付请求，注入 HTTP 500 异常响应，验证前端容错与库存不丢失
  3. weak_network_delay : 模拟弱网 2.5s 延迟，配合前端重复点击验证 Idempotency-Key 幂等防重

运行方式（本机安装 mitmproxy 后）：
  MITM_SCENARIO=price_tamper mitmdump -p 8888 -s scripts/mitm_tamper_addon.py
"""
from __future__ import annotations

import json
import os
import time

try:
    from mitmproxy import http  # type: ignore
except ImportError:  # 允许无 mitmproxy 环境下做语法检查
    http = None  # type: ignore

SCENARIO = os.getenv("MITM_SCENARIO", "price_tamper")


class TradeLabTamperAddon:
    def request(self, flow) -> None:
        if SCENARIO == "price_tamper" and flow.request.method == "POST" and flow.request.path.endswith("/api/orders"):
            try:
                payload = json.loads(flow.request.get_text() or "{}")
            except ValueError:
                return
            payload["total_cents"] = 1
            for item in payload.get("items", []):
                if isinstance(item, dict):
                    item["price_cents"] = 1
            flow.request.set_text(json.dumps(payload, ensure_ascii=False))
            flow.request.headers["X-QA-Tampered"] = "price_cents=1"

        elif SCENARIO == "weak_network_delay" and flow.request.method == "POST" and "/api/orders" in flow.request.path:
            time.sleep(2.5)

        elif SCENARIO == "fault_500" and flow.request.method == "POST" and flow.request.path.endswith("/pay"):
            if http is not None:
                flow.response = http.Response.make(
                    500,
                    json.dumps({"code": "MOCK_GATEWAY_500", "message": "QA 抓包注入：模拟支付网关 500 异常"}, ensure_ascii=False).encode("utf-8"),
                    {"Content-Type": "application/json; charset=utf-8", "X-QA-Mocked": "true"},
                )


addons = [TradeLabTamperAddon()]
