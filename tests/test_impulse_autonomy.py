"""自主行动念头池（Impulse Pool）、后台多源策展、多样性调度与反馈闭环测试。"""

from __future__ import annotations

import datetime as dt
import json
import urllib.request
from pathlib import Path

from agentbrain.acl import hash_token
from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig
from agentbrain.impulse import ImpulseStore, curate_impulses
from agentbrain.index import reindex
from agentbrain.proactive import ProactiveStore
from agentbrain.proactive_clock import ManualClock
from agentbrain.server import BrokerService, create_http_server


def _build_env(tmp_path: Path, *, diary_gate: bool = False) -> tuple[AppConfig, Path]:
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / "lily"
    (profile_dir / "10_Working").mkdir(parents=True, exist_ok=True)
    (profile_dir / "20_LongTerm" / "Entities").mkdir(parents=True, exist_ok=True)
    (profile_dir / "20_LongTerm" / "Facts").mkdir(parents=True, exist_ok=True)
    (profile_dir / "30_Diary" / "Private").mkdir(parents=True, exist_ok=True)
    (profile_dir / "30_Diary" / "Public").mkdir(parents=True, exist_ok=True)

    # STATE.md 含持续线索
    (profile_dir / "20_LongTerm" / "Entities" / "STATE.md").write_text(
        "---\ntype: state\ntitle: STATE\n---\n\n# STATE\n\n"
        "### 念头\n<!-- section_key: 状态.念头 -->\n"
        "一直想把老照片和车模摆件的光影拍一组对比图。\n"
        "> 已废止（2026-11-01）：早就翻篇的旧念头\n\n"
        "### 想添\n<!-- section_key: 状态.想添 -->\n"
        "想添一只小巧的暖光台灯放在书桌角落。\n",
        encoding="utf-8",
    )

    # BOX.md 含未读收件 + 保险柜（保险柜绝不能泄漏进念头池）
    (profile_dir / "20_LongTerm" / "Entities" / "BOX.md").write_text(
        "---\ntype: entity\ntitle: BOX\n---\n\n# BOX\n\n"
        "### 收件\n- [ ] 2026-12-07 — 记得看看那张老唱片封面\n\n"
        "### 发件\n\n"
        "### 保险柜\n- 绝密保险柜口令XYZ999\n",
        encoding="utf-8",
    )

    # 长期事实（用于后台 FTS 联想）
    (profile_dir / "20_LongTerm" / "Facts" / "FACT-02-日常.md").write_text(
        "---\ntype: fact\ntitle: 日常\nsummary: 车模收藏与日常习惯\n---\n\n# 日常\n\n"
        "### 车模收藏\n<!-- section_key: 日常.车模 -->\n他喜欢法拉利和保时捷 1:64 车模摆件，常在台灯下看漆面质感。\n",
        encoding="utf-8",
    )

    # 12 天前的旧私账（应进入 memory_echo）
    old_day = "2026-11-26"
    (profile_dir / "30_Diary" / "Private" / f"{old_day}.md").write_text(
        f"# {old_day}\n\n"
        "- [21:15:00] (hermes) [wander] 突然想起他书架上那台银色车模在晚霞里反光的样子，一直没问过它是哪一年收的。\n"
        "- [22:00:00] (hermes) 触发器插件预算 ticker NO_REPLY 调试日志不应进入念头池。\n",
        encoding="utf-8",
    )

    # 近期 1 天前私账（应进入 daily_detail）
    recent_day = "2026-12-07"
    (profile_dir / "30_Diary" / "Private" / f"{recent_day}.md").write_text(
        f"# {recent_day}\n\n"
        "- [14:20:00] (hermes) 午后泡了一杯热乌龙，窗外风声很轻。\n",
        encoding="utf-8",
    )

    soul_file = tmp_path / "SOUL.md"
    soul_file.write_text("# Lily\n你是 Lily。\n", encoding="utf-8")
    broker = BrokerConfig(
        vault_root=vault,
        soul_path=soul_file,
        port=18765,
        role="primary",
        index_dir=tmp_path / "runtime" / "index",
        rev_dir=tmp_path / "runtime" / "rev",
        state_dir=tmp_path / "runtime" / "state",
        audit_dir=tmp_path / "runtime" / "audit",
        log_dir=tmp_path / "runtime" / "logs",
    )
    mem = MemoryConfig(
        profile="lily",
        diary_gate=diary_gate,
        diary_layout="flat",
        clients={
            "hermes:lily": {
                "domain": "personal",
                "can_casual": True,
            },
        },
    )
    cfg = AppConfig(
        broker=broker,
        memory=mem,
        broker_config_path=tmp_path / "broker.yaml",
        memory_config_path=vault / "memory.yaml",
    )
    reindex(cfg)
    return cfg, tmp_path / "runtime"


def test_curate_multi_source_and_box_isolation(tmp_path: Path) -> None:
    cfg, _ = _build_env(tmp_path)
    now_utc = dt.datetime(2026, 12, 8, 6, 0, tzinfo=dt.timezone.utc)
    clock = ManualClock(now_utc)

    # 写入跨端事件（一条工作、一条生活）
    pstore = ProactiveStore.from_app_config(cfg, clock=clock)
    pstore.ingest_event(
        client="antigravity",
        session_id="sess-agy-1",
        event_id="ev-work-1",
        event_kind="human_turn",
        occurred_at=now_utc - dt.timedelta(hours=2),
        content="User: 帮我把 pytest 报错和 server.py 的接口修一下\nAssistant: 好的",
    )
    pstore.ingest_event(
        client="antigravity",
        session_id="sess-agy-2",
        event_id="ev-life-1",
        event_kind="human_turn",
        occurred_at=now_utc - dt.timedelta(hours=1),
        content="User: 刚才散步看到路边银杏叶落了一地，心情挺舒坦的\nAssistant: 真好",
    )

    istore = ImpulseStore.from_app_config(cfg, clock=clock)
    res = curate_impulses(cfg, istore, now_utc=now_utc, can_casual=True)
    assert res["ok"] is True
    by = res["added_by_type"]
    assert by["ongoing_thread"] >= 1
    assert by["memory_echo"] >= 1
    assert by["cross_channel"] >= 1
    assert by["box_inbox"] == 1
    assert by["daily_detail"] >= 1

    snap = istore.snapshot(allow_casual=True, limit=20, now_utc=now_utc)
    all_text = json.dumps(snap, ensure_ascii=False)
    # 保险柜绝不泄漏、元词噪音不入池、已废止 STATE 不入池
    assert "绝密保险柜口令XYZ999" not in all_text
    assert "ticker" not in all_text
    assert "早就翻篇的旧念头" not in all_text

    # memory_echo 应当带上后台 FTS5 联想背景（命中车模事实）
    echoes = [p for p in snap["pending"] if p["topic_type"] == "memory_echo"]
    assert echoes and echoes[0]["background_count"] >= 1

    # 7 天指纹去重：再跑一次策展不应重复入池
    res2 = curate_impulses(cfg, istore, now_utc=now_utc, can_casual=True)
    assert res2["added_total"] == 0


def test_diversity_cooldown_and_feedback_weights(tmp_path: Path) -> None:
    cfg, _ = _build_env(tmp_path)
    now_utc = dt.datetime(2026, 12, 8, 6, 0, tzinfo=dt.timezone.utc)
    clock = ManualClock(now_utc)
    istore = ImpulseStore.from_app_config(cfg, clock=clock)

    id_d1 = istore.enqueue_impulse(
        topic_type="daily_detail",
        title="日常一：午后热乌龙",
        grounding="diary:private:2026-12-07:1",
        context_bundle={"summary": "午后热乌龙"},
        salience=0.80,
        now_utc=now_utc,
    )
    id_d2 = istore.enqueue_impulse(
        topic_type="daily_detail",
        title="日常二：窗台白石子",
        grounding="diary:private:2026-12-07:2",
        context_bundle={"summary": "窗台白石子"},
        salience=0.79,
        now_utc=now_utc,
    )
    id_e1 = istore.enqueue_impulse(
        topic_type="memory_echo",
        title="旧事回响：银色车模",
        grounding="diary:private:2026-11-26:1",
        context_bundle={"summary": "12天前想起车模"},
        salience=0.75,
        now_utc=now_utc,
    )
    assert id_d1 and id_d2 and id_e1

    # 第 1 次：日常一 salience 最高（0.80）胜出
    first = istore.pick_next(channel="onebot:1", claim=True, now_utc=now_utc)
    assert first is not None and first["id"] == id_d1

    # 第 2 次：即使日常二 salience 0.79 > 旧事回响 0.75，机械多样性冷却（×0.20）强制切到 memory_echo
    second = istore.pick_next(channel="onebot:1", claim=True, now_utc=now_utc + dt.timedelta(minutes=5))
    assert second is not None and second["topic_type"] == "memory_echo"
    assert second["score_breakdown"]["diversity_penalty"] == 1.15

    # 反馈闭环：replied_deep 提权，重复调用同一 impulse_id 幂等不刷权，ignored 降权，silent 不惩罚
    fb1 = istore.record_feedback(impulse_id=id_e1, outcome="replied_deep", now_utc=now_utc)
    assert fb1["ok"] is True and fb1["new_weight"] > 1.0
    fb1_dup = istore.record_feedback(impulse_id=id_e1, outcome="replied_deep", now_utc=now_utc)
    assert fb1_dup["duplicate"] is True and fb1_dup["new_weight"] == fb1["new_weight"]
    fb2 = istore.record_feedback(impulse_id=id_d1, outcome="ignored", now_utc=now_utc)
    assert fb2["ok"] is True and fb2["new_weight"] < 1.0
    before_silent = fb1["new_weight"]
    fb3 = istore.record_feedback(impulse_id=id_e1, outcome="silent", now_utc=now_utc)
    assert fb3["new_weight"] == before_silent


def test_diary_gate_blocks_private_impulses_for_non_casual(tmp_path: Path) -> None:
    cfg, _ = _build_env(tmp_path, diary_gate=True)
    now_utc = dt.datetime(2026, 12, 8, 6, 0, tzinfo=dt.timezone.utc)
    istore = ImpulseStore.from_app_config(cfg, clock=ManualClock(now_utc))
    istore.enqueue_impulse(
        topic_type="daily_detail",
        title="私密日记条目",
        grounding="diary:private:2026-12-07:99",
        context_bundle={"summary": "私密内容"},
        salience=0.9,
        requires_casual=True,
        now_utc=now_utc,
    )
    istore.enqueue_impulse(
        topic_type="cross_channel",
        title="公开跨端动态",
        grounding="event:agy:1",
        context_bundle={"summary": "公开动态"},
        salience=0.6,
        requires_casual=False,
        now_utc=now_utc,
    )

    picked = istore.pick_next(channel="work", allow_casual=False, claim=False, now_utc=now_utc)
    assert picked is not None
    assert picked["topic_type"] == "cross_channel"


def test_http_impulse_endpoints_and_focus_guard(tmp_path: Path) -> None:
    cfg, _ = _build_env(tmp_path)
    tokens_path = tmp_path / "tokens.json"
    tokens_path.write_text(
        json.dumps({hash_token("tok-casual"): "hermes:lily"}),
        encoding="utf-8",
    )
    server = create_http_server(cfg, host="127.0.0.1", port=0, tokens_path=tokens_path)
    port = server.server_address[1]
    import threading
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        def _req(method: str, path: str, body: dict | None = None) -> dict:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=data,
                headers={"Authorization": "Bearer tok-casual", "Content-Type": "application/json"},
                method=method,
            )
            with opener.open(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        # 1) 手动添加一条持续线索
        th = _req("POST", "/v1/impulse/thread", {"title": "整理胶片样张", "summary": "周末想挑几张扫出来的胶片"})
        assert th["ok"] is True

        # 2) 触发后台策展
        cur = _req("POST", "/v1/impulse/curate", {})
        assert cur["ok"] is True and cur["pending_count"] >= 2

        # 3) 查看池子
        pool = _req("GET", "/v1/impulse/pool?limit=10")
        assert pool["ok"] is True and pool["pending_count"] >= 2

        # 4) 挑选卡片并联动 focus_guard
        nxt = _req("POST", "/v1/impulse/next", {
            "channel": "onebot:2196303472",
            "claim": True,
            "recent_user_text": "帮我修一下 pytest 报错和 server.py 接口",
        })
        assert nxt["ok"] is True
        assert nxt["focus_guard"]["reason"] == "focused_work"
        assert nxt["user_state"] == "post_work"
        assert nxt["impulse"] is not None

        # 5) 回传实际发出的正文（反重复镜子）
        sent_res = _req("POST", "/v1/impulse/sent", {
            "impulse_id": nxt["impulse"]["id"],
            "sent_text": "刚忙完是不是脑子都发烫了，先喘口气别盯屏幕了。",
        })
        assert sent_res["ok"] is True

        # 6) 写回反馈（双维权重 + replied_deep 反哺共同线索）
        fb = _req("POST", "/v1/impulse/feedback", {
            "impulse_id": nxt["impulse"]["id"],
            "outcome": "replied_deep",
            "note": "聊了五轮",
            "thread_seed": {"title": "模拟经营数值曲线", "summary": "刚才聊到中后期经济膨胀怎么压住"},
        })
        assert fb["ok"] is True and fb["new_weight"] > 1.0 and fb["new_opener_weight"] > 1.0
        assert fb.get("seeded_thread", {}).get("source") == "conversation"

        # 7) 再拉池子快照，验证反重复镜子和双维权重透出
        pool2 = _req("GET", "/v1/impulse/pool?limit=10")
        assert pool2["recent_sent_texts"]
        assert "脑子都发烫了" in pool2["recent_sent_texts"][0]
        assert pool2["opener_weights"]
    finally:
        server.shutdown()
        server.server_close()


def test_schema_migration_from_legacy_db(tmp_path: Path) -> None:
    """旧库缺少 opener_mode 等新列时，ImpulseStore 应幂等迁移且旧卡片可兜底调度。"""
    import sqlite3

    db_path = tmp_path / "legacy_impulse.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE impulse_pool (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            topic_type TEXT NOT NULL,
            title TEXT NOT NULL,
            grounding TEXT NOT NULL,
            context_bundle_json TEXT NOT NULL,
            salience REAL NOT NULL DEFAULT 0.6,
            trigger_hint TEXT NOT NULL DEFAULT 'any',
            dedupe_hash TEXT NOT NULL,
            requires_casual INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at_us INTEGER NOT NULL,
            expires_at_us INTEGER NOT NULL,
            dispatched_at_us INTEGER,
            dispatched_channel TEXT,
            feedback_at_us INTEGER,
            feedback_note TEXT
        );
        CREATE TABLE ongoing_threads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            summary TEXT NOT NULL,
            stage TEXT NOT NULL DEFAULT 'active',
            source TEXT NOT NULL DEFAULT 'state',
            mention_count INTEGER NOT NULL DEFAULT 0,
            last_mentioned_us INTEGER NOT NULL DEFAULT 0,
            created_at_us INTEGER NOT NULL,
            updated_at_us INTEGER NOT NULL
        );
        CREATE TABLE topic_feedback (
            topic_type TEXT PRIMARY KEY,
            weight REAL NOT NULL DEFAULT 1.0,
            positive_count INTEGER NOT NULL DEFAULT 0,
            neutral_count INTEGER NOT NULL DEFAULT 0,
            negative_count INTEGER NOT NULL DEFAULT 0,
            last_dispatched_us INTEGER NOT NULL DEFAULT 0,
            last_feedback_us INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    now_utc = dt.datetime(2026, 12, 12, 6, 0, tzinfo=dt.timezone.utc)
    now_us = int(now_utc.timestamp() * 1_000_000)
    conn.execute(
        "INSERT INTO impulse_pool (topic_type, title, grounding, context_bundle_json, salience, "
        "trigger_hint, dedupe_hash, requires_casual, status, created_at_us, expires_at_us) "
        "VALUES ('daily_detail', '旧卡标题', 'diary:old:1', '{\"summary\":\"旧卡摘要\"}', 0.8, "
        "'any', 'oldhash1', 0, 'pending', ?, ?)",
        (now_us, now_us + 86400 * 1_000_000),
    )
    conn.commit()
    conn.close()

    store = ImpulseStore(db_path, clock=ManualClock(now_utc))
    picked = store.pick_next(channel="onebot:1", claim=True, now_utc=now_utc)
    assert picked is not None
    assert picked["opener_mode"] == "micro_moment"
    assert picked["opener_category"] == "B_daily"
    assert picked["length_hint"]


def test_opener_mode_dual_cooldown_and_state_adaptation(tmp_path: Path) -> None:
    """验证 13 种 opener_mode 的双维冷却与 post_work / 深夜状态适配。"""
    from agentbrain.impulse import OPENER_MODES

    assert len(OPENER_MODES) == 14
    cfg, _ = _build_env(tmp_path)
    # 本地时间 14:00（UTC 06:00 +8）
    day_utc = dt.datetime(2026, 12, 12, 6, 0, tzinfo=dt.timezone.utc)
    store = ImpulseStore.from_app_config(cfg, clock=ManualClock(day_utc))

    # 放入两张不同 topic_type，一个是深沉随想，一个是轻戳
    id_deep = store.enqueue_impulse(
        topic_type="memory_echo",
        title="旧事随想",
        grounding="g:deep",
        context_bundle={"summary": "一段深沉随想"},
        salience=0.85,
        opener_mode="quiet_musing",
        now_utc=day_utc,
    )
    id_poke = store.enqueue_impulse(
        topic_type="freeform",
        title="轻松吐槽",
        grounding="g:poke",
        context_bundle={"summary": "轻松戳一下"},
        salience=0.72,
        opener_mode="playful_poke",
        now_utc=day_utc,
    )
    assert id_deep and id_poke

    # post_work 状态强压 quiet_musing，抬高 playful_poke
    picked_pw = store.pick_next(channel="onebot:1", user_state="post_work", claim=False, now_utc=day_utc)
    assert picked_pw is not None and picked_pw["id"] == id_poke

    # 实际认领 playful_poke 后，再放入一张同 mode 与一张不同大类（C_relational）
    store.pick_next(channel="onebot:1", user_state="post_work", claim=True, now_utc=day_utc)
    store.enqueue_impulse(
        topic_type="daily_detail",
        title="再来一个轻戳",
        grounding="g:poke2",
        context_bundle={"summary": "轻戳2"},
        salience=0.85,
        opener_mode="playful_poke",
        now_utc=day_utc,
    )
    id_check = store.enqueue_impulse(
        topic_type="light_care",
        title="轻关心一下",
        grounding="g:care",
        context_bundle={"summary": "轻关心"},
        salience=0.75,
        opener_mode="gentle_check",
        now_utc=day_utc,
    )
    picked_next = store.pick_next(channel="onebot:1", user_state="idle", claim=True, now_utc=day_utc + dt.timedelta(minutes=5))
    assert picked_next is not None and picked_next["id"] == id_check
    assert picked_next["score_breakdown"]["opener_diversity"] == 1.15


def test_freeform_slots_and_background_fermentation(tmp_path: Path) -> None:
    """验证无锚点自由槽位、后台 LLM 发酵、ADR-63 第三人称拦截、fail-open 与日配额截断。"""
    from dataclasses import replace
    from agentbrain.config import ImpulseConfig
    from agentbrain.impulse_ferment import ferment_pending_impulses, validate_fermented_payload

    cfg, _ = _build_env(tmp_path)
    cfg = replace(
        cfg,
        memory=replace(
            cfg.memory,
            impulse=ImpulseConfig(ferment_enabled=True, ferment_max_per_cycle=2, ferment_daily_cap=2),
        ),
    )
    now_utc = dt.datetime(2026, 12, 12, 6, 0, tzinfo=dt.timezone.utc)
    store = ImpulseStore.from_app_config(cfg, clock=ManualClock(now_utc))

    # 1) 策展应自动补入 2 张 freeform 自由位（不传 ferment 以单独测发酵）
    res = curate_impulses(cfg, store, now_utc=now_utc, can_casual=True, ferment=False)
    assert res["added_by_type"]["freeform"] == 2

    # 2) 校验 ADR-63 拦截第三人称「她」和元噪音
    assert validate_fermented_payload(
        {"opener_mode": "half_hook", "spark": "她刚才突然想到一件事想跟你说"},
        fallback_mode="half_hook",
        topic_type="freeform",
    ) is None
    assert validate_fermented_payload(
        {"opener_mode": "half_hook", "spark": "触发器提醒我发一条消息"},
        fallback_mode="half_hook",
        topic_type="freeform",
    ) is None

    # 3) Mock 正常发酵 + 日配额截断
    calls: list[str] = []

    def _mock_ok(_cfg, _sys, user_prompt: str) -> dict:
        calls.append(user_prompt)
        return {
            "opener_mode": "quick_choice",
            "energy_level": "light",
            "spark": "刚突然冒出个傻问题，想问问你如果今天多出两小时会干嘛。",
            "hook_angle": "直接二选一抛出去，别自己替对方答完",
            "avoid": "不要写小作文",
        }

    fres1 = ferment_pending_impulses(cfg, store, now_utc=now_utc, model_caller=_mock_ok)
    assert fres1["fermented"] == 2
    assert len(calls) == 2

    snap = store.snapshot(allow_casual=True, limit=20, now_utc=now_utc)
    fermented_cards = [p for p in snap["pending"] if p["is_fermented"]]
    assert len(fermented_cards) == 2
    assert fermented_cards[0]["spark"].startswith("刚突然冒出")

    # 达到日配额上限（2）后不再调用模型
    fres2 = ferment_pending_impulses(cfg, store, now_utc=now_utc, model_caller=_mock_ok)
    assert fres2["fermented"] == 0 and fres2["skipped_reason"] == "daily_cap_reached"
    assert len(calls) == 2

    # 4) Fail-open：模型抛错不崩溃
    cfg_more = replace(
        cfg,
        memory=replace(
            cfg.memory,
            impulse=ImpulseConfig(ferment_enabled=True, ferment_max_per_cycle=2, ferment_daily_cap=10),
        ),
    )

    def _mock_boom(_cfg, _sys, _usr):
        raise RuntimeError("simulated network timeout")

    fres3 = ferment_pending_impulses(cfg_more, store, now_utc=now_utc, model_caller=_mock_boom)
    assert fres3["ok"] is True and fres3["fermented"] == 0 and fres3["failed"] >= 1


def test_light_care_remembered_and_meal_slot_scoring(tmp_path: Path) -> None:
    """验证日常关心（具体惦记 + 时段生活关心）策展与错时段抑制。"""
    cfg, _ = _build_env(tmp_path)
    # 本地 12:15（UTC 04:15 +8）
    lunch_utc = dt.datetime(2026, 12, 13, 4, 15, tzinfo=dt.timezone.utc)
    clock = ManualClock(lunch_utc)

    pstore = ProactiveStore.from_app_config(cfg, clock=clock)
    pstore.ingest_event(
        client="antigravity",
        session_id="sess-care-1",
        event_id="ev-care-1",
        event_kind="human_turn",
        occurred_at=lunch_utc - dt.timedelta(hours=18),
        content="User: 昨晚熬夜写稿，今天左腿还有点发酸\nAssistant: 早点歇着",
    )

    store = ImpulseStore.from_app_config(cfg, clock=clock)
    res = curate_impulses(cfg, store, now_utc=lunch_utc, can_casual=True, ferment=False)
    assert res["added_by_type"]["light_care"] == 2

    snap = store.snapshot(allow_casual=True, limit=20, now_utc=lunch_utc)
    care_cards = [p for p in snap["pending"] if p["topic_type"] == "light_care"]
    assert len(care_cards) == 2
    assert all(c["opener_mode"] == "warm_care" for c in care_cards)
    hints = {c["trigger_hint"] for c in care_cards}
    assert "lunch" in hints and "any" in hints

    # 验证 lunch 卡片在午饭点加权，在晚上 21:00 被强抑制
    lunch_only = ImpulseStore(tmp_path / "meal_only.db", clock=clock)
    lunch_only.enqueue_impulse(
        topic_type="light_care",
        title="日常关心：午饭与歇口气",
        grounding="care:2026-12-13:lunch",
        context_bundle={"summary": "问午饭"},
        salience=0.70,
        trigger_hint="lunch",
        opener_mode="warm_care",
        ttl_hours=24.0,
        now_utc=lunch_utc,
    )
    at_lunch = lunch_only.pick_next(claim=False, min_score=0.01, now_utc=lunch_utc)
    at_night = lunch_only.pick_next(
        claim=False,
        min_score=0.01,
        now_utc=dt.datetime(2026, 12, 13, 13, 0, tzinfo=dt.timezone.utc),  # 本地 21:00
    )
    assert at_lunch is not None and at_night is not None
    assert at_lunch["score"] > at_night["score"] * 3.0
