# 散装补给站分装机容量观测操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `stage-catalog` | revision, created |
| 2 | `stage-policy` | revision |
| 3 | `publish-catalog` | generation |
| 4 | `publish-policy` | generation |
| 5 | `stage-catalog` | revision, created |
| 6 | `publish-policy` | HTTP 409 |
| 7 | `rank-refill-slots` | count, contract |
| 8 | `record-signal` | HTTP 422 |
| 9 | `record-signal` | inserted |
| 10 | `explain-slot-capacity` | capacity_ml, source |
| 11 | `rank-refill-slots` | count, contract |
| 12 | `record-signal` | inserted |
| 13 | `rank-refill-slots` | count, suppressed |
| 14 | `audit-refill-coverage` | coverage |

## 罐料预约排班演示

在新数据库运行
`python3 -m service --db state/bookings.sqlite3 demo --scenario fixtures/bookings-demo.json`。
场景覆盖同一罐料被多单共享时的排班与确认：

| 阶段 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 注册罐与时段 | `register-tank` | inserted, available_ml |
| 候约单入队 | `place-waiting-order` | position |
| 最大成单排班 | `plan-tank-bookings` | seated, unseated, assignments |
| 确认与重试 | `confirm-booking` | inserted, reserved_ml（重试 inserted=false） |
| 晚到盘点停推 | `stocktake-tank` | stopped, shortage_ml |
| 缺量回读 | `inspect-tank` / `list-tank-bookings` | available_ml, shortage_ml |
| 停推罐拒绝新单 | `confirm-booking` | HTTP 409 |
| 补货恢复 | `stocktake-tank` | stopped=false |
