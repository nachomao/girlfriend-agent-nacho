import sqlite3
from contextlib import closing

import pytest

from src.core.config import Config
from src.core.graph_memory import GraphMemoryEngine
from src.core.memory import MemoryEngine
from src.core.soul import SoulEngine
from src.core.soul.types import DiaryEntry, SemanticFact
from test_gf_turn_recovery import card, turn_cli


@pytest.fixture
def recall(turn_cli, monkeypatch):
    data_dir, run = turn_cli
    monkeypatch.setenv("GIRLFRIEND_LIGHTWEIGHT_MEMORY", "true")
    config = Config(data_dir=str(data_dir))
    config.ensure_dirs()
    memory = MemoryEngine(config)
    soul = SoulEngine(config, memory_engine=memory)
    return soul, memory, run


def test_gf_turn_recalls_old_fact_by_short_chinese_query(recall):
    soul, memory, run = recall
    old = soul.store.store_semantic_fact("植物", "位置", "薄荷种在北窗", confidence=0.4)
    with closing(sqlite3.connect(soul.store.db_path)) as conn, conn:
        conn.execute("UPDATE semantic_facts SET last_seen_at = '2001-01-01' WHERE id = ?", (old.id,))
    for index in range(14):
        soul.store.store_semantic_fact("记录", f"日程{index}", f"周末行程{index}", confidence=0.99)

    distinct = "薄荷种在北窗，夜间挪到室内"
    soul.store.store_semantic_fact("植物", "位置", distinct, confidence=0.5)
    soul.store.store_semantic_fact("赠品", "标签", "薄荷种在北窗", confidence=0.45)
    memory.store_memory("薄荷种在北窗", "fact")
    memory.store_memory("植物.位置: 薄荷种在北窗", "fact")
    memory.store_memory("薄荷盆用陶盆", "fact")
    memory.store_memory("薄荷盆用陶盆", "fact")

    result = card(run("薄荷？"), 1)
    assert "- 植物.位置: 薄荷种在北窗\n" in result
    assert f"- 植物.位置: {distinct}\n" in result
    assert "- 赠品.标签: 薄荷种在北窗\n" in result
    assert result.count("- 植物.位置: 薄荷种在北窗\n") == 1
    assert "\n- 薄荷种在北窗\n" not in result
    assert result.count("\n- 薄荷盆用陶盆\n") == 1
    assert result.index("植物.位置: 薄荷种在北窗\n") < result.index("周末行程")


def test_correction_floor_uses_valid_facts_even_after_consolidation(recall):
    soul, _, run = recall
    old = soul.self_cognition.record_user_correction("旧误解", "不再有效的事实", key_name="饮食")
    current = soul.self_cognition.record_user_correction("新的旧误解", "只喝燕麦奶", key_name="饮食")
    # A fresh generic copy must not take the place of the pinned correction.
    soul.store.store_semantic_fact("user_preference", "饮食", "只喝燕麦奶", confidence=1.0)
    soul.store.consolidate_semantic_facts(
        [current["fact_id"]],
        SemanticFact(id="summary", subject="饮食杂记", key_name="概要", value_text="整理饮食", objectivity="belief"),
    )
    for index in range(10):
        soul.store.store_semantic_fact("设备", str(index), f"打印机配置{index}", confidence=1.0)

    result = card(run("打印机"), 1)
    assert result.count("user_preference.饮食: 只喝燕麦奶") == 1
    assert "[认知修正]" not in result
    assert "- user_preference.饮食: 不再有效的事实" not in result
    ids = [f["id"] for f in soul.get_context(query="打印机")["structured"]["recent_facts"]]
    assert current["fact_id"] in ids
    assert old["fact_id"] not in ids


def test_empty_and_no_reliable_match_keep_original_order(recall):
    soul, memory, run = recall
    for key, confidence in [("one", 0.8), ("two", 0.9), ("three", 0.7)]:
        soul.store.store_semantic_fact("目录", key, f"月历条目{key}", confidence=confidence)
    soul.store.add_diary_entry(DiaryEntry(id="older", summary="薄荷养护日记", created_at="2001-01-01"))
    soul.store.add_diary_entry(DiaryEntry(id="newer", summary="月历近日记", created_at="2002-01-01"))
    low = memory.store_memory("记录乙", "fact")
    high = memory.store_memory("记录甲", "fact")
    memory.reinforce_memory(high, 0.5)
    memory.reinforce_memory(low, 0.1)

    passive = soul.get_context()
    assert "_injected_memory_texts" not in passive
    for query in ("", "月球", "记得？"):
        output = soul.get_context(query=query)
        assert [f["key_name"] for f in output["structured"]["recent_facts"]] == ["two", "one", "three"]
        assert "月历近日记" in output["context_prompt"]
    output = card(run("月球"), 1)  # A one-character overlap with 月历 isn't a reliable hit.
    assert output.index("月历条目two") < output.index("月历条目one") < output.index("月历条目three")
    assert output.index("记录甲") < output.index("记录乙")
    assert "薄荷养护日记" in card(run("薄荷"), 2)
    assert run(feed="").stdout.startswith("=== GF_TURN_EMPTY ===")


def test_budget_packs_complete_entries_before_lower_priority_material(recall):
    soul, memory, run = recall
    soul.store.set_working_goal("核对合成目标", plan=["备选步骤" * 50] * 4)
    item = soul.store.create_work_item("合成工作正在进行")
    soul.store.start_work_item(item.id)
    soul.store.store_procedural_rule("收到确认", "先复述用户确认的内容")
    soul.self_cognition.record_user_correction("旧地址", "先按合成新地址核对", key_name="地址")
    soul.store.store_semantic_fact("植物", "养护", "薄荷每周换水", confidence=0.3)
    for index in range(10):
        soul.store.store_semantic_fact("大型条目", str(index), "参照资料" * 125, confidence=0.9)
    for index in range(4):
        soul.store.add_discovery(f"候选发现{index} " + "背景材料" * 123, "care_plan")
    soul.store.add_diary_entry(DiaryEntry(id="oversize", summary="日记资料" * 250))
    memory.store_memory("薄荷" * 1300 + "片段尾标", "fact")
    memory.store_memory("薄荷花盆春季更换", "fact")
    for index in range(10):
        memory.store_memory(f"片段{index} " + "背景文字" * 160, "fact")

    result = card(run("薄荷"), 1)
    start = result.index("## 灵魂自我认知与后台记忆")
    soul_prompt = result[start:].split("\n===", 1)[0].rstrip()
    assert len(soul_prompt) <= 1800
    for expected in ("核对合成目标", "合成工作正在进行", "先复述用户确认的内容", "先按合成新地址核对", "薄荷每周换水"):
        assert expected in soul_prompt
    assert "[truncated]" not in soul_prompt

    memory_prompt = result.split("=== 相关记忆（仅引用真实记录，禁止编造） ===\n", 1)[1].split("\n===", 1)[0]
    assert len(memory_prompt.strip()) <= 2500
    assert memory_prompt.startswith("- 薄荷花盆春季更换\n")
    assert "片段尾标" not in memory_prompt
    assert soul.store.list_pending_discoveries(unsurfaced_only=True)

    # Required lines survive even when the requested budget alone cannot hold them.
    tight = soul.get_context(query="薄荷", max_chars=30)["context_prompt"]
    assert "合成工作正在进行" in tight
    assert "先复述用户确认的内容" in tight
    assert "先按合成新地址核对" in tight
    assert "薄荷每周换水" not in tight


def test_gf_turn_keeps_distinct_graph_edges_without_repeating_an_edge(recall):
    soul, _, run = recall
    graph = GraphMemoryEngine(soul.config)
    graph.add_node("mint", "entity", "薄荷")
    graph.add_node("pot", "entity", "陶盆")
    graph.add_edge("mint", "pot", "related_to")
    graph.add_edge("pot", "mint", "about")
    graph.save_graph()

    result = card(run("薄荷"), 1)
    assert result.count("薄荷 --related_to--> 陶盆") == 1
    assert result.count("陶盆 --about--> 薄荷") == 1


def test_gf_turn_never_recalls_archived_episode_text(recall):
    soul, _, run = recall
    archive_text = "风琴档案唯一码 ZX1977"
    old_id = soul.store.add_episodic_record(
        archive_text, created_at="2001-01-01T00:00:00+00:00", open_loops=[archive_text],
    )
    soul.store.add_episodic_record("活跃候选", open_loops=["活跃事项"])
    soul.store.prune_oversized_tables(keep_episodes=1)
    assert soul.store.list_archived_episodic_records(record_id=old_id)[0]["summary"] == archive_text

    assert archive_text not in card(run("风琴"), 1)
    context = soul.get_context(query="风琴")
    assert context["structured"]["open_loops"] == ["活跃事项"]
    assert archive_text not in context["context_prompt"]
