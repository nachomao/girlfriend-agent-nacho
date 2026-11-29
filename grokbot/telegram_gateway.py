#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Plan B scaffold: deterministic Telegram gateway for the girlfriend-agent soul pipeline.

Status: SCAFFOLD — not deployed. It refuses to start until both secrets are
provided via environment variables (see telegram_gateway.env.example):
  TELEGRAM_BOT_TOKEN  (from @BotFather)
  XAI_API_KEY         (xAI API key)

Architecture (per fix-proposal-gemini.md section 2.4):
  Telegram (long polling, no public endpoint needed)
    -> this gateway (plain code, no model self-discipline involved)
    -> gf_turn.py state step (100% synchronous: state mutation, layer
       detection, previous-reply recording, turn audit)
    -> xAI chat completions API using the persona context gf_turn printed
    -> reply sent back to Telegram; the reply text is stored and fed back
       as PREV on the next turn, closing the loop in code.

Zero data migration: it reads/writes the same data dir as the Grok Bot
deployment (~/.girlfriend-agent by default) and calls the same gf_turn.py.

Only the Python standard library is used, so it runs on the repo venv.
"""

import json
import os
import subprocess
import sys
import time
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get(
    "GIRLFRIEND_AGENT_DATA", os.path.expanduser("~/.girlfriend-agent")
)
GF_TURN = os.environ.get("GF_TURN_SCRIPT", os.path.join(HERE, "gf_turn.py"))
STATE_FILE = os.path.join(DATA_DIR, "telegram_gateway_state.json")
XAI_URL = "https://api.x.ai/v1/chat/completions"
XAI_MODEL = os.environ.get("XAI_MODEL", "").strip() or os.environ.get(
    "SOUL_LLM_MODEL", ""
).strip() or "grok-3-mini"
POLL_TIMEOUT = 30


def log(*args):
    print(time.strftime("[%Y-%m-%d %H:%M:%S]"), *args, flush=True)


def http_json(url, payload=None, headers=None, timeout=60):
    data = None
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def tg_api(token, method, **params):
    url = "https://api.telegram.org/bot%s/%s" % (token, method)
    return http_json(url, payload=params, timeout=POLL_TIMEOUT + 15)


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"offset": 0, "last_reply": "", "last_layer": "", "history": []}


def save_state(state):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def run_gf_turn(state, user_text):
    """Run the deterministic state step. Returns (context_text, active_layer).

    Feeds PREV:/MSG: on stdin exactly like the Grok Bot skill does, so the
    previous assistant reply is recorded and state is mutated in code,
    before any generation happens.
    """
    feed = ""
    if state.get("last_reply"):
        feed += "PREV: %s\nPREV_LAYER: %s\n" % (
            state["last_reply"].replace("\n", " "),
            state.get("last_layer") or "baseline",
        )
    feed += "MSG: %s\n" % user_text.replace("\n", " ")
    env = dict(os.environ)
    env.setdefault("GIRLFRIEND_LIGHTWEIGHT_MEMORY", "true")
    proc = subprocess.run(
        [sys.executable, GF_TURN, "--data-dir", DATA_DIR],
        input=feed,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    out = proc.stdout or ""
    if "GF_TURN_OK" not in out and "GF_TURN_FALLBACK" not in out:
        raise RuntimeError("gf_turn failed: %s %s" % (out[:300], (proc.stderr or "")[:300]))
    layer = state.get("last_layer") or "baseline"
    for line in out.splitlines():
        if "命中层" in line and ":" in line:
            layer = line.rsplit(":", 1)[-1].strip() or layer
        elif "命中层" in line and "：" in line:
            layer = line.rsplit("：", 1)[-1].strip() or layer
    return out, layer


def generate_reply(context_text, history, user_text, api_key):
    messages = [{"role": "system", "content": context_text}]
    for item in history[-10:]:
        messages.append(item)
    messages.append({"role": "user", "content": user_text})
    resp = http_json(
        XAI_URL,
        payload={"model": XAI_MODEL, "messages": messages, "temperature": 0.7},
        headers={"Authorization": "Bearer %s" % api_key},
        timeout=120,
    )
    return resp["choices"][0]["message"]["content"].strip()


def handle_message(token, api_key, state, chat_id, user_text):
    context_text, layer = run_gf_turn(state, user_text)
    reply = generate_reply(context_text, state.get("history", []), user_text, api_key)
    if not reply:
        reply = "嗯。"
    tg_api(token, "sendMessage", chat_id=chat_id, text=reply)
    history = state.get("history", [])
    history.append({"role": "user", "content": user_text})
    history.append({"role": "assistant", "content": reply})
    state["history"] = history[-20:]
    state["last_reply"] = reply
    state["last_layer"] = layer
    save_state(state)
    log("turn ok chat=%s layer=%s reply_len=%d" % (chat_id, layer, len(reply)))


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    api_key = os.environ.get("XAI_API_KEY", "").strip()
    missing = []
    if not token:
        missing.append("TELEGRAM_BOT_TOKEN")
    if not api_key:
        missing.append("XAI_API_KEY")
    if missing:
        print("REFUSING TO START — missing secrets: %s" % ", ".join(missing))
        print("Copy telegram_gateway.env.example to telegram_gateway.env, fill them in,")
        print("then:  set -a; . ./telegram_gateway.env; set +a;  python3 telegram_gateway.py")
        return 2
    owner = os.environ.get("TG_OWNER_CHAT_ID", "").strip()
    state = load_state()
    log("gateway up. data_dir=%s model=%s owner=%s" % (DATA_DIR, XAI_MODEL, owner or "(any)"))
    while True:
        try:
            resp = tg_api(
                token,
                "getUpdates",
                offset=state.get("offset", 0),
                timeout=POLL_TIMEOUT,
            )
            for upd in resp.get("result", []):
                state["offset"] = upd["update_id"] + 1
                save_state(state)
                msg = upd.get("message") or upd.get("edited_message") or {}
                chat_id = str((msg.get("chat") or {}).get("id", ""))
                text = (msg.get("text") or "").strip()
                if not chat_id or not text:
                    continue
                if owner and chat_id != owner:
                    log("ignored message from non-owner chat %s" % chat_id)
                    continue
                try:
                    handle_message(token, api_key, state, chat_id, text)
                except Exception as exc:  # keep polling; surface the failure
                    log("turn failed: %r" % (exc,))
                    try:
                        tg_api(token, "sendMessage", chat_id=chat_id,
                               text="（系统）这一轮管线出错了，错误已记录。")
                    except Exception:
                        pass
        except urllib.error.URLError as exc:
            log("poll network error: %r; retry in 5s" % (exc,))
            time.sleep(5)
        except Exception as exc:
            log("poll error: %r; retry in 5s" % (exc,))
            time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
