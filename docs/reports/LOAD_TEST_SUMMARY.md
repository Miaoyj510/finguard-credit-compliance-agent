# 并发压测汇总（切片 10.1 · GATE-8 G8-03）

> **口径**：全部为**实测**，不是估算。压的是**只读 API**（界面真实调用路径），**不触发模型调用**；模型侧成本按**公开定价折算，非合同价**，见各轮报告。
>
> **边界**：本机为**演示形态**（i5-1135G7 / 16GB / 无 GPU）。这些数字反映**这套机器**的容量，**不是**云上规格；云上需在 staging 复测。

## 1. 结果总表

| 后端 | 并发 | 请求数 | 错误数 | 错误率 | RPS | P50 (ms) | P95 (ms) | P99 (ms) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| SQLite | 50 | 24403 | 0 | 0.0000% | 1217.99 | 22.06 | 90.62 | 137.98 |
| SQLite | 100 | 25293 | 0 | 0.0000% | 1008.89 | 45.53 | 206.57 | 325.17 |
| postgres | 50 | 15602 | 0 | 0.0000% | 775.75 | 4.24 | 230.48 | 315.15 |
| postgres | 100 | 16999 | 0 | 0.0000% | 674.39 | 4.58 | 478.51 | 679.5 |

## 2. 怎么读这张表

| 结论 | 依据 |
| --- | --- |
| **50—100 并发下错误率为 0** | 四个场景（两后端 × 两档并发）错误数均为 0 |
| SQLite 形态吞吐更高 | 本机文件库 + 单写者，读多写少场景下最省 |
| postgres 形态 P95 更高 | 每次读都过一次网络往返；**这是形态差异，不是缺陷** |
| PRD 的「P95 ≤ 10 分钟」不是这条指标 | 该口径指**整件业务件的端到端处理**（含模型调用），只读 API 的 P95 是**毫秒级**；两者不是一回事 |

## 3. 这轮压测**逼出来的两个真缺陷**（已修）

| 缺陷 | 根因 | 处置 |
| --- | --- | --- |
| 服务端监听队列只有 5 | 标准库 ``ThreadingHTTPServer`` 默认 ``request_queue_size=5``，并发一上来连接被**直接拒掉** | 放大到 128（``api/server.py``） |
| 身份服务在并发登录下自崩 | 单条 sqlite 连接服务多线程 + 大量 ``with self._conn:``（BEGIN/COMMIT），事务状态互相踩 | 实例级 ``RLock`` 串行化（``identity/local.py``），并补 3 条并发断言 |

> 这两条**只有压测能发现**——功能测试是串行的，根本碰不到「两个线程同时进事务」。

## 4. 仍然**未评测**的部分

- **staging 环境复测**：本机不是客户方 staging，跨可用区延迟、带宽、真实负载下的表现**未评测**。
- **模型调用路径的端到端并发**：本轮压的是只读 API；带模型调用的业务件并发**未评测**（受限于 MiniMax 配额与出域策略）。
- **峰值持续时长**：本轮每档 20—25 秒；「持续 10 分钟不掉链子」**未评测**。
- **多实例横向扩展**：本轮是单进程多线程；多实例 + 负载均衡**未评测**。
- **写路径的高并发**：本轮写路径只有登录与签核；事件写入的并发已由契约测试（8 线程 × 6 次追加，链连续性）覆盖，但**不是压测口径**。

## 5. 复跑方式

```bash
# SQLite 形态
python scripts/demo_sign_flow.py
FINGUARD_IDENTITY_DB=data/identity.db FINGUARD_DB_PATH=data/finguard.db \
    python -m finguard.api
python scripts/load_test.py --base http://127.0.0.1:8765 --concurrency 50

# postgres 形态
docker compose -f docker-compose.pg.yml up -d
python scripts/demo_sign_flow.py --db postgresql://finguard:finguard@127.0.0.1:55432/finguard
FINGUARD_IDENTITY_DB=data/identity.db \
FINGUARD_DB_PATH=postgresql://finguard:finguard@127.0.0.1:55432/finguard \
    python -m finguard.api
python scripts/load_test.py --base http://127.0.0.1:8765 --concurrency 100
```

