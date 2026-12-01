# xAI Grok Bot Routines 配置清单（零额外 API 费用）

在 xAI Grok Bot 中，**Routine** 会在云端按时间表自动唤醒你的 Bot（即使你关机也会运行）。
下方 3 个 Routine 直接复用 **Grok Bot 自己的推理大脑 + 原生工具**，无需配置第二个付费 API Key！

---

## Routine 1：后台自主规划（每 2 小时一次）

- **建议名称**：`girlfriend-autonomous-planner`
- **建议频率**：Every 2 hours（或白天 `0 */2 8-23 * *`）
- **绑定 Skill**：`gf-soul-planner`
- **Routine 执行指令（复制粘贴）**：

```text
执行技能 gf-soul-planner 完成一次后台自主规划：
1. 运行 `python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py planner prepare`。
2. 如果返回 `ready: false`（例如用户刚刚在对话中 `presence-guard`），立刻结束本次 Routine，不要向用户发送任何打扰消息。
3. 如果返回 `ready: true`：
   - 仔细阅读 `planner_prompt` 中的活跃目标、工作队列、未闭环事项、近期用户情绪趋势、预算提示和防死循环警告。
   - 如果 `forced_action` 为 `introspect`，直接执行 `gf-soul-reflect` 流程。
   - 否则从 `allowed_actions` 中选定 1 个最能提升陪伴质量或推进未闭环事项的动作（例如准备一条符合当前人格模板基调的隐蔽记挂/盯防关注点 `care_plan`（绝不生成甜腻或顺从规则）、梳理未闭环目标 `nudge_focus`、或使用你自带的网页搜索了解用户最近感兴趣的话题）。
   - 执行完成后，必须运行 `python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py planner commit --action <动作> --reason "<原因>" --outcome success --detail "<结果>" --discovery "<下次聊天可自然分享的1句发现/关心>"`。
4. 主动消息（有条件）：先看 prepare 返回的 `outreach` 字段。
   - 若 `outreach.allowed` 为 true 且 `candidates` 非空，你可以——不是必须——挑第一个候选由头主动发一条消息：先运行 `gf-turn "[主动跟进] <该候选的 summary>"` 取得本轮执行卡，严格按卡内等级与命中层写一句话发到对话里：只接那个由头，不寒暄、不解释为什么突然发消息、不提例行任务或系统，冷淡底色不变。发完必须运行 `python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py planner commit --action outreach --reason "<原因>" --outcome success --detail "<发出的消息>" --hook "<该候选的 summary>"` 落账。本轮最多发一条。
   - 若 `outreach.allowed` 为 false 或没有候选，本次 Routine 保持静默后台思考：不要主动给用户发消息，把成果存进 `discovery` 等待下次用户找你聊天时自然带出。
```

---

## Routine 2：每日自我认知修正 + 睡眠巩固（每天凌晨 03:00）

- **建议名称**：`girlfriend-self-reflection-and-sleep`
- **建议频率**：Daily at 03:00（你的本地时区）
- **绑定 Skill**：`gf-soul-reflect`
- **Routine 执行指令（复制粘贴）**：

```text
执行技能 gf-soul-reflect 完成每日自我认知修正与睡眠巩固：
1. 运行 `python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py reflect prepare`。
2. 如果返回 `deferred: true`（没有新的已验证证据），跳过自我认知修改，直接进入第 4 步（禁止凭空编造认知变化）。
3. 如果返回 `ready: true`：
   - 严格只依据 `user_prompt` 中的「用户明确指正」「已验证有效经验」「近期失败偏差」「已验证事实」与「关系观察模式」进行反思。
   - 按 `system_prompt` 的 JSON 结构生成更新后的 `summary`、`strategy`、`next_question`、`uncertainties`、`evidence_strength`、`corrections`（把用户指正过的误解写进 `previous_belief -> corrected_understanding`）以及最多 2 条可复用 `new_rules`。
   - 调用 `python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py reflect commit --json-input '<你的JSON>'` 持久化并打 Git 检查点。
4. 运行睡眠巩固周期：`python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py sleep`。
5. 静默完成，不要在凌晨打扰用户。
```

---

## Routine 3：周期人格微调（每 2 天一次）

- **建议名称**：`girlfriend-personality-evolve`
- **建议频率**：Every 2 days at 22:30
- **绑定 Skill**：`gf-soul-manage`
- **Routine 执行指令（复制粘贴）**：

```text
检查近期互动并执行人格微调：
1. 运行 `python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py status` 检查近期亲密度与灵魂健康度（SQS）。
2. 如果最近有新的聊天记录，运行 `python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py evolve` 执行情境驱动的人格微调（单次不超过 10%，自动 Git 提交可回退）。
3. 静默完成即可；仅当 SQS 出现明显异常或有待审批的高风险进化提案时，记录简短摘要留待下次对话告知。
```
