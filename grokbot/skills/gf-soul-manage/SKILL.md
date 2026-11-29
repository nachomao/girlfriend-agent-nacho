---
name: gf-soul-manage
description: "Use to initialize persona templates, inspect relationship & soul status, read sleep diaries or self-model revision history, manage autonomous work queue, compute Soul Quality Score (SQS), run 7-chat personality evolution, or roll back state to a Git commit."
---

# Girlfriend Soul Management & Diagnostics

## Initialize Persona & Self-Model (First Run)

```bash
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py init \
  --template gentle \
  --nickname "<USER_NICKNAME>" \
  --summary "<INITIAL_SELF_SUMMARY>"
```

Available templates: `default`, `gentle`, `tsundere`, `lively`, `intellectual`, `little_sister`, `custom_skeleton`, `yandere_cold`.

## Inspect Status, Context, Diaries, Revisions, and SQS Score

```bash
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py status
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py context
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py diary --limit 5
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py revisions --limit 10
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py score --window-hours 24
```

## Manage Autonomous Work Queue

```bash
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py work-queue list
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py work-queue add \
  --title "记住周末帮对方查京都红叶攻略" \
  --desc "整理交通和人少的时间段" \
  --priority 3
```

## Periodic Personality Evolution & Git Rollback

```bash
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py evolve
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py rollback <COMMIT_HASH>
```

## Optional Mode B Always-On Daemon (With OpenAI/xAI API Key)

```bash
export SOUL_LLM_PROVIDER=xai
export SOUL_LLM_API_KEY="xai-..."
python3 ~/girlfriend-agent/grokbot/gf_soul_cli.py daemon --interval 600
```
