"""P0 止血任务组 B 回归测试：P-1(dead 复活冷却与上限)、P-2(nightly_diary 消抢跑 + STATE 放行)、S-1(禁写 box.md)、P-3(提示词/校验对齐 + agy_rules 热加载)。"""

from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

import pytest

import agentbrain.agy_rules as agy_rules_mod
from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig, ProactiveConfig
from agentbrain.proactive import (
    DEAD_NIGHTLY_MAX_RESURRECTS,
    DEAD_NIGHTLY_RESURRECT_COOLDOWN_SECONDS,
    ProactiveStore,
)
from agentbrain.proactive_apply import BatchValidationError, validate_and_apply_batch
from agentbrain.proactive_clock import ManualClock
from agentbrain.proactive_worker import _strip_non_diary_ops
from agentbrain.prompt_lib import load_prompt
from agentbrain.section_audit import apply_audit


def _make_cfg(
    tmp_path: Path,
    *,
    proactive: ProactiveConfig | None = None,
) -> AppConfig:
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / "lily"
    for sub in (
        "10_Working",
        "10_Working/.state",
        "20_LongTerm/Facts",
        "20_LongTerm/Decisions",
        "20_LongTerm/Entities",
        "20_LongTerm/Projects",
        "20_LongTerm/MOC",
        "30_Diary/Public",
        "30_Diary/Private",
    ):
        (profile_dir / sub).mkdir(parents=True, exist_ok=True)
    soul = tmp_path / "SOUL.md"
    soul.write_text("---\nname: lily\n---\n# SOUL\nLily\n", encoding="utf-8")
    (profile_dir / "10_Working" / "HOT.md").write_text("# HOT\ninitial\n", encoding="utf-8")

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
        agy_rules_path=tmp_path / "GEMINI.md",
    )
    broker.ensure_runtime_dirs()
    return AppConfig(
        broker=broker,
        memory=MemoryConfig(
            profile="lily",
            clients={"hermes": {"domain": "work"}, "antigravity": {"domain": "personal"}},
            proactive=proactive or ProactiveConfig(enabled=True),
        ),
        broker_config_path=tmp_path / "broker.yaml",
        memory_config_path=profile_dir / "memory.yaml",
    )


def _seed_closed_nightly_window(
    store: ProactiveStore,
    clock: ManualClock,
    *,
    day: dt.date = dt.date(2026, 12, 5),
) -> None:
    store.ingest_event(
        client="hermes",
        session_id="s-night",
        event_id="ev-1",
        content="今天完成了夜间调度止血方案讨论。",
        occurred_at=dt.datetime(day.year, day.month, day.day, 4, 0, tzinfo=dt.timezone.utc),
    )
    # UTC 15:30 = UTC+8 23:30，已跨过 23:00 关窗点
    clock.set_utc(dt.datetime(day.year, day.month, day.day, 15, 30, tzinfo=dt.timezone.utc))
    store.tick()


def _fail_job_to_dead(store: ProactiveStore, clock: ManualClock, *, worker_prefix: str = "w") -> int:
    """将当前可认领任务反复失败直至进入 dead 状态，返回 job_id。"""
    job_id: int | None = None
    for idx in range(10):
        claimed = store.claim_job(f"{worker_prefix}-{idx}")
        assert claimed is not None
        job_id = claimed.job_id
        new_status = store.ack_job_failure(claimed.job_id, claimed.lease_token, error=f"boom #{idx}")
        if new_status == "dead":
            return job_id
        # 推进时钟越过退避时间
        clock.advance(seconds=600)
    raise AssertionError("任务未能进入 dead 状态")


# ---------------------------------------------------------------------------
# P-1: tick() 对 dead 夜间任务的冷却与复活上限
# ---------------------------------------------------------------------------


def test_p1_tick_dead_nightly_respects_cooldown_and_max_resurrects(tmp_path: Path) -> None:
    tz = dt.timezone(dt.timedelta(hours=8))
    clock = ManualClock(dt.datetime(2026, 12, 4, 2, 0, tzinfo=dt.timezone.utc), tz=tz)
    cfg = _make_cfg(
        tmp_path,
        proactive=ProactiveConfig(
            enabled=True,
            nightly_split_enabled=False,
            max_attempts=1,
        ),
    )
    store = ProactiveStore.from_app_config(cfg, clock=clock)
    _seed_closed_nightly_window(store, clock)

    assert DEAD_NIGHTLY_RESURRECT_COOLDOWN_SECONDS == 1800
    assert DEAD_NIGHTLY_MAX_RESURRECTS == 3

    # 第 1 次跑死
    job_id = _fail_job_to_dead(store, clock, worker_prefix="w0")

    # 冷却期内（前进 15 秒 / 10 分钟 / 29 分 59 秒）均不得复活
    for delta in (15, 600, 1184):
        clock.advance(seconds=delta)
        res = store.tick()
        assert res.windows_requeued_dead == 0
        with sqlite3.connect(cfg.proactive_db_path) as conn:
            row = conn.execute("SELECT status, resurrect_count FROM jobs WHERE id = ?", (job_id,)).fetchone()
        assert row == ("dead", 0)

    # 满 30 分钟后：第 1 次复活
    clock.advance(seconds=1)
    res1 = store.tick()
    assert res1.windows_requeued_dead == 1
    with sqlite3.connect(cfg.proactive_db_path) as conn:
        row = conn.execute("SELECT status, resurrect_count FROM jobs WHERE id = ?", (job_id,)).fetchone()
    assert row == ("pending", 1)

    # 再经历第 2、3 次死亡与冷却复活
    for expected_resurrect in (2, 3):
        assert _fail_job_to_dead(store, clock, worker_prefix=f"w{expected_resurrect}") == job_id
        # 冷却期内不复活
        clock.advance(seconds=1799)
        assert store.tick().windows_requeued_dead == 0
        # 满冷却期复活
        clock.advance(seconds=1)
        res = store.tick()
        assert res.windows_requeued_dead == 1
        with sqlite3.connect(cfg.proactive_db_path) as conn:
            row = conn.execute("SELECT status, resurrect_count FROM jobs WHERE id = ?", (job_id,)).fetchone()
        assert row == ("pending", expected_resurrect)

    # 第 4 次死亡后已达上限（resurrect_count == 3），即使过了很久也不再自动复活
    assert _fail_job_to_dead(store, clock, worker_prefix="w-final") == job_id
    clock.advance(seconds=86400)
    res_capped = store.tick()
    assert res_capped.windows_requeued_dead == 0
    assert res_capped.jobs_created == 0
    with sqlite3.connect(cfg.proactive_db_path) as conn:
        row = conn.execute("SELECT status, resurrect_count FROM jobs WHERE id = ?", (job_id,)).fetchone()
    assert row == ("dead", 3)


def test_p1_resurrect_count_migration_is_idempotent_on_legacy_db(tmp_path: Path) -> None:
    """模拟旧版 lily.db（jobs 表无 resurrect_count 列），确认 _ensure_migrations 幂等补列。"""
    tz = dt.timezone(dt.timedelta(hours=8))
    clock = ManualClock(dt.datetime(2026, 12, 4, 2, 0, tzinfo=dt.timezone.utc), tz=tz)
    cfg = _make_cfg(tmp_path)
    db_path = cfg.proactive_db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # 先建库，再重建一个不含 resurrect_count 的旧版 jobs 表
    store = ProactiveStore.from_app_config(cfg, clock=clock)
    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TABLE jobs")
        conn.execute(
            """
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                idempotency_key TEXT UNIQUE NOT NULL,
                job_type TEXT NOT NULL,
                status TEXT NOT NULL,
                client TEXT,
                session_id TEXT,
                batch_start INTEGER,
                batch_end INTEGER,
                window_id TEXT,
                revision INTEGER,
                since_event_id INTEGER,
                until_event_id INTEGER,
                event_count INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL,
                worker_id TEXT,
                lease_token TEXT,
                claimed_at_us INTEGER,
                lease_expires_at_us INTEGER,
                next_retry_at_us INTEGER,
                last_error TEXT,
                last_error_at_utc TEXT,
                outcome TEXT,
                result_summary_json TEXT,
                created_at_utc TEXT NOT NULL,
                created_at_us INTEGER NOT NULL,
                finished_at_us INTEGER
            )
            """
        )

    # 重新 init_db 应自动补齐 resurrect_count 且再次调用幂等
    store.init_db()
    store.init_db()
    with sqlite3.connect(db_path) as conn:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    assert "resurrect_count" in cols


# ---------------------------------------------------------------------------
# P-2: nightly_diary 消除抢跑 + _strip_non_diary_ops 放行 STATE
# ---------------------------------------------------------------------------


def test_p2_nightly_diary_waits_for_nightly_work_terminal_state_succeeded(tmp_path: Path) -> None:
    tz = dt.timezone(dt.timedelta(hours=8))
    clock = ManualClock(dt.datetime(2026, 12, 4, 2, 0, tzinfo=dt.timezone.utc), tz=tz)
    cfg = _make_cfg(
        tmp_path,
        proactive=ProactiveConfig(
            enabled=True,
            nightly_split_enabled=True,
            nightly_split_threshold_chars=10,
            max_attempts=3,
        ),
    )
    store = ProactiveStore.from_app_config(cfg, clock=clock)
    _seed_closed_nightly_window(store, clock)

    # 1. 首次认领必然拿到 nightly_work，且其处于 running 时不能抢跑认领 nightly_diary
    work_job = store.claim_job("w-work-1")
    assert work_job is not None
    assert work_job.job_type == "nightly_work"
    assert store.claim_job("w-diary-early-1") is None

    # 2. nightly_work 失败进入 retry_wait 时，nightly_diary 依然不能被认领
    status_after_fail = store.ack_job_failure(work_job.job_id, work_job.lease_token, error="transient 502")
    assert status_after_fail == "retry_wait"
    assert store.peek_next_claimable_job() is None
    assert store.claim_job("w-diary-early-2") is None

    # 3. 推进时间让 nightly_work 重试并成功
    clock.advance(seconds=120)
    work_retry = store.claim_job("w-work-2")
    assert work_retry is not None
    assert work_retry.job_type == "nightly_work"
    store.ack_job_success(work_retry.job_id, work_retry.lease_token, outcome="no_change")

    # 4. nightly_work 进入 succeeded 后，nightly_diary 放行可被认领
    diary_job = store.claim_job("w-diary-ok")
    assert diary_job is not None
    assert diary_job.job_type == "nightly_diary"


def test_p2_nightly_diary_unblocked_when_nightly_work_becomes_dead(tmp_path: Path) -> None:
    tz = dt.timezone(dt.timedelta(hours=8))
    clock = ManualClock(dt.datetime(2026, 12, 4, 2, 0, tzinfo=dt.timezone.utc), tz=tz)
    cfg = _make_cfg(
        tmp_path,
        proactive=ProactiveConfig(
            enabled=True,
            nightly_split_enabled=True,
            nightly_split_threshold_chars=10,
            max_attempts=1,
        ),
    )
    store = ProactiveStore.from_app_config(cfg, clock=clock)
    _seed_closed_nightly_window(store, clock)

    work_job = store.claim_job("w-work-dead")
    assert work_job is not None and work_job.job_type == "nightly_work"
    assert store.ack_job_failure(work_job.job_id, work_job.lease_token, error="fatal") == "dead"

    # nightly_work 已进入终态 dead，nightly_diary 不再被无限卡死
    diary_job = store.claim_job("w-diary-after-dead")
    assert diary_job is not None
    assert diary_job.job_type == "nightly_diary"


def test_p2_strip_non_diary_ops_keeps_diary_and_state_strips_others() -> None:
    raw = {
        "outcome": "operations",
        "operations": [
            {
                "op_type": "diary_append",
                "ledger": "private",
                "kind": "daily",
                "content": "今晚有点困但还是把复盘写完了。",
                "source_refs": ["e-1"],
            },
            {
                "op_type": "longterm_upsert",
                "note_type": "state",
                "title": "现在",
                "section_key": "状态.现在",
                "content": "夜里在窗边整理小盒子。",
                "source_refs": ["e-1"],
            },
            {
                "op_type": "longterm_upsert",
                "note_type": "fact",
                "title": "不该出现的事实",
                "content": "应被剥离。",
                "source_refs": ["e-1"],
            },
            {
                "op_type": "longterm_upsert",
                "note_type": "decision",
                "title": "不该出现的决策",
                "content": "应被剥离。",
                "source_refs": ["e-1"],
            },
            {
                "op_type": "hot_update",
                "content": "# HOT\n应被剥离",
                "source_refs": ["e-1"],
            },
        ],
    }

    cleaned, removed = _strip_non_diary_ops(raw)
    assert removed == 3
    assert cleaned["outcome"] == "operations"
    kept_ops = cleaned["operations"]
    assert len(kept_ops) == 2
    assert kept_ops[0]["op_type"] == "diary_append"
    assert kept_ops[1]["op_type"] == "longterm_upsert"
    assert kept_ops[1]["note_type"] == "state"


# ---------------------------------------------------------------------------
# S-1 联动: proactive_apply 拒绝 longterm_upsert 直接写 BOX.md
# ---------------------------------------------------------------------------


def test_s1_proactive_apply_blocks_longterm_upsert_to_box_md(tmp_path: Path) -> None:
    tz = dt.timezone(dt.timedelta(hours=8))
    clock = ManualClock(dt.datetime(2026, 12, 5, 10, 0, tzinfo=dt.timezone.utc), tz=tz)
    cfg = _make_cfg(tmp_path)
    store = ProactiveStore.from_app_config(cfg, clock=clock)

    # 即使 BOX.md 已存在于 Entities 目录，longterm_upsert 也绝不允许直接覆写
    box_file = cfg.profile_dir / "20_LongTerm" / "Entities" / "BOX.md"
    original_box = "# BOX\n\n## 收件\n\n## 发件\n\n## 保险柜\n- 秘密\n"
    box_file.write_text(original_box, encoding="utf-8")

    for i in range(1, 6):
        store.ingest_event(client="hermes", session_id="s-box", event_id=f"bx-{i}", content=f"msg {i}")
    job = store.claim_job("w-box")
    assert job is not None
    events = store.get_job_events(job.job_id)

    with pytest.raises(BatchValidationError):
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
                        "note_type": "entity",
                        "title": "BOX",
                        "content": "试图覆写 BOX.md",
                        "source_refs": ["bx-1"],
                    }
                ],
            },
            clock=clock,
        )

    assert box_file.read_text(encoding="utf-8") == original_box


# ---------------------------------------------------------------------------
# P-3: section_audit 校验非法英文 section_key + agy_rules 动态加载 + 提示词口径对齐
# ---------------------------------------------------------------------------


def test_p3_section_audit_rejects_english_section_key_and_falls_back(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    rel = "20_LongTerm/Facts/FACT-01-工作.md"
    fact_file = cfg.profile_dir / rel
    fact_file.write_text(
        "---\n"
        "type: fact\n"
        "title: 工作\n"
        "updated: '2026-12-05'\n"
        "status: active\n"
        "---\n\n"
        "# 工作\n\n"
        "<!-- agentbrain:managed:start -->\n"
        "### 记忆同步约定\n"
        "<!-- section_key: 记忆系统.同步 -->\n\n"
        "每次改完记忆库都要同步索引。\n\n"
        "### 记忆索引同步\n\n"
        "改动后同步索引。\n"
        "<!-- agentbrain:managed:end -->\n",
        encoding="utf-8",
    )

    # 非法英文 section_key 应被拒绝并安全回退保留 keep_sec 原有 section_key
    summaries = apply_audit(
        cfg,
        {
            rel: [
                {
                    "keep": "记忆同步约定",
                    "retire": ["记忆索引同步"],
                    "merged_content": "每次改动长期笔记后统一触发索引同步。",
                    "section_key": "memory.sync",
                }
            ]
        },
        today_str="2026-12-06",
    )
    assert len(summaries) == 1
    text = fact_file.read_text(encoding="utf-8")
    assert "<!-- section_key: 记忆系统.同步 -->" in text
    assert "memory.sync" not in text

    # 合法受控中文大类应允许更新
    fact_file.write_text(
        "---\n"
        "type: fact\n"
        "title: 工作\n"
        "---\n\n"
        "# 工作\n\n"
        "<!-- agentbrain:managed:start -->\n"
        "### 记忆同步约定\n"
        "<!-- section_key: 记忆系统.同步 -->\n\n"
        "每次改完记忆库都要同步索引。\n\n"
        "### 记忆索引同步\n\n"
        "改动后同步索引。\n"
        "<!-- agentbrain:managed:end -->\n",
        encoding="utf-8",
    )
    apply_audit(
        cfg,
        {
            rel: [
                {
                    "keep": "记忆同步约定",
                    "retire": ["记忆索引同步"],
                    "merged_content": "每次改动长期笔记后统一触发索引同步。",
                    "section_key": "工具.索引同步",
                }
            ]
        },
        today_str="2026-12-06",
    )
    text2 = fact_file.read_text(encoding="utf-8")
    assert "<!-- section_key: 工具.索引同步 -->" in text2


def test_p3_agy_rules_loads_tool_rules_dynamically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not hasattr(agy_rules_mod, "TOOL_RULES")

    cfg = _make_cfg(tmp_path)
    version = {"n": 1}

    def fake_load_prompt(name: str) -> str:
        assert name == "agy_tool_rules"
        return f"DYNAMIC-TOOL-RULES-V{version['n']}"

    monkeypatch.setattr(agy_rules_mod, "load_prompt", fake_load_prompt)

    out1 = agy_rules_mod.build_agy_rules(cfg)
    assert "DYNAMIC-TOOL-RULES-V1" in out1

    version["n"] = 2
    out2 = agy_rules_mod.build_agy_rules(cfg)
    assert "DYNAMIC-TOOL-RULES-V2" in out2
    assert "DYNAMIC-TOOL-RULES-V1" not in out2


def test_p3_prompt_assets_alignment(tmp_path: Path) -> None:
    sa_text = load_prompt("section_audit")
    assert "英文点分键" not in sa_text
    for root in ("记忆系统", "通道", "自主行动", "人格", "工具", "桌面", "工作", "日常"):
        assert root in sa_text

    sys_text = load_prompt("review_system")
    assert "LAPTOP-SJD5R344" not in sys_text
    assert "设备.远程" not in sys_text
    assert "`STATE.md`、`BOX.md`、`_Overview.md`、`COGNITION.md`" in sys_text
    lily_sys_text = load_prompt("review_system", config=_make_cfg(tmp_path))
    assert "`Lily.md`" in lily_sys_text and "`STATE.md`" in lily_sys_text and "`BOX.md`" in lily_sys_text
    for slot in ("状态.现在", "状态.这几天", "状态.空间", "状态.想添", "状态.念头"):
        assert slot in sys_text

    rep_text = load_prompt("review_repair")
    assert "fact / decision / entity / state / moc" in rep_text
    assert "wander" in rep_text
    assert "空窗口" in rep_text
