"""日常轨迹暗渠（LifeLog）与日常页归档豁免专项回归测试：
1. 句级 diff：只抽取被真正删改的句子，未动过的句子不重复落盘；
2. 日记包含率去重：已在公账/私账日记里提过的旧日常跳过不入 LifeLog，只有日记漏记的才入；
3. 状态.现在（瞬时态）与工作页（FACT-01-工作）绝不进 LifeLog；
4. LifeLog 自动进入 diary_entries / diary_fts（ledger='lifelog'），支持 search_diary 召回并受 diary.gate 门控；
5. plan_section_archive 豁免 FACT-02-日常 / FACT-03-创意，只归档工作类小节。
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from agentbrain.archive import plan_section_archive
from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig, ProactiveConfig
from agentbrain.diary import append_diary
from agentbrain.index import reindex, touch_sections_access
from agentbrain.lifelog import (
    bigram_containment,
    capture_daily_lifelog,
    extract_removed_sentences,
    lifelog_month_file,
)
from agentbrain.proactive import ProactiveStore
from agentbrain.proactive_apply import validate_and_apply_batch
from agentbrain.proactive_clock import ManualClock
from agentbrain.retrieve import search_diary


def _make_cfg(tmp_path: Path, *, diary_gate: bool = False) -> AppConfig:
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / "lily"
    for sub in (
        "10_Working",
        "20_LongTerm/Facts",
        "20_LongTerm/Decisions",
        "20_LongTerm/Entities",
        "20_LongTerm/Projects",
        "30_Diary/Public",
        "30_Diary/Private",
    ):
        (profile_dir / sub).mkdir(parents=True, exist_ok=True)
    soul = tmp_path / "SOUL.md"
    soul.write_text("# SOUL\n你是 Lily。\n", encoding="utf-8")
    (profile_dir / "10_Working" / "HOT.md").write_text("# HOT\n热记忆。\n", encoding="utf-8")
    rt = tmp_path / "runtime"
    broker = BrokerConfig(
        vault_root=vault,
        soul_path=soul,
        port=18799,
        role="primary",
        index_dir=rt / "index",
        rev_dir=rt / "rev",
        state_dir=rt / "state",
        audit_dir=rt / "audit",
        log_dir=rt / "log",
    )
    broker.ensure_runtime_dirs()
    return AppConfig(
        broker=broker,
        memory=MemoryConfig(
            profile="lily",
            diary_gate=diary_gate,
            diary_layout="flat",
            clients={"hermes:lily": {"domain": "personal", "can_casual": True}},
            proactive=ProactiveConfig(enabled=True, section_archive_after_days=14),
        ),
        broker_config_path=tmp_path / "broker.yaml",
        memory_config_path=profile_dir / "memory.yaml",
    )


def test_sentence_diff_and_diary_containment_filter(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    # 1) 句级 diff 只抓被删改的句子，未改动的保留句不入候选
    old = "窗台左边白花盆里养着一盆薄荷。桌上那只黄铜小陀螺转起来特别稳。墙上挂着一幅旧星图。"
    new = "窗台左边白花盆里养着一盆薄荷。墙上挂着一幅旧星图。新买了一盏暖黄色的复古台灯。"
    removed = extract_removed_sentences(old, new)
    assert removed == ["桌上那只黄铜小陀螺转起来特别稳"]

    # 2) 写一条包含「黄铜小陀螺」的私账日记，验证包含率去重会过滤掉它
    append_diary(
        cfg,
        ledger="private",
        content="今晚在书桌前把玩那只黄铜小陀螺，转起来特别稳，看着就让人静下来。",
        now=dt.datetime(2026, 12, 11, 22, 30, 0),
    )
    reindex(cfg)
    assert bigram_containment("桌上那只黄铜小陀螺转起来特别稳", "今晚在书桌前把玩那只黄铜小陀螺，转起来特别稳") >= 0.45

    saved_covered = capture_daily_lifelog(
        cfg,
        rel_path="20_LongTerm/Entities/STATE.md",
        section_key="状态.空间",
        title="我的空间",
        old_section_body=old,
        new_section_body=new,
        event_date="2026-12-12",
    )
    assert saved_covered == []

    # 3) 日记里完全没提过的旧日常 -> 必须沉入 LifeLog 且可被 search_diary 搜到
    old2 = "想要一件过膝的灰蓝长风衣，口袋真能装东西。窗边想给星星留个座。"
    new2 = "窗边想给星星留个座。新添一条想要一只玻璃镇纸。"
    saved_uncovered = capture_daily_lifelog(
        cfg,
        rel_path="20_LongTerm/Entities/STATE.md",
        section_key="状态.想添",
        title="想添",
        old_section_body=old2,
        new_section_body=new2,
        event_date="2026-12-12",
    )
    assert len(saved_uncovered) == 1
    assert "灰蓝长风衣" in saved_uncovered[0]
    ll_file = lifelog_month_file(cfg, "2026-12-12")
    assert ll_file.is_file()
    assert "(状态.想添)" in ll_file.read_text(encoding="utf-8")

    # 再次捕获同一句应幂等去重
    saved_dup = capture_daily_lifelog(
        cfg,
        rel_path="20_LongTerm/Entities/STATE.md",
        section_key="状态.想添",
        title="想添",
        old_section_body=old2,
        new_section_body=new2,
        event_date="2026-12-12",
    )
    assert saved_dup == []

    # 情景记忆检索能自然捞出 LifeLog
    res_all = search_diary(cfg, "灰蓝长风衣", ledger="all", min_score=0.1, can_casual=True)
    assert any(h["ledger"] == "lifelog" and "灰蓝长风衣" in h["content"] for h in res_all["hits"])

    # diary.gate 开启且非 casual 时屏蔽 lifelog
    cfg_gated = _make_cfg(tmp_path, diary_gate=True)
    res_blocked = search_diary(cfg_gated, "灰蓝长风衣", ledger="all", min_score=0.1, can_casual=False)
    assert not any(h["ledger"] == "lifelog" for h in res_blocked["hits"])


def test_proactive_apply_captures_state_and_daily_but_skips_now_and_work(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    clock = ManualClock(dt.datetime(2026, 12, 12, 2, 0, tzinfo=dt.timezone.utc), tz=dt.timezone(dt.timedelta(hours=8)))
    store = ProactiveStore.from_app_config(cfg, clock=clock)

    (cfg.profile_dir / "20_LongTerm" / "Entities" / "STATE.md").write_text(
        "---\ntype: state\ntitle: STATE\nproactive_owned: true\n---\n\n# STATE\n\n"
        "<!-- agentbrain:managed:start -->\n"
        "### 现在\n<!-- section_key: 状态.现在 -->\n昨晚十点半在听复古收音机。\n\n"
        "### 念头\n<!-- section_key: 状态.念头 -->\n一直想把老胶片底片重新扫描一遍留作纪念。\n"
        "<!-- agentbrain:managed:end -->\n",
        encoding="utf-8",
    )
    (cfg.profile_dir / "20_LongTerm" / "Facts" / "FACT-01-工作.md").write_text(
        "---\ntype: fact\ntitle: 工作\nproactive_owned: true\n---\n\n# 工作\n\n"
        "<!-- agentbrain:managed:start -->\n"
        "### 构建工具\n<!-- section_key: 工作.构建 -->\n旧版使用 webpack 打包前端。\n"
        "<!-- agentbrain:managed:end -->\n",
        encoding="utf-8",
    )
    (cfg.profile_dir / "20_LongTerm" / "Facts" / "FACT-02-日常.md").write_text(
        "---\ntype: fact\ntitle: 日常\nproactive_owned: true\n---\n\n# 日常\n\n"
        "<!-- agentbrain:managed:start -->\n"
        "### 桌面车库模型收藏\n<!-- section_key: 日常.他的收藏 -->\n"
        "他说过忙完继续拍给我看，至今还没看完。\n"
        "<!-- agentbrain:managed:end -->\n",
        encoding="utf-8",
    )

    for i in range(1, 6):
        store.ingest_event(client="hermes", session_id="s-ll", event_id=f"e-{i}", content=f"turn {i}")
    job = store.claim_job("w-ll")
    assert job is not None
    events = store.get_job_events(job.job_id)

    validate_and_apply_batch(
        cfg,
        store,
        job,
        events,
        {
            "outcome": "operations",
            "operations": [
                {
                    "op_type": "longterm_upsert",
                    "note_type": "state",
                    "title": "现在",
                    "section_key": "状态.现在",
                    "content": "周六早上刚起床喝了杯温水。",
                    "source_refs": ["e-1"],
                },
                {
                    "op_type": "longterm_upsert",
                    "note_type": "state",
                    "title": "念头",
                    "section_key": "状态.念头",
                    "content": "最近在琢磨周末去哪家旧书店逛逛。",
                    "source_refs": ["e-2"],
                },
                {
                    "op_type": "longterm_upsert",
                    "note_type": "fact",
                    "merge_into": "工作",
                    "title": "构建工具",
                    "section_key": "工作.构建",
                    "content": "新版已迁至 vite，旧版 webpack 因冷启动过慢弃用。",
                    "source_refs": ["e-3"],
                },
                {
                    "op_type": "longterm_upsert",
                    "note_type": "fact",
                    "merge_into": "日常",
                    "title": "桌面车库模型收藏",
                    "section_key": "日常.他的收藏",
                    "content": "六层亚克力 24 格全貌今天上午已经拍给我看完了。",
                    "source_refs": ["e-4"],
                },
            ],
        },
        clock=clock,
    )

    ll_file = lifelog_month_file(cfg, "2026-12-12")
    assert ll_file.is_file()
    ll_text = ll_file.read_text(encoding="utf-8")
    # 状态.念头 进 LifeLog
    assert "老胶片底片重新扫描" in ll_text
    # 状态.现在、FACT-01-工作、以及 FACT-02-日常的事实更新（旧承诺已兑现）绝不进 LifeLog
    assert "复古收音机" not in ll_text
    assert "webpack" not in ll_text
    assert "至今还没看完" not in ll_text


def test_section_archive_exempts_daily_and_creative_facts(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    for fname, title, sk1, sk2 in (
        ("FACT-01-工作.md", "工作", "工作.旧工具", "工作.新工具"),
        ("FACT-02-日常.md", "日常", "日常.旧喜好", "日常.新喜好"),
        ("FACT-03-创意.md", "创意", "创意.旧点子", "创意.新点子"),
    ):
        (cfg.profile_dir / "20_LongTerm" / "Facts" / fname).write_text(
            f"---\ntype: fact\ntitle: {title}\n---\n\n# {title}\n\n"
            f"<!-- agentbrain:managed:start -->\n"
            f"### 第一节\n<!-- section_key: {sk1} -->\n第一段内容。\n\n"
            f"### 第二节\n<!-- section_key: {sk2} -->\n第二段内容。\n"
            f"<!-- agentbrain:managed:end -->\n",
            encoding="utf-8",
        )
    reindex(cfg)

    # 将三页的小节时间模拟为 30 天前
    now_us = int(dt.datetime(2026, 12, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp() * 1_000_000)
    old_us = now_us - 30 * 86_400 * 1_000_000
    from agentbrain.index import connect_db

    with connect_db(cfg.broker.db_path, immediate=True) as conn:
        conn.execute(
            "UPDATE sections SET first_seen_us = ?, last_ref_us = ?, last_update_us = ?",
            (old_us, old_us, old_us),
        )
        conn.commit()

    cands = plan_section_archive(cfg, now_us=now_us, days=14)
    cand_paths = {c.note_path for c in cands}
    assert "20_LongTerm/Facts/FACT-01-工作.md" in cand_paths
    assert "20_LongTerm/Facts/FACT-02-日常.md" not in cand_paths
    assert "20_LongTerm/Facts/FACT-03-创意.md" not in cand_paths
