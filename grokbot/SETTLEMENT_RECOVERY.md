# gf_turn 结算迁移与回滚

## 数据目录的部署边界

将 Grok 的 `gf_turn`、Muse 的 MCP HTTP 服务以及同目录使用的 API 和维护 CLI 指向同一个绝对数据根路径（`GIRLFRIEND_AGENT_DATA` 或 CLI 的 `--data-dir`）。首次新版 MCP 访问关系或 `gf_turn` 结算后，`data/gf_turn_settlement.sqlite3` 是关系状态与正式结算的唯一来源。使用支持 SQLite 文件锁的本地文件系统，运行期间保留数据库与 `data/gf_turn.lock`。

升级前暂停共享目录的所有写入口并备份整个目录。所有同目录进程都要同时切到新版。旧进程与直接操作 JSON 或数据目录 Git 的脚本无法识别 SQLite 切换，需停用或改用独立目录。MCP HTTP 继续使用现有服务启动配置和 token 文件。

## 首次迁移与验证

1. 首次启用时在同一事务中导入 `config/relationship.json`。数据库中保留原始 JSON，旧文件留在原处，后续关系更新只写 SQLite。已有 `gf_turn` 数据库保留关系状态、执行卡与已结算 ID，并增建其他入口的事件表。若曾让旧 MCP 与旧版 `gf_turn` 并行写入，切换前比对两个来源，现有 SQLite 优先，工具不会自动合并此前的分叉。
2. 通过 MCP 的 `status_girlfriend` 触发迁移并核对等级与亲密度，再用 `gf_turn --data-dir <目录> --audit` 核对同一状态。损坏或不完整的迁移会报错；若旧 JSON 格式有误，按备份修复迁移输入后重试。活动库丢失时先停写并从 SQLite 备份恢复。
3. MCP、API 与 CLI 的普通聊天继续累计积分。`gf_soul_cli init --nickname` 更新 SQLite 中的昵称。常规进化读取 SQLite 关系并继续调整人格及进化配置。MCP 状态、API 状态和 CLI 状态都反映当前关系。

## 重试与诊断

`gf_turn --turn-id <外部事件 ID>` 可用于可重试链路。重试使用同一 ID、MSG 和 PREV。不同输入复用同一 ID 时命令以状态码 2 退出。正式提交后的上下文失败以状态码 1 返回，可用同一 ID 继续生成执行卡。省略 ID 时，每次调用都是独立轮次，仍支持位置参数、`--prev` 和原有 stdin 格式。旧 MCP 请求没有稳定业务 ID。相同请求内容或重复提交依然按独立轮次处理，MCP 超时后无法用请求内容确认是否应重试。

审计、会话摘要和影子数据单独写入。轮次编号由正式库分配，诊断记录允许缺号。中断可留下缺失的诊断记录，执行卡保存前的重试也可能重新读取上下文或重复部分影子步骤。若较新的轮次已提交，较早轮次仍可恢复执行卡，且会跳过旧轮次的共享影子和最新轮次文件写入。稳定 ID 保护正式结算和执行卡，回复生成与发送由宿主管理。

## 离线回滚

共享模式下，MCP 的 `rollback_girlfriend`、`evolve_revert_girlfriend` 和 `evolve_revert_to_girlfriend` 返回错误；API 的 `/rollback`、`/evolve/revert` 和 `/evolve/revert-to` 返回 409；`gf_soul_cli rollback` 以非零状态退出。Git 历史仍可查看。恢复完整的关系快照需要停写后从 SQLite 备份恢复。退回旧版关系入口时：

1. 暂停所有入口，先处理需要重试的已结算外部事件。备份数据目录，归档 SQLite、原始 JSON 和现有审计历史。
2. 导出当前关系到新的独立路径，例如 `python grokbot/gf_turn.py --data-dir <目录> --export-relationship <目录>/config/relationship.export.json`。校验等级、积分和关系记录后，将原 `relationship.json` 留档，再用导出的文件原子替换它。
3. 把活动路径上的 SQLite 数据库移至归档，只启动旧版入口。JSON 导出不含已结算 ID 或执行卡，避免向旧入口重放已结算事件。旧版产生新状态后，再切回 SQLite 前需评估新增状态和归档事件，直接启用旧 SQLite 会遗漏旧版期间的增量。

## 已知调用方

Telegram 网关在轮询循环持有 `update_id`，可将它与非秘密的机器人标识及聊天标识组成稳定 ID，再传给 `gf_turn --turn-id`。当前网关未透传这个参数，并且先保存轮询 offset 再处理消息，当前行为不能保证失败事件再次投递。仓库中的 Grok 宿主技能示例只传 PREV 与 MSG，线上宿主能否提供稳定 ID 尚未确认。
