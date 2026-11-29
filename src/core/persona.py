import json
import os
import shutil

from src.core.config import Config
from src.core.models import (
    PersonaConfig, PersonalityBase, RelationshipState, _clamp,
)

# Attribute → Personality dimension mapping with weights
ATTR_TO_PERSONALITY_MAP: dict[str, dict[str, float]] = {
    "care": {"warmth": 0.8, "gentleness": 0.2},
    "understanding": {"proactivity": 0.3, "shyness": -0.1},
    "expression": {"humor": 0.4, "proactivity": 0.3, "shyness": -0.3},
    "memory_attr": {"curiosity": 0.5, "proactivity": 0.5},
    "humor": {"humor": 1.0},
    "intuition": {"proactivity": 0.6, "curiosity": 0.4},
    "courage": {"stubbornness": 0.5, "proactivity": 0.3, "shyness": -0.2},
    "sensitivity": {"warmth": 0.4, "shyness": 0.3, "gentleness": 0.3},
}

_DE_AI_DIM_KEYWORDS: dict[str, tuple[str, ...]] = {
    "emotion_naturalness": ("语气词", "情感波动", "情绪自然度"),
    "chatter_ratio": ("闲聊比例", "闲聊"),
    "personal_depth": ("分享偏好", "个人深度", "主观感受"),
    "proactivity_randomness": ("主动提问", "开话题", "开启话题", "主动性随机性"),
    "mistake_rate": ("记错细节", "犯小错误"),
    "nickname": ("亲昵称呼", "昵称"),
}

_TEMPLATE_PROMPT_FALLBACK_BY_NAME: dict[str, str] = {
    "冷淡病娇": "yandere_cold",
}


def resolve_trusted_level(level) -> int:
    """Validate host/system level; missing or invalid values fall back to Lv0."""
    if isinstance(level, bool) or not isinstance(level, int):
        return 0
    if level < 0 or level > 6:
        return 0
    return level


def get_effective_attr_map(persona: PersonaConfig | None) -> dict[str, dict[str, float]]:
    """Build effective attribute->personality mapping, applying template-level attr_weight_overrides."""
    effective: dict[str, dict[str, float]] = {
        attr: dict(dims) for attr, dims in ATTR_TO_PERSONALITY_MAP.items()
    }
    if persona is None or not persona.attr_weight_overrides:
        return effective

    overrides = persona.attr_weight_overrides
    explicit_proactivity_attrs: set[str] = set()
    for attr_name, override_val in overrides.items():
        if str(attr_name).startswith("_") or not isinstance(override_val, dict):
            continue
        target_dims = effective.setdefault(attr_name, {})
        for dim_name, weight in override_val.items():
            if str(dim_name).startswith("_"):
                continue
            target_dims[dim_name] = float(weight)
            if dim_name == "proactivity":
                explicit_proactivity_attrs.add(attr_name)

    proactivity_scale = overrides.get("_proactivity_scale")
    if isinstance(proactivity_scale, (int, float)) and not isinstance(proactivity_scale, bool):
        scale = float(proactivity_scale)
        for attr_name, dim_map in effective.items():
            if "proactivity" in dim_map and attr_name not in explicit_proactivity_attrs:
                dim_map["proactivity"] = dim_map["proactivity"] * scale

    return effective


def get_locked_evolution_dims(persona: PersonaConfig | None) -> set[str]:
    """Return personality_base dims whose persistent evolution/Soul write delta must remain 0."""
    if persona is None:
        return set()
    if persona.evolution_locked_dims is not None:
        return set(persona.evolution_locked_dims)
    if persona.output_ranges is not None and persona.attr_weight_overrides is not None:
        return {"warmth", "gentleness", "proactivity"} & set(persona.output_ranges.keys())
    return set()


def filter_de_ai_rules(
    rule_entries: list[tuple[str, str]],
    de_ai_policy: dict | None,
    *,
    user_asked_personal: bool = False,
    has_known_facts: bool = False,
) -> list[str]:
    """Filter de-AI rules according to template-level de_ai_policy."""
    if not de_ai_policy:
        return [text for _, text in rule_entries]

    blocked_rules = [str(r) for r in de_ai_policy.get("blocked_rules", []) if r]
    gated = de_ai_policy.get("gated", {}) or {}
    allowed_replacements = [str(r) for r in de_ai_policy.get("allowed_replacements", []) if r]

    filtered: list[str] = []
    for dim_key, text in rule_entries:
        if dim_key in gated:
            if dim_key == "personal_depth":
                if user_asked_personal and has_known_facts:
                    filtered.append("仅基于已知事实简要回答对方主动问起的个人问题")
            continue

        direct_block = any(b in text or text in b for b in blocked_rules)
        kw_block = any(
            kw in b
            for b in blocked_rules
            for kw in _DE_AI_DIM_KEYWORDS.get(dim_key, ())
        )
        nickname_block = any(
            kw in text
            for kw in _DE_AI_DIM_KEYWORDS["nickname"]
        ) and any(
            kw in b
            for b in blocked_rules
            for kw in _DE_AI_DIM_KEYWORDS["nickname"]
        )
        if direct_block or kw_block or nickname_block:
            continue
        filtered.append(text)

    if allowed_replacements:
        filtered.append("允许的自然化替代行为：" + "、".join(allowed_replacements))

    return filtered


class PersonaEngine:
    def __init__(self, config: Config):
        self.config = config

    def load_persona(self) -> PersonaConfig:
        path = self.config.persona_config_path
        if not os.path.isfile(path):
            return PersonaConfig()
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return PersonaConfig(**data)

    def apply_template(self, template_id: str) -> PersonaConfig:
        src_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates")
        src_path = os.path.join(src_dir, f"{template_id}.json")
        if not os.path.isfile(src_path):
            raise FileNotFoundError(f"Template '{template_id}' not found at {src_path}")

        with open(src_path, encoding="utf-8") as f:
            data = json.load(f)

        data.setdefault("template_id", template_id)
        prompts_subdir = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), "prompts", template_id
        )
        if os.path.isdir(prompts_subdir):
            data.setdefault("level_prompts_subdir", template_id)

        os.makedirs(os.path.dirname(self.config.persona_config_path), exist_ok=True)
        with open(self.config.persona_config_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

        # Also cache to local templates dir
        dst_dir = self.config.templates_dir
        os.makedirs(dst_dir, exist_ok=True)
        shutil.copy2(src_path, os.path.join(dst_dir, f"{template_id}.json"))

        return PersonaConfig(**data)

    def get_current_persona(
        self,
        persona: PersonaConfig,
        state: RelationshipState,
        active_layer: str | None = None,
    ) -> PersonalityBase:
        base = persona.personality_base.model_copy()
        effective_map = get_effective_attr_map(persona)
        adjustments: dict[str, float] = {}
        for attr_name, dim_map in effective_map.items():
            attr_val = float(getattr(state.attributes, attr_name, 0.0))
            for dim_name, weight in dim_map.items():
                adjustments[dim_name] = adjustments.get(dim_name, 0.0) + attr_val * weight / 100.0

        values: dict[str, float] = {
            dim: _clamp(getattr(base, dim) + adjustments.get(dim, 0.0))
            for dim in PersonalityBase.model_fields
        }

        if persona.output_ranges:
            for dim in PersonalityBase.model_fields:
                rng = persona.output_ranges.get(dim)
                if isinstance(rng, (list, tuple)) and len(rng) == 2:
                    lo, hi = float(rng[0]), float(rng[1])
                    values[dim] = _clamp(round(values[dim], 6), lo, hi)

        if active_layer and persona.layer_overrides:
            layer_cfg = persona.layer_overrides.get(active_layer)
            if isinstance(layer_cfg, dict):
                safe_level = resolve_trusted_level(state.current_level)
                pro_by_lvl = layer_cfg.get("proactivity_by_level")
                if isinstance(pro_by_lvl, dict) and str(safe_level) in pro_by_lvl:
                    values["proactivity"] = _clamp(float(pro_by_lvl[str(safe_level)]))
                for dim in PersonalityBase.model_fields:
                    if dim in layer_cfg and isinstance(layer_cfg[dim], (int, float)) and not isinstance(layer_cfg[dim], bool):
                        values[dim] = _clamp(float(layer_cfg[dim]))

        return base.model_copy(update=values)

    def resolve_speech_style(self, persona: PersonaConfig, level: int) -> dict[str, str]:
        """Resolve speech_style by level when speech_style_by_level is configured; unlocked-only."""
        safe_level = resolve_trusted_level(level)
        if not persona.speech_style_by_level:
            return persona.speech_style.model_dump()

        resolved: dict[str, str] = {}
        for slot, tiers in persona.speech_style_by_level.items():
            if str(slot).startswith("_") or not isinstance(tiers, dict):
                continue
            eligible: list[tuple[int, str]] = []
            for tier_key, text in tiers.items():
                try:
                    tier_lv = int(tier_key)
                except (TypeError, ValueError):
                    continue
                if tier_lv <= safe_level:
                    eligible.append((tier_lv, str(text)))
            if eligible:
                eligible.sort(key=lambda item: item[0])
                resolved[slot] = eligible[-1][1]
            else:
                resolved[slot] = ""
        return resolved

    def _resolve_prompt_subdir(self, persona: PersonaConfig | None) -> str | None:
        if persona is None and os.path.isfile(self.config.persona_config_path):
            try:
                persona = self.load_persona()
            except Exception:
                persona = None
        if persona is None:
            return None
        if persona.level_prompts_subdir:
            return persona.level_prompts_subdir
        builtin_prompts = os.path.join(os.path.dirname(os.path.dirname(__file__)), "prompts")
        if persona.template_id:
            if os.path.isdir(os.path.join(self.config.level_prompts_dir, persona.template_id)) or os.path.isdir(
                os.path.join(builtin_prompts, persona.template_id)
            ):
                return persona.template_id
        if persona.name in _TEMPLATE_PROMPT_FALLBACK_BY_NAME:
            return _TEMPLATE_PROMPT_FALLBACK_BY_NAME[persona.name]
        return None

    def get_level_prompt(
        self,
        level: int,
        state: RelationshipState,
        persona: PersonaConfig | None = None,
    ) -> str:
        safe_level = resolve_trusted_level(level)
        builtin_prompts = os.path.join(os.path.dirname(os.path.dirname(__file__)), "prompts")
        subdir = self._resolve_prompt_subdir(persona)

        candidates: list[str] = []
        if subdir:
            candidates.extend([
                os.path.join(self.config.level_prompts_dir, subdir, f"lv{safe_level}.json"),
                os.path.join(builtin_prompts, subdir, f"lv{safe_level}.json"),
                os.path.join(self.config.level_prompts_dir, subdir, "lv0.json"),
                os.path.join(builtin_prompts, subdir, "lv0.json"),
            ])
        else:
            candidates.extend([
                os.path.join(self.config.level_prompts_dir, f"lv{safe_level}.json"),
                os.path.join(builtin_prompts, f"lv{safe_level}.json"),
            ])
            if safe_level != 0:
                candidates.extend([
                    os.path.join(self.config.level_prompts_dir, "lv0.json"),
                    os.path.join(builtin_prompts, "lv0.json"),
                ])

        prompt_path = next((p for p in candidates if os.path.isfile(p)), None)
        if prompt_path is None:
            return f"你是{state.nickname or '对方'}的伙伴，当前关系等级0。"

        with open(prompt_path, encoding="utf-8") as f:
            data = json.load(f)

        prompt = data.get("prompt", "")
        prompt = prompt.replace("{user_name}", state.nickname or "你")
        prompt = prompt.replace("{gf_name}", "我")
        prompt = prompt.replace("{nickname}", state.nickname or "你")
        prompt = prompt.replace("{shared_jokes}", "、".join(state.shared_jokes) if state.shared_jokes else "暂无")
        prompt = prompt.replace("{rituals}", "、".join(state.rituals) if state.rituals else "暂无")
        return prompt

    def get_de_ai_instructions(
        self,
        state: RelationshipState,
        persona: PersonaConfig | None = None,
        *,
        user_asked_personal: bool = False,
        has_known_facts: bool = False,
    ) -> str:
        d = state.de_ai_score
        rule_entries: list[tuple[str, str]] = []

        if d.structured_output > 0.6:
            rule_entries.append(("structured_output", "减少结构化输出（如列表、编号），改用自然段落式表达"))
        if d.precision_level > 0.6:
            rule_entries.append(("precision_level", "降低精确度，偶尔使用模糊表达（'大概''可能''好像'）"))
        if d.emotion_naturalness < 0.5:
            rule_entries.append(("emotion_naturalness", "增加情绪自然度，加入语气词和情感波动"))
        if d.proactivity_randomness < 0.5:
            rule_entries.append(("proactivity_randomness", "增加主动性随机性，偶尔主动开启话题或发问"))
        if d.chatter_ratio < 0.4:
            rule_entries.append(("chatter_ratio", "适当增加闲聊比例，不必每次都回应核心问题"))
        if d.mistake_rate < 0.1:
            rule_entries.append(("mistake_rate", "偶尔犯小错误或记错细节，显得更真实"))
        if d.hesitation_rate < 0.2:
            rule_entries.append(("hesitation_rate", "偶尔犹豫或改口，增加表达的自然感"))
        if d.personal_depth < 0.4:
            rule_entries.append(("personal_depth", "增加个人深度，分享自己的偏好和主观感受"))

        policy = persona.de_ai_policy if persona is not None else None
        rules = filter_de_ai_rules(
            rule_entries,
            policy,
            user_asked_personal=user_asked_personal,
            has_known_facts=has_known_facts,
        )

        if not rules:
            return ""
        return "去AI味行为规则：" + "；".join(rules)

    def update_persona_field(self, field: str, value, auto_commit: bool = True) -> PersonaConfig:
        """更新 persona 字段，先验后改：先验证整体模型再写入"""
        persona = self.load_persona()

        # Build proposed state with the new value (no mutation of persona object yet)
        proposed_data = persona.model_dump()
        if "." in field:
            parts = field.split(".")
            target = proposed_data
            for part in parts[:-1]:
                target = target[part]
            target[parts[-1]] = value
        else:
            proposed_data[field] = value

        # Validate proposed state first - rejects illegal values before any mutation
        validated = PersonaConfig.model_validate(proposed_data)

        # Save the validated state (validated already contains correct typed values)
        with open(self.config.persona_config_path, "w", encoding="utf-8") as f:
            json.dump(validated.model_dump(), f, ensure_ascii=False, indent=2)

        if auto_commit:
            try:
                from src.core.git_manager import GitManager
                git_mgr = GitManager(data_dir=self.config.data_dir)
                git_mgr.commit(f"persona update: {field}")
            except Exception:
                pass  # Git commit is best-effort

        return validated
