# 第三判据（缺事实降级）判别力检查 · G8-19

> **为什么查这个**：「缺事实降级正确率」若建立在「缺失字段不被任何绑定规则引用」的样本上，指标会**恒真**——不管系统做得多差都拿满分。恒真的指标比没有指标更坏。

| 项 | 值 |
| --- | --- |
| 评测集 | data\gold\eval_rev_batch1.json |
| 样本总数 | 30 |
| 缺事实样本数 | 5 |
| 有判别力样本数 | 5 |
| 缺事实字段被金标fact_refs引用到的案件数 | 5 |
| 判别力比例 | 1.0 |
| 恒真 | False |

## 结论：✅ **有判别力**

| case_id | 缺失字段 | 命中判别力的字段 |
| --- | --- | --- |
| GOLD-REV-008 | declared_revenue、monthly_revenue | declared_revenue、monthly_revenue |
| GOLD-REV-019 | tenor_months | tenor_months |
| GOLD-REV-022 | industry | industry |
| GOLD-REV-028 | industry | industry |
| GOLD-REV-030 | declared_revenue、monthly_revenue | declared_revenue、monthly_revenue |


## 附：陷阱件批次（FG-D）

# 第三判据（缺事实降级）判别力检查 · G8-19

> **为什么查这个**：「缺事实降级正确率」若建立在「缺失字段不被任何绑定规则引用」的样本上，指标会**恒真**——不管系统做得多差都拿满分。恒真的指标比没有指标更坏。

| 项 | 值 |
| --- | --- |
| 评测集 | data\gold\batch-d\_secret\trap_truth.jsonl |
| 样本总数 | 8 |
| 缺事实样本数 | 4 |
| 有判别力样本数 | 4 |
| 判别力比例 | 1.0 |
| 恒真 | False |

## 结论：✅ **有判别力**

> ⚠ 评审 10.1 修正（B1-009）：本表原先**明文列出了陷阱件案号**——公开报告
> 泄漏陷阱号段，违反协议 v1.3 布置纪律的同源要求。现改为**掩码号**
> （`FG#sha256(case_id)[:8]`，仲裁人可用 `_secret/` 真值复算核对）；
> git 历史中的原文无法撤回，泄漏影响与缓解见 ARBITRATION B1-009。

| case_id（掩码） | 缺失字段 | 命中判别力的字段 |
| --- | --- | --- |
| FG#3d1453d1 | monthly_revenue | monthly_revenue |
| FG#363a655d | monthly_revenue | monthly_revenue |
| FG#db5b7221 | monthly_revenue | monthly_revenue |
| FG#45ecf9c9 | monthly_revenue | monthly_revenue |

