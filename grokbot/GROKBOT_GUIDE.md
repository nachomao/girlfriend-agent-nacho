# 在 xAI Grok Bot 上部署 Girlfriend Agent + Agent Soul 指南

本项目将 **`rau1cs/agent-soul`** 的完整灵魂内核（**后台自主规划**、**证据门控自我认知修正**、**睡眠记忆巩固**、**SQS 健康评分**、**安全护栏**）原生融合进了 **`Elephenman/girlfriend-agent`**（7 维人格状态机、亲密度/Lv0–Lv6 升级、去 AI 味、情景图谱、56 种进化结局、Git 回退），并针对 **xAI 官方 Grok Bot 云端环境** 做了零重依赖、双模式适配。

---

## 一、架构总览：为什么这套设计天然契合 Grok Bot？

| 痛点 | 本方案的解决方式 |
|------|----------------|
| Grok Bot 云端 VM 会休眠，常驻服务可能被暂停 | `grokbot/gf_soul_cli.py` **进程内直连 SQLite WAL + Git**，启动 <200ms，无需守着后台端口 |
| `chromadb + sentence-transformers` 安装包近 2GB | `MemoryEngine` 自动降级为内置 SQLite 轻量检索（零 PyTorch 依赖），装 `requirements-grokbot.txt` 几秒完成 |
| 不想为后台思考额外付第二份 LLM API 账单 | **双模式大脑**：默认零额外 Key，直接用 Grok Bot 的 **Routine** 定时唤醒并借用 Grok 自身大脑完成规划与自省；配置 `SOUL_LLM_API_KEY` 后也可跑独立后台守护循环（带 SQLite 每日硬上限防爆账单） |
| 后台循环容易跑偏、打扰正在聊天的用户或凭空胡编人设 | 完整移植 `agent-soul` 护栏：**在场避让**（60s/120s）、**防死循环熔断**、**目标放弃学习**、**80/20 验证-探索预算**、**证据门控自省**（无新证据绝不瞎改）、**SSRF & 提示词注入过滤** |

---

## 二、5 分钟上线到 xAI Grok Bot

### 第 1 步：把仓库放到 Grok Bot 的云端环境并执行安装脚本

在 Grok Bot 对话或云端终端中，将本仓库放到 `~/girlfriend-agent` 后运行：

```bash
cd ~/girlfriend-agent
bash grokbot/install_grokbot.sh gentle "你的昵称"
```

安装脚本会自动完成：
1. 安装轻量依赖（`requirements-grokbot.txt`）
2. 将 4 个技能安装到 `~/agent-data/workflows/`：
   - `gf-soul-chat`（每轮对话上下文注入 + 记忆/纠错沉淀）
   - `gf-soul-planner`（后台自主规划）
   - `gf-soul-reflect`（证据门控自我认知修正 + 睡眠巩固）
   - `gf-soul-manage`（状态、日记、工作队列、SQS 评分、回退）
3. 初始化 `~/.girlfriend-agent/`（含 `soul.db` SQLite 基板与 Git 回退仓库）

> 安装后在 Grok Bot 的 `Settings > Plugins > Yours` 或输入 `/` 确认这 4 个 Skill 已生效。

### 第 2 步：配置 Bot Instructions

打开 [`grokbot/BOT_INSTRUCTIONS.md`](./BOT_INSTRUCTIONS.md)，复制其中内容粘贴到你的 Grok Bot 角色设置（Bot Details / Instructions）中。

### 第 3 步：创建 2~3 个 Grok Bot Routines（零额外 API Key）

打开 [`grokbot/ROUTINES.md`](./ROUTINES.md)，在 Grok Bot 中按模板创建定时 Routine：
1. **`girlfriend-autonomous-planner`**（每 2 小时）：后台自主规划，静默运行，有新想法或关心点存入 `pending_discoveries`，等你下次聊天时自然提起。
2. **`girlfriend-self-reflection-and-sleep`**（每天 03:00）：汇总已验证证据与你的明确指正，修正自我认知模型并沉淀行为规则，然后执行睡眠压缩、记忆衰减、写日记、计算 SQS、恢复精力。
3. **`girlfriend-personality-evolve`**（每 2 天）：触发女友 7 维人格微调并打 Git 检查点。

---

## 三、可选：开启 Mode B（独立后台常驻守护进程）

如果你想让引擎不依赖 Routine、自己 24 小时按周期调用外部 OpenAI/xAI 兼容 API（如 xAI `grok-3-mini`、OpenRouter 免费模型、Groq、Ollama）：

```bash
cp .env.example .env
# 编辑 .env 填入 SOUL_LLM_PROVIDER / SOUL_LLM_API_KEY / SOUL_DAILY_CAP
export SOUL_LLM_PROVIDER=xai
export SOUL_LLM_API_KEY="xai-你的key"
export SOUL_DAILY_CAP=100
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py daemon --interval 600
```

- 每日 LLM 调用次数持久化在 `soul.db` 的 `api_call_caps` 表中，进程重启也不会清零。
- 紧急熔断开关：`export SOUL_PLANNER_DISABLED=true` 立刻暂停后台自主循环，不影响聊天。
- 如需让后台自主联网搜索/探测公开 URL，显式开启 `export SOUL_WEB_PROBE_ENABLED=true`（默认关闭；开启后内置 SSRF 内网/元数据拦截与 17 类提示词注入清洗）。

---

## 四、常用命令速查

```bash
# 查看亲密度 + 自我认知 + 精力 + 队列 + SQS 评分
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py status

# 查看完整灵魂上下文（~800 tokens）
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py context

# 手动记录一次「用户指正」测试自我认知修正
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py correct \
  --old "以为用户喜欢喝美式咖啡" \
  --new "用户其实只喝热拿铁，晚上不喝咖啡"

# 查看自我认知修订历史（含原认知 vs 修正后认知）
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py revisions

# 查看睡眠日记与 8 维灵魂健康分 (SQS)
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py diary
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py score
```
