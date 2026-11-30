# postgres 生产形态存储验证留档（切片 9.8）

> **这份文件的用途**：把「postgres 形态验过了」这句话**变成可复算的事实**，
> 而不是一句声明。评审方按下面的命令重跑一遍，结论必须一致。
> **没跑过就是未评测**——GATE-8 同一口径，不因「代码写了」而放宽。

## 1. 一句话结论

| 项 | 结论 |
| --- | --- |
| 存储契约（SQLite + postgres **同一套断言**） | **38 / 38 全部通过**（实测，2026-11-30） |
| postgres 实例 | `postgres:16-alpine`（docker，本机回环 `127.0.0.1:55432`） |
| 一键复跑命令 | `python scripts/pg_check.py` |
| 默认全量回归里的 postgres 部分 | **跳过 = 未评测**（别人的机器 / CI 上不一定有 postgres） |
| 退出码 | 0 = 契约全过；1 = 有失败或环境不可用 |

## 2. 复跑方式（评审方照此执行）

```bash
# 1) 起 postgres（单独编排，不进默认演示编排）
docker compose -f docker-compose.pg.yml up -d

# 2) 一键验证（自动起容器 → 跑契约 → 打结论）
python scripts/pg_check.py

# 3) 或手动跑（等价）
FINGUARD_TEST_PG_DSN=postgresql://finguard:finguard@127.0.0.1:55432/finguard \
    python scripts/verify.py --suite storage
```

预期末行：`结果：38 / 38 全部通过`。

## 2.1 API 层在 postgres 形态下也验过（不是只验存储层）

`FINGUARD_DB_PATH=postgresql://…` 启动 API 后，`scripts/ui_check.py --base http://127.0.0.1:8798`
实测结果：

| 检查项 | postgres 形态实测 | SQLite 形态实测 |
| --- | --- | --- |
| 未登录访问 `/api/cases` | HTTP 401 ✓ | HTTP 401 ✓ |
| `POST /api/session` 登录 | HTTP 200，角色=内控合规审查岗 / GATE-A ✓ | 同 ✓ |
| `GET /api/cases` | HTTP 200，取到真实案件 ✓ | 同 ✓ |
| `GET /api/cases/{id}` | HTTP 200，stage 可读 ✓ | 同 ✓ |
| `GET /api/cases/{id}/signatures` | HTTP 404（该数据集未造签核留痕，属预期） | HTTP 200，GATE-A 已签 ✓ |
| 静态页 4 个 | 全部 200 ✓ | 全部 200 ✓ |
| 案件表无写死演示行 / 有渲染容器 / 有空态元素 | ✓ | ✓ |

**结论**：换库只改**一个环境变量**，API 与界面**一行代码不用改**——
这正是「存储接口收敛成一层」当初的设计意图，现在有实测证据了。

## 3. 契约覆盖什么（37 项断言 + 1 条后端选择）

同一份 `tests/test_storage_contract.py`，`StorageContractMixin` 里的断言
**一字不改**地跑两个后端：

| 组 | 断言项 | 为什么它在契约里 |
| --- | --- | --- |
| 案件 | 存读往返 / 重复保存是更新 / 列表按业务日倒序 / 更新阶段 / 不存在返回空 | PRD 9.4 只读优先 + 案件是所有留痕的挂载点 |
| 事件与哈希链 | 追加与链校验 / 链头锚点存在且与链尾一致 / **改写内容则链校验失败** / **删尾被锚点检出** / 孤儿事件被外键拒绝 | PRD 8.9 留痕不可改写；只追加与锚点是「结论可回放」的地基 |
| 卷宗 | 幂等重存**不升版本** / 改写**版本递增且旧版留痕** / 读取还原六层容器 | G8-16：版本号是「这一层被改过几次」的唯一凭据 |
| 意见 | 改写留痕 / 幂等重存不升版本 / 读取带版本号 | 同上；意见是产品主输出 |
| 接口 | 仓库暴露锁 / 缺锁拒绝构造事件日志 / **回放引擎吃落库事件零改动** | 切片 6 的回放与切片 9.0 的 API 必须**换库不改代码** |

## 4. 两个后端的口径差异（刻意记录，不是遗漏）

| 维度 | SQLite 形态 | postgres 形态 | 为什么不同 |
| --- | --- | --- | --- |
| 并发写 | **单写者约束**（同文件同进程只允许一个实例，构造即报错） | 多进程可同时写 | sqlite 的 WAL 只保证读写并存，不保证两个写者的读改写原子；postgres 有行级锁与 MVCC |
| seq 分配 | 单写者天然串行 | **会话级 advisory lock**（`pg_advisory_lock`）圈住「取 seq → 落库」 | 两端都要「下一个 seq」唯一 |
| 链位一致�� | 单写者天然保证 | 落库时 `SELECT … FOR UPDATE` 锁链头锚点 + **链位一致性校验**（不符即报错，不静默写入） | 二次保险：并发写不能把链写歪 |
| 链头证明 | `persistence.anchor_proof()` | **同一个** `persistence.anchor_proof()` | 验链与写链各算各的 → 两个后端算出两种 proof，这是最难查的偏差 |
| 迁移 | `ALTER TABLE ADD COLUMN` + `PRAGMA table_info` | `ADD COLUMN IF NOT EXISTS` + `ON CONFLICT DO NOTHING` | 方言差异；迁移语义一致（只加列、只补历史，不改数据不删表） |
| 关闭 | `PRAGMA wal_checkpoint(TRUNCATE)` | 无（postgres 没有 WAL 边文件） | 形态差异 |

## 5. 明确写下的边界（不夸大）

| 项 | 状态 |
| --- | --- |
| postgres 契约在本机 `postgres:16-alpine` 上实测 | ✅ 已做（38/38） |
| **50–100 并发压测**（PRD 7.6.3 生产形态） | ❌ **未评测**——属 GATE-8 未完成项，本切片不碰 |
| postgres 备份 / 主备 / RTO·RPO | ❌ **未评测**——属 GATE-8 未完成项 |
| pgvector 向量库接入 | ❌ **不做**——本项目的判定走 DSL 规则引擎，向量检索只负责找依据，不进判定路径 |
| 连接池 / 多实例 API 横向扩展 | ❌ **未评测**——`postgres_repo` 每实例一连接，连接池留生产形态切片 |
| 凭据托管 | ❌ **不做**——编排里的口令是**本地一次性开发口令**，只对回环地址开放；生产由部署环境注入 |

## 6. 纪律

1. **缺依赖 / 连不上 = 报错退出**，绝不静默退回 SQLite——「以为在生产形态跑的演示」
   是最坏的一种假象。
2. postgres 的失败**不会**被默认回归吞成「通过」：默认跑法里它是**跳过项**，
   跳过在报告里显式计数，与 GATE-8 的「未评测 ≠ 达标」同一口径。
3. 编排口令**不进 Git 的生产路径**：`docker-compose.pg.yml` 是**验证用编排**，
   与 `docker-compose.yml`（演示形态，评审逐条断言过）**物理分开**，
   后者一行未动。
