# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 罐料预约与排班动作

| 动作 | 主要入参 | 说明 |
| --- | --- | --- |
| `register-tank` | tank, slot, total_ml, product, time | 注册一罐料并绑定唯一分装时段（可重放） |
| `stocktake-tank` | event, tank, total_ml, time | 盘点改总量，事件自然键去重；低于已约量时停推（可重放） |
| `place-waiting-order` | order, product, quantity_ml, preferences, time | 候约单，preferences 为按原推荐名次排序的时段（可重放） |
| `plan-tank-bookings` | product | 先扣已约量再排班，返回每单时段/罐/名次与停推时段 |
| `confirm-booking` | order, slot, quantity_ml, time | 确认预约并扣量，重试不重复扣（可重放） |
| `inspect-tank` | tank | 回读总量、已约量、可用量、缺量与停推状态 |
| `list-tank-bookings` | tank | 列出该罐全部已确认预约 |

排班以最大化成单数为先；成单数相同时按候约顺序比较各单原推荐名次取字典序最优。
整单排入，不拆零。常见 409：`tank_exists`、`slot_taken`、`order_exists`、
`event_changed`、`quantity_changed`、`slot_not_preferred`、`product_mismatch`、
`capacity_exhausted`、`tank_stopped`；404：`tank_missing`、`order_missing`；候约偏好
引用未注册时段返回 422 `slot_unknown`。停推罐的 `available_ml` 可能为负，其绝对值与
`shortage_ml` 一致，用于回读缺量。
