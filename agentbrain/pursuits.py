"""EIG（Expected Information Gain，求知饥饿度）驱动的受控对照自主研习模块（Pursuits）。

设计目标：
1. 寄生于既有闲时漫游配额（`explore_daily_cap` 的 ~70%），零新增后台轮询或额外日配额；
2. 以 `<profile_dir>/10_Working/Activities/<slug>/` 为真实落盘工作区：
   - `index.md`：记录研习元数据、假设键、置信度 `p`、动量、步数与一句话唤醒轻语；
   - 真实手稿产物：如单变量双盲微对照的 `v1_baseline.md`、`v2_applied.md` 与 `notes.md`，
     或波普尔证伪检索的 `notes.md`；
3. 求知饥饿度打分：
   `EIG = salience * 4 * p * (1 - p) * momentum`
   当 `p ≈ 0.5`（悬念最大、最缺反例或对照印证）时自动获得最高优先级；
   一旦分不出高下转入 `waiting_dialogue` 或已验证 `verified`，动量归零，杜绝原地死循环自嗨；
4. 推进与发消息彻底解耦：默认 `share_policy = "keep_private"`（仅在对话自然触及母题/症状云时由
   `[PURSUIT_WHISPER]` 唤醒 1 行线索），仅在显式开启且达成真正验证里程碑时才允许低频入池；
5. 严格遵守真人工作退避（近 30 分钟内有真人工作轮次时自动退避）与 `SOUL.md` SHA-256 只读不变量。
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from agentbrain.atomic import atomic_write_text
from agentbrain.cognition import (
    VALID_DOMAINS,
    _as_clean_list,
    _bigram_containment,
    _clean_single_line,
    _normalize_domain,
    _strip_prefix,
    apply_cognition_operations,
    guard_soul_immutable,
    invalidate_cognition_cache,
    load_cognition_document,
)
from agentbrain.config import AppConfig, ProactiveConfigError, validate_proactive_worker_config
from agentbrain.focus_guard import _has_strong_work_signal
from agentbrain.impulse import OPENER_MODES, ImpulseStore, _META_NOISE_RE, _clean_snippet
from agentbrain.impulse_ferment import _default_model_caller
from agentbrain.index import connect_db
from agentbrain.parse import split_frontmatter
from agentbrain.proactive_clock import dt_to_us, ensure_utc

_LOGGER = logging.getLogger(__name__)

VALID_PURSUIT_KINDS = frozenset({"micro_contrast", "falsification"})
VALID_PURSUIT_STATUSES = frozenset({
    "active",
    "waiting_dialogue",
    "verified",
    "needs_recheck",
    "archived",
})
INACTIVE_GRAPH_STATUSES = frozenset({"archived"})
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff_-]+")
_URL_IN_TEXT_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)


def _resolve_agent_name(config: AppConfig) -> str:
    persona = getattr(config.memory, "persona", None)
    if persona is not None:
        name = str(getattr(persona, "agent_name", "") or "").strip()
        if name:
            return name
    prof = str(getattr(config.memory, "profile", "") or "").strip()
    if prof and prof.lower() not in ("default", "work"):
        return prof.capitalize()
    return "Assistant"


def _resolve_forbidden_self_re(config: AppConfig) -> re.Pattern[str] | None:
    persona = getattr(config.memory, "persona", None)
    if persona is not None:
        compiler = getattr(persona, "compile_forbidden_self_re", None)
        if callable(compiler):
            return compiler()
        raw = getattr(persona, "forbidden_self_pronouns", None)
        if raw is not None:
            toks = [re.escape(str(x).strip()) for x in raw if str(x).strip()]
            return re.compile("|".join(toks)) if toks else None
    return re.compile("她")


def sanitize_pursuit_slug(raw: str) -> str:
    s = str(raw or "").strip().lower()
    s = re.sub(r"[\s./:\\]+", "-", s)
    s = _SLUG_CLEAN_RE.sub("-", s)
    s = re.sub(r"-{2,}", "-", s).strip("-_")
    return s[:48] or "pursuit"


def activities_root_dir(config: AppConfig) -> Path:
    return config.profile_dir / "10_Working" / "Activities"


def compute_eig(salience: float, confidence_p: float, momentum: float = 1.0) -> float:
    """计算求知饥饿度：`EIG = salience * 4 * p * (1 - p) * momentum`。"""
    s = max(0.0, float(salience))
    m = max(0.0, float(momentum))
    p = min(0.99, max(0.01, float(confidence_p)))
    return round(s * 4.0 * p * (1.0 - p) * m, 6)


@dataclass
class PursuitRecord:
    slug: str
    title: str
    kind: str = "micro_contrast"
    domain: str = "creative"
    status: str = "active"
    hypothesis_key: str = ""
    salience: float = 0.85
    confidence_p: float = 0.50
    momentum: float = 1.0
    step_count: int = 0
    max_steps: int = 4
    motifs: list[str] = field(default_factory=list)
    transfer_hooks: list[str] = field(default_factory=list)
    inhibit_cues: list[str] = field(default_factory=list)
    artifacts: list[str] = field(default_factory=list)
    source_refs: list[str] = field(default_factory=list)
    share_policy: str = "keep_private"
    whisper_summary: str = ""
    notes_log: list[str] = field(default_factory=list)
    created: str = ""
    updated: str = ""

    @property
    def eig(self) -> float:
        if self.status not in ("active", "needs_recheck") or self.step_count >= self.max_steps:
            return 0.0
        eff_m = self.momentum * (1.1 if self.status == "needs_recheck" else 1.0)
        return compute_eig(self.salience, self.confidence_p, eff_m)


def _render_pursuit_index(rec: PursuitRecord, *, today_iso: str) -> str:
    fm = {
        "type": "working",
        "slug": rec.slug,
        "title": rec.title,
        "kind": rec.kind if rec.kind in VALID_PURSUIT_KINDS else "micro_contrast",
        "domain": _normalize_domain(rec.domain, "creative"),
        "status": rec.status if rec.status in VALID_PURSUIT_STATUSES else "active",
        "hypothesis_key": rec.hypothesis_key,
        "salience": round(float(rec.salience), 4),
        "confidence_p": round(float(rec.confidence_p), 4),
        "momentum": round(float(rec.momentum), 4),
        "step_count": int(rec.step_count),
        "max_steps": int(rec.max_steps),
        "motifs": list(rec.motifs),
        "transfer_hooks": list(rec.transfer_hooks),
        "inhibit_cues": list(rec.inhibit_cues),
        "artifacts": list(rec.artifacts),
        "source_refs": list(rec.source_refs),
        "share_policy": rec.share_policy or "keep_private",
        "created": rec.created or today_iso,
        "updated": today_iso,
    }
    fm_yaml = yaml.safe_dump(
        fm,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    ).rstrip("\n")
    whisper = _clean_single_line(rec.whisper_summary or rec.title, 88)
    lines = [
        "---",
        fm_yaml,
        "---",
        "",
        f"# {rec.title}",
        "",
        whisper,
    ]
    if rec.notes_log:
        lines.append("")
        lines.append("## 研习推进记录")
        for entry in rec.notes_log[-10:]:
            lines.append(f"- {_clean_single_line(entry, 180)}")
    lines.append("")
    return "\n".join(lines)


def parse_pursuit_index(index_path: Path) -> PursuitRecord | None:
    if not index_path.is_file():
        return None
    try:
        raw = index_path.read_text(encoding="utf-8")
    except OSError:
        return None
    fm, body = split_frontmatter(raw)
    if not isinstance(fm, dict):
        fm = {}
    slug = sanitize_pursuit_slug(str(fm.get("slug") or index_path.parent.name))
    title = _clean_single_line(fm.get("title") or slug, 90)
    kind = str(fm.get("kind") or "micro_contrast").strip().lower()
    if kind not in VALID_PURSUIT_KINDS:
        kind = "micro_contrast"
    status = str(fm.get("status") or "active").strip().lower()
    if status not in VALID_PURSUIT_STATUSES:
        status = "active"

    whisper = ""
    log_items: list[str] = []
    in_log = False
    for ln in body.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith("# "):
            continue
        if s.startswith("## "):
            in_log = "推进记录" in s or "Steps" in s
            continue
        if in_log and s.startswith("- "):
            log_items.append(s[2:].strip())
        elif not whisper and not s.startswith(("#", "<!--", "- ")):
            whisper = _clean_single_line(s, 88)

    return PursuitRecord(
        slug=slug,
        title=title,
        kind=kind,
        domain=_normalize_domain(fm.get("domain"), "creative"),
        status=status,
        hypothesis_key=str(fm.get("hypothesis_key") or "").strip(),
        salience=float(fm.get("salience", 0.85)),
        confidence_p=float(fm.get("confidence_p", 0.50)),
        momentum=float(fm.get("momentum", 1.0)),
        step_count=int(fm.get("step_count", 0)),
        max_steps=max(1, int(fm.get("max_steps", 4))),
        motifs=_as_clean_list(fm.get("motifs")),
        transfer_hooks=_as_clean_list(fm.get("transfer_hooks")),
        inhibit_cues=_as_clean_list(fm.get("inhibit_cues")),
        artifacts=_as_clean_list(fm.get("artifacts")),
        source_refs=_as_clean_list(fm.get("source_refs")),
        share_policy=str(fm.get("share_policy") or "keep_private").strip(),
        whisper_summary=whisper or title,
        notes_log=log_items,
        created=str(fm.get("created") or ""),
        updated=str(fm.get("updated") or ""),
    )


def list_pursuits(config: AppConfig, *, include_inactive: bool = False) -> list[PursuitRecord]:
    root = activities_root_dir(config)
    if not root.is_dir():
        return []
    out: list[PursuitRecord] = []
    for idx_path in sorted(root.glob("*/index.md")):
        rec = parse_pursuit_index(idx_path)
        if rec is None:
            continue
        if not include_inactive and rec.status in INACTIVE_GRAPH_STATUSES:
            continue
        out.append(rec)
    return out


def save_pursuit(
    config: AppConfig,
    rec: PursuitRecord,
    *,
    now_utc: dt.datetime | None = None,
) -> Path:
    now_dt = ensure_utc(now_utc or dt.datetime.now(dt.timezone.utc))
    today_iso = now_dt.astimezone().date().isoformat()
    rec.slug = sanitize_pursuit_slug(rec.slug)
    p_dir = activities_root_dir(config) / rec.slug
    idx_path = p_dir / "index.md"
    content = _render_pursuit_index(rec, today_iso=today_iso)
    with guard_soul_immutable(config, idx_path):
        atomic_write_text(idx_path, content)
    invalidate_cognition_cache(config)
    return idx_path


def upsert_pursuit(
    config: AppConfig,
    *,
    slug: str,
    title: str,
    kind: str = "micro_contrast",
    domain: str = "creative",
    status: str = "active",
    hypothesis_key: str = "",
    salience: float = 0.85,
    confidence_p: float = 0.50,
    momentum: float = 1.0,
    motifs: list[str] | None = None,
    transfer_hooks: list[str] | None = None,
    inhibit_cues: list[str] | None = None,
    whisper_summary: str = "",
    source_refs: list[str] | None = None,
    share_policy: str = "keep_private",
    now_utc: dt.datetime | None = None,
) -> PursuitRecord:
    clean_slug = sanitize_pursuit_slug(slug)
    idx_path = activities_root_dir(config) / clean_slug / "index.md"
    prev = parse_pursuit_index(idx_path)
    now_dt = ensure_utc(now_utc or dt.datetime.now(dt.timezone.utc))
    today_iso = now_dt.astimezone().date().isoformat()

    rec = PursuitRecord(
        slug=clean_slug,
        title=_clean_single_line(title, 90),
        kind=kind if kind in VALID_PURSUIT_KINDS else (prev.kind if prev else "micro_contrast"),
        domain=_normalize_domain(domain, prev.domain if prev else "creative"),
        status=status if status in VALID_PURSUIT_STATUSES else (prev.status if prev else "active"),
        hypothesis_key=_strip_prefix(hypothesis_key, "lens:") or (prev.hypothesis_key if prev else ""),
        salience=salience,
        confidence_p=confidence_p,
        momentum=momentum,
        step_count=prev.step_count if prev else 0,
        max_steps=prev.max_steps if prev else 4,
        motifs=list(motifs) if motifs is not None else (list(prev.motifs) if prev else []),
        transfer_hooks=list(transfer_hooks) if transfer_hooks is not None else (list(prev.transfer_hooks) if prev else []),
        inhibit_cues=list(inhibit_cues) if inhibit_cues is not None else (list(prev.inhibit_cues) if prev else []),
        artifacts=list(prev.artifacts) if prev else [],
        source_refs=list(source_refs) if source_refs is not None else (list(prev.source_refs) if prev else []),
        share_policy=share_policy or (prev.share_policy if prev else "keep_private"),
        whisper_summary=_clean_single_line(
            whisper_summary or (prev.whisper_summary if prev else title),
            88,
        ),
        notes_log=list(prev.notes_log) if prev else [],
        created=(prev.created if (prev and prev.created) else today_iso),
        updated=today_iso,
    )
    save_pursuit(config, rec, now_utc=now_dt)
    return rec


# ── 近 30 分钟真人工作退避检测 ───────────────────────────────────────────────────


def has_recent_human_work_activity(
    config: AppConfig,
    *,
    now_utc: dt.datetime | None = None,
    window_minutes: float = 30.0,
) -> bool:
    """检查近 `window_minutes` 分钟内是否发生过真人工作轮次；若是则闲时慢钟主动退避。"""
    pdb = config.proactive_db_path
    if not pdb.is_file():
        return False
    now_dt = ensure_utc(now_utc or dt.datetime.now(dt.timezone.utc))
    cutoff_us = dt_to_us(now_dt) - int(max(1.0, float(window_minutes)) * 60.0 * 1_000_000)

    extra_work: tuple[str, ...] = ()
    ret = getattr(config.memory, "retrieval", None)
    if ret is not None:
        extra_work = tuple(getattr(ret, "focus_work_keywords", ()) or ())
    clients_cfg = getattr(config.memory, "clients", {}) or {}

    try:
        with connect_db(pdb) as conn:
            tables = {
                str(r["name"])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "events" not in tables:
                return False
            rows = conn.execute(
                """
                SELECT client, content
                FROM events
                WHERE event_kind = 'human_turn'
                  AND countable = 1
                  AND occurred_at_us >= ?
                ORDER BY occurred_at_us DESC
                LIMIT 5
                """,
                (cutoff_us,),
            ).fetchall()
    except sqlite3.Error:
        return False

    for r in rows:
        client_name = str(r["client"] or "").strip()
        c_meta = clients_cfg.get(client_name)
        if isinstance(c_meta, dict):
            if str(c_meta.get("domain") or "").strip().lower() == "work" and not bool(c_meta.get("can_casual", False)):
                return True
        text = str(r["content"] or "")
        if _has_strong_work_signal(text, extra_keywords=extra_work):
            return True
    return False


# ── 求知饥饿度（EIG）自动选题器 ──────────────────────────────────────────────────


def rank_epistemic_candidates(
    config: AppConfig,
    *,
    min_eig: float = 0.25,
) -> list[dict[str, Any]]:
    """0-Token 扫描所有活跃研习课题、未决张力与待印证假设透镜，按 EIG 降序返回。"""
    candidates: list[dict[str, Any]] = []
    existing_pursuits = list_pursuits(config, include_inactive=True)
    covered_keys: set[str] = set()

    for p in existing_pursuits:
        if p.hypothesis_key:
            covered_keys.add(p.hypothesis_key)
        covered_keys.add(p.slug)
        eig_val = p.eig
        if eig_val >= min_eig:
            candidates.append(
                {
                    "source_type": "pursuit",
                    "slug": p.slug,
                    "title": p.title,
                    "kind": p.kind,
                    "domain": p.domain,
                    "hypothesis_key": p.hypothesis_key,
                    "salience": p.salience,
                    "confidence_p": p.confidence_p,
                    "momentum": p.momentum,
                    "eig": eig_val,
                    "motifs": list(p.motifs),
                    "transfer_hooks": list(p.transfer_hooks),
                    "summary": p.whisper_summary,
                }
            )

    doc = load_cognition_document(config)

    # 未决张力：p = 0.50（最大不确定度 4*p*(1-p) = 1.0）
    for t_key, tn in doc.tensions.items():
        if tn.status != "open":
            continue
        slug = sanitize_pursuit_slug(f"tension-{t_key}")
        if t_key in covered_keys or slug in covered_keys:
            continue
        kind = "micro_contrast" if tn.domain in ("creative", "daily", "shared") else "falsification"
        eig_val = compute_eig(0.88, 0.50, 1.0)
        if eig_val >= min_eig:
            candidates.append(
                {
                    "source_type": "tension",
                    "slug": slug,
                    "title": tn.title or t_key,
                    "kind": kind,
                    "domain": tn.domain,
                    "hypothesis_key": t_key,
                    "salience": 0.88,
                    "confidence_p": 0.50,
                    "momentum": 1.0,
                    "eig": eig_val,
                    "motifs": list(tn.motifs),
                    "transfer_hooks": [],
                    "summary": f"{tn.side_a} ⚡ {tn.side_b}".strip(" ⚡"),
                }
            )

    # 假设态透镜或发生摩擦待分裂的透镜
    for l_key, ln in doc.lenses.items():
        if ln.stage == "retired":
            continue
        is_target = ln.stage == "hypothesis" or ln.flag_mitosis or ln.needs_recheck
        if not is_target:
            continue
        slug = sanitize_pursuit_slug(f"study-{l_key}")
        if l_key in covered_keys or slug in covered_keys:
            continue
        p_est = (1.0 + ln.s_stat) / (2.0 + ln.s_stat + ln.f_stat)
        if ln.flag_mitosis or ln.needs_recheck:
            p_est = 0.50
        sal = 0.86 if (ln.flag_mitosis or ln.needs_recheck) else 0.82
        kind = "micro_contrast" if ln.domain in ("creative", "shared") else "falsification"
        eig_val = compute_eig(sal, p_est, 1.0)
        if eig_val >= min_eig:
            candidates.append(
                {
                    "source_type": "lens",
                    "slug": slug,
                    "title": ln.title or l_key,
                    "kind": kind,
                    "domain": ln.domain,
                    "hypothesis_key": l_key,
                    "salience": sal,
                    "confidence_p": round(p_est, 4),
                    "momentum": 1.0,
                    "eig": eig_val,
                    "motifs": list(ln.motifs),
                    "transfer_hooks": list(ln.transfer_hooks),
                    "summary": ln.body,
                }
            )

    candidates.sort(key=lambda c: (float(c["eig"]), str(c["slug"])), reverse=True)
    return candidates


# ── 两大反自嗨执行原语：受控双版本微对照 & 波普尔证伪搜索 ─────────────────────────


def _execute_micro_contrast_step(
    config: AppConfig,
    rec: PursuitRecord,
    *,
    summary_context: str,
    model_caller: Callable[[AppConfig, str, str], dict[str, Any]] | None,
    today_iso: str,
) -> dict[str, Any]:
    """执行单变量双版本微对照手稿落盘（`v1_baseline.md` vs `v2_applied.md` + `notes.md`）。"""
    agent_name = _resolve_agent_name(config)
    forbidden_re = _resolve_forbidden_self_re(config)

    v1_text = ""
    v2_text = ""
    contrast_note = ""
    verdict = "waiting_dialogue"
    whisper = ""
    extra_hooks: list[str] = []

    if model_caller is not None:
        sys_prompt = (
            f"你是我（{agent_name}）的后台受控微对照研习器。禁止自我吹捧打高分！\n"
            "请围绕给定的审美/表达/机制张力，设计同一个 100-180 字的具体微场景，严格控制单一变量写出两版对照手稿：\n"
            "- `v1_baseline`：按常规套路写（如彻底交代完结局、把道理说满或穷举分支）；\n"
            "- `v2_applied`：施加校准支点写（如停在变化起势尚未落定的临界半秒、用具体动作反差留白）；\n"
            "然后客观指出两版余韵/结构差异；若难分高下或值得听听对方直觉，将 verdict 设为 `waiting_dialogue`。\n"
            "严格输出 JSON：\n"
            '{"scene_title": "<微场景标题>", '
            '"v1_baseline": "<第1版完整草稿正文>", '
            '"v2_applied": "<第2版单变量对照草稿正文>", '
            '"contrast_observation": "<60-140字具体差异观察，不吹捧>", '
            '"whisper_summary": "<45-75字第一人称手稿摘要，供对话触及时轻声想起>", '
            '"transfer_hooks": ["<4-8个相关日常口语触发词，如写故事/短篇/两个结局/琢磨写法>"], '
            '"verdict": "waiting_dialogue|verified_milestone"}'
        )
        user_prompt = (
            f"【研习课题】{rec.title}\n"
            f"【关联假设/张力】{summary_context}\n"
            f"【结构母题】{', '.join(rec.motifs) if rec.motifs else '待提炼'}"
        )
        try:
            res = model_caller(config, sys_prompt, user_prompt)
            if isinstance(res, dict):
                v1_text = str(res.get("v1_baseline") or "").strip()
                v2_text = str(res.get("v2_applied") or "").strip()
                contrast_note = str(res.get("contrast_observation") or "").strip()
                whisper = _clean_single_line(res.get("whisper_summary") or "", 85)
                extra_hooks = _as_clean_list(res.get("transfer_hooks"), max_items=10)
                raw_v = str(res.get("verdict") or "waiting_dialogue").strip()
                if raw_v in ("waiting_dialogue", "verified_milestone"):
                    verdict = raw_v
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("pursuit micro_contrast LLM failed, using deterministic contrast: %s", exc)

    if not v1_text or not v2_text:
        v1_text = (
            f"# {rec.title} · 基线版 (v1_baseline)\n\n"
            f"围绕「{summary_context or rec.title}」的常规闭环写法：\n"
            "把前因后果彻底交代清楚，角色推门离开房间，灯光熄灭，用一句总结陈词为段落画上完整句号。"
        )
        v2_text = (
            f"# {rec.title} · 支点对照版 (v2_applied)\n\n"
            f"围绕「{summary_context or rec.title}」的单变量校准写法：\n"
            "删掉结尾解释与总结句，画面停在手指刚把门把手往下压了一半、走廊广播刚响起第一声的临界瞬间，留出最后半步呼吸缝隙。"
        )
        contrast_note = (
            "单变量对照观察：v1 交代彻底但余韵在句号处立刻消散；"
            "v2 在动作已起势但结果未落定时切停，注意力反而会在读完后继续向前延伸。暂挂起等待真实对话印证直觉。"
        )
        verdict = "waiting_dialogue"

    if forbidden_re is not None:
        if forbidden_re.search(whisper):
            whisper = ""

    if not whisper:
        whisper = _clean_single_line(
            f"10_Working/Activities/{rec.slug}/ 下已写好 v1_baseline 与 v2_applied 双版本对照手稿（{rec.title}）。",
            85,
        )

    default_story_hooks = ["写故事", "短篇", "琢磨过类似的写法", "平时也琢磨", "两个结局"]
    rec.transfer_hooks = list(dict.fromkeys(rec.transfer_hooks + extra_hooks + default_story_hooks))[:18]

    p_dir = activities_root_dir(config) / rec.slug
    v1_path = p_dir / "v1_baseline.md"
    v2_path = p_dir / "v2_applied.md"
    notes_path = p_dir / "notes.md"

    v1_doc = v1_text if v1_text.startswith("#") else f"# {rec.title} (v1_baseline)\n\n{v1_text}\n"
    v2_doc = v2_text if v2_text.startswith("#") else f"# {rec.title} (v2_applied)\n\n{v2_text}\n"
    notes_doc = (
        f"# 对照研习笔记：{rec.title}\n\n"
        f"- 日期：{today_iso}\n"
        f"- 关联支点：{summary_context or rec.hypothesis_key or rec.title}\n"
        f"- 结论状态：`{verdict}`\n\n"
        f"## 单变量差异观察\n\n{contrast_note}\n"
    )

    with guard_soul_immutable(config, v1_path):
        atomic_write_text(v1_path, v1_doc.rstrip() + "\n")
        atomic_write_text(v2_path, v2_doc.rstrip() + "\n")
        atomic_write_text(notes_path, notes_doc)

    rec.artifacts = list(dict.fromkeys(rec.artifacts + ["v1_baseline.md", "v2_applied.md", "notes.md"]))
    rec.step_count += 1
    rec.whisper_summary = whisper
    rec.status = "verified" if verdict == "verified_milestone" else "waiting_dialogue"
    rec.confidence_p = 0.78 if verdict == "verified_milestone" else 0.56
    rec.notes_log.append(f"[{today_iso}] 完成 v1_baseline.md 与 v2_applied.md 单变量微对照 -> {rec.status}")
    save_pursuit(config, rec)

    return {
        "kind": "micro_contrast",
        "slug": rec.slug,
        "status": rec.status,
        "verdict": verdict,
        "artifacts": list(rec.artifacts),
        "dir": str(p_dir),
        "whisper_summary": rec.whisper_summary,
    }


def _execute_falsification_step(
    config: AppConfig,
    rec: PursuitRecord,
    *,
    summary_context: str,
    model_caller: Callable[[AppConfig, str, str], dict[str, Any]] | None,
    search_fn: Callable[..., list[dict[str, Any]]] | None,
    today_iso: str,
) -> dict[str, Any]:
    """执行波普尔证伪检索：主动构造能推翻当前猜想的反例查询，落盘 `notes.md` 并更新假设边界。"""
    agent_name = _resolve_agent_name(config)
    counter_query = f"{rec.title} 反例 边界失效 什么时候不适用"
    fallback_queries = [f"{rec.title} counterexample limitation"]

    if model_caller is not None:
        sys_prompt = (
            f"你是我（{agent_name}）的波普尔证伪研习器。禁止搜顺风支持材料！\n"
            "针对当前猜想，请专门构造一条寻找『反例、失效边界或相反场景同样成立』的搜索词，严格输出 JSON：\n"
            '{"counter_query": "<找反例的主搜索词>", "fallback_queries": ["<跨语种反例补查词>"]}'
        )
        try:
            q_res = model_caller(config, sys_prompt, f"【待证伪猜想】{rec.title}\n{summary_context}")
            if isinstance(q_res, dict) and str(q_res.get("counter_query") or "").strip():
                counter_query = _clean_snippet(str(q_res["counter_query"]), 80)
                fallback_queries = [
                    _clean_snippet(str(x), 80)
                    for x in (q_res.get("fallback_queries") or [])
                    if _clean_snippet(str(x), 80)
                ][:2]
        except Exception:  # noqa: BLE001
            pass

    items: list[dict[str, Any]] = []
    try:
        from agentbrain.explorer import resolve_search_credentials, smart_multilingual_search

        creds = resolve_search_credentials(config)
        if search_fn is not None or any(
            creds.get(k) for k in ("BRAVE_SEARCH_API_KEY", "FIRECRAWL_API_KEY", "EXA_API_KEY")
        ):
            items, _meta = smart_multilingual_search(
                counter_query,
                fallback_queries,
                is_news=False,
                creds=creds,
                seen_urls=set(),
                allow_exa=False,
                search_fn=search_fn,
            )
    except Exception:  # noqa: BLE001
        items = []

    snippets = [
        f"- {_URL_IN_TEXT_RE.sub('', str(it.get('title') or '')).strip()}：{_URL_IN_TEXT_RE.sub('', str(it.get('snippet') or '')).strip()}"
        for it in items[:3]
        if str(it.get("title") or "").strip()
    ]

    boundary_finding = (
        f"证伪检索词：「{counter_query}」。"
        + (
            f" 检索到 {len(snippets)} 条外部反例线索，提示该判断需补充前置适用边界，不可泛化为无条件铁律。"
            if snippets
            else " 暂未接入外部反例网页，已标注边界约束待后续真人交互锚点印证。"
        )
    )

    if model_caller is not None and snippets:
        digest_sys = (
            f"你是我（{agent_name}）的反例边界提炼器。根据搜到的反例线索，指出原猜想在什么边界下会失效，严格输出 JSON：\n"
            '{"boundary_finding": "<60-130字反例与失效边界结论，绝不含URL>", '
            '"inhibit_cues": ["<2-5个失效边界触发词>"]}'
        )
        try:
            d_res = model_caller(
                config,
                digest_sys,
                f"【原猜想】{rec.title} ({summary_context})\n【反例线索】\n" + "\n".join(snippets),
            )
            if isinstance(d_res, dict) and str(d_res.get("boundary_finding") or "").strip():
                boundary_finding = _URL_IN_TEXT_RE.sub("", str(d_res["boundary_finding"])).strip()
                new_inh = _as_clean_list(d_res.get("inhibit_cues"), max_items=6)
                rec.inhibit_cues = list(dict.fromkeys(rec.inhibit_cues + new_inh))[:12]
        except Exception:  # noqa: BLE001
            pass

    p_dir = activities_root_dir(config) / rec.slug
    notes_path = p_dir / "notes.md"
    evidence_block = "\n".join(snippets) if snippets else "- （本地边界推演，等待真实交互锚点进一步检验）"
    notes_doc = (
        f"# 波普尔证伪笔记：{rec.title}\n\n"
        f"- 日期：{today_iso}\n"
        f"- 反例查询：{counter_query}\n\n"
        f"## 反例线索摘录（已脱链）\n\n{evidence_block}\n\n"
        f"## 边界校准结论\n\n{boundary_finding}\n"
    )
    with guard_soul_immutable(config, notes_path):
        atomic_write_text(notes_path, notes_doc)

    # 自主研习回写认知层必须带 has_human_source=False（严格受防自激幻觉防火墙约束！）
    if rec.hypothesis_key and rec.inhibit_cues:
        doc = load_cognition_document(config)
        existing_ln = doc.lenses.get(rec.hypothesis_key)
        if existing_ln is not None:
            apply_cognition_operations(
                config,
                [
                    {
                        "op_type": "lens_upsert",
                        "lens_key": existing_ln.lens_key,
                        "title": existing_ln.title,
                        "domain": existing_ln.domain,
                        "body": existing_ln.body,
                        "motifs": existing_ln.motifs,
                        "transfer_hooks": existing_ln.transfer_hooks,
                        "inhibit_cues": list(dict.fromkeys(existing_ln.inhibit_cues + rec.inhibit_cues)),
                        "source_refs": [f"pursuit:{rec.slug}"],
                    }
                ],
                has_human_source=False,
            )

    rec.artifacts = list(dict.fromkeys(rec.artifacts + ["notes.md"]))
    rec.step_count += 1
    rec.status = "waiting_dialogue"
    rec.confidence_p = 0.55
    rec.whisper_summary = _clean_single_line(
        f"后台在 Activities/{rec.slug}/ 做了反例边界查验：{boundary_finding}",
        85,
    )
    rec.notes_log.append(f"[{today_iso}] 执行波普尔证伪检索（{counter_query}）-> waiting_dialogue")
    save_pursuit(config, rec)

    return {
        "kind": "falsification",
        "slug": rec.slug,
        "status": rec.status,
        "counter_query": counter_query,
        "candidates_found": len(items),
        "artifacts": list(rec.artifacts),
        "dir": str(p_dir),
        "whisper_summary": rec.whisper_summary,
    }


def run_pursuit_step(
    config: AppConfig,
    candidate: dict[str, Any] | None = None,
    *,
    store: ImpulseStore | None = None,
    now_utc: dt.datetime | None = None,
    model_caller: Callable[[AppConfig, str, str], dict[str, Any]] | None = None,
    search_fn: Callable[..., list[dict[str, Any]]] | None = None,
    force: bool = False,
    share_on_milestone: bool = False,
) -> dict[str, Any]:
    """执行单步有界 EIG 自主研习（默认 `keep_private` 零打扰落盘手稿）。"""
    now_dt = ensure_utc(now_utc or dt.datetime.now(dt.timezone.utc))
    today_iso = now_dt.astimezone().date().isoformat()

    if not force and has_recent_human_work_activity(config, now_utc=now_dt, window_minutes=30.0):
        return {
            "ok": True,
            "executed": False,
            "impulse_added": 0,
            "skipped_reason": "recent_human_work_backoff",
        }

    picked = candidate
    if picked is None:
        ranked = rank_epistemic_candidates(config)
        if not ranked:
            return {
                "ok": True,
                "executed": False,
                "impulse_added": 0,
                "skipped_reason": "no_high_eig_candidate",
            }
        picked = ranked[0]

    active_caller = model_caller
    if active_caller is None and config.memory.proactive.enabled:
        try:
            validate_proactive_worker_config(config.memory.proactive)
            active_caller = _default_model_caller
        except ProactiveConfigError:
            active_caller = None

    rec = upsert_pursuit(
        config,
        slug=str(picked["slug"]),
        title=str(picked["title"]),
        kind=str(picked.get("kind") or "micro_contrast"),
        domain=str(picked.get("domain") or "creative"),
        status="active",
        hypothesis_key=str(picked.get("hypothesis_key") or ""),
        salience=float(picked.get("salience", 0.85)),
        confidence_p=float(picked.get("confidence_p", 0.50)),
        momentum=float(picked.get("momentum", 1.0)),
        motifs=list(picked.get("motifs") or []),
        transfer_hooks=list(picked.get("transfer_hooks") or []),
        whisper_summary=str(picked.get("summary") or picked["title"]),
        now_utc=now_dt,
    )

    summary_ctx = str(picked.get("summary") or rec.whisper_summary)
    if rec.kind == "falsification":
        step_out = _execute_falsification_step(
            config,
            rec,
            summary_context=summary_ctx,
            model_caller=active_caller,
            search_fn=search_fn,
            today_iso=today_iso,
        )
    else:
        step_out = _execute_micro_contrast_step(
            config,
            rec,
            summary_context=summary_ctx,
            model_caller=active_caller,
            today_iso=today_iso,
        )

    # 推进与发消息默认彻底解耦（keep_private）；仅显式开启且达成 verified 里程碑才允许入念头池
    impulse_added = 0
    allow_share = bool(share_on_milestone or rec.share_policy == "milestone_impulse")
    if allow_share and step_out.get("status") == "verified":
        spark = _URL_IN_TEXT_RE.sub("", step_out.get("whisper_summary") or "").strip()
        forbidden_re = _resolve_forbidden_self_re(config)
        if (
            len(spark) >= 12
            and not _META_NOISE_RE.search(spark)
            and (forbidden_re is None or not forbidden_re.search(spark))
        ):
            target_store = store or ImpulseStore.from_app_config(config)
            meta_mode = OPENER_MODES["quick_choice"]
            cid = target_store.enqueue_impulse(
                topic_type="ongoing_thread",
                title=rec.title[:60],
                grounding=f"pursuit:{rec.slug}:step:{rec.step_count}",
                context_bundle={
                    "summary": spark,
                    "background": [],
                    "pursuit_slug": rec.slug,
                    "no_link": True,
                },
                salience=0.78,
                trigger_hint="any",
                ttl_hours=48.0,
                requires_casual=True,
                opener_mode="quick_choice",
                energy_level=meta_mode["energy_level"],
                now_utc=now_dt,
            )
            if cid is not None:
                impulse_added = 1

    return {
        "ok": True,
        "executed": True,
        "eig": float(picked.get("eig", 0.0)),
        "impulse_added": impulse_added,
        **step_out,
    }


def flag_pursuits_for_retraction(
    config: AppConfig,
    *,
    note_path: str = "",
    section_key: str = "",
    old_text: str = "",
) -> int:
    """当底层事实被纠正或覆写时，将引用该旧事实的研习课题置为 `needs_recheck`。"""
    flagged = 0
    for rec in list_pursuits(config, include_inactive=False):
        if rec.status == "needs_recheck":
            continue
        ref_blob = " ".join(rec.source_refs + [rec.hypothesis_key])
        hit_ref = bool(
            (note_path and note_path in ref_blob)
            or (section_key and section_key in ref_blob)
        )
        hit_text = _bigram_containment(f"{rec.title} {rec.whisper_summary}", old_text) >= 0.42
        if hit_ref or hit_text:
            rec.status = "needs_recheck"
            save_pursuit(config, rec)
            flagged += 1
    return flagged
