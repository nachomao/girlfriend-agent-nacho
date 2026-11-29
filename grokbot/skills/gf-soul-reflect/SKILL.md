---
name: gf-soul-reflect
description: "Use for evidence-gated self-cognition correction (self-model revision) and sleep consolidation. Inspects verified user corrections, successes, failures, and relationship patterns, updates self-model with explicit belief-correction audit trails, crystallizes behavioral rules, and runs sleep compaction + diary + SQS scoring."
---

# Self-Cognition Correction & Sleep Consolidation Playbook (自我认知修正)

## Step 1: Gather Verified Evidence (Evidence Gate)

```bash
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py reflect prepare
```

- If `"deferred": true` (zero new verified evidence), **do NOT fabricate a self-model change**. Proceed directly to Step 3 (sleep) if scheduled.

## Step 2: Reason Strictly From Verified Evidence & Commit Revision

Read `system_prompt`, `user_prompt`, and `evidence_ids` from Step 1.
Produce a strict JSON object grounded ONLY in the evidence provided:

```json
{
  "summary": "基于真实经历的一句话自我认知",
  "strategy": "下一步具体陪伴与沟通策略",
  "next_question": "下一步最想了解或确认的具体问题",
  "uncertainties": ["明确知道自己还不确定的事"],
  "evidence_strength": "thin|moderate|strong",
  "corrections": [
    {
      "previous_belief": "原认知/误解",
      "corrected_understanding": "根据证据修正后的认知",
      "reason": "对应证据依据"
    }
  ],
  "new_rules": [
    {
      "trigger": "触发情境",
      "rule": "应遵守的行为规则"
    }
  ],
  "evidence_ids": ["copy exact IDs from prepare output"]
}
```

Commit the revision (automatically saves version diff in `self_model_revisions`, runs rule dedup/cap gate, verifies completed work items, and creates a Git rollback checkpoint):

```bash
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py reflect commit --json-input '<JSON_STRING>'
```

*(Alternative Mode B / Deterministic one-liner: `python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py reflect run`)*

## Step 3: Sleep Consolidation Cycle

Compact stale episodes into semantic facts, recursively consolidate related facts, decay memory/graph weights, write a sleep diary, compute 8-metric Soul Quality Score (SQS), and restore energy:

```bash
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py sleep
```
