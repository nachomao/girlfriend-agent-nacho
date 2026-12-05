# SoulFrame 使用文档（RUNBOOK）

在一台普通 Linux 主机（云服务器、本地机器、容器或沙箱均可）上从零部署 SoulFrame，并接入任意一个支持工具调用的宿主模型，跑通第一轮对话。架构说明见 [ARCHITECTURE.md](ARCHITECTURE.md)；本文只讲操作。

文中出现的产品名与平台名均为示例，不是前提：宿主可以是任何支持 MCP 或等价函数调用的模型产品，也可以是自研智能体框架走 CLI 注入。

## 1. 前置要求

- Linux（或兼容的类 Unix 环境），Python 3.11+，git；
- 一个可供宿主模型调用本系统的通道：本机进程间调用（stdio/CLI）或 HTTP；
- 磁盘空间很小（代码与数据合计百 MB 量级）；无 GPU 要求；引擎本身不调用任何模型 API（生成由宿主完成），因此部署机不需要任何模型密钥。

## 2. 获取与安装

```bash
git clone <本仓库地址> girlfriend-agent
cd girlfriend-agent
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

依赖注意事项：

- **`mcp` 钉版 `==1.30.0`**：`mcp` 2.x 改动了服务端接口，本项目所用的工具注册与会话管理接口在 2.x 上不兼容，故在 requirements 中钉死 1.30.0。升级前必须先跑全量测试验证兼容性，不要直接放开上限。
- 其余依赖均为常见库（SQLite、向量库等），按 requirements 安装即可。
- 若只需轻量记忆模式（跳过向量库加载），运行时设置环境变量 `GIRLFRIEND_LIGHTWEIGHT_MEMORY=true`。

## 3. 数据目录与初始化

SoulFrame 的全部状态都在一个**数据根目录**里，与代码目录分离。由环境变量指定：

```bash
export GIRLFRIEND_AGENT_DATA=/path/to/data-root
```

目录布局（初始化后自动生成）：

```text
<data-root>/
  config/
    persona.json          # 人格定义（模板实例化结果）
    relationship.json     # 旧关系状态（共享模式下仅用于首次迁移）
    settings.json         # 运行设置
    prob_hmac.key         # 概率账本 HMAC 密钥（权限 600，见下）
    level_prompts/        # 可选：覆盖内置等级正文
  data/
    gf_turn_settlement.sqlite3  # 共享模式的正式关系状态与结算记录
    soul.db               # 自我模型/任务等（SQLite WAL）
    turn_audit.jsonl      # 逐轮审计日志
    prob_shadow_state.json / prob_shadow_ledger.db   # 概率影子账本
    evolution_shadow.json / evolution_shadow_log/    # 进化影子
    interaction_observe.json                         # R4 观察记录
    chroma_db/ graphrag_db/                          # 记忆库
  templates/              # 运行时模板副本
```

初始化一个人格实例（模板名对应 `src/templates/` 下的文件名，如示例中的内置模板）：

```bash
.venv/bin/python grokbot/gf_soul_cli.py init --template <模板名> --data-dir "$GIRLFRIEND_AGENT_DATA"
```

生成概率账本的 HMAC 密钥（概率好感影子记账必需；缺失时概率分支安全降级为不记账，其余功能不受影响）：

```bash
python3 -c "import secrets; print(secrets.token_hex(32))" > "$GIRLFRIEND_AGENT_DATA/config/prob_hmac.key"
chmod 600 "$GIRLFRIEND_AGENT_DATA/config/prob_hmac.key"
```

**密钥只存放在部署机本地，永不提交进仓库、永不写入任何文档与对话。** 更换密钥会使既有影子账本的回放校验失效，非必要不换。

## 4. 配置项清单

| 配置 | 位置 | 说明 |
|---|---|---|
| `GIRLFRIEND_AGENT_DATA` | 环境变量 | 数据根目录；所有运行模式共用，未设置时用程序默认目录（不推荐，显式设置便于备份与迁移） |
| `GIRLFRIEND_LIGHTWEIGHT_MEMORY` | 环境变量 | `true` 时跳过向量记忆加载，降低内存占用 |
| `MCP_HTTP_PORT` | 环境变量 | HTTP 模式监听端口，默认 8766（仅绑定 127.0.0.1） |
| `MCP_HTTP_TOKEN` | 环境变量 | HTTP 模式的 Bearer 令牌；与 `MCP_HTTP_TOKEN_FILE` 二选一 |
| `MCP_HTTP_TOKEN_FILE` | 环境变量 | 存放 HTTP 令牌的文件路径（文件内容即令牌，权限应为 600） |
| 人格模板 | `src/templates/*.json` | 初始化时选定；实例化后存于数据根 `config/persona.json` |
| 等级正文 | `src/prompts/<模板名>/lv0.json` … `lv6.json` | 按心理动机编写；数据根 `config/level_prompts/` 下同名文件可覆盖内置版 |
| 节奏档案 | 概率结算配置 | 慢热/标准/快节奏三档，安装时选定；所有者变更只影响未来结算并写审计 |

未设置任何 HTTP 令牌时，HTTP 模式以无鉴权方式运行——**只允许绑定本机回环或可信内网**，对外暴露必须设置令牌并经 HTTPS 反向代理。

## 5. 三种运行模式

### 5.1 CLI 模式（gf_turn）

适合宿主走「子进程注入」的接入方式，或人工调试：

```bash
# 参数传入一条用户消息，标准输出即本轮执行卡
.venv/bin/python grokbot/gf_turn.py "用户消息" --data-dir "$GIRLFRIEND_AGENT_DATA"

# 也可以从标准输入读取（首行消息，可附带上一轮回复用于观察量计算）
printf '用户消息\n' | .venv/bin/python grokbot/gf_turn.py --data-dir "$GIRLFRIEND_AGENT_DATA"

# 常用可选参数：--prev "<上一轮助手回复>"  --now "<ISO 时间，测试用>"  --audit（只输出审计摘要）
```

宿主侧职责：把标准输出的执行卡注入本轮生成上下文，再由宿主模型生成回复（见 ARCHITECTURE「宿主接入契约」）。

### 5.2 MCP stdio 模式

适合与引擎同机部署的 MCP 客户端（大多数桌面智能体与 IDE 助手）：

```bash
GIRLFRIEND_AGENT_DATA=/path/to/data-root .venv/bin/python -m src.mcp_server
```

客户端配置的通用形态（以支持 MCP 的客户端为例，字段名按各客户端文档对应）：

```json
{
  "mcpServers": {
    "soulframe": {
      "command": "/path/to/girlfriend-agent/.venv/bin/python",
      "args": ["-m", "src.mcp_server"],
      "cwd": "/path/to/girlfriend-agent",
      "env": { "GIRLFRIEND_AGENT_DATA": "/path/to/data-root" }
    }
  }
}
```

### 5.3 MCP HTTP 模式

适合引擎与宿主不在同一台机器、或需要多客户端共享一个实例的部署：

```bash
export GIRLFRIEND_AGENT_DATA=/path/to/data-root
export MCP_HTTP_PORT=8766
export MCP_HTTP_TOKEN_FILE=/path/to/token-file   # 或直接 MCP_HTTP_TOKEN
.venv/bin/python mcp_http_server.py
curl http://127.0.0.1:8766/health    # 返回 ok 即服务正常
```

服务只绑定 127.0.0.1。对外提供访问时，用反向代理、隧道或平台的端口发布能力把端口映射出去，并在映射层启用 HTTPS。任意 MCP 客户端的连接形态（地址 + Bearer 头）：

```json
{
  "mcpServers": {
    "soulframe": {
      "type": "streamable-http",
      "url": "https://<你的地址>/mcp/",
      "headers": { "Authorization": "Bearer <你的令牌>" }
    }
  }
}
```

注意 URL 末尾的 `/mcp/` 带斜杠形态；不带斜杠时部分服务端会返回重定向，某些客户端不跟随 POST 重定向。

连接后在宿主侧还须完成契约配置：把对话工具设为**每轮必调**（或等价的系统级指令），否则轮次会绕过管线（见 ARCHITECTURE「宿主接入契约」第 1 条）。仅「已连接、工具已启用」不等于管线在跑——验证方法见第 6 节。

## 6. 第一轮验收

1. 调状态工具（或 `gf_soul_cli.py status`）确认能读到等级与亲密度（新实例应为 Lv0、亲密度 0）；
2. 经宿主发一轮普通对话，确认回复符合当前等级的人格口径；
3. 检查数据根 `data/turn_audit.jsonl` 新增了 1 行，且该行含概率与进化影子字段——**审计行在增长，才证明管线真在跑**；宿主界面上是否显示工具调用痕迹因产品而异，不作判据；
4. 再发一轮包含明确语义的消息（如明确的信任表态），确认审计行中概率影子点数出现相应增量。

## 7. 日常运维

### 7.1 手动定点（CR-14）

所有者可以把关系直接设定到目标等级（例如新实例跳过冷启动期）：

- 定点**只能向上**：系统不提供降级接口；
- 执行后正式点数被设为目标等级的门槛起点，并写一条审计记录；不伪造历史结算与影子记录；
- **定点到 Lv3 及以上（解锁占有阶段）时，必须同时植入一条「一见钟情」类锚点记忆**（内容大意为初见即被吸引），以记忆形态写入记忆存储——不写进人格提示词。这样高等级表现有共同经历之外的成立依据；
- 定点到 Lv1/Lv2 时，流程应提示「没有记忆铺垫会影响体验」——仅提示，不阻断；
- 定点后影子账本的点数种子以正式点数为准重新对齐，门禁计数不受定点影响（定点不产生轮次）。

### 7.2 影子门禁的计数与评估

- 计数来源：`data/turn_audit.jsonl` 中带概率影子字段的行数（概率门禁）与带进化影子字段的行数（三期门禁），以及 `prob_shadow_state.json` 的累计点数；
- 现行门禁口径：概率好感启用需影子期 ≥7 天且 ≥200 真实轮次、且离线差分验收通过（标注集回放精确率达标、严重误判为 0）；三期 Step 2 需 ≥7 天且 ≥100 真实轮次；
- 评估流程：先读计数与天数 → 跑差分验收 → 三项全达标才按启用步骤操作（先全量备份，再翻开关，再冒烟，再核正式状态零污染）；未达标只记录剩余量；
- **禁止**以改参数、补写审计行等方式凑门禁；所有者豁免必须显式记录并进入审计；
- 若审计行长期不增长，先排查轮次是否真经过管线（第 6 节第 3 条），以及承载真实流量的入口是否都接入了影子桥接（见 ARCHITECTURE 的 shadow_bridge 一节）。

### 7.3 备份与回滚

- **备份对象**：整个数据根目录 + 当前代码版本标识（提交哈希）。正式状态都在数据根里，代码可由仓库重建；
- 任何高风险操作（转正新模板、翻启用开关、进化灰度）之前先做一份带日期的备份，并记录关键文件的 SHA-256（覆盖 `data/soul.db`，以及共享模式下的 `data/gf_turn_settlement.sqlite3` 或切换前的 `config/relationship.json`）；
- **回滚**：停服务 → 用备份覆盖数据根 → 代码切回对应版本 → 启服务 → 调状态工具核对等级/亲密度与备份时一致。退回旧入口前按[结算库离线回滚](grokbot/SETTLEMENT_RECOVERY.md#离线回滚)导出状态；
- 零污染核查：对操作前后做哈希对比，正式状态文件的变化只能来自真实对话轮次，测试与验收一律使用数据根的**副本**（复制到临时目录并改 `GIRLFRIEND_AGENT_DATA` 指向副本）。

### 7.4 测试

```bash
.venv/bin/python -m pytest -q
```

说明：

- 部分用例会调用 git 提交，进化相关测试需要可用的 git 身份；无身份时以环境变量注入即可，例如 `GIT_AUTHOR_NAME=... GIT_AUTHOR_EMAIL=...`；
- 集成测试文件需要 `pytest-asyncio`，缺失时可先 `--ignore=tests/test_soul_integration.py` 跑其余用例；
- 判定层与桥接的专项测试分别在 `tests/test_layer_judge.py`（需同目录的 `tests/battery_cases.jsonl` 电池数据）与 `tests/test_shadow_bridge.py`。

## 8. 故障排查要点

| 症状 | 先查 |
|---|---|
| 工具列表为空/客户端连上但没有工具 | `mcp` 版本是否为钉版 1.30.0（2.x 不兼容） |
| HTTP 401 | 客户端 Bearer 令牌与服务端 `MCP_HTTP_TOKEN`/`MCP_HTTP_TOKEN_FILE` 是否一致 |
| 审计行不增长 | 本轮是否真经过管线（宿主是否每轮必调对话工具）；数据根指向是否正确 |
| 概率影子点数恒为空 | `config/prob_hmac.key` 是否存在且可读（缺失时该分支降级不记账） |
| 状态读到的是空实例 | `GIRLFRIEND_AGENT_DATA` 是否指向了预期的数据根（多个实例共用一台机时最常见） |
| 升级依赖后大面积失败 | 先回滚 `mcp` 到钉版，再逐项排查其余依赖 |
