"""P1 工程组 1 单元测试：检索重做（R-2~R-6, S-2）+ 双轨情景记忆引擎（H-5）。"""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import replace
from pathlib import Path

import pytest

from agentbrain.config import AppConfig, RetrievalConfig
from agentbrain.diary import append_diary, parse_diary_file_entries
from agentbrain.focus_guard import should_recall_diary
from agentbrain.index import connect_db, reindex, reindex_diary_only
from agentbrain.parse import parse_note, sanitize_for_index
from agentbrain.retrieve import (
    _clean_summary_text,
    _make_excerpt,
    recall_trigger,
    search_diary,
    search_notes,
)
from agentbrain.segment import segment_query, segment_text


def _write_note(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. R-2：HTML 注释与正文 `> 已废止` 行剥离
# ---------------------------------------------------------------------------


def test_r2_strip_html_comments_and_deprecated_quotes_preserves_section_key(
    isolated_env: AppConfig,
) -> None:
    note_path = isolated_env.profile_dir / "20_LongTerm" / "Facts" / "净化测试.md"
    raw = (
        "---\n"
        "type: fact\n"
        "created: 2026-12-01\n"
        "category: stable_profile\n"
        "---\n"
        "# 净化测试\n"
        "<!-- agentbrain:managed:start -->\n"
        "### 核心约定\n"
        "<!-- section_key: core_rule -->\n"
        "> 已废止：旧版同步策略幽灵词X99不再使用\n"
        "新版同步策略采用增量哈希校验。\n"
        "<!-- agentbrain:managed:end -->\n"
    )
    _write_note(note_path, raw)

    parsed = parse_note(note_path, raw)
    # section_key 提取不能被破坏
    assert any(sec.key == "core_rule" for sec in parsed.sections)
    # 送入 chunks 的文本已净化，不含注释与 `> 已废止` 行
    joined_chunks = "\n".join(parsed.chunks)
    assert "agentbrain:managed" not in joined_chunks
    assert "section_key:" not in joined_chunks
    assert "幽灵词X99" not in joined_chunks
    assert "增量哈希校验" in joined_chunks
    # 原始磁盘文件保持不动
    assert "幽灵词X99" in note_path.read_text(encoding="utf-8")

    reindex(isolated_env)
    # 搜废止行独有词应 0 命中
    res_ghost = search_notes(isolated_env, "幽灵词X99")
    assert res_ghost["hits"] == []

    # 搜有效正文应命中且 excerpt/summary 均无 HTML 注释与已废止行
    res_valid = search_notes(isolated_env, "增量哈希校验")
    assert len(res_valid["hits"]) == 1
    hit = res_valid["hits"][0]
    assert "<!--" not in hit["excerpt"]
    assert "已废止" not in hit["excerpt"]
    assert "<!--" not in hit["summary"]

    # 直接测辅助函数
    dirty = "<!-- agentbrain:managed:start -->\n<!-- section_key: k1 -->\n> 已废止：旧内容\n真正有用的正文句子。"
    assert "<!--" not in _make_excerpt(dirty)
    assert "已废止" not in _make_excerpt(dirty)
    assert "真正有用的正文句子" in _make_excerpt(dirty)
    assert "<!--" not in _clean_summary_text(dirty)
    assert "已废止" not in _clean_summary_text(dirty)
    assert "<!--" not in sanitize_for_index(dirty)


# ---------------------------------------------------------------------------
# 2. R-3：复合标识符分词 + 过滤单字符 ASCII + 保留中英混排孤立单汉字
# ---------------------------------------------------------------------------


def test_r3_compound_identifiers_single_ascii_filter_and_cjk_single_char() -> None:
    toks_adr = segment_text("检查 ADR-03 和 FACT-01 以及 memory_write 与 PROJ-09")
    assert "adr-03" in toks_adr
    assert "fact-01" in toks_adr
    assert "memory_write" in toks_adr
    assert "proj-09" in toks_adr
    assert "03" not in toks_adr
    assert "01" not in toks_adr
    assert "09" not in toks_adr

    # 单字符 ASCII 应被过滤
    toks_noise = segment_text("a 1 i x hello 2026")
    assert "a" not in toks_noise
    assert "1" not in toks_noise
    assert "i" not in toks_noise
    assert "x" not in toks_noise
    assert "hello" in toks_noise
    assert "2026" in toks_noise

    # 中英混排中的孤立单汉字应保留
    toks_c = segment_text("C盘空间不足，第2版发布")
    assert "盘" in toks_c
    assert "第" in toks_c
    assert "版" in toks_c
    assert "c" not in toks_c
    assert "2" not in toks_c


def test_r3_single_cjk_search_no_longer_dead_code(isolated_env: AppConfig) -> None:
    d = isolated_env.profile_dir / "20_LongTerm" / "Facts"
    _write_note(
        d / "磁盘清理.md",
        "---\ntype: fact\ncreated: 2026-12-01\ncategory: stable_profile\n---\n# 磁盘清理\nC盘空间快满了需要清理。\n",
    )
    for i in range(5):
        _write_note(
            d / f"其他说明{i}.md",
            f"---\ntype: fact\ncreated: 2026-12-01\ncategory: stable_profile\n---\n# 其他说明{i}\n普通日常记录第{i}条。\n",
        )
    reindex(isolated_env)

    # C盘 -> token ["盘"]，不再被 if not evidence_tokens 提前丢弃
    res = search_notes(isolated_env, "C盘")
    assert len(res["hits"]) == 1
    assert res["hits"][0]["title"] == "磁盘清理"


# ---------------------------------------------------------------------------
# 3. R-4 + R-5：长查询保护、trigger 废止降权与不霸榜、过期乘性降权、fts_weak 封顶
# ---------------------------------------------------------------------------


def test_r4_long_query_protection_caps_tokens_and_recalls_target(isolated_env: AppConfig) -> None:
    d = isolated_env.profile_dir / "20_LongTerm" / "Decisions"
    _write_note(
        d / "ADR-47.md",
        "---\ntype: decision\ncreated: 2026-12-01\ncategory: stable_profile\n---\n# ADR-47 废止判定\n废止惩罚只认 frontmatter 的 superseded_by 字段。\n",
    )
    for i in range(6):
        _write_note(
            d / f"长文干扰{i}.md",
            f"---\ntype: fact\ncreated: 2026-12-01\ncategory: stable_profile\n---\n# 长文干扰{i}\n"
            + ("今天讨论了很多日常杂项与会议纪要安排，没有任何具体结论。" * 5)
            + "\n",
        )
    reindex(isolated_env)

    long_query = (
        "今天讨论了很多日常杂项与会议纪要安排，大家聊了天气咖啡午餐通勤计划项目排期以及很多零碎想法，"
        "中间还穿插了各种随口提到的名词与背景故事，但最后我想确认的是 ADR-47 关于 superseded_by 的具体规则。"
    )
    _, _, ev_toks = segment_query(long_query)
    assert len(ev_toks) > 28

    res = search_notes(isolated_env, long_query)
    assert res["hits"]
    assert res["hits"][0]["title"] == "ADR-47"


def test_r5_trigger_superseded_expired_demotion_and_no_monopoly(isolated_env: AppConfig) -> None:
    d = isolated_env.profile_dir / "20_LongTerm" / "Decisions"
    # 4 条普通 trigger 笔记共享触发词 "同步器"
    for i in range(4):
        _write_note(
            d / f"触发规则{i}.md",
            f"---\ntype: decision\ncreated: 2026-12-01\ncategory: stable_profile\nkeys: [\"同步器\"]\norder: {10 + i * 10}\n---\n# 触发规则{i}\n同步器通用约定 {i}。\n",
        )
    # 1 条已废止的 trigger 笔记
    _write_note(
        d / "已废止触发.md",
        "---\ntype: decision\ncreated: 2026-11-01\nsuperseded_by: \"[[触发规则0]]\"\ncategory: stable_profile\nkeys: [\"同步器\"]\norder: 1\n---\n# 已废止触发\n旧版同步器规则。\n",
    )
    # 1 条已过期的 trigger 笔记
    _write_note(
        d / "已过期触发.md",
        "---\ntype: decision\ncreated: 2025-01-01\nvalid_to: 2025-06-01\ncategory: event\nkeys: [\"同步器\"]\norder: 2\n---\n# 已过期触发\n过期同步器规则。\n",
    )
    # 3 条高相关 FTS 笔记（无 trigger keys）
    for i in range(3):
        _write_note(
            d / f"深度排查{i}.md",
            f"---\ntype: fact\ncreated: 2026-12-01\ncategory: stable_profile\n---\n# 深度排查{i}\n同步器并发锁死与 WAL 检查点排查方案 {i}。\n",
        )
    reindex(isolated_env)

    with connect_db(isolated_env.broker.db_path) as conn:
        t_hits = recall_trigger(
            conn,
            "同步器",
            ret_cfg=isolated_env.memory.retrieval,
            today=dt.date(2026, 12, 6),
        )
    by_title = {h.title: h for h in t_hits}
    assert by_title["已废止触发"].score < 0.7
    assert by_title["已废止触发"].demoted is True
    assert by_title["已过期触发"].score < 0.4
    assert by_title["已过期触发"].demoted is True
    # 降权的 trigger 排在未降权 trigger 之后
    assert [h.title for h in t_hits[-2:]] == ["已废止触发", "已过期触发"]

    # k=4 时 trigger 最多占 max(1, 4//2) = 2 个槽位，至少 2 个槽位留给高相关 FTS
    res = search_notes(
        isolated_env,
        "同步器 并发锁死 WAL 检查点",
        today=dt.date(2026, 12, 6),
        k_override=4,
    )
    hits = res["hits"]
    assert len(hits) == 4
    trig_count = sum(1 for h in hits if h["source"] == "trigger")
    fts_count = sum(1 for h in hits if h["source"] == "fts")
    assert trig_count <= 2
    assert fts_count >= 2


def test_r5_expired_multiplicative_penalty_and_fts_weak_cap(isolated_env: AppConfig) -> None:
    d = isolated_env.profile_dir / "20_LongTerm" / "Facts"
    _write_note(
        d / "有效结论.md",
        "---\ntype: fact\ncreated: 2026-12-01\ncategory: stable_profile\n---\n# 有效结论\n分布式共识算法详解。\n",
    )
    _write_note(
        d / "过期结论.md",
        "---\ntype: fact\ncreated: 2026-12-01\nvalid_to: 2026-11-01\ncategory: stable_profile\n---\n# 过期结论\n分布式共识算法详解。\n",
    )
    for i in range(6):
        _write_note(
            d / f"背景记录{i}.md",
            f"---\ntype: fact\ncreated: 2026-12-01\ncategory: stable_profile\n---\n# 背景记录{i}\n系统日常运行日志 {i}。\n",
        )
    reindex(isolated_env)

    # 过期笔记应受到乘性降权（远小于有效笔记分数的 0.25 倍）
    res = search_notes(isolated_env, "分布式共识算法", today=dt.date(2026, 12, 6))
    scores = {h["title"]: h["score"] for h in res["hits"]}
    assert scores["过期结论"] < scores["有效结论"] * 0.25

    # fts_weak 封顶 <= 0.5，且废止/过期同样降权
    _write_note(
        d / "弱证据废止.md",
        "---\ntype: fact\ncreated: 2026-12-01\nsuperseded_by: \"[[背景记录0]]\"\ncategory: stable_profile\n---\n# 弱证据废止\n系统日常运行日志汇总。\n",
    )
    reindex(isolated_env)
    res_weak = search_notes(isolated_env, "系统", today=dt.date(2026, 12, 6), k_override=10)
    assert res_weak.get("evidence_gate") == "bypassed"
    assert all(h["score"] <= 0.5 for h in res_weak["hits"])
    weak_scores = {h["title"]: h["score"] for h in res_weak["hits"]}
    if "弱证据废止" in weak_scores and "背景记录0" in weak_scores:
        assert weak_scores["弱证据废止"] < weak_scores["背景记录0"]


def test_r5_search_notes_optional_filters_and_revision(isolated_env: AppConfig) -> None:
    _write_note(
        isolated_env.profile_dir / "20_LongTerm" / "Decisions" / "ADR-10.md",
        "---\ntype: decision\ncreated: 2026-12-01\ncategory: stable_profile\n---\n# ADR-10\n量子检索策略，关联 [[Facts/事实10]]。\n",
    )
    _write_note(
        isolated_env.profile_dir / "20_LongTerm" / "Facts" / "事实10.md",
        "---\ntype: fact\ncreated: 2026-12-01\ncategory: stable_profile\n---\n# 事实10\n量子检索策略实现说明。\n",
    )
    stats = reindex(isolated_env)

    res = search_notes(
        isolated_env,
        "量子检索策略",
        include_connected=False,
        include_excerpt=False,
        note_types=["decision"],
        path_prefix="20_LongTerm/Decisions",
    )
    assert res["revision"] == stats.revision
    assert len(res["hits"]) == 1
    assert res["hits"][0]["title"] == "ADR-10"
    assert res["hits"][0]["connected"] == []
    assert res["hits"][0]["excerpt"] == ""


# ---------------------------------------------------------------------------
# 4. S-2 + H-5：大小写无关排除 + 物理隔离 diary_entries/diary_fts + 正则修复
# ---------------------------------------------------------------------------


def test_s2_case_insensitive_exclusions_and_diary_table_isolation(isolated_env: AppConfig) -> None:
    # 大小写混写的排除路径不应进入主库 notes
    _write_note(
        isolated_env.profile_dir / "20_LongTerm" / "Entities" / "box.md",
        "---\ntype: entity\n---\n# BOX\n保险柜里的秘密。\n",
    )
    _write_note(
        isolated_env.profile_dir / "20_LongTerm" / "Facts" / "正常笔记.md",
        "---\ntype: fact\ncreated: 2026-12-01\ncategory: stable_profile\n---\n# 正常笔记\n主库有效内容。\n",
    )
    s1 = reindex(isolated_env)
    assert s1.total_notes == 1
    rev1 = s1.revision

    # 写入公/私账日记（含括号开头无署名条目）
    pub_file = isolated_env.profile_dir / "30_Diary" / "Public" / "2026-12-01.md"
    _write_note(
        pub_file,
        "# 2026-12-01 (public)\n\n"
        "- [20:15:00] (下雨了) 今天在客厅摆弄新到的薄荷绿车模。\n"
        "- [21:00:00] (hermes) 晚上聊了很久关于星图和玻璃罐的故事。\n",
    )
    entries = parse_diary_file_entries(pub_file, "public")
    assert len(entries) == 2
    # 无署名括号开头正文绝不被误吞
    assert entries[0]["content"].startswith("(下雨了)")
    assert entries[0]["author"] == ""
    assert entries[0]["time_hm"] == "20:15"
    assert entries[1]["author"] == "hermes"

    # reindex 应同步 diary_entries/diary_fts，但不增加 notes 数量也不递增 rev
    s2 = reindex(isolated_env)
    assert s2.total_notes == 1
    assert s2.revision == rev1

    with connect_db(isolated_env.broker.db_path) as conn:
        cnt_entries = conn.execute("SELECT COUNT(*) FROM diary_entries").fetchone()[0]
        cnt_fts = conn.execute("SELECT COUNT(*) FROM diary_fts").fetchone()[0]
        assert cnt_entries == 2
        assert cnt_fts == 2

    # 独立增量更新 reindex_diary_only + 删除同步
    pri_file = isolated_env.profile_dir / "30_Diary" / "Private" / "2026-12-01.md"
    _write_note(
        pri_file,
        "# 2026-12-01 (private)\n\n"
        "- [22:00:00] (hermes) [wander] 突然想起他答应车模到货后要拍给我看。\n",
    )
    d_stats = reindex_diary_only(isolated_env, pri_file)
    assert d_stats["written_entries"] == 1
    with connect_db(isolated_env.broker.db_path) as conn:
        row = conn.execute("SELECT kind, ledger FROM diary_entries WHERE ledger = 'private'").fetchone()
        assert row["kind"] == "wander"

    # 删除文件后 sync 应清理
    pri_file.unlink()
    reindex_diary_only(isolated_env)
    with connect_db(isolated_env.broker.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM diary_entries WHERE ledger = 'private'").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# 5. H-5：focus_guard.should_recall_diary 30+ 边界样本
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "kwargs", "expected_allow", "expected_reason"),
    [
        # --- 类别 1：系统 / 策略屏蔽 & 无意义 ---
        ("今天心情不错", {"client_can_casual": False}, False, "system_or_policy"),
        ("随便聊聊", {"mode": "cron"}, False, "system_or_policy"),
        ("巡检一下", {"mode": "heartbeat"}, False, "system_or_policy"),
        ("子任务执行", {"mode": "subagent"}, False, "system_or_policy"),
        ("系统通知", {"mode": "system_notice"}, False, "system_or_policy"),
        ("[IMPORTANT] 请执行夜间复盘", {}, False, "system_or_policy"),
        ("[INTERNAL] sync done", {}, False, "system_or_policy"),
        ("[Cronjob] 定时任务触发", {}, False, "system_or_policy"),
        ("[ASYNC] worker finished", {}, False, "system_or_policy"),
        ("[PREVIOUS_REVIEW_RESULT] ok", {}, False, "system_or_policy"),
        ("heartbeat #42 alive", {}, False, "system_or_policy"),
        ("   ", {}, False, "trivial"),
        ("???", {}, False, "trivial"),
        # --- 类别 2：显式放松通道（含代码/堆栈与纯强工程请求降噪覆盖） ---
        ("帮我看个 pytest 报错", {"mode": "chat"}, False, "focused_work"),
        ("在干嘛呀", {"channel": "qq"}, True, "casual_channel"),
        ("晚饭吃啥", {"channel": "weixin"}, True, "casual_channel"),
        ("自主漫步一下", {"channel": "autonomous"}, True, "casual_channel"),
        ("看看这段代码:\n```python\nprint(1)\n```", {"channel": "qq"}, False, "casual_code_override"),
        ("Traceback (most recent call last):\n  File 'a.py'", {"mode": "chat"}, False, "casual_code_override"),
        # --- 类别 3：生活 / 情绪 / 回忆破冰词 ---
        ("今天写代码写得好累啊，pytest 一直挂", {}, True, "personal_cue"),
        ("你还记得上次我们聊过那部电影吗", {}, True, "personal_cue"),
        ("有点焦虑，睡不着", {}, True, "personal_cue"),
        ("今天心情有点低落，想聊聊", {}, True, "personal_cue"),
        ("突然想起那天晚上的事", {}, True, "personal_cue"),
        ("晚安，早点休息", {}, True, "personal_cue"),
        ("最近怎么样呀，陪我聊会儿", {}, True, "personal_cue"),
        # --- 类别 4：强工作信号 ---
        ("帮我重构一下检索模块", {}, False, "focused_work"),
        ("执行 pytest tests/test_parse.py 报错了", {}, False, "focused_work"),
        ("查看 E:\\Code\\mem-broker\\agentbrain\\retrieve.py", {}, False, "focused_work"),
        ("读取 /var/log/app/error.log 排查问题", {}, False, "focused_work"),
        ("修改 memory.yaml 配置", {}, False, "focused_work"),
        ("SELECT * FROM notes WHERE id = 1", {}, False, "focused_work"),
        ("git status 看下改动", {}, False, "focused_work"),
        ("帮我准备明天的 PPT 讲稿和汇报", {}, False, "focused_work"),
        ("检查 SQLite 数据库端口和进程", {}, False, "focused_work"),
        ("AssertionError: expected 1 got 2", {}, False, "focused_work"),
        # --- 类别 5：普通日常对话 ---
        ("今天午后阳光真好", {}, True, "normal_chat"),
        ("周末想去海边吹吹风", {}, True, "normal_chat"),
        ("刚泡了一杯热茶", {}, True, "normal_chat"),
    ],
)
def test_h5_focus_guard_30_plus_cases(
    query: str,
    kwargs: dict,
    expected_allow: bool,
    expected_reason: str,
) -> None:
    allow, reason = should_recall_diary(query, **kwargs)
    assert allow is expected_allow
    assert reason == expected_reason


def test_h5_focus_guard_config_overrides(isolated_env: AppConfig) -> None:
    custom_ret = replace(
        isolated_env.memory.retrieval,
        focus_personal_cues=("小橘猫",),
        focus_work_keywords=("周报看板",),
    )
    cfg = replace(isolated_env, memory=replace(isolated_env.memory, retrieval=custom_ret))

    assert should_recall_diary("小橘猫今天晒太阳了", config=cfg) == (True, "personal_cue")
    assert should_recall_diary("更新一下周报看板", config=cfg) == (False, "focused_work")


# ---------------------------------------------------------------------------
# 6. H-5：search_diary 成串故事线正序 + 同日公私账互补配对 + 门控 + 截断
# ---------------------------------------------------------------------------


def test_h5_search_diary_storyline_pairing_gate_and_budget(isolated_env: AppConfig) -> None:
    today = dt.date.today()
    d1 = today - dt.timedelta(days=5)
    d2 = today - dt.timedelta(days=2)

    # 第 1 天：公账记事 + 私账互补感受
    append_diary(
        isolated_env,
        ledger="public",
        content="下午他下单了五辆复古小车模，说等快递到了第一时间拆箱。",
        now=dt.datetime(d1.year, d1.month, d1.day, 15, 20, 0),
    )
    append_diary(
        isolated_env,
        ledger="private",
        content="听他兴冲冲挑复古小车模的样子，感觉他今天心情亮堂了不少。",
        now=dt.datetime(d1.year, d1.month, d1.day, 22, 10, 0),
    )
    # 第 2 天：公账后续进展 + 私账 wander
    append_diary(
        isolated_env,
        ledger="public",
        content="车模快递终于到货了，他摆在书桌台灯下拍了好几张照片。",
        now=dt.datetime(d2.year, d2.month, d2.day, 19, 30, 0),
    )
    append_diary(
        isolated_env,
        ledger="private",
        kind="wander",
        content="台灯照在车模漆面上的反光，像极了夏夜公路边的霓虹。",
        now=dt.datetime(d2.year, d2.month, d2.day, 23, 5, 0),
    )
    # 无关条目
    append_diary(
        isolated_env,
        ledger="public",
        content="中午吃了一碗牛肉面，顺便去超市买了牛奶。",
        now=dt.datetime(d2.year, d2.month, d2.day, 12, 0, 0),
    )
    reindex_diary_only(isolated_env)

    # 1. 成串故事线按时间正序 + 同日公私账互补配对
    res = search_diary(isolated_env, "车模到货拍照", k=5, max_chars=600, min_score=0.1)
    hits = res["hits"]
    assert len(hits) >= 2
    # 按 (entry_date, time_hm) 严格时间正序
    timestamps = [(h["entry_date"], h["time_hm"]) for h in hits]
    assert timestamps == sorted(timestamps)
    # 同时包含公账与私账，且不含无关牛肉面
    assert any(h["ledger"] == "public" for h in hits)
    assert any(h["ledger"] == "private" for h in hits)
    assert all("牛肉面" not in h["content"] for h in hits)

    # 2. 同日公私账互补配对标记 paired=True（仅查公账独有词“拆箱”，私账无“拆箱”但同日共现“复古小车模”）
    res_pair = search_diary(isolated_env, "拆箱", k=5, max_chars=600, min_score=0.1)
    assert any(h["ledger"] == "public" and "拆箱" in h["content"] for h in res_pair["hits"])
    assert any(h["ledger"] == "private" and h["paired"] is True for h in res_pair["hits"])

    # 3. diary_gate 开启且 can_casual=False 时强制只返 public
    gated_cfg = replace(isolated_env, memory=replace(isolated_env.memory, diary_gate=True))
    res_gated = search_diary(
        gated_cfg,
        "车模",
        ledger="all",
        can_casual=False,
        k=5,
        max_chars=600,
        min_score=0.1,
    )
    assert res_gated["hits"]
    assert all(h["ledger"] == "public" for h in res_gated["hits"])

    # 4. max_chars 预算截断
    res_budget = search_diary(isolated_env, "车模", k=5, max_chars=40, min_score=0.1)
    assert res_budget["truncated"] is True
    assert res_budget["total_chars"] <= 40
