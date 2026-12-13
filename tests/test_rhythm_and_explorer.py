"""自适应作息引擎（rhythm.py）与全球多语种自主漫游（explorer.py）单元测试。"""

from __future__ import annotations

import datetime as dt
import json
import threading
import urllib.request
from dataclasses import replace
from pathlib import Path

from agentbrain.acl import hash_token
from agentbrain.config import AppConfig, BrokerConfig, ImpulseConfig, MemoryConfig
from agentbrain.explorer import run_web_exploration, smart_multilingual_search
from agentbrain.impulse import ImpulseStore
from agentbrain.index import reindex
from agentbrain.proactive import ProactiveStore
from agentbrain.proactive_clock import ManualClock
from agentbrain.rhythm import (
    DailyRhythmSample,
    cluster_daily_schedules,
    compute_rhythm_profile,
    extract_dialogue_rhythm_cues,
)
from agentbrain.server import create_http_server


def _make_cfg(tmp_path: Path) -> AppConfig:
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / "lily"
    (profile_dir / "10_Working").mkdir(parents=True, exist_ok=True)
    (profile_dir / "20_LongTerm" / "Entities").mkdir(parents=True, exist_ok=True)
    (profile_dir / "30_Diary" / "Private").mkdir(parents=True, exist_ok=True)
    (profile_dir / "30_Diary" / "Public").mkdir(parents=True, exist_ok=True)
    soul = tmp_path / "SOUL.md"
    soul.write_text("# Lily\n你是 Lily。\n", encoding="utf-8")
    broker = BrokerConfig(
        vault_root=vault,
        soul_path=soul,
        port=18765,
        role="primary",
        index_dir=tmp_path / "rt" / "index",
        rev_dir=tmp_path / "rt" / "rev",
        state_dir=tmp_path / "rt" / "state",
        audit_dir=tmp_path / "rt" / "audit",
        log_dir=tmp_path / "rt" / "logs",
    )
    mem = MemoryConfig(
        profile="lily",
        diary_gate=False,
        clients={"hermes:lily": {"domain": "personal", "can_casual": True}},
        impulse=ImpulseConfig(
            ferment_enabled=False,
            explore_enabled=True,
            explore_daily_cap=2,
            explore_max_reads_per_run=2,
            explore_exa_daily_cap=1,
        ),
    )
    cfg = AppConfig(
        broker=broker,
        memory=mem,
        broker_config_path=tmp_path / "broker.yaml",
        memory_config_path=vault / "memory.yaml",
    )
    reindex(cfg)
    return cfg


def test_extract_dialogue_rhythm_cues() -> None:
    tz = dt.timezone(dt.timedelta(hours=8))
    morning = dt.datetime(2026, 12, 13, 10, 30, tzinfo=tz)
    cues = extract_dialogue_rhythm_cues("昨晚两点半才睡，今天刚起床", morning)
    kinds = {(c["day"].isoformat(), c["kind"]): c["hour"] for c in cues}
    assert kinds[("2026-12-12", "sleep")] == 26.5
    assert kinds[("2026-12-13", "wake")] == 10.5

    noon = dt.datetime(2026, 12, 13, 13, 15, tzinfo=tz)
    cues2 = extract_dialogue_rhythm_cues("刚吃完午饭，明天早八好困", noon)
    kinds2 = {(c["day"].isoformat(), c["kind"]): c["hour"] for c in cues2}
    assert kinds2[("2026-12-13", "lunch")] == 13.25
    assert kinds2[("2026-12-14", "plan_early")] == 7.5


def test_cluster_daily_schedules_merges_similar_days() -> None:
    samples = [
        DailyRhythmSample(dt.date(2026, 12, 1), 9.0, 12.2, 18.5, 23.5),
        DailyRhythmSample(dt.date(2026, 12, 2), 9.4, 12.5, 18.8, 23.8),
        DailyRhythmSample(dt.date(2026, 12, 3), 8.8, 12.0, 18.2, 23.2),
        DailyRhythmSample(dt.date(2026, 12, 6), 12.0, 14.5, 20.5, 26.5),
        DailyRhythmSample(dt.date(2026, 12, 7), 11.6, 14.2, 20.0, 26.0),
    ]
    clusters = cluster_daily_schedules(samples)
    assert len(clusters) == 2
    labels = {c["label"]: c["days"] for c in clusters}
    assert labels["regular"] == 3
    assert labels["late_owl"] == 2


def test_compute_rhythm_profile_and_http_endpoint(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    tz = dt.timezone(dt.timedelta(hours=8))
    now_local = dt.datetime(2026, 12, 13, 12, 30, tzinfo=tz)
    now_utc = now_local.astimezone(dt.timezone.utc)
    clock = ManualClock(now_utc)

    pstore = ProactiveStore.from_app_config(cfg, clock=clock)
    # 写入 4 天常规作息 + 昨晚熬夜到 2:30 的对话线索
    for d in (8, 9, 10, 11):
        pstore.ingest_event(
            client="hermes",
            session_id="s1",
            event_id=f"wake-{d}",
            event_kind="human_turn",
            occurred_at=dt.datetime(2026, 12, d, 9, 0, tzinfo=tz).astimezone(dt.timezone.utc),
            content="User: 早上好\nAssistant: 早安",
        )
        pstore.ingest_event(
            client="hermes",
            session_id="s1",
            event_id=f"sleep-{d}",
            event_kind="human_turn",
            occurred_at=dt.datetime(2026, 12, d, 23, 0, tzinfo=tz).astimezone(dt.timezone.utc),
            content="User: 准备睡了晚安\nAssistant: 晚安",
        )
    pstore.ingest_event(
        client="hermes",
        session_id="s1",
        event_id="late-12",
        event_kind="human_turn",
        occurred_at=dt.datetime(2026, 12, 13, 11, 20, tzinfo=tz).astimezone(dt.timezone.utc),
        content="User: 昨晚两点半才睡，今天刚醒\nAssistant: 慢慢缓",
    )

    prof = compute_rhythm_profile(cfg, now_utc=now_utc)
    assert prof["ok"] is True
    assert prof["sample_days"] >= 4
    assert any("起床" in s for s in prof["today_signals"])
    assert prof["anchors"]["wake"] >= 11.0

    # 验证 GET /v1/rhythm 端点
    tokens_path = tmp_path / "tokens.json"
    tokens_path.write_text(json.dumps({hash_token("tok"): "hermes:lily"}), encoding="utf-8")
    server = create_http_server(cfg, host="127.0.0.1", port=0, tokens_path=tokens_path)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/rhythm",
            headers={"Authorization": "Bearer tok"},
            method="GET",
        )
        with opener.open(req, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        assert body["ok"] is True and "slots_hhmm" in body and "suggested_quiet" in body
    finally:
        server.shutdown()
        server.server_close()


def test_smart_multilingual_search_escalation() -> None:
    calls: list[tuple[str, str]] = []

    def _mock_search_sufficient(engine: str, q: str, *, is_news: bool) -> list[dict]:
        calls.append((engine, q))
        return [
            {"url": f"https://example.org/a{i}", "title": f"Title {i}", "snippet": "A sufficiently detailed description of an interesting topic.", "content": ""}
            for i in range(3)
        ]

    items, meta = smart_multilingual_search(
        "有趣的独立游戏机制",
        ["interesting indie game mechanics"],
        is_news=False,
        creds={},
        seen_urls=set(),
        allow_exa=True,
        search_fn=_mock_search_sufficient,
    )
    assert len(items) == 3
    assert meta["escalated_language"] is False
    assert meta["used_exa"] is False
    assert len(calls) == 1

    # 第一语种结果不足 -> 跨语种补查 -> 仍不足 -> 升级 Exa
    calls.clear()

    def _mock_search_sparse(engine: str, q: str, *, is_news: bool) -> list[dict]:
        calls.append((engine, q))
        if engine == "exa":
            return [
                {"url": "https://blog.example.com/deep", "title": "Deep Essay", "snippet": "Deep content from exa search.", "content": "Full clean text from exa."}
            ]
        return [{"url": f"https://weak.example.com/{len(calls)}", "title": "Short", "snippet": "tiny", "content": ""}]

    items2, meta2 = smart_multilingual_search(
        "冷门建筑光影装置",
        ["obscure architectural light installation"],
        is_news=False,
        creds={},
        seen_urls=set(),
        allow_exa=True,
        search_fn=_mock_search_sparse,
    )
    assert meta2["escalated_language"] is True
    assert meta2["used_exa"] is True
    assert any(it["url"] == "https://blog.example.com/deep" for it in items2)


def test_run_web_exploration_no_links_and_dedupe(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    now_utc = dt.datetime(2026, 12, 13, 6, 0, tzinfo=dt.timezone.utc)
    store = ImpulseStore.from_app_config(cfg, clock=ManualClock(now_utc))

    def _mock_search(engine: str, q: str, *, is_news: bool) -> list[dict]:
        return [
            {
                "url": "https://news.example.com/weird-frog",
                "title": "Scientists discover glowing frog",
                "snippet": "A newly observed amphibian glows gently under moonlight in cloud forests.",
                "content": "",
                "engine": engine,
            },
            {
                "url": "https://news.example.com/boring-ad",
                "title": "Buy now",
                "snippet": "Sponsored marketing text with no real substance at all.",
                "content": "",
                "engine": engine,
            },
        ]

    def _mock_scrape(url: str) -> str:
        return f"Clean article body for {url}: scientists found a tiny translucent frog glowing under twilight."

    def _mock_llm(_cfg, sys_prompt: str, user_prompt: str) -> dict:
        if "规划器" in sys_prompt:
            return {
                "primary_query": "奇怪的发光青蛙 新发现",
                "fallback_queries": ["glowing frog discovery news"],
                "is_news": True,
            }
        if "boring-ad" in user_prompt or "Buy now" in user_prompt:
            return {"worth_sharing": False}
        return {
            "worth_sharing": True,
            "opener_mode": "shared_wonder",
            "title": "月光下会发光的小青蛙",
            "spark": "刚才刷全球新闻看到科学家发现一种月光下会微微发光的透明小青蛙 https://news.example.com/weird-frog 感觉像游戏里的生物。",
            "hook_angle": "随口分享这个画面感，不要甩链接",
            "avoid": "绝不附带网址",
            "new_interest": "生物荧光冷知识",
        }

    res = run_web_exploration(
        cfg,
        store=store,
        now_utc=now_utc,
        model_caller=_mock_llm,
        search_fn=_mock_search,
        scrape_fn=_mock_scrape,
    )
    assert res["ok"] is True
    assert res["added"] == 1

    # 验证卡片入池、为熟念头且绝不含任何 URL
    snap = store.snapshot(allow_casual=True, limit=10, now_utc=now_utc)
    ww = [p for p in snap["pending"] if p["topic_type"] == "world_watch"]
    assert len(ww) == 1
    assert ww[0]["is_fermented"] is True
    assert "http" not in ww[0]["spark"]
    assert "example.com" not in ww[0]["spark"]

    # 再次运行：同一 URL 已被 7 天去重，不会重复入池
    res2 = run_web_exploration(
        cfg,
        store=store,
        now_utc=now_utc + dt.timedelta(hours=1),
        model_caller=_mock_llm,
        search_fn=_mock_search,
        scrape_fn=_mock_scrape,
    )
    assert res2["added"] == 0

    # 第 3 次运行：达到每日上限 2 次，自动跳过
    res3 = run_web_exploration(
        cfg,
        store=store,
        now_utc=now_utc + dt.timedelta(hours=2),
        model_caller=_mock_llm,
        search_fn=_mock_search,
        scrape_fn=_mock_scrape,
    )
    assert res3["skipped_reason"] == "daily_cap_reached"
