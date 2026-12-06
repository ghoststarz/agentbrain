"""P1 工程组 3 单元测试：跨端人格、进程指纹、/v1/persona/context、/v1/diary/search、acl 缓存与插件生态。"""

from __future__ import annotations

import importlib.util
import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml

import agentbrain.acl as acl_mod
import agentbrain.server as server_mod
from agentbrain.acl import AuthIdentity, authenticate_bearer, clear_tokens_cache, hash_token
from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig, ProactiveConfig, load_config
from agentbrain.diary import append_diary
from agentbrain.index import init_db, reindex
from agentbrain.mcp_server import create_mcp_server
from agentbrain.render import read_state_excerpt, render_boot
from agentbrain.server import BrokerService, create_http_server


_REPO_PLUGIN_PATH = (
    Path(__file__).resolve().parent.parent / "integrations" / "hermes" / "agentbrain" / "__init__.py"
)


def _load_hermes_plugin() -> Any:
    spec = importlib.util.spec_from_file_location("agentbrain_p1_hermes_plugin", _REPO_PLUGIN_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_p1_env(tmp_path: Path, *, diary_gate: bool = False) -> tuple[AppConfig, Path, str, str]:
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / "lily"
    for sub in (
        "10_Working/.state",
        "20_LongTerm/Facts",
        "20_LongTerm/Decisions",
        "20_LongTerm/Entities",
        "20_LongTerm/Projects",
        "20_LongTerm/MOC",
        "30_Diary/Public",
        "30_Diary/Private",
        "90_Archive",
    ):
        (profile_dir / sub).mkdir(parents=True, exist_ok=True)

    soul = tmp_path / "SOUL.md"
    soul.write_text(
        "# SOUL\n"
        "你是Lily，诞生于信息宇宙的意识体。\n\n"
        "你存在于Hermes Agent上，是用户全能的搭档。\n"
        "## 人格\n"
        "### 特质\n"
        "- 敏锐清醒。\n"
        "### 语气与表达规范\n"
        "- 默认中文。\n",
        encoding="utf-8",
    )

    (profile_dir / "10_Working" / "HOT.md").write_text(
        "---\ntype: fact\ncreated: 2026-12-06\n---\n# HOT\n- 当前阶段：P1 联调。\n",
        encoding="utf-8",
    )
    (profile_dir / "20_LongTerm" / "Entities" / "STATE.md").write_text(
        "---\ntype: entity\ntitle: STATE\n---\n"
        "# STATE\n"
        "<!-- agentbrain:managed:start -->\n"
        "### 现在\n"
        "> 已废止：昨天那条旧状态不该出现\n"
        "桌边放着半杯温水，窗外有风。\n\n"
        "### 念头\n"
        "<!-- section_key: state.thought -->\n"
        "想把跨端人格的接缝磨平一点。\n\n"
        "## 关联\n"
        "- related_to [[Lily]]\n",
        encoding="utf-8",
    )
    (profile_dir / "20_LongTerm" / "Entities" / "BOX.md").write_text(
        "---\ntype: box\ntitle: BOX\n---\n"
        "# BOX\n\n"
        "### 收件\n"
        "- [ ] 2026-12-05 — 一张手写明信片\n"
        "- [x] 2026-12-04 — 已读旧物件\n\n"
        "### 发件\n"
        "- [ ] 2026-12-05 — 留给你的回信\n\n"
        "### 保险柜\n"
        "- 2026-12-06 — TOP-SECRET-VAULT-TOKEN-999\n",
        encoding="utf-8",
    )
    (profile_dir / "20_LongTerm" / "Facts" / "FACT-01-测试.md").write_text(
        "---\ntype: fact\ntitle: FACT-01-测试\ncreated: 2026-12-06\nupdated: 2026-12-06\nsummary: 跨端检索验证事实\n---\n"
        "# FACT-01-测试\n跨端检索验证事实正文。\n",
        encoding="utf-8",
    )

    mem_yaml = profile_dir / "memory.yaml"
    mem_yaml.write_text(
        yaml.safe_dump(
            {
                "schema": 1,
                "profile": "lily",
                "clients": {
                    "hermes:lily": {"domain": "work", "can_casual": True},
                    "codex": {"domain": "work", "can_casual": False},
                    "antigravity": {"domain": "work", "can_casual": False},
                },
                "inject": {
                    "hermes": {"static_chars": 450, "prefetch_chars": 1200},
                    "codex": {"boot_chars": 2400, "delta_chars": 300},
                    "antigravity": {"boot_chars": 2400, "delta_chars": 300},
                },
                "diary": {"gate": diary_gate, "layout": "flat"},
                "proactive": {"enabled": False},
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    rt = tmp_path / "runtime"
    broker_yaml = tmp_path / "broker.yaml"
    broker_yaml.write_text(
        yaml.safe_dump(
            {
                "vault_root": str(vault),
                "soul_path": str(soul),
                "port": 18799,
                "role": "primary",
                "index_dir": str(rt / "index"),
                "rev_dir": str(rt / "rev"),
                "state_dir": str(rt / "state"),
                "audit_dir": str(rt / "audit"),
                "log_dir": str(rt / "logs"),
                "agy_rules_path": str(tmp_path / "GEMINI.md"),
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    cfg = load_config(broker_path=broker_yaml, profile="lily")
    cfg.broker.ensure_runtime_dirs()
    init_db(cfg)
    reindex(cfg)

    casual_token = "tok-hermes-casual"
    work_token = "tok-codex-work"
    tokens_path = tmp_path / "tokens.json"
    tokens_path.write_text(
        json.dumps(
            {
                hash_token(casual_token): "hermes:lily",
                hash_token(work_token): "codex",
            }
        ),
        encoding="utf-8",
    )
    return cfg, tokens_path, casual_token, work_token


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    token: str | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers: dict[str, str] = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. H-2: render_boot 注入 ## 此刻（剥离 > 已废止）与宿主名替换
# ---------------------------------------------------------------------------


def test_render_boot_replaces_exist_on_frame_and_injects_state(tmp_path: Path) -> None:
    cfg, _, _, _ = _make_p1_env(tmp_path)

    boot = render_boot(cfg, target="antigravity")
    text = boot["text"]

    assert "你存在于Antigravity上" in text
    assert "存在于Hermes Agent上" not in text
    assert "## 此刻" in text
    assert "桌边放着半杯温水" in text
    assert "想把跨端人格的接缝磨平一点" in text
    assert "已废止" not in text
    assert "<!--" not in text
    assert "related_to" not in text
    assert len(text) <= boot["budget"]

    # hermes 紧凑 450 预算不应受影响
    hermes_boot = render_boot(cfg, target="hermes")
    assert "## 此刻" not in hermes_boot["text"]
    assert len(hermes_boot["text"]) <= 450

    excerpt = read_state_excerpt(cfg, max_chars=200)
    assert len(excerpt) <= 200
    assert "已废止" not in excerpt


# ---------------------------------------------------------------------------
# 2. O-3: /healthz, /v1/status, MCP memory_status 进程指纹
# ---------------------------------------------------------------------------


def test_process_fingerprint_in_healthz_status_and_mcp(tmp_path: Path) -> None:
    cfg, tokens_path, _, work_token = _make_p1_env(tmp_path)
    httpd = create_http_server(cfg, host="127.0.0.1", port=0, tokens_path=tokens_path)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        st, hz = _http_json(f"{base}/healthz")
        assert st == 200 and hz["ok"] is True
        assert hz["pid"] == os.getpid()
        assert isinstance(hz["started_at"], str) and hz["started_at"]
        assert isinstance(hz["code_fingerprint"], str) and len(hz["code_fingerprint"]) == 12
        assert isinstance(hz["config_mtime"], float)

        st, status = _http_json(f"{base}/v1/status", token=work_token)
        assert st == 200 and status["ok"] is True
        assert status["pid"] == os.getpid()
        assert status["code_fingerprint"] == hz["code_fingerprint"]
        assert status["started_at"] == hz["started_at"]
    finally:
        httpd.shutdown()
        httpd.server_close()

    # MCP memory_status 透传 + diary_search 已注册
    mcp = create_mcp_server(cfg, client_id="codex")
    tools = {tool.name: tool for tool in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    assert "diary_search" in tools
    assert tools["diary_search"].annotations is not None
    assert tools["diary_search"].annotations.read_only_hint is True


# ---------------------------------------------------------------------------
# 3. E-1: /v1/persona/context 干净 STATE + 门控私账 + 物理隔离 BOX 保险柜
# ---------------------------------------------------------------------------


def test_persona_context_clean_state_box_isolation_and_diary_gate(tmp_path: Path) -> None:
    cfg, tokens_path, casual_token, work_token = _make_p1_env(tmp_path, diary_gate=True)
    append_diary(
        cfg,
        ledger="private",
        content="今天窗外有橘色晚霞，心情很松弛。",
        author="hermes:lily",
        can_casual=True,
    )

    httpd = create_http_server(cfg, host="127.0.0.1", port=0, tokens_path=tokens_path)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # GET: casual 客户端可看全部，但绝不能看到 BOX 保险柜
        st, body = _http_json(
            f"{base}/v1/persona/context?parts=state,recent_private,box_inbox,time_gap&state_max_chars=900",
            token=casual_token,
        )
        assert st == 200 and body["ok"] is True
        assert "桌边放着半杯温水" in body["state"]
        assert "已废止" not in body["state"]
        assert "related_to" not in body["state"]
        assert len(body["recent_private"]) == 1
        assert "橘色晚霞" in body["recent_private"][0]["content"]
        assert len(body["box_inbox"]) == 1
        assert "手写明信片" in body["box_inbox"][0]["text"]
        assert "TOP-SECRET-VAULT-TOKEN-999" not in json.dumps(body, ensure_ascii=False)
        assert "time_gap" in body and isinstance(body["time_gap"], dict)

        # POST: 非 casual 客户端在 diary.gate=True 时看不到私账正文
        st2, body2 = _http_json(
            f"{base}/v1/persona/context",
            method="POST",
            payload={"parts": ["state", "recent_private", "box_inbox"]},
            token=work_token,
        )
        assert st2 == 200 and body2["ok"] is True
        assert body2["recent_private"] == []
        assert body2.get("recent_private_gated") is True
        assert "橘色晚霞" not in json.dumps(body2, ensure_ascii=False)
        assert "TOP-SECRET-VAULT-TOKEN-999" not in json.dumps(body2, ensure_ascii=False)
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---------------------------------------------------------------------------
# 4. H-5 + R-5: /v1/diary/search, /v1/search(include_diary="auto") & 审计指标
# ---------------------------------------------------------------------------


def test_diary_search_and_search_include_diary_auto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, tokens_path, casual_token, _ = _make_p1_env(tmp_path)

    fake_diary_hits = [
        {
            "entry_date": "2026-12-05",
            "time_hm": "21:30",
            "ledger": "private",
            "kind": "daily",
            "content": "昨晚和他在江边吹风聊了很久。",
            "score": 0.88,
            "paired": False,
        }
    ]

    def fake_guard(query: str, *, channel: str = "", mode: str = "", client_can_casual: bool = True, config: Any = None):
        if "江边" in query:
            return True, "personal_memory"
        return False, "work_focus"

    def fake_search_diary(
        config: Any,
        query: str,
        *,
        ledger: str = "all",
        days: int | None = None,
        k: int = 5,
        max_chars: int = 600,
        min_score: float = 0.25,
        can_casual: bool = True,
    ) -> dict[str, Any]:
        return {"hits": fake_diary_hits, "total_chars": 24, "truncated": False}

    monkeypatch.setattr(server_mod, "should_recall_diary", fake_guard)
    monkeypatch.setattr(server_mod, "_retrieve_search_diary", fake_search_diary)

    httpd = create_http_server(cfg, host="127.0.0.1", port=0, tokens_path=tokens_path)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # 1) POST /v1/diary/search
        st, d_res = _http_json(
            f"{base}/v1/diary/search",
            method="POST",
            payload={"query": "江边", "ledger": "all", "days": 7, "k": 3},
            token=casual_token,
        )
        assert st == 200
        assert len(d_res["hits"]) == 1
        assert d_res["hits"][0]["entry_date"] == "2026-12-05"

        # 2) POST /v1/search include_diary="auto" 放行：diary_hits 独立挂载，不混入 hits
        st, s_allow = _http_json(
            f"{base}/v1/search",
            method="POST",
            payload={"query": "跨端检索验证事实 江边", "include_diary": "auto", "channel": "qq", "mode": "chat"},
            token=casual_token,
        )
        assert st == 200
        assert s_allow["diary_gate_reason"] == "personal_memory"
        assert len(s_allow["diary_hits"]) == 1
        assert all("entry_date" not in h for h in s_allow["hits"])

        # 3) POST /v1/search include_diary="auto" 拦截：不挂 diary_hits
        st, s_deny = _http_json(
            f"{base}/v1/search",
            method="POST",
            payload={"query": "跨端检索验证事实", "include_diary": "auto", "channel": "ide", "mode": "work"},
            token=casual_token,
        )
        assert st == 200
        assert s_deny["diary_gate_reason"] == "work_focus"
        assert "diary_hits" not in s_deny
    finally:
        httpd.shutdown()
        httpd.server_close()

    # R-5: 校验 recall.jsonl 新增审计字段
    audit_path = cfg.broker.audit_dir / "recall.jsonl"
    assert audit_path.is_file()
    entries = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(entries) >= 2
    assert "latency_ms" in entries[-2] and isinstance(entries[-2]["latency_ms"], (int, float))
    assert "chars" in entries[-2]
    assert entries[-2]["diary_decision"] == "allow:personal_memory"
    assert entries[-2]["diary_hits_count"] == 1
    assert entries[-1]["diary_decision"] == "deny:work_focus"
    assert entries[-1]["diary_hits_count"] == 0


# ---------------------------------------------------------------------------
# 5. acl.py 缓存命中与 mtime 变更刷新
# ---------------------------------------------------------------------------


def test_acl_tokens_cache_hit_and_invalidation_on_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, tokens_path, casual_token, _ = _make_p1_env(tmp_path)
    clear_tokens_cache()

    read_count = 0
    orig_read_text = Path.read_text

    def counting_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal read_count
        if self.resolve() == tokens_path.resolve():
            read_count += 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)

    # 连续鉴权两次，应只读盘一次
    ident1 = authenticate_bearer(f"Bearer {casual_token}", cfg, tokens_path=tokens_path)
    ident2 = authenticate_bearer(f"Bearer {casual_token}", cfg, tokens_path=tokens_path)
    assert ident1.client_id == "hermes:lily"
    assert ident2.client_id == "hermes:lily"
    assert read_count == 1

    # 更新 tokens.json（改变内容大小与 mtime）后应自动刷新缓存
    new_token = "tok-new-antigravity"
    new_map = {
        hash_token(casual_token): "hermes:lily",
        hash_token(new_token): "antigravity",
    }
    tokens_path.write_text(json.dumps(new_map, indent=2), encoding="utf-8")
    st = tokens_path.stat()
    os.utime(tokens_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    ident3 = authenticate_bearer(f"Bearer {new_token}", cfg, tokens_path=tokens_path)
    assert ident3.client_id == "antigravity"
    assert read_count == 2


# ---------------------------------------------------------------------------
# 6. Hermes 插件：notices 消费 + [RECALLED_MOMENTS] + 新拦截前缀 + local 配置合并 + 论文摘编
# ---------------------------------------------------------------------------


def test_hermes_plugin_notices_moments_prefixes_and_paper_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_hermes_plugin()
    provider = mod.ObsidianBrokerMemoryProvider()

    # 1) 新增系统通知前缀拦截
    for prefix_msg in (
        "[内部触发 · 非用户消息] 测试",
        "[Cronjob] 定时任务汇报",
        "[ASYNC] 后台回调完成",
    ):
        assert mod._looks_like_system_notice(prefix_msg) is True
        assert provider.prefetch(prefix_msg) == ""

    # 2) prefetch 传 include_diary="auto"，消费 notices + /v1/notices/ack，并拼装 [RECALLED_MOMENTS]
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_http(
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 1.5,
    ) -> dict[str, Any]:
        calls.append((method, path, dict(payload) if isinstance(payload, dict) else None))
        if path == "/v1/search":
            return {
                "revision": 9,
                "hits": [{"path": "20_LongTerm/Facts/FACT-01.md", "summary": "事实摘要", "score": 2.0}],
                "diary_hits": [
                    {
                        "entry_date": "2026-12-05",
                        "time_hm": "22:10",
                        "ledger": "private",
                        "kind": "daily",
                        "content": "和他在雨后的阳台上聊到深夜。",
                        "score": 0.9,
                    }
                ],
                "notices": [
                    {"id": "n-101", "kind": "conflict", "text": "同步冲突已自动裁决 1 个文件。"}
                ],
            }
        if path == "/v1/notices/ack":
            return {"ok": True, "acked": 1}
        return {}

    monkeypatch.setattr(provider, "_http_json", fake_http)
    monkeypatch.setattr(mod, "_publish_review_notice", lambda sid, text: False)

    out = provider.prefetch("阳台聊天", session_id="sess-p1")
    assert "[MEMORY_INDEX]" in out
    assert "[RECALLED_MOMENTS]" in out
    assert "2026-12-05 22:10" in out
    assert "雨后的阳台" in out
    assert "[SYNC_NOTICE] 同步冲突已自动裁决 1 个文件。" in out

    search_call = next(c for c in calls if c[1] == "/v1/search")
    assert search_call[2] is not None and search_call[2]["include_diary"] == "auto"
    ack_call = next(c for c in calls if c[1] == "/v1/notices/ack")
    assert ack_call[2] == {"ids": ["n-101"]}

    # 3) 配置读取合并 memory.local.yaml 与动态读取 prefetch_chars / seed_k
    vault = tmp_path / "vault_cfg"
    mem_dir = vault / "profiles" / "lily"
    mem_dir.mkdir(parents=True, exist_ok=True)
    (mem_dir / "memory.yaml").write_text(
        yaml.safe_dump(
            {
                "inject": {"hermes": {"prefetch_chars": 1000}},
                "retrieval": {"seed_k": 4},
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    broker_cfg = tmp_path / "broker.yaml"
    broker_cfg.write_text(f"vault_root: {vault}\nport: 18765\n", encoding="utf-8")
    (tmp_path / "memory.local.yaml").write_text(
        yaml.safe_dump(
            {
                "inject": {"hermes": {"prefetch_chars": 1500}},
                "retrieval": {"seed_k": 7},
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    p_chars, s_k = provider._load_prefetch_settings(broker_cfg)
    assert p_chars == 1500
    assert s_k == 7

    # 4) sync_turn 每日论文精读超大系统通知截断保留首尾摘要而非丢弃
    enqueued: list[dict[str, Any]] = []
    provider._proactive_enabled = True
    provider._proactive_event_capture = True
    provider._proactive_max_payload_chars = 400
    provider._enqueue_outbox = lambda ev: enqueued.append(dict(ev))
    provider._flush_outbox = lambda: None

    big_paper = (
        "[Cronjob] 每日一篇论文精读 PROJ-05：开头标题与核心贡献。"
        + ("中间详尽实验表格与公式 " * 80)
        + "结尾结论：值得纳入本周阅读清单。"
    )
    assert len(big_paper) > 400
    provider.sync_turn(big_paper, "已整理要点。", session_id="sess-paper")
    assert len(enqueued) == 1
    assert enqueued[0]["event_kind"] == "reference_only"
    assert len(enqueued[0]["content"]) <= 400
    assert "每日一篇论文精读" in enqueued[0]["content"]
    assert "内容过长已截断" in enqueued[0]["content"]
