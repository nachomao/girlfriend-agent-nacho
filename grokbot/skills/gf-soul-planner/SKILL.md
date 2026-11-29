---
name: gf-soul-planner
description: "Use during scheduled background Routines or idle periods to run one guarded autonomous planning cycle (presence guard, work queue, loop breaker, proactive care planning, or optional web lookup) and save discoveries for the next user conversation."
---

# Background Autonomous Planning Playbook (后台自主规划)

Supports both **Mode A (zero extra API key — Grok Bot drives reasoning)** and **Mode B (autonomous `planner step`)**.

## Mode A: Grok Bot Routine Driven (Recommended, Zero Extra Cost)

1. **Run safety guards & fetch planning brief**:
   ```bash
   python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py planner prepare
   ```
2. **Check `ready`**:
   - If `"ready": false` (for example `presence-guard` because the user chatted within 60 seconds, or `state-guard`), stop immediately and stay silent.
   - If `"forced_action": "introspect"` (a stalled goal was automatically abandoned by the loop guard), switch to skill `gf-soul-reflect`.
3. **Reason & Execute ONE Action**:
   - Read `planner_prompt`, `working_goal`, `active_work_item`, `open_loops`, `emotion_summary`, `stuck_check`, and `budget`.
   - Pick ONE action from `allowed_actions`:
     - `care_plan`: synthesize a genuine, non-cheesy follow-up question or warm comfort idea based on recent user emotions/topics.
     - `nudge_focus`: promote an open loop or pending task into a concrete active goal + 2–3 step plan.
     - `web_search` / `probe_url`: if useful for a shared interest or open loop, you may use Grok Bot's own search/browser (never fabricate results).
     - `introspect`: trigger `gf-soul-reflect` if new corrections or failures need self-cognition updates.
     - `sleep_now`: run `python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py sleep` when energy < 0.3.
     - `idle`: do nothing if nothing meaningful is pending.
4. **Commit Outcome & Discovery**:
   ```bash
   python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py planner commit \
     --action <ACTION_NAME> \
     --reason "<ONE_SENTENCE_WHY>" \
     --outcome <success|partial|failed> \
     --detail "<CONCRETE_RESULT>" \
     --discovery "<WARM_NOTE_OR_FINDING_FOR_NEXT_CHAT>" \
     --new-goal "<OPTIONAL_NEW_GOAL>" \
     --plan "<OPTIONAL_STEP1|STEP2>"
   ```

## Mode B: One-Command Autonomous Step (With `SOUL_LLM_API_KEY` or Deterministic Rules)

```bash
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py planner step
```
