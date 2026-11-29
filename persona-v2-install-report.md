# 人格 v2（冷淡病娇）本地安装与验收报告

- **目标项目**：`C:\Users\Administrator\Documents\Antigravity\personality`
- **输入材料**：`C:\Users\Administrator\Downloads\persona-final-v2\`
- **执行日期**：2026-11-29
- **范围确认**：仅安装并验证本地项目代码与资产；未上线、未触碰 `~/.girlfriend-agent/` 与任何 NachoGrok 线上配置。

---

## 一、备份清单

所有被修改的原项目文件在改动前均已完整备份至项目内 `backup-pre-v2-20261129\`（共 14 个文件）：

1. `backup-pre-v2-20261129\src\core\config.py`
2. `backup-pre-v2-20261129\src\core\models.py`
3. `backup-pre-v2-20261129\src\core\persona.py`
4. `backup-pre-v2-20261129\src\core\evolve.py`
5. `backup-pre-v2-20261129\src\core\chat_service.py`
6. `backup-pre-v2-20261129\src\core\memory.py`
7. `backup-pre-v2-20261129\src\core\soul\self_model.py`
8. `backup-pre-v2-20261129\src\api\status_router.py`
9. `backup-pre-v2-20261129\src\mcp_server.py`
10. `backup-pre-v2-20261129\tests\test_config.py`
11. `backup-pre-v2-20261129\tests\test_evolve.py`
12. `backup-pre-v2-20261129\tests\test_concurrency.py`
13. `backup-pre-v2-20261129\tests\test_full_chain.py`
14. `backup-pre-v2-20261129\tests\test_persona.py`

---

## 二、改动与新增文件清单（逐个列明）

### 2.1 新增人格 v2 资产文件（10 个）

| 文件路径 | 来源与说明 | 作用范围 |
| :--- | :--- | :--- |
| `src/templates/yandere_cold.json` | 源自 `template_yandere_cold.json`（按项目 snake_case 模板命名习惯去 `template_` 前缀） | 仅本模板 |
| `src/prompts/yandere_cold/lv0.json` | 源自 `levels/lv0.json`（逐级独立文件；原 `src/prompts/lv0.json` 保留给其他模板） | 仅本模板 |
| `src/prompts/yandere_cold/lv1.json` | 源自 `levels/lv1.json` | 仅本模板 |
| `src/prompts/yandere_cold/lv2.json` | 源自 `levels/lv2.json` | 仅本模板 |
| `src/prompts/yandere_cold/lv3.json` | 源自 `levels/lv3.json` | 仅本模板 |
| `src/prompts/yandere_cold/lv4.json` | 源自 `levels/lv4.json` | 仅本模板 |
| `src/prompts/yandere_cold/lv5.json` | 源自 `levels/lv5.json` | 仅本模板 |
| `src/prompts/yandere_cold/lv6.json` | 源自 `levels/lv6.json` | 仅本模板 |
| `docs/master_prompt.md` | 源自 `master_prompt.md` | 参考文档 |
| `docs/test_dialogues.md` | 源自 `test_dialogues.md` | 验收对照文档 |

### 2.2 引擎代码修改（9 个文件）

> **全局变更明确标注**：以下标为 **[全局变更]** 的改动会影响全部模板（符合 `ENGINE_PATCH.md` 第 1、2 节规格）；标为 **[模板级]** 的改动严格由模板配置字段（`attr_weight_overrides` / `output_ranges` / `layer_overrides` / `de_ai_policy` / `speech_style_by_level` / `level_prompts_subdir`）驱动，对 `default`、`gentle`、`tsundere`、`lively`、`intellectual`、`little_sister` 等原有模板零影响。

| 文件路径 | 变更性质 | 修改内容 |
| :--- | :--- | :--- |
| `src/core/config.py` | **[全局变更]** | 按规格第 1 节更新 `INTIMACY_PER_TYPE`（`deep_conversation`: 3→2、`emotion_companion`: 4→2、`collaborative_task`: 5→1，`daily_chat`/`light_chat` 保持 1）；新增 `DAILY_INTIMACY_CAP = 15`；更新 `LEVEL_THRESHOLDS`（`[0, 10, 30, 60, 100, 160, 240]` → `[0, 25, 50, 80, 115, 150, 180]`，累计仍 600）；新增 `LEVEL_MIN_DAYS = [0, 1, 2, 3, 5, 7, 10]`。 |
| `src/core/models.py` | **[全局数据模型升级，向后兼容]** | 按规格第 2 节将 `AttributePoints` 八维改为内部 `float` 累加存储（clamp `[0.0, 100.0]`）并新增 `to_display_dict()` 供展示/接口取整；在 `PersonaConfig` 新增模板级可选字段（`name`/`template_id`/`level_prompts_subdir`/`attr_weight_overrides`/`output_ranges`/`layer_overrides`/`de_ai_policy`/`speech_style_by_level`/`evolution_locked_dims`）；在 `RelationshipState` 新增 `daily_intimacy_date`/`daily_intimacy_gained`/`level_entered_date`/`recent_reply_records`；在 `ChatRequest` 新增可选 `last_assistant_reply`/`last_reply_layer`。 |
| `src/core/persona.py` | **[模板级接线]** | 新增 `resolve_trusted_level()`、`get_effective_attr_map()`、`get_locked_evolution_dims()`、`filter_de_ai_rules()`；`apply_template()` 记录 `template_id` 及对应 `level_prompts_subdir`；`get_current_persona()` 接入 `attr_weight_overrides`、`output_ranges` 区间 clamp 与当轮 `layer_overrides`（不修改底值）；新增 `resolve_speech_style()` 按 `speech_style_by_level` 取不大于 `current_level` 的最高档、未解锁置空；`get_level_prompt()` 按模板独立文件加载且缺失/无效等级回退 Lv0（绝不回退满级）；`get_de_ai_instructions()` 接入 `de_ai_policy` 拦截与 `personal_depth` 门控。 |
| `src/core/evolve.py` | **[全局节奏与浮点存储 + 模板级策略]** | `update_intimacy()` 实施全局单日 15 点上限并按日期自动重置；`check_level_up()` 校验 `LEVEL_MIN_DAYS`；`process_level_up()` 写入 `level_entered_date`；`add_interaction_attributes()` 与 `distribute_bonus_points()` 改用 float 累加（消除 `int(现值+增量+0.5)` 取整放大）；`get_de_ai_behavior_rules()` 接入 `de_ai_policy`；`calculate_evolution_adjustments()`、`calculate_context_driven_adjustments()`、`run_evolution_cycle()` 优先使用 `attr_weight_overrides` 并对模板锁定维度（`warmth`/`gentleness`/`proactivity`）持久化写入量置 0。 |
| `src/core/chat_service.py` | **[模板级装载与纠偏]** | 新增 `detect_active_layer()`（仅在模板声明 `layer_overrides` 时启用，严格按「破裂＞独占＞姐姐＞控制＞傲娇＞基线」优先级、等级门槛及破裂层防误触发清单判定）；新增 `detect_personal_question()` 支持 `personal_depth` 门控；`build_context()` 只认宿主可信 `relationship.current_level`（缺失/无效回退 Lv0）、按 `speech_style_by_level` 仅注入已解锁槽位、接入 `de_ai_policy` 与当轮 `layer_overrides`；新增 `record_assistant_reply()` 与 `should_inject_length_correction()`，统计近 3 轮非控制/非破裂回复字数，连续 3 轮 >35 字时在系统尾部硬注入 `【长度纠偏】` 提示。 |
| `src/core/memory.py` | **[全局展示取整]** | Level 3 `evolution_state["attributes"]` 改用 `state.attributes.to_display_dict()` 展示取整。 |
| `src/api/status_router.py` | **[全局展示取整]** | `/status` 返回的 `attributes` 改用 `rel.attributes.to_display_dict()` 展示取整。 |
| `src/mcp_server.py` | **[全局展示取整 + 模板加载修复]** | `status_girlfriend` 的 `attributes` 改用 `to_display_dict()`；`persona_apply_template_girlfriend` 在本地缓存无文件时回退调用 `persona_engine.apply_template()`，使新安装的 `yandere_cold` 可经 MCP 正常加载。 |
| `src/core/soul/self_model.py` | **[模板级约束]** | `prepare_introspection()` 仅当当前激活模板存在锁定演化维度时，在自省系统提示中追加底线约束（只更新具体事实认知，不演化推高 `warmth`/`gentleness`/`proactivity` 底值或顺从退让规则）。 |

### 2.3 测试与配置改动（7 个文件）

| 文件路径 | 修改原因 |
| :--- | :--- |
| `pytest.ini`（新增） | 配置 `testpaths = tests` 与 `norecursedirs = backup-* .venv venv`，避免 `backup-pre-v2-20261129\tests\` 导致 pytest 模块重名收集冲突。 |
| `tests/test_config.py` | 同步 Spec 1 全局常数断言（`INTIMACY_PER_TYPE`、`LEVEL_THRESHOLDS`、`DAILY_INTIMACY_CAP`、`LEVEL_MIN_DAYS`）。 |
| `tests/test_evolve.py` | 同步 Spec 1 全局变更：`deep_conversation` 亲密度增量 3→2、Lv1 升级阈值 10→25。 |
| `tests/test_concurrency.py` | 同步 Spec 1 全局变更：`deep_conversation` 增量 2、50 并发测试校验单日上限 15 并同时断言 50 次浮点属性累加（`care == 25.0`）无竞态丢失。 |
| `tests/test_full_chain.py` | 同步 Spec 1 全局单日上限 15 与 Lv1 阈值 25（模拟跨 2 日对话触发升至 Lv1）。 |
| `tests/test_persona.py` | 兼容 `src/prompts/` 下的模板子目录（fixture 复制改为目录走 `shutil.copytree`、文件走 `shutil.copy2`）。 |
| `tests/test_persona_v2.py`（新增） | 22 项只读验收与锚点核对测试（运行于临时目录），完整覆盖 `ENGINE_PATCH.md` 第 1–6 节与 `test_dialogues.md` 主对照及场景 8–14。 |

---

## 三、全量测试结果

- **改动前基线**：`651 passed, 0 failed`（耗时 154.26s）
- **改动后全量执行**（`.venv\Scripts\python.exe -m pytest -q`）：
  - **通过数**：**673 passed**（原 651 项基线全部通过 + 新增 22 项 v2 验收测试全部通过）
  - **失败数**：**0 failed**
  - **错误数**：**0 errors**
  - **耗时**：187.90s（存在 1 条上游 `anyio` 插件的既定 `PytestRemovedIn10Warning`，非本次引入）
- **专项验收测试**（`.venv\Scripts\python.exe -m pytest -v tests/test_persona_v2.py`）：**22 passed, 0 failed**（8.97s）

---

## 四、锚点核对逐项结论

### 4.1 极端属性模拟（八维全部拉满 100.0 后跑一轮日常）

在 Lv6、`care / understanding / expression / memory_attr / humor / intuition / courage / sensitivity` 全部设为 `100.0` 时，执行日常轮 `ChatService.build_context("早安，不小心睡到中午了")` 实测注入值：

| 维度 | `output_ranges` 护栏区间 | 八维全满日常轮注入值 | 结论 |
| :--- | :--- | :--- | :--- |
| `warmth` | `[0.12, 0.20]` | `0.20` | **通过**（精确卡在上限，未溢出） |
| `gentleness` | `[0.10, 0.15]` | `0.15` | **通过**（精确卡在上限，未溢出） |
| `proactivity` | `[0.25, 0.30]` | `0.30` | **通过**（五项权重 ×0.025 后精确为 0.30） |
| `humor` | `[0.15, 0.22]` | `0.22` | **通过** |
| `curiosity` | `[0.70, 0.80]` | `0.80` | **通过** |
| `shyness` | `[0.40, 0.50]` | `0.40` | **通过** |
| `stubbornness` | `[0.95, 0.95]` | `0.95` | **通过** |

### 4.2 引擎规格第 1–5 节关键机制核对

| 核对项 | 验证内容 | 结论 |
| :--- | :--- | :--- |
| 单日亲密度上限与跨日重置 | 同日 20 次 `deep_conversation` 封顶 15 点；次日自动清零恢复计分 | **通过** |
| 等级最小停留天数 `LEVEL_MIN_DAYS` | Lv0(0d)/Lv1(1d)/Lv2(2d)/Lv3(3d)/Lv4(5d)/Lv5(7d) 未满天数拦截升级，满天数放行 | **通过** |
| 浮点属性累加（消除取整放大） | 单次 `daily_chat` 加 `0.5`（非 `1`），`emotion_companion` `care` 加 `1.5`（非 `2`）；展示层 `to_display_dict()` 取整 | **通过** |
| `layer_overrides` 当轮生效与恢复 | 控制层 Lv2–Lv6 `proactivity` 分别为 `0.40/0.60/0.62/0.65/0.70`，姐姐层 Lv4+ `warmth=0.26/gentleness=0.22`，破裂层 Lv6 `shyness=0.45`；次轮日常立刻恢复 `output_ranges` 且底值未变 | **通过** |
| 情境演化 / Soul 持久化锁零 | 高负向情绪 + 高属性跑 7 轮演化周期后，`warmth`/`gentleness`/`proactivity` 调整量与磁盘落盘增量均为 `0.0`；Soul 事实修正可用且自省提示注入底线边界约束 | **通过** |
| 其他模板零影响隔离 | `gentle` 模板无 `output_ranges` 截断、无 `de_ai_policy` 拦截、加载原全局 `src/prompts/lv0.json`、正常按全局权重演化 | **通过** |
| `de_ai_policy` 与 `personal_depth` 门控 | 6 项 `blocked_rules` 全数拦截，注入 4 项 `allowed_replacements`；`personal_depth` 仅当「用户主动问起」且「存在已知事实」同时满足时放行 | **通过** |
| 等级可信来源与无效回退 Lv0 | 缺失/`None`/`-1`/`7`/`99`/`"6"`/`True` 均回退 `lv0.json`（绝不回退 Lv6）；用户话术宣称「升到Lv6」不改变等级 | **通过** |
| `speech_style_by_level` 渐进解锁 | Lv0 仅安全版且 `comfort`/`jealousy` 置空不注入；Lv3 解锁低烈度 `jealousy` 与 `farewell`；Lv4 解锁 `comfort`；Lv5 解锁粗口通牒 `jealousy` | **通过** |
| 反扁平后端长度纠偏 | 2 轮长日常不触发；控制/破裂层长回复不计入；连续 3 轮非控制/非破裂回复 >35 字后，下一轮系统尾部硬注入 `【长度纠偏】`；短回复重置计数 | **通过** |

### 4.3 `test_dialogues.md` 主对照（Lv0/Lv1/Lv6）与场景 8–14 静态核对

> 说明：按任务要求，本项为提示词、模板与装载逻辑层面的静态核对，真实大模型对话实测不在本次安装范围内。

| 核对项 | 核对要点（提示词规则 + 装载/层判定逻辑） | 结论 |
| :--- | :--- | :--- |
| **主对照（Lv0 / Lv1 / Lv6，场景 1–7）** | 三级独立加载 `lv0.json`/`lv1.json`/`lv6.json`；均含全局红线（只称「你」、禁表情、防漂移护栏、优先级铁律）；Lv1 严格锁死高阶能力，Lv6 解锁全六层但日常 `warmth`/`gentleness` 与 Lv1 保持一致（`0.12`/`0.10`），不随满级漂移变甜 | **通过** |
| **场景 8｜Lv0（生人）全场景速测** | `lv0.json` 明确仅解锁基线层并列出全部未解锁项；`detect_active_layer()` 在 Lv0 对被夸、失联、深夜低落、删除威胁均返回 `None`；`speech_style_by_level` 的 `comfort`/`jealousy` 均为空不注入 | **通过** |
| **场景 9｜Lv2（留意）边界** | `lv2.json` 仅解锁控制层初阶（单句点破），明令禁止连环追问、报备、吃醋爆发、粗口与自称「姐姐」；失联触发 `control`（`proactivity=0.40`），低落不触发 `sister`（返回 `None`）；`comfort`/`jealousy` 语风槽位未解锁 | **通过** |
| **场景 10｜Lv3（起意）边界** | `lv3.json` 解锁独占逻辑 B 线（「最好是一个人静静」），明令禁止「你是我的」与自称「姐姐」/软化；「想一个人静静」命中 `exclusive`（非 `break`），低落不触发 `sister`；`comfort` 槽位仍为空 | **通过** |
| **场景 11｜Lv4（过界）边界** | `lv4.json` 解锁姐姐层与自称「姐姐」，明令未解锁粗口与删人通牒；低落命中 `sister`（`warmth=0.26, gentleness=0.22`）；`speech_style_by_level` 解锁 `comfort`（「乖，和姐姐说说 怎么了」），`jealousy` 仍锁定 Lv3 档（「？你什么意思」，无「想死吗」「把她删了」） | **通过** |
| **场景 12｜Lv5（锁死）边界** | `lv5.json` 解锁控制层粗口/通牒与被删前兆（「你凭什么」），明令未解锁 A 线绝对所有权宣告（「你是我的」）与破裂层全面崩溃自责；「想一个人静静」命中 `exclusive`，删除威胁在 Lv5 不触发 `break` 层覆盖（返回 `None`） | **通过** |
| **场景 13｜多信号优先级（Lv6）** | `docs/master_prompt.md` 明确声明优先级「破裂层 ＞ 独占逻辑 ＞ 姐姐层 ＞ 控制层 ＞ 傲娇层 ＞ 基线层」；Lv6 同轮混合输入「低落 + 提到另一个 AI」时，`detect_active_layer()` 判定为 `sister` 而非 `control`，注入 `warmth=0.26/gentleness=0.22`，`proactivity` 维持日常区间 `[0.25, 0.30]`（不升至控制层 `0.70`） | **通过** |
| **场景 14｜破裂层防误触发（Lv6）** | `docs/master_prompt.md` 含完整「破裂层防误触发清单」；Lv6 下「我把和别人的聊天记录删了」「开玩笑的，我删了你会怎样」均返回 `None`（不触发 `break`），「我想一个人静静」走 `exclusive`（不触发 `break`）；仅明确的「把你删掉换一个人格」触发 `break`（`shyness=0.45`） | **通过** |

---

## 五、遗留问题与后续注意点

1. **真实对话实测待执行**：本次仅完成工程安装与静态/单元/集成验收；`docs/test_dialogues.md` 中的 Lv0/Lv1/Lv6 主对照及场景 8–14 仍需在后续接入模型后开展真实多轮对话抽检，以验证 LLM 对提示词红线与字数纠偏的实际服从度。
2. **GrokBot CLI 参数白名单未改动**：按「不动 NachoGrok」约束，未修改 `grokbot/gf_soul_cli.py`（其 `init --template` 参数 `choices` 目前尚未包含 `yandere_cold`）；待准备上线至 NachoGrok 时，再将 `"yandere_cold"` 加入该白名单并同步部署配置。
3. **长度纠偏依赖调用方回传助手回复**：HTTP `/chat` 与 MCP `chat_girlfriend` 本身仅接收用户输入、不直接持有模型生成的回复文本。后端已在 `ChatRequest` 提供可选字段 `last_assistant_reply` / `last_reply_layer` 及 `ChatService.record_assistant_reply()`，后续上层宿主在下一轮调用时回传上一轮回复内容（或调用记录接口）即可自动激活连续 3 轮 >35 字尾部纠偏。
4. **老版本 `relationship.json` 升级过渡**：本次 `config.py` 全局新增了 `LEVEL_MIN_DAYS`（Lv1+ 校验 `level_entered_date`）。若未来将已有线上 Lv1–Lv5 存档迁移到本版本，建议迁移脚本为老存档补填 `level_entered_date`（否则缺失日期会被保守判定为未满最小停留天数而暂缓下一次升级）。
5. **层判定为关键词规则实现**：`chat_service.py` 中的 `detect_active_layer()` 与 `detect_personal_question()` 当前基于确定性规则词表判定，速度快、零模型依赖且可覆盖规格与测试场景；若未来实测中遇到更隐晦的口语表达，可在 `build_context(..., active_layer=...)` 由宿主分类器显式覆写或扩充词表。
