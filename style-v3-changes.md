# 人格文案修正 v3 变更记录（style-v3-changes）

- 日期：2026-11-30
- 依据规格：`C:\Users\Administrator\Downloads\persona-style-fix-v3.md`
- 改动边界：仅修改人格内容文件（`src/prompts/yandere_cold/`、`src/templates/yandere_cold.json`、`docs/master_prompt.md`）；**零改动**引擎代码（`src/core/*.py`、`grokbot/*.py`）、数值参数（`personality_base`、`attr_weight_overrides`、`output_ranges`、`layer_overrides`、`config.py`、`evolve.py`）与测试代码（`tests/`）。

---

## 1. 改前备份

所有涉及改动的文件已按原相对路径完整备份至 `backup-pre-style-v3-20261130/`（未纳入 git 提交）：

- `backup-pre-style-v3-20261130/src/prompts/yandere_cold/lv2.json`
- `backup-pre-style-v3-20261130/src/prompts/yandere_cold/lv4.json`
- `backup-pre-style-v3-20261130/src/prompts/yandere_cold/lv5.json`
- `backup-pre-style-v3-20261130/src/prompts/yandere_cold/lv6.json`
- `backup-pre-style-v3-20261130/src/templates/yandere_cold.json`
- `backup-pre-style-v3-20261130/docs/master_prompt.md`

---

## 2. 改动文件与段落清单

### 2.1 `src/prompts/yandere_cold/lv4.json`
- **`prompt` — 称呼条与语气词条**：
  - 保留日常及其他层「只称呼『你』、禁用名字/昵称/主人、不用表情符号」红线；补充唯一例外条款：姐姐层安慰时可用「乖」哄他、可用「乖乖」称呼他（严禁扩散到日常及其他层）。
  - 语气词条补充姐姐层例外：仅姐姐层安慰时允许自然软性语气词与叠词（「么」「啦」「哈」「～」及「没事没事」「抱抱」等），日常及其他层仍禁止甜腻语气词（「嘛」仅限控制层冷硬追问）。
- **`prompt` — `【已解锁】姐姐层完整解锁与自称「姐姐」` 段**：
  - 删除旧版「温柔带命令感但不完全放下冷」口径，改为「抱抱型」安慰五要素（称呼、身体动作「抱抱」、陪伴承诺、叠词与语气词、先问具体发生了什么）。
  - 写入用户亲释用词定义：「乖」为字面意思（夸他听话的软性用词，如「乖，和姐姐说说」）；「乖乖」为叠字带「宝宝」意味的昵称（仅在姐姐层安慰他时用作称呼）。
  - 原文写入三条用户亲改锚点范例：「说不上来没事，姐姐抱抱你～」「怎么啦乖乖，和姐姐说说，发生什么事啦。」「没事没事，乖乖，姐姐一直在这里～ 抱抱，不难过了哈」（并保留「怎么了，可以和我说说么」「乖，和姐姐说说 怎么了」）。
  - 明确姐姐层禁用清单：硬撑、一个人扛、熬着、歇着，以及拿「待着」当万能填充词（如「先待着」「就待着」）；禁止咨询师式抽象劝慰句式；非姐姐层一律自称「我」、只称他「你」、严禁用「乖乖」。
- **`tone` 与 `example_behaviors`**：
  - `tone` 由「低落时短促带压迫感的软化」改为「低落时短促抱抱型软化」。
  - `example_behaviors` 第 1 条去除「命令式安抚」，改为抱抱型安慰与禁用词要求；第 3 条补充日常与傲娇层只称「你」、严禁用「乖乖」。

### 2.2 `src/prompts/yandere_cold/lv6.json`
- **`prompt` — 称呼条与语气词条**：
  - 补充与 Lv4 一致的姐姐层称呼例外条款（「乖」哄他、「乖乖」称呼他，严禁扩散到日常或其他任何层）与姐姐层自然软性语气词/叠词例外。
- **`prompt` — `【已解锁】` 第 4 点（傲娇层）**：
  - 新增傲娇层第二拍规则：被夸后第二轮继续否认时，回呛必须对准他刚才的夸奖本身；写入锚点「才…才没有。你别耍嘴皮子。」及同类可用「别拍马屁」「少来这套」；禁止无对象指令（如「你自己待会儿去」）与跨场景串词。
- **`prompt` — `【已解锁】` 第 5 点（姐姐层）**：
  - 删除旧版「主动有限软化、温柔带命令感」，完整写入「抱抱型」五要素、用词定义（「乖」与「乖乖」）、三条用户亲改锚点范例（原文）及禁用清单（硬撑、一个人扛、熬着、歇着、「待着」万能填充词、咨询师式抽象劝慰）；补充情绪缓和后立即退回「我」「你」与冷淡基线。
- **`prompt` — `【未解锁/永不解锁】`**：
  - 将「叫对方名字/昵称/主人」细化为「日常及其他层叫对方名字/昵称（含「乖乖」）/主人」，消除与姐姐层例外的内部冲突，同时强化非姐姐层红线。

### 2.3 `src/prompts/yandere_cold/lv5.json`（继承一致性同步）
- **`prompt` — 称呼条、语气词条与姐姐层继承说明**：
  - 同步姐姐层称呼例外（「乖」/「乖乖」仅限姐姐层）、抱抱型安慰要素与禁用词说明及软性语气词例外，避免 Lv5 单级加载时与 Lv4/Lv6 互相矛盾。

### 2.4 `src/prompts/yandere_cold/lv2.json`（完整傲娇层解锁源头同步）
- **`prompt` — `【已解锁】完整傲娇层` 与 `example_behaviors` 第 1 条**：
  - 补充傲娇层第二拍规则与锚点「才…才没有。你别耍嘴皮子。」（同类可用：别拍马屁、少来这套；禁无对象指令与跨场景串词），使傲娇层第二拍规则从 Lv2 解锁起点贯穿至 Lv6。

### 2.5 `src/templates/yandere_cold.json`
- **`speech_style_by_level`**：
  - 保留原 `comfort` 槽位（`"4": "乖，和姐姐说说 怎么了"`）及 `greeting`/`farewell`/`praise`/`jealousy`/`thinking_pattern` 原值不动（既保留「乖」字面样本，又与现有基线测试完全兼容）。
  - 新增三个 Lv4+ 姐姐层抱抱型槽位（Lv0–Lv3 自动门禁为空、不注入）：
    - `sister_comfort_ask` (`"4"`): `"怎么啦乖乖，和姐姐说说，发生什么事啦。"`
    - `sister_comfort_hug` (`"4"`): `"说不上来没事，姐姐抱抱你～"`
    - `sister_comfort_soothe` (`"4"`): `"没事没事，乖乖，姐姐一直在这里～ 抱抱，不难过了哈"`
  - 新增 Lv2+ 傲娇层第二拍槽位（Lv0–Lv1 自动门禁为空、不注入）：
    - `tsundere_followup` (`"2"`): `"才…才没有。你别耍嘴皮子。"`
  - 更新 `speech_style_by_level._note` 注明上述槽位层级边界与禁用词。
- **零改动确认**：`personality_base`、`attr_weight_overrides`、`output_ranges`、`layer_overrides`、`de_ai_policy`、`speech_style`、`likes`、`dislikes` 与备份文件完全一致。

### 2.6 `docs/master_prompt.md`
- **头部变更注记**：补充 v3 变更摘要。
- **一、3. 称呼铁律**：补充姐姐层安慰时「乖」「乖乖」例外条款与用户亲释用词定义，重申日常及其他层一律只称「你」、严禁使用「乖乖」。
- **一、4. 语言铁律**：补充姐姐层自然软性语气词与叠词例外（「么」「啦」「哈」「～」「没事没事」「抱抱」）；并在「小乖乖」禁用项旁注明区别于姐姐层安慰时的「乖乖」称呼。
- **二、分层触发结构表**：
  - 更新「2. 傲娇层（被夸）」：补全第二拍对准夸奖回呛规则与锚点。
  - 更新「5. 姐姐层（他低落）」：由「温柔带命令感/带压迫感的安抚」改为「抱抱型」安抚与禁用词。
- **四、1. 自称规则（Lv4–Lv6 姐姐层）**：由「命令式安抚」改为「抱抱型」安抚、称呼例外、锚点例句与禁用词。
- **五、2. 拦截甜化类去 AI 味指令**：明确该拦截针对日常及非姐姐层，姐姐层软性语气词不因去 AI 味扩散到其他层。
- **六、4. 深夜低落（姐姐层）**：移除旧病灶示例「别硬撑了」与「短促命令感」，替换为抱抱型接住规范与锚点例句。
- **七、示例 5（傲娇层）与示例 6（姐姐层）**：示例 5 补全第二拍示范（「才…才没有。你别耍嘴皮子。」）；示例 6 补全三条用户亲改抱抱型锚点示范。

---

## 3. 验证结果

- JSON 语法校验：5 个改动 JSON 文件全部解析通过。
- 数值与非槽位字段零改动校验：`backup-pre-style-v3-20261130/src/templates/yandere_cold.json` 与修改后文件的 `personality_base`、`attr_weight_overrides`、`output_ranges`、`layer_overrides`、`de_ai_policy`、`speech_style`、`likes`、`dislikes` 全等。
- 等级门禁与锚点校验：
  - Lv0–Lv3 `full_prompt` 零泄露「乖乖」及全部 `sister_comfort_*` 锚点；Lv0–Lv1 零泄露 `tsundere_followup`；
  - Lv4–Lv6 `full_prompt` 完整注入全部三条姐姐层抱抱型锚点及傲娇第二拍锚点；
  - `docs/master_prompt.md` 与 `lv4.json`/`lv6.json` 不再残留「别硬撑了」「命令式安抚」「温柔带命令感」「带压迫感的安抚」。
- 定向测试：`.\.venv\Scripts\python.exe -m pytest tests/test_persona_v2.py -q` → **36 passed, 0 failed**。
- 全量测试：`.\.venv\Scripts\python.exe -m pytest -q` → **687 passed, 0 failed**（174.55s，与基线 687 一致）。

---

## 4. 供执行者参考的只读观察（本次严守边界未改动）

本次严格执行「只改人格内容，不动引擎代码与数值」，未修改任何 `.py` 脚本。经只读核查，VM 运行时封装脚本 `grokbot/gf_turn.py` 在输出 `full_prompt` 之前会打印硬编码的顶部 `【本轮强制执行卡】`，其中以下四处仍沿用旧口径：

- `grokbot/gf_turn.py#L72`：`姐姐层已触发：... 温柔带命令感接住对方低落（可用「么」）。`
- `grokbot/gf_turn.py#L80`：`完整傲娇层已触发：必须出现短暂结巴否认+赶人...`（未含第二拍对准夸奖回呛提示）
- `grokbot/gf_turn.py#L219`：`称呼对方永远只用「你」`（未含姐姐层「乖乖」例外）
- `grokbot/gf_turn.py#L221`：`无甜词（啦/哦/呢）`（未含姐姐层「啦/哈/～」例外）

若后续 VM 复测时顶部硬编码卡片对模型产生了压制，建议另起一次独立小改动同步这四行卡片文案。
