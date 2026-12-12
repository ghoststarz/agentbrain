"""AgentBrain mem-broker 命令行接口：init / reindex / search / status / doctor。"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Sequence

from agentbrain.atomic import atomic_write_json
from agentbrain.config import AppConfig, load_config
from agentbrain.index import connect_db, init_db, reindex
from agentbrain.links import audit_links, rename_note
from agentbrain.retrieve import search_notes
from agentbrain.serve import dispatch_serve_command, register_serve_subparsers


def _ensure_utf8_stdio() -> None:
    """在 Windows 下强制标准输出使用 UTF-8，避免中文输出编码异常。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _cmd_init(config: AppConfig) -> int:
    db_path = init_db(config)
    print(f"Initialized agentbrain runtime at: {config.broker.index_dir}")
    print(f"Database: {db_path}")
    print(f"Vault: {config.broker.vault_root} (profile={config.memory.profile})")
    return 0


def _cmd_reindex(config: AppConfig) -> int:
    stats = reindex(config)
    print(
        f"Reindex complete: notes={stats.total_notes} "
        f"(added={stats.added}, updated={stats.updated}, skipped={stats.skipped}, deleted={stats.deleted}), "
        f"chunks={stats.total_chunks}, links={stats.total_links}, "
        f"converged_facts={stats.converged_facts}, revision={stats.revision}"
    )
    # 手改结构化文件（HOT.md / 项目页）后只能靠 reindex 生效——这也是「内容变了」的
    # 确切信号之一，所以顺手把 agy 的规则文件刷到最新，别让 agy 继续读旧快照。
    try:
        from agentbrain.agy_rules import sync_agy_rules

        res = sync_agy_rules(config)
        if res.get("changed"):
            print(f"agy 规则文件已刷新：{res['path']} ({res['chars']} 字)")
    except Exception as exc:  # noqa: BLE001 —— 刷不了也不该让索引失败
        print(f"WARN: agy 规则同步失败（忽略）：{exc}")
    return 0


def _cmd_search(config: AppConfig, query: str) -> int:
    res = search_notes(config, query)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_sections(
    config: AppConfig,
    *,
    stale: int | None,
    as_json: bool,
    all_sections: bool = False,
) -> int:
    from agentbrain.archive import plan_section_archive

    stale_days = max(
        1,
        int(stale if stale is not None else config.memory.proactive.section_archive_after_days),
    )
    now_us = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1_000_000)
    candidates = plan_section_archive(config, now_us, days=stale_days)
    cand_keys = {(c.note_path, c.section_key) for c in candidates}
    scope_prefix = (
        str(config.memory.proactive.section_archive_scope_prefix or "20_LongTerm/Facts/")
        .replace("\\", "/")
        .strip()
        or "20_LongTerm/Facts/"
    )

    def _date(ts_us: int) -> str:
        if int(ts_us or 0) <= 0:
            return "从未"
        return dt.datetime.fromtimestamp(int(ts_us) / 1_000_000, tz=dt.timezone.utc).strftime("%Y-%m-%d")

    scope_rows: list[dict[str, object]] = []
    db_path = config.broker.db_path
    if db_path.exists():
        try:
            with connect_db(db_path) as conn:
                tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sections'"
                ).fetchone()
                if tbl is not None:
                    for row in conn.execute(
                        """
                        SELECT note_path, section_key, heading, first_seen_us, last_ref_us, last_update_us
                        FROM sections
                        WHERE archived_at_utc IS NULL
                        ORDER BY note_path, section_key
                        """
                    ).fetchall():
                        note_path = str(row["note_path"] or "")
                        if not note_path.startswith(scope_prefix):
                            continue
                        first_seen_us = int(row["first_seen_us"] or 0)
                        last_ref_us = int(row["last_ref_us"] or 0)
                        last_update_us = int(row["last_update_us"] or 0)
                        effective_last_us = max(first_seen_us, last_ref_us, last_update_us)
                        scope_rows.append(
                            {
                                "note_path": note_path,
                                "section_key": str(row["section_key"] or ""),
                                "heading": str(row["heading"] or ""),
                                "last_ref": _date(last_ref_us),
                                "last_ref_us": last_ref_us,
                                "first_seen_us": first_seen_us,
                                "last_update_us": last_update_us,
                                "effective_last_us": effective_last_us,
                                "stale_days": max(0, (now_us - effective_last_us) // (86_400 * 1_000_000)),
                            }
                        )
        except Exception as exc:  # noqa: BLE001
            print(f"读取 sections 失败：{type(exc).__name__}: {exc}", file=sys.stderr)

    if as_json:
        payload = []
        for cand in candidates:
            payload.append(
                {
                    "note_path": cand.note_path,
                    "section_key": cand.section_key,
                    "heading": cand.heading,
                    "last_ref": _date(cand.last_ref_us),
                    "last_ref_us": cand.last_ref_us,
                    "first_seen_us": cand.first_seen_us,
                    "last_update_us": cand.last_update_us,
                    "effective_last_us": cand.effective_last_us,
                    "stale_days": max(0, (now_us - cand.effective_last_us) // (86_400 * 1_000_000)),
                }
            )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    rows = sorted(scope_rows, key=lambda r: (-int(r["stale_days"]), str(r["note_path"]), str(r["section_key"])))
    if not all_sections:
        rows = [r for r in rows if (str(r["note_path"]), str(r["section_key"])) in cand_keys]
    if not rows:
        print(f"候选：0 条（范围内小节共 {len(scope_rows)} 个，均未超过 {stale_days} 天；加 --all 查看全部）")
        return 0

    cur_path = ""
    for r in rows:
        if r["note_path"] != cur_path:
            cur_path = str(r["note_path"])
            print(f"\n{cur_path}")
        flag = " ← 候选" if (str(r["note_path"]), str(r["section_key"])) in cand_keys else ""
        print(f"  {r['heading']} ｜ 上次引用 {r['last_ref']} ｜ {r['stale_days']} 天{flag}")
    print(
        f"\n候选：{len(candidates)} 条（阈值 {stale_days} 天；范围内小节共 {len(scope_rows)} 个）"
    )
    return 0


def _cmd_status(config: AppConfig) -> int:
    db_path = config.broker.db_path
    notes_cnt = chunks_cnt = links_cnt = revision = 0
    updated_at = "N/A"
    if db_path.exists():
        with connect_db(db_path) as conn:
            notes_cnt = int(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0])
            chunks_cnt = int(conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
            links_cnt = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])
            rev_row = conn.execute(
                "SELECT revision, updated_at FROM rev WHERE scope = ?",
                (config.memory.profile,),
            ).fetchone()
            if rev_row:
                revision = int(rev_row["revision"])
                updated_at = str(rev_row["updated_at"])

    in_vault = config.broker.vault_root in db_path.parents
    print(f"profile: {config.memory.profile}")
    print(f"vault_root: {config.broker.vault_root}")
    print(f"index_db: {db_path}")
    print(f"index_inside_vault: {in_vault}")
    print(f"notes: {notes_cnt}, chunks: {chunks_cnt}, links: {links_cnt}")
    print(f"revision: {revision} (updated_at={updated_at})")
    return 0


def _cmd_doctor(config: AppConfig) -> int:
    issues: list[str] = []

    print(f"[OK] broker.yaml: {config.broker_config_path}")
    print(f"[OK] memory.yaml: {config.memory_config_path} (identity.mode={config.memory.identity_mode})")

    if config.broker.vault_root.exists():
        print(f"[OK] vault_root exists: {config.broker.vault_root}")
    else:
        issues.append(f"vault_root missing: {config.broker.vault_root}")

    db_path = config.broker.db_path
    if config.broker.vault_root in db_path.parents:
        issues.append(f"index_db must not be inside vault: {db_path}")
    else:
        print(f"[OK] index_db isolated from vault: {db_path}")

    # 检查 FTS5 可用性
    try:
        tmp_conn = sqlite3.connect(":memory:")
        tmp_conn.execute("CREATE VIRTUAL TABLE _fts_check USING fts5(x)")
        tmp_conn.close()
        print("[OK] SQLite FTS5 available")
    except sqlite3.Error as exc:
        issues.append(f"SQLite FTS5 unavailable: {exc}")

    # 只读检查 SOUL.md 存在性与漂移
    soul_path = config.broker.soul_path
    if soul_path is None:
        print("[WARN] 未配置 soul_path：只影响复盘时的人格注入（memory / search 正常工作）")
    elif not soul_path.exists():
        issues.append(f"SOUL.md missing: {soul_path}")
        print(f"[FAIL] SOUL missing: {soul_path}")
    else:
        current_hash = _sha256_file(soul_path)
        baseline_file = config.broker.state_dir / "soul_baseline.json"
        if baseline_file.exists():
            baseline = json.loads(baseline_file.read_text(encoding="utf-8"))
            expected_hash = baseline.get("sha256")
            if expected_hash == current_hash:
                print(f"[OK] SOUL exists, no drift (sha256={current_hash[:12]}...): {soul_path}")
            else:
                issues.append(f"SOUL drift detected: expected={expected_hash}, current={current_hash}")
                print(f"[WARN] SOUL drift detected: {soul_path}")
        else:
            config.broker.ensure_runtime_dirs()
            atomic_write_json(
                baseline_file,
                {"soul_path": str(soul_path), "sha256": current_hash},
            )
            print(f"[OK] SOUL exists, baseline recorded, no drift (sha256={current_hash[:12]}...): {soul_path}")

    if config.profile_dir.exists():
        dangling = audit_links(config)
        print(f"dangling_links: {len(dangling)}")
    else:
        print("dangling_links: 0")

    if issues:
        for err in issues:
            print(f"[ERROR] {err}", file=sys.stderr)
        return 1
    return 0


def _cmd_links_check(config: AppConfig) -> int:
    dangling = audit_links(config)
    if not dangling:
        print(f"links check OK: 0 dangling links (profile={config.memory.profile})")
        return 0
    for item in dangling:
        sugg = item.get("suggestion") or []
        sugg_str = f" (suggestions: {', '.join(sugg)})" if sugg else ""
        print(f"{item['src']}:{item['line']} -> [[{item['target']}]]{sugg_str}")
    print(f"dangling_links: {len(dangling)}")
    return 1


def _cmd_rename(config: AppConfig, target: str, new_title: str, *, dry_run: bool = False) -> int:
    from agentbrain.proactive_apply import BatchValidationError

    try:
        res = rename_note(config, target, new_title, dry_run=dry_run)
    except (FileNotFoundError, FileExistsError, ValueError, BatchValidationError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    mode = "[DRY-RUN] " if dry_run else ""
    if res["no_op"]:
        print(f"{mode}no-op: {res['old_path']} 已是目标名称与标题，无需写入")
        return 0

    if res["file_renamed"]:
        print(f"{mode}rename: {res['old_path']} -> {res['new_path']}")
    else:
        print(f"{mode}update: {res['new_path']}")
    print(f"{mode}title: {res['old_title']!r} -> {res['new_title']!r}")
    if res["aliases"]:
        print(f"{mode}aliases: {res['aliases']}")
    updates = res["link_updates"]
    print(f"{mode}link_updates: {len(updates)}")
    for item in updates:
        print(f"  {item['file']}:{item['line']}: {item['old']} -> {item['new']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentbrain", description="AgentBrain mem-broker CLI")
    parser.add_argument("--config", default=None, help="指定 broker.yaml 路径")
    parser.add_argument("--profile", default="", help="指定记忆域 profile（默认从 vault 的 profiles/ 自动探测）")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="初始化运行时目录与索引库")
    sub.add_parser("reindex", help="增量索引 Vault 笔记")
    p_search = sub.add_parser("search", help="检索记忆")
    p_search.add_argument("query", nargs="+", help="检索词")
    p_sections = sub.add_parser("sections", help="只读查看超过阈值未被引用的小节归档候选")
    p_sections.add_argument("--stale", type=int, default=None, help="未引用天数阈值（默认取配置 section_archive_after_days）")
    p_sections.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_sections.add_argument("--all", action="store_true", dest="all_sections", help="列出范围内全部小节（不只候选）")
    sub.add_parser("status", help="查看索引状态")
    sub.add_parser("doctor", help="环境与 SOUL 漂移诊断")

    p_links = sub.add_parser("links", help="链接维护与审计")
    links_sub = p_links.add_subparsers(dest="links_action", required=True)
    p_links_check = links_sub.add_parser("check", help="只读扫描全库断链（有断链则退出码 1）")
    p_links_check.add_argument("--config", dest="sub_config", default=None, help="指定 broker.yaml 路径")
    p_links_check.add_argument("--profile", dest="sub_profile", default="", help="指定记忆域 profile")

    p_rename = sub.add_parser("rename", help="把一篇笔记改名并级联更新全库双链引用")
    p_rename.add_argument("target", help="目标笔记（rel_path 或 title）")
    p_rename.add_argument("--to", dest="new_title", required=True, help="新标题")
    p_rename.add_argument("--dry-run", action="store_true", help="试运行：仅打印将发生的改动，不写盘")
    p_rename.add_argument("--config", dest="sub_config", default=None, help="指定 broker.yaml 路径")
    p_rename.add_argument("--profile", dest="sub_profile", default="", help="指定记忆域 profile")
    p_agy = sub.add_parser("sync-agy", help="把身份与热记忆写进 agy 的全局规则文件")
    p_agy.add_argument("--target", default="antigravity", help="渲染目标（默认 antigravity）")

    sub.add_parser("review-status", help="查看主动评审调度脱敏状态（不含原文）")
    sub.add_parser("review-tick", help="执行一次夜间窗口检查与可选 IDE 增量扫描")
    sub.add_parser("review-catchup", help="显式从头补录配置中的 agy_ide_roots 历史")

    p_rrun = sub.add_parser("review-run", help="运行一次主动评审 worker（支持 dry-run 与导出提示词）")
    p_rrun.add_argument("--dry-run", action="store_true", help="试运行：校验但不写入 Vault")
    p_rrun.add_argument("--export-prompts", default="", help="导出待评审任务提示词到此目录（不调用模型）")

    p_rcli = sub.add_parser("review-cli-event", help="显式记录 agy CLI 参考事件（不计入人类轮次）")
    p_rcli.add_argument("--session-id", required=True, help="会话 ID")
    p_rcli.add_argument("--content", default="", help="事件文本内容")
    p_rcli.add_argument("--file", default="", help="从文件读取事件内容")
    p_rcli.add_argument("--event-id", default="", help="可选显式 event_id")

    p_rrec = sub.add_parser("review-reconcile-countable", help="一次性幂等收敛历史可计数口径与轮次水位")
    p_rrec.add_argument("--force", action="store_true", help="强制重新扫描并收敛（忽略已迁移标记）")

    p_rc = sub.add_parser("resolve-conflicts", help="对 git rebase 冲突后的工作树执行确定性裁决（不调用模型与 git）")
    p_rc.add_argument("--vault", required=True, help="Vault 根目录路径")
    p_rc.add_argument("--dry-run", action="store_true", help="试运行：仅打印裁决计划，不写盘")
    p_rc.add_argument("--files", nargs="*", default=None, help="可选：待裁决的相对路径列表（省略时自动扫描含冲突标记的文件）")
    p_rc.add_argument("--notices-path", default=None, help="可选：自定义 notices.jsonl 路径")
    p_rc.add_argument("--no-notices", action="store_true", help="不写入 notices.jsonl")
    p_rc.add_argument(
        "--out",
        default=None,
        help="可选：把结果 JSON 以 UTF-8 写入该文件（PowerShell 调起时用它，绕开控制台编码）",
    )

    p_media = sub.add_parser("media", help="管理 40_Media 精选多模态记忆")
    media_sub = p_media.add_subparsers(dest="media_action", required=True)
    media_sub.add_parser("stats", help="查看媒体库统计与当月配额占用")
    p_media_list = media_sub.add_parser("list", help="列出最近的精选多模态记忆")
    p_media_list.add_argument("-k", type=int, default=10, help="返回条数上限")
    p_media_list.add_argument("--type", dest="media_type", default=None, help="按类型过滤：image/video/audio")
    p_media_search = media_sub.add_parser("search", help="按关键词检索精选多模态记忆")
    p_media_search.add_argument("query", nargs="+", help="检索词")
    p_media_search.add_argument("-k", type=int, default=5, help="返回条数上限")
    p_media_search.add_argument("--type", dest="media_type", default=None, help="按类型过滤：image/video/audio")
    p_media_save = media_sub.add_parser("save", help="压缩并收藏一条图片/短视频/音频记忆")
    p_media_save.add_argument("source_path", help="本地媒体源文件路径")
    p_media_save.add_argument("--title", required=True, help="简短标题")
    p_media_save.add_argument("--reason", required=True, help="为什么留它")
    p_media_save.add_argument("--summary", required=True, help="画面或声音速写")
    p_media_save.add_argument("--type", dest="media_type", default="auto", help="auto/image/video/audio")
    p_media_save.add_argument("--clip-start", type=float, default=None, help="音视频起始秒数")
    p_media_save.add_argument("--clip-duration", type=float, default=None, help="音视频截取秒数")
    p_media_save.add_argument("--tag", action="append", default=[], help="标签（可重复传入）")
    p_media_save.add_argument("--related", action="append", default=[], help="关联笔记（可重复传入）")
    p_media_save.add_argument("--private", action="store_true", help="标记为私密（不进自动召回）")
    p_media_save.add_argument("--force", action="store_true", help="忽略当月软配额强制收藏")
    p_media_del = media_sub.add_parser("delete", help="按 media_id 删除精选多模态记忆")
    p_media_del.add_argument("media_id", help="要删除的 media_id")

    register_serve_subparsers(sub)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _ensure_utf8_stdio()
    args_list = list(sys.argv[1:] if argv is None else argv)
    # 兼容 `python -m agentbrain cli <subcommand>` 与 `python -m agentbrain <subcommand>`
    if args_list and args_list[0] == "cli":
        args_list = args_list[1:]

    parser = build_parser()
    args = parser.parse_args(args_list)

    if args.command == "resolve-conflicts":
        from agentbrain.conflicts import resolve_conflicts

        res = resolve_conflicts(
            Path(args.vault),
            rel_paths=args.files,
            dry_run=bool(args.dry_run),
            profile=args.profile,
            notices_path=Path(args.notices_path) if args.notices_path else None,
            write_notices=not bool(args.no_notices),
        )
        payload = json.dumps(res, ensure_ascii=False, indent=2)
        out_path = getattr(args, "out", None)
        if out_path:
            target = Path(out_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(payload + "\n", encoding="utf-8")
            # stdout 只留 ASCII：PowerShell 侧按 UA/ANSI 解码中文会乱码
            print(f"written {target}")
        else:
            print(payload)
        return 0

    eff_config = getattr(args, "sub_config", None) or args.config
    eff_profile = getattr(args, "sub_profile", "") or args.profile
    config = load_config(broker_path=eff_config, profile=eff_profile)

    if args.command == "init":
        return _cmd_init(config)
    if args.command == "reindex":
        return _cmd_reindex(config)
    if args.command == "search":
        return _cmd_search(config, " ".join(args.query))
    if args.command == "sections":
        return _cmd_sections(
            config,
            stale=args.stale,
            as_json=bool(args.json),
            all_sections=bool(getattr(args, "all_sections", False)),
        )
    if args.command == "status":
        return _cmd_status(config)
    if args.command == "doctor":
        return _cmd_doctor(config)
    if args.command == "links":
        if args.links_action == "check":
            return _cmd_links_check(config)
        return 2
    if args.command == "rename":
        return _cmd_rename(config, args.target, args.new_title, dry_run=bool(args.dry_run))
    if args.command == "sync-agy":
        from agentbrain.agy_rules import sync_agy_rules

        res = sync_agy_rules(config, target=args.target)
        print(f"写入 {res['path']}（{res['chars']} 字，changed={res['changed']}）")
        if res["backed_up"]:
            print("检测到非本工具生成的内容，已备份为 .md.bak-agentbrain")
        return 0
    if args.command == "review-status":
        from agentbrain.proactive import ProactiveStore

        store = ProactiveStore.from_app_config(config)
        st = store.get_status()
        st["adapters"] = store.list_adapter_cursors()
        st["runner"] = store.get_adapter_cursor("proactive_runner", "status") or {
            "last_error": None,
            "unavailable_sources": [],
        }
        st["enabled"] = bool(config.memory.proactive.enabled)
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0
    if args.command == "review-tick":
        if not config.memory.proactive.enabled:
            print(json.dumps({"enabled": False, "skipped": True}, ensure_ascii=False, indent=2))
            return 0
        from agentbrain.proactive import ProactiveStore
        from agentbrain.proactive_adapters import scan_agy_ide_roots

        store = ProactiveStore.from_app_config(config)
        ide = None
        if config.memory.proactive.agy_ide_enabled and config.memory.proactive.agy_ide_roots:
            ide = scan_agy_ide_roots(store, config.memory.proactive.agy_ide_roots, catchup=False)
        tick = store.tick()
        print(json.dumps({
            "tick": tick.__dict__,
            "ide": ide.__dict__ if ide else None,
        }, ensure_ascii=False, indent=2))
        return 0
    if args.command == "review-catchup":
        if not config.memory.proactive.enabled:
            print(json.dumps({"error": "proactive_disabled", "detail": "proactive.enabled 为 false"}, ensure_ascii=False))
            return 1
        from agentbrain.proactive import ProactiveStore
        from agentbrain.proactive_adapters import scan_agy_ide_roots

        store = ProactiveStore.from_app_config(config)
        ide = scan_agy_ide_roots(store, config.memory.proactive.agy_ide_roots, catchup=True)
        tick = store.tick(include_historical=True)
        print(json.dumps({
            "catchup": True,
            "ide": ide.__dict__,
            "tick": tick.__dict__,
        }, ensure_ascii=False, indent=2))
        return 0
    if args.command == "review-run":
        from agentbrain.proactive import ProactiveStore
        from agentbrain.proactive_runner import export_review_prompts
        from agentbrain.proactive_worker import run_worker_once

        store = ProactiveStore.from_app_config(config)
        if args.export_prompts:
            files = export_review_prompts(config, store, Path(args.export_prompts))
            print(json.dumps({"exported": [str(f) for f in files]}, ensure_ascii=False, indent=2))
            return 0
        if not config.memory.proactive.enabled:
            print("proactive.enabled 为 false，已拒绝运行模型评审（无网络调用）。")
            return 1
        res = run_worker_once(config, store, dry_run=bool(args.dry_run))
        print(json.dumps(res.__dict__ if res else {"status": "idle"}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "review-cli-event":
        if not config.memory.proactive.enabled:
            print(json.dumps({"error": "proactive_disabled", "detail": "proactive.enabled 为 false"}, ensure_ascii=False))
            return 1
        from agentbrain.proactive import ProactiveStore
        from agentbrain.proactive_adapters import ingest_cli_reference_event

        content = args.content
        if args.file:
            content = Path(args.file).read_text(encoding="utf-8")
        store = ProactiveStore.from_app_config(config)
        res = ingest_cli_reference_event(
            store,
            session_id=args.session_id,
            content=content,
            event_id=args.event_id or None,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.command == "review-reconcile-countable":
        from agentbrain.proactive import ProactiveStore

        store = ProactiveStore.from_app_config(config)
        res = store.reconcile_countable_events(force=bool(args.force))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.command == "media":
        from agentbrain.index import reindex_media_only
        from agentbrain.media import MediaError, delete_media, get_media_stats, save_media
        from agentbrain.retrieve import search_media

        action = args.media_action
        try:
            if action == "stats":
                print(json.dumps(get_media_stats(config), ensure_ascii=False, indent=2))
                return 0
            if action == "list":
                res = search_media(config, "*", media_type=args.media_type, k=args.k, can_casual=True)
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if action == "search":
                res = search_media(
                    config,
                    " ".join(args.query),
                    media_type=args.media_type,
                    k=args.k,
                    can_casual=True,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if action == "save":
                res = save_media(
                    config,
                    source_path=args.source_path,
                    title=args.title,
                    reason=args.reason,
                    visual_summary=args.summary,
                    media_type=args.media_type,
                    clip_start=args.clip_start,
                    clip_duration=args.clip_duration,
                    tags=list(args.tag or []),
                    related=list(args.related or []),
                    private=bool(args.private),
                    source_client="cli",
                    force=bool(args.force),
                )
                reindex_media_only(config)
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if action == "delete":
                res = delete_media(config, args.media_id)
                reindex_media_only(config)
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
        except MediaError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1
        return 2
    serve_rc = dispatch_serve_command(config, args)
    if serve_rc is not None:
        return serve_rc
    return 2
