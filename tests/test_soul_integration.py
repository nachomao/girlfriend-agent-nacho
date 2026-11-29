"""Integration tests for FastAPI /soul/* routes, ChatService soul injection,
MCP soul tools, and xAI Grok Bot CLI (`grokbot/gf_soul_cli.py`)."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from src.core.config import Config, get_config, reset_config
from src.engine_server import app, lifespan


@pytest_asyncio.fixture
async def client(temp_data_dir):
    reset_config()
    get_config(data_dir=temp_data_dir)
    async with lifespan(app):
        transport = ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    reset_config()


class TestSoulAPIIntegration:
    @pytest.mark.asyncio
    async def test_full_soul_api_lifecycle_and_chat_injection(self, client):
        # 1. Record a user correction
        resp = await client.post(
            "/soul/correction",
            json={
                "previous_assumption": "以为用户喜欢吃辣",
                "corrected_truth": "用户不吃辣，偏爱清淡粤菜",
                "key_name": "diet",
            },
        )
        assert resp.status_code == 200
        corr = resp.json()
        assert corr["ok"] is True

        # 2. Prepare introspection (Mode A Grok Bot step 1)
        prep_resp = await client.get("/soul/introspect/prepare")
        assert prep_resp.status_code == 200
        prep = prep_resp.json()
        assert prep["ready"] is True
        assert corr["episode_id"] in prep["evidence_ids"]

        # 3. Commit self-model revision (Mode A Grok Bot step 2)
        rev_resp = await client.post(
            "/soul/self-model/revise",
            json={
                "summary": "记住你饮食偏好的温柔伴侣",
                "strategy": "聊美食时优先提粤菜和清淡菜品",
                "next_question": "周末想吃早茶还是煲仔饭？",
                "corrections": [{
                    "previous_belief": "以为用户喜欢吃辣",
                    "corrected_understanding": "用户不吃辣，偏爱清淡粤菜",
                    "reason": "用户亲自纠错",
                }],
                "evidence_ids": prep["evidence_ids"],
            },
        )
        assert rev_resp.status_code == 200
        assert rev_resp.json()["ok"] is True

        # 4. Enqueue autonomous work item + commit a background discovery
        wq_resp = await client.post(
            "/soul/work-queue",
            json={"title": "找一家安静的粤菜馆", "description": "适合周末放松", "priority": 3},
        )
        assert wq_resp.status_code == 200

        commit_resp = await client.post(
            "/soul/planner/commit",
            json={
                "action": "care_plan",
                "reason": "记着对方爱吃粤菜",
                "discovery": "突然想到一家口碑不错的广式早茶店，周末要不要聊聊想吃什么点心？",
            },
        )
        assert commit_resp.status_code == 200

        # 5. Chat injects self-model, belief correction, AND surfaces the pending discovery!
        chat_resp = await client.post(
            "/chat",
            json={"user_message": "好饿啊晚上吃什么", "level": 2, "interaction_type": "daily_chat"},
        )
        assert chat_resp.status_code == 200
        prompt = chat_resp.json()["persona_prompt"]
        assert "粤菜" in prompt
        assert "广式早茶" in prompt

        # 6. Immediately after chat, planner presence guard pauses autonomous step
        step_resp = await client.post("/soul/planner/step", json={"ignore_presence": False})
        assert step_resp.status_code == 200
        assert step_resp.json()["executed"] is False
        assert step_resp.json()["planner_source"] == "presence-guard"

        # 7. Sleep, Diary, Revisions, SQS, Status
        sleep_resp = await client.post("/soul/sleep", json={"min_age_hours": 0.0})
        assert sleep_resp.status_code == 200
        assert sleep_resp.json()["ok"] is True

        score_resp = await client.get("/soul/score")
        assert score_resp.status_code == 200
        assert len(score_resp.json()["metrics"]) == 8

        status_resp = await client.get("/status")
        assert status_resp.status_code == 200
        assert "soul" in status_resp.json()


class TestMCPAndGrokBotCLI:
    @pytest.mark.asyncio
    async def test_mcp_exposes_soul_tools(self, temp_data_dir, monkeypatch):
        monkeypatch.setenv("GIRLFRIEND_AGENT_DATA", temp_data_dir)
        reset_config()
        import src.mcp_server as mcp_mod

        mcp_mod._engines = None
        tools = await mcp_mod.list_tools()
        names = {t.name for t in tools}
        for expected in [
            "chat_girlfriend",
            "soul_context_girlfriend",
            "soul_status_girlfriend",
            "soul_planner_step_girlfriend",
            "soul_planner_prepare_girlfriend",
            "soul_planner_commit_girlfriend",
            "soul_introspect_girlfriend",
            "soul_revise_self_model_girlfriend",
            "soul_record_correction_girlfriend",
            "soul_sleep_girlfriend",
            "soul_work_queue_girlfriend",
            "soul_score_girlfriend",
            "soul_diary_girlfriend",
        ]:
            assert expected in names

        out = await mcp_mod.call_tool("soul_status_girlfriend", {})
        data = json.loads(out[0].text)
        assert "self_model" in data
        assert "sqs" in data
        mcp_mod._engines = None
        reset_config()

    def test_grokbot_cli_end_to_end(self, temp_data_dir):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cli = os.path.join(repo_root, "grokbot", "gf_soul_cli.py")
        env = dict(os.environ)
        env["GIRLFRIEND_LIGHTWEIGHT_MEMORY"] = "true"

        def run_cli(*args: str) -> dict:
            proc = subprocess.run(
                [sys.executable, cli, "--data-dir", temp_data_dir, *args],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            return json.loads(proc.stdout)

        # 1. init
        init_out = run_cli("init", "--template", "gentle", "--nickname", "阿明")
        assert init_out["ok"] is True
        assert init_out["nickname"] == "阿明"

        # 2. remember + correct
        rem = run_cli("remember", "周末想去爬山", "--type", "event", "--open-loop", "周六提醒看天气预报")
        assert rem["ok"] is True

        corr = run_cli("correct", "--old", "以为不喜欢户外", "--new", "其实很喜欢轻松的徒步爬山")
        assert corr["ok"] is True

        # 3. reflect prepare -> commit (Grok Bot Routine Mode A)
        prep = run_cli("reflect", "prepare")
        assert prep["ready"] is True

        commit_payload = json.dumps(
            {
                "summary": "陪阿明记录生活与情绪的温柔伴侣",
                "strategy": "记住阿明喜欢轻松徒步，周末前自然提醒天气",
                "next_question": "这周六打算去哪条路线呀？",
                "corrections": [
                    {
                        "previous_belief": "以为不喜欢户外",
                        "corrected_understanding": "喜欢轻松的徒步爬山",
                        "reason": "用户明确指正",
                    }
                ],
                "evidence_ids": prep["evidence_ids"],
            },
            ensure_ascii=False,
        )
        rev = run_cli("reflect", "commit", "--json-input", commit_payload)
        assert rev["ok"] is True

        # 4. planner prepare -> commit (Grok Bot Routine Mode A)
        p_prep = run_cli("planner", "prepare", "--ignore-presence")
        assert p_prep["ready"] is True

        p_comm = run_cli(
            "planner",
            "commit",
            "--action",
            "care_plan",
            "--reason",
            "提醒周末徒步看天气",
            "--discovery",
            "对了，周末徒步前记得看下山区天气和带双舒服的鞋呀～",
        )
        assert p_comm["ok"] is True

        # 5. chat returns hydrated girlfriend + soul context with correction + discovery
        chat_out = run_cli("chat", "下班了好累", "--level", "2", "--type", "emotion_companion", "--json")
        assert "徒步" in chat_out["persona_prompt"]
        assert "山区天气" in chat_out["persona_prompt"]

        # 6. sleep + score
        slp = run_cli("sleep", "--min-age-hours", "0")
        assert slp["ok"] is True
        sc = run_cli("score")
        assert len(sc["metrics"]) == 8
