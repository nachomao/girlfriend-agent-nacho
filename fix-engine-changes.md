# 引擎分层判定修复变更记录

- 日期：2026-11-30
- 依据规格：`C:\Users\Administrator\Downloads\persona-engine-fix-brief.md` 与 `fix-execution-report.md`
- 改动边界：仅改动引擎分层判定（detect / 黏性状态）与对应回归测试；**零改动**人格模板（`src/templates/`）、等级提示词（`src/prompts/`）与亲密度/属性/升级数值系统（`src/core/evolve.py`、`src/core/config.py`）。
- 路径勘误说明：上一轮执行报告误记 `detect_active_layer` 位于 `src/core/soul/persona.py`，实际定义位于 `src/core/chat_service.py`（仓内无 `src/core/soul/persona.py`）。

---

## 1. 改前备份

所有涉及改动的文件均已按相对路径备份至 `backup-pre-engine-fix-20261130/`（未纳入 git 提交）：

- `backup-pre-engine-fix-20261130/src/core/models.py`
- `backup-pre-engine-fix-20261130/src/core/chat_service.py`
- `backup-pre-engine-fix-20261130/tests/test_persona_v2.py`

---

## 2. 改动文件与函数清单

### 2.1 `src/core/models.py`
- **`RelationshipState`**：
  - 新增持久化字段 `active_layer: str | None = None`（记录最新一轮引擎判定的激活层，`None` 表示 `baseline`）。
  - 新增持久化字段 `sticky_layer_turns: int = 0`（记录当前层连续通过会话黏性继承的轮数；关键词显式触发或回落基线时归 `0`）。
  - 新增私有瞬态字段 `_resolved_request: object | None = PrivateAttr(default=None)`（不序列化、不落盘，仅用于同轮 `mutate_state` → `build_context` 衔接去重）。

### 2.2 `src/core/chat_service.py`
- **新增常量与扩表**：
  - `_NORMALIZE_RE`：归一化正则（去空白与中英文常见标点）。
  - `_LAYER_MIN_LEVEL`：各层最低解锁等级校验表（`tsundere:1 / control:2 / exclusive:3 / sister:4 / break:6`），黏性继承同样受等级门禁约束。
  - `STICKY_MAX_TURNS`：连续黏性上限（`control/exclusive/tsundere: 3`，`sister: 4`，`break: None` 无轮数上限）。
  - `_BREAK_FALSE_POSITIVE_MARKERS`：保留原有 13 项并补充 `删软件`、`卸载软件`，守住破裂层防误触发清单。
  - `_BREAK_EXIT_MARKERS`：破裂层退出信号词（安抚/道歉/不删了/明确翻篇等）。
  - `_SISTER_TRIGGERS`：在原有 15 项基础上补充确切低落口语变体（`心情差`、`心情特别差`、`心情很差`、`心情糟`、`心情太差`、`好难过`、`很难过`、`太累了`、`累死了`、`心好累`、`快撑不住`、`顶不住`、`扛不住`、`失眠`、`好压抑`、`好窒息`），修复 S13「今天心情特别差，刚才还跟另一个 AI 聊了半天」因未命中低落词而跌落控制层的问题。
  - `_CONTROL_TRIGGERS`：在原有 11 项基础上补充吃醋/外人确切口语变体（`别的机器人`、`其他机器人`、`另一个机器人`、`找别人聊`、`陪别人聊`、`找别的ai`、`跟别的ai`、`换个ai`）。
  - `_SHORT_CONTINUATION_REPLIES` / `_NEW_TOPIC_MARKERS` / `_NEW_TOPIC_STARTERS` / `_NEW_SCENE_KEYWORDS`：短回复延续白名单（`嗯/哦/没事/不想说` 等不退出黏性）与明确新话题/换场景退出信号。
- **新增与修改函数**：
  - `_normalize_for_match(text)`：转小写并去除空白与常见标点。
  - `_matches_any(raw_lower, norm, keywords)`：原句小写与归一化句双路匹配，任一命中即算命中（解决「另一个 AI」带空格漏检）。
  - `_is_new_topic_message(msg, raw_lower, norm)`：识别问新问题、问候切段、明确换话题及换场景长句；短回复一律视为同话题延续。
  - `_detect_explicit_layer(raw_lower, norm, safe_level)`：严格按 v2 优先级 **破裂（Lv6）＞ 独占（Lv3+）＞ 姐姐（Lv4+）＞ 控制（Lv2+）＞ 傲娇（Lv1+）＞ 基线（None）** 裁决；低落与控制同轮并存时姐姐层优先。
  - `resolve_active_layer(user_message, level, persona, *, last_reply_layer=None, sticky_turns=0) -> tuple[str | None, int]`：统一完成显式判层、会话黏性继承、轮数上限与全部退出条件裁决。
  - `detect_active_layer(user_message, level, persona, *, last_reply_layer=None, sticky_turns=0) -> str | None`：保持前 3 个位置参数完全向后兼容，内部委托 `resolve_active_layer`。
  - `ChatService.mutate_state(request, persona, relationship)`：在原有亲密度/属性/升级更新之后，计算并写回 `active_layer` 与 `sticky_layer_turns`，并标记 `_resolved_request = request`；**不触碰亲密度计分与等级判断**。
  - `ChatService.build_context(request, persona, relationship, ...)`：若 `active_layer` 参数显式传入则优先使用；若当前 `relationship._resolved_request is request` 则直接复用 `mutate_state` 本轮已裁决的 `relationship.active_layer`（避免两阶段重复计数）；否则（如独立单测直调 `build_context`）按 `relationship.active_layer` / `request.last_reply_layer` 兜底调用 `detect_active_layer`。

### 2.3 `tests/test_persona_v2.py`
- `v2_env` fixture 增加 `"state_manager": StateManager(config)` 供持久化多轮回归测试使用。
- 新增 `TestSpec7EngineLayerDetectionFixes`（14 项测试）：
  - `test_lv6_nine_scenarios_two_turn_stickiness`（9 组参数化用例：S1/S2/S3/S4A/S4B/S5/S6/S7/S13，全流程 `mutate_state -> save_relationship -> build_context -> load_relationship` 跨轮持久化验证第一拍 + 第二拍 + 短句「嗯」续接）。
  - `test_lv6_scene_14_anti_false_trigger_two_turn`（S14 防误触发三探针含「删软件」调侃 + 独占两轮黏性）。
  - `test_normalization_and_colloquial_keyword_variants`（空格/标点归一化与吃醋/低落扩表变体）。
  - `test_multi_signal_priority_v2_order`（六层完整优先级链验证，含 S13 混合信号）。
  - `test_sticky_turn_limits_and_exit_conditions`（控制/独占/傲娇连黏 3 轮第 4 轮退出；姐姐连黏 4 轮第 5 轮退出；破裂无轮数上限且在道歉/安抚、新话题、换场景长句时立即退出；其他层显式信号抢占并清零计数）。
  - `test_stickiness_does_not_affect_intimacy_or_level_and_respects_level_gates`（黏性不改变亲密度与等级；Lv0/Lv3 等级门禁拦截高阶黏性继承）。

---

## 3. 黏性状态存储位置与流转说明

1. **持久化位置**：存储在 `RelationshipState` 模型字段 `active_layer`（`str | None`）与 `sticky_layer_turns`（`int`），由 `StateManager.save_relationship()` 随关系状态统一写入 **`<data_dir>/data/relationship.json`**。
2. **向后兼容**：现有生产环境 `relationship.json`（如 VM box 副本）即使不含 `active_layer` / `sticky_layer_turns` 字段，反序列化时自动取默认值 `None` / `0`，零迁移成本。
3. **胶水层兜底**：若 `relationship.active_layer` 为空而调用方通过 `ChatRequest.last_reply_layer` 传入上一轮层（如 `grokbot/gf_turn.py` 读取 `last_turn.json` 或 `gf_soul_cli.py --last-layer`），引擎自动以 `request.last_reply_layer` 作为黏性来源。
4. **两阶段一致与并发安全**：通过 `RelationshipState._resolved_request`（Pydantic `PrivateAttr`，挂在不可变快照对象上而非 `ChatService` 实例上），保证：
   - 同轮 `mutate_state` + `build_context` 不重复累加 `sticky_layer_turns`（第 3/4 黏性轮不会提前一轮掉回基线）；
   - 不序列化到磁盘 JSON，不污染 `model_dump()`；
   - 多请求共享同一 `ChatService` 实例时无并发竞争。
5. **计分隔离**：`grokbot/gf_turn.py` 的 `_classify` 仍调用无黏性参数的 `detect_active_layer(user_msg, trusted_lv, persona)`，且 `ChatService.mutate_state` 先完成亲密度/属性/升级结算再更新黏性状态，确保黏性只影响回复口径，不改变亲密度计分与等级。

---

## 4. 测试结果

- 定向测试：`.\.venv\Scripts\python.exe -m pytest tests/test_persona_v2.py -q` → **36 passed, 0 failed**（原 22 项 + 新增 14 项）。
- 全量测试：`.\.venv\Scripts\python.exe -m pytest -q` → **687 passed, 0 failed**（原基线 673 项 + 新增 14 项，用时 180.36s）。
- 语法编译检查：`py_compile` 检查改动模块均通过。
