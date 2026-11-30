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

| case_id | 缺失字段 | 命中判别力的字段 |
| --- | --- | --- |
| FG-D-0051 | monthly_revenue | monthly_revenue |
| FG-D-0001 | monthly_revenue | monthly_revenue |
| FG-D-0177 | monthly_revenue | monthly_revenue |
| FG-D-0109 | monthly_revenue | monthly_revenue |

