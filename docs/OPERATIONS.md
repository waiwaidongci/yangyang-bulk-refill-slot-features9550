# 运维说明

CLI 及 HTTP 使用同一 SQLite 文件。SEARCH_DB 可配置路径，SEARCH_HOST
和 SEARCH_PORT 可配置 HTTP 监听。默认绑定 127.0.0.1:8080。服务面向可信操作人员，
对外部署时由调用方提供认证、网络访问控制和 TLS。

连接开启外键校验，WAL 允许读取已提交快照。动作、审计及可选回执在同一写事务内
提交。业务拒绝会完整回滚当前动作。只读审计可以和业务动作并行。

罐料写动作（注册、盘点、下单、确认）同样在单个 `BEGIN IMMEDIATE` 事务内提交，
因此确认与盘点并发时按拿到写锁的入账先后串行，不会出现交叉扣量或超卖。确认动作
既可由调用方带 Idempotency-Key 去重，也在领域层按订单号识别已存在预约：重复确认
直接回读既有预约而不再扣量。排班与回读类动作不写状态、不使用幂等缓存，每次都基于
最新已确认量重算。

维护时用 SQLite 的备份接口创建一致备份。恢复前停止进程并确认目标路径；
重启后运行 `python3 -m service.probe` 检查状态。容器重建时保留 Compose 卷。

罐料排班演示使用独立场景文件：
`python3 -m service --db state/bookings.sqlite3 demo --scenario fixtures/bookings-demo.json`。
该场景同时演示确认重试不重复扣量、晚到盘点触发停推以及补货后自动恢复。
