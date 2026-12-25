# 第 3 周实战实验记录：抓包篡改/弱网容错 + 慢查询 `EXPLAIN` 索引调优 + K8s/监控排障速查

> 本实验基于 TradeLab 电商与秒杀系统，全部脚本均可本地/CI 一键复现，面向中大厂软件测试与测试开发面试的专项追问场景。

---

## 实验 A：抓包改价防篡改 + 弱网重复点击幂等 + 异常取消库存守恒

### 1. 抓包脚本（`mitmproxy` / `mitmdump`）
* 脚本位置：[`scripts/mitm_tamper_addon.py`](../scripts/mitm_tamper_addon.py)
* 支持通过环境变量 `MITM_SCENARIO` 切换三大经典抓包专项：
  - `price_tamper`：拦截 `POST /api/orders`，将请求体中的 `price_cents` 和 `total_cents` 篡改为 `1`（1 分钱）；
  - `fault_500`：拦截 `POST /api/orders/*/pay`，直接返回 Mock HTTP `500` 异常响应，验证前端容错与订单状态安全；
  - `weak_network_delay`：对下单请求注入 `2.5s` 弱网延迟，配合重复点击验证 `Idempotency-Key` 幂等防重。

### 2. 自动化回归验证（已接入 GitHub Actions）
运行 `python scripts/run_security_and_fault_lab.py`，在独立临时端口和临时数据库上自动验证 3 类核心场景：

| 专项场景 | 模拟手法 | 预期防御与实测结果 | 状态 |
| :--- | :--- | :--- | :---: |
| **价格防篡改** | 客户端请求体注入 `price_cents: 1, total_cents: 1` 购买原价 19900 分机械键盘 | 服务端完全忽略客户端金额字段，按库内单价计算 `total_cents = 19900` | ✅ PASS |
| **弱网重复提交幂等** | 5 线程并发携带相同 `Idempotency-Key` 重复下单；随后同键改参数重放 | 5 次并发仅生成 **1 笔订单**；同键异参返回 `HTTP 409 IDEMPOTENCY_CONFLICT` | ✅ PASS |
| **支付异常取消回补** | 模拟支付失败/超时后取消订单，直连数据库核对商品库存 | 取消后库存 100% 原子回补（商品 3 恢复 `50`），守恒偏差为 `0` | ✅ PASS |

---

## 实验 B：50,000 行订单表慢查询 `EXPLAIN` 诊断与联合索引调优

### 1. 业务高频查询 SQL
```sql
SELECT id, status, total_cents, created_at
FROM orders
WHERE user_id = ? AND status = ?
ORDER BY created_at DESC
LIMIT 20;
```

### 2. `EXPLAIN QUERY PLAN` 瓶颈诊断与索引设计
运行 `python scripts/run_perf_explain_lab.py`（50,000 条订单 × 120 轮高频查询实测）：

* **优化前执行计划**：
  - `SEARCH orders USING INDEX sqlite_autoindex_orders_1 (user_id=?)`
  - **`USE TEMP B-TREE FOR ORDER BY`**（瓶颈根因：表上仅有 `UNIQUE(user_id, idempotency_key)`，无法覆盖 `status` 过滤与 `created_at DESC` 排序，每次查询都必须回表扫描该用户全部订单并做临时 B-Tree 排序，在 MySQL InnoDB 中等价于 `Using where; Using filesort`）。
* **优化方案（遵循最左前缀 + 消除临时排序原则）**：
  ```sql
  CREATE INDEX idx_orders_user_status_created
  ON orders(user_id, status, created_at DESC);
  ```
* **优化后执行计划**：
  - **`SEARCH orders USING INDEX idx_orders_user_status_created (user_id=? AND status=?)`**（完全消除 `USE TEMP B-TREE FOR ORDER BY`）。

### 3. 压测实测对比（50,000 行订单）

| 性能指标 | 优化前（无联合索引） | 优化后（建立联合索引） | 提升幅度 |
| :--- | :---: | :---: | :---: |
| **执行计划** | 仅命中 `user_id` + `USE TEMP B-TREE` | 精准命中 `(user_id, status, created_at DESC)` | 消除临时排序 |
| **P50 延迟** | 0.340 ms | **0.079 ms** | **4.3x 提速** |
| **P95 延迟** | 0.607 ms | **0.170 ms** | **3.6x 提速** |
| **P99 延迟** | 0.814 ms | **0.260 ms** | **3.1x 提速** |
| **查询 QPS** | 2,675.4 req/s | **10,654.4 req/s** | **4.0x 提升** |

---

## 附：中大厂测开高频排障速查（K8s `kubectl` / Prometheus + Grafana / Linux）

### 1. Kubernetes（`kubectl`）测试环境排障 8 件套
```bash
kubectl get pods -n test-env -o wide                       # 查看 Pod 状态与所在节点
kubectl describe pod <pod-name> -n test-env                # 查 CrashLoopBackOff / OOMKilled / 镜像拉取失败原因
kubectl logs -f --tail=200 <pod-name> -n test-env          # 实时追踪业务异常堆栈
kubectl logs --previous <pod-name> -n test-env             # 查看容器崩溃重启前的最后日志（高频考点！）
kubectl exec -it <pod-name> -n test-env -- /bin/sh         # 进入容器抓包/查环境变量/测内网连通性
kubectl top pod -n test-env                                # 实时查看容器 CPU 与内存水位
kubectl get events -n test-env --sort-by=.lastTimestamp    # 按时间排序查集群异常事件
kubectl rollout undo deployment/<app> -n test-env          # 冒烟失败一键回滚测试环境版本
```

### 2. 性能压测监控闭环（Locust/JMeter + Prometheus + Grafana）
压测发现 TPS 拐点或 P99 飙升时，按“**四层漏斗**”定位瓶颈（面试标准答法）：
1. **压测机与网络层**：先排除施压机自身 CPU/句柄打满（`ulimit -n`）或连接池耗尽；
2. **应用层（Grafana / JVM / Python）**：看 CPU 使用率、线程阻塞数、GC 停顿（Full GC 频率）与接口错误率（502/503/504）；
3. **中间件与缓存层（Redis / MQ）**：看缓存命中率、连接数、是否发生缓存击穿/雪崩或队列积压；
4. **数据库层（MySQL / SQLite）**：抓慢查询日志（`slow_query_log`）→ `EXPLAIN` 看 `type`（避免 `ALL` 全表扫描）与 `Extra`（避免 `Using filesort` / `Using temporary`）→ 查锁等待（`SHOW ENGINE INNODB STATUS` / 事务写锁竞争）。
