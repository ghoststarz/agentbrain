"""SERA v2.1（Synaptic Emergence & Reflective Agency）突触涌现与慢脑编译引擎。

核心职责：
1. 以人类可读可改的 `<profile_dir>/20_LongTerm/Entities/<cognition_file>`（默认 `COGNITION.md`）为认知真源，
   分 `## 核心支点 (Axioms)`、`## 认知透镜 (Lenses)`、`## 未决张力 (Open Tensions)` 三节受管维护；
2. 构建动态双极突触图谱：融合主库 `notes/chunks`、情景表 `diary_entries`、漫游记录 `EXPLORE_LOG.md`、
   认知透镜/公理、活跃研习手稿 `10_Working/Activities/*/index.md`、Motif-IDF 二部折叠共振桥、
   互斥兄弟透镜侧向抑制边，以及原子快照于 `10_Working/.state/synapses.json` 的 Oja 赫布突触；
3. 前台快脑（0 LLM 调用，3,000 节点 `< 2 ms`）：
   - `recall_cognitive_overlay`：IDF 词面种子 + 6 字窗口否定前缀守卫的 `transfer_hooks` 匹配 +
     会话短时程激活余温栈 `a_trace`（支持工作/日常挂起与恢复） + 4 步活跃前沿稀疏 Signed PPR
     （赢家通吃差分侧向抑制 `max(0, a_u - a_v)`） + `Beta(2+S, 1+F)` 可靠性加权；
     严格死守 `stance_block <= 220` 字（至多 2 条透镜）、`pursuit_block <= 100` 字、`focused_work` 物理断路；
   - `observe_turn_feedback`：下一轮 0-Token 信用分配（顺畅延续 -> `S += 0.5` + Oja 行封顶 `<= 1.50` 赫布强化；
     摩擦纠错 -> `F += 1.5`，满足 `F >= 1.5` 且失败占比 `>= 0.28` 时标记有丝分裂）；
4. 后台慢脑编译与稳态防退化：
   - `build_crucible_context`：0-Token 组装 `<cognitive_crucible>`（未决张力 / 预测误差反差对 /
     Koestler 异质双轨碰撞 `B(A, B)` / 周度已验证透镜连通核）；
   - `apply_cognition_operations`：投影 `tension_capture`、`lens_upsert`、`lens_split`、`axiom_crystallize`，
     死守 `SOUL.md` SHA-256 只读锁与真人锚点晋升铁壁（`has_human_source=False` 永不晋升 `validated`）；
   - `run_nightly_homeostasis`：赫布权重 `0.96` 衰减 + `< 0.025` 弱边裁剪 + 超 21 天未获双真人锚点假设退役；
   - `notify_retraction`：事实撤回/覆写时级联标记相关假设与研习手稿 `needs_recheck`。
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import logging
import math
import re
import sqlite3
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

import yaml

from agentbrain.atomic import atomic_write_json, atomic_write_text
from agentbrain.config import AppConfig
from agentbrain.index import connect_db
from agentbrain.parse import split_frontmatter
from agentbrain.proactive_clock import ensure_utc
from agentbrain.segment import CJK_STOP_TOKENS, segment_for_index, segment_query, segment_text

_LOGGER = logging.getLogger(__name__)

MANAGED_START = "<!-- agentbrain:managed:start -->"
MANAGED_END = "<!-- agentbrain:managed:end -->"

AXIOMS_HEADING = "## 核心支点 (Axioms)"
LENSES_HEADING = "## 认知透镜 (Lenses)"
TENSIONS_HEADING = "## 未决张力 (Open Tensions)"

VALID_DOMAINS = frozenset({"work", "daily", "creative", "shared"})
VALID_STAGES = frozenset({"hypothesis", "validated", "retired"})

MAX_LENS_BODY_CHARS = 110
MAX_STANCE_BLOCK_CHARS = 220
MAX_PURSUIT_BLOCK_CHARS = 100
MAX_TRAJECTORY_LINES = 2
OJA_ROW_CAP = 1.50
HYPOTHESIS_STAGE_CAP = 0.65

# 6 字窗口否定前缀守卫（拦截「还没想好定稿」「不到定稿」「没拍个板」等假阳性触发）
_NEGATION_PREFIX_RE = re.compile(
    r"(?:还没|尚未|不是|不到|并非|别急着|先不|没到|不想|不要)[^，。！？,.!?]{0,4}$"
    r"|没[^，。！？,.!?]{0,2}$"
)

# 2–4 字中文 cue 的口语轻量夹字（拍板 ↔ 拍个板 / 定下来 ↔ 定了下来）
_LIGHT_CUE_GAP = r"(?:一下|个|下|了|着|一)?"
_CUE_PATTERN_CACHE: dict[str, re.Pattern[str] | None] = {}

# 显式恢复挂起域语境的口语线索
_RESUME_CUE_RE = re.compile(
    r"回到刚才|接着刚才|继续刚才|回到之前|刚才那(?:个|两个|两版|版|篇|条)"
)

# 前台 0-Token 信用分配：切话题重置 vs 摩擦/纠错
_TOPIC_SWITCH_RE = re.compile(
    r"先停一下|插个正事|换个话题|先不说这个|另外问个|顺便查下|扯远了"
)
_FRICTION_FEEDBACK_RE = re.compile(
    r"不对|其实不是|说反了|记错了|搞错了|并不是|不是这个意思|理解错了|方向偏了"
    r"|别急着(?:挑|给|下结论|列|改|评)|其实还没想好|我还没想好|不用给我列|反而是|不是让你"
)

# 睡眠期 0-Token 原始事件惊奇/预测误差与行为反差探测器
_SURPRISE_EPISODE_RE = re.compile(
    r"推翻|原本以为|当时以为|以前以为|原以为|其实是|反而是|并不是|并非单纯|没想到|出乎意料|真凶是|碰壁"
)
_PUSHBACK_EPISODE_RE = re.compile(
    r"还没想好|挑刺|碰壁|列了.*?(?:缺陷|问题|毛病)|太早下结论|掐灭|不想听建议"
)
_PRAISE_EPISODE_RE = re.compile(
    r"最省心|获赞|直接拍板|拍板.*?(?:省心|好|准)|反馈不错|夸的是|最亮眼|效果很稳"
)

# 跨领域抽象结构原型词表（纯结构/张力维度，零具体业务/测试名词，用于冷启动二跳结构共振）
_LATENT_STRUCTURAL_MOTIFS: dict[str, tuple[str, ...]] = {
    "临界悬停感": (
        "悬停", "临界", "尚未落", "未落定", "前几秒", "前一秒", "刚响", "起势", "停顿镜头", "悬停切", "变化前"
    ),
    "留白与未落定": (
        "留白", "未完成", "呼吸缝隙", "戛然", "停在", "余韵", "想象空间", "半步"
    ),
    "探索与决断分寸": (
        "草图", "初稿", "起笔", "探索", "生发", "定稿", "拍板", "决断", "终稿", "成型方案"
    ),
    "正交组合涌现": (
        "融卡", "自由融合", "正交", "基础标签", "原子属性", "组合涌现", "固定科技树", "死分支"
    ),
    "具体动作与微瑕活人感": (
        "播音腔", "呼吸颗粒", "气息停顿", "微瑕", "活人", "抽象大词", "总结金句", "动作反差", "说教"
    ),
    "先查真实生效路径": (
        "没生效", "默认字符串", "真实加载", "覆盖路径", "真凶是", "读取路径"
    ),
    "幂等与状态机边界": (
        "幂等", "防重扣", "重复扣款", "状态机", "idempotency"
    ),
}

_SELF_GENERATED_REF_PREFIXES = (
    "wander:",
    "explore:",
    "pursuit:",
    "self:",
    "activity:",
    "crucible:",
    "state:",
)

_SERA_AXIOM_COMMENT_RE = re.compile(r"^<!--\s*sera_axiom:\s*(\{.*\})\s*-->$")
_SERA_LENS_COMMENT_RE = re.compile(r"^<!--\s*sera_lens:\s*(\{.*\})\s*-->$")
_SERA_TENSION_COMMENT_RE = re.compile(r"^<!--\s*sera_tension:\s*(\{.*\})\s*-->$")
_SECTION_KEY_COMMENT_RE = re.compile(r"^<!--\s*section_key:\s*(.+?)\s*-->$")
_EXPLORE_BULLET_RE = re.compile(r"^-\s*\*\*\[(?P<hm>[^\]]+)\]\s*(?P<title>.+?)\*\*\s*$")


# ── 1. 基础守卫、路径解析与否定前缀匹配 ─────────────────────────────────────────


def _colloquial_cue_pattern(cue: str) -> re.Pattern[str] | None:
    """为 2–4 字纯中文 cue 生成允许字间夹入 1 个轻量助词/量词的正则。"""
    if cue in _CUE_PATTERN_CACHE:
        return _CUE_PATTERN_CACHE[cue]
    pat: re.Pattern[str] | None = None
    if 2 <= len(cue) <= 4 and all("\u4e00" <= ch <= "\u9fff" for ch in cue):
        pat = re.compile(_LIGHT_CUE_GAP.join(re.escape(ch) for ch in cue))
    _CUE_PATTERN_CACHE[cue] = pat
    return pat


def has_unnegated_cue(text_lower: str, cue: str) -> bool:
    """检查 cue 是否在文本中以非否定姿态出现（6 字符前向否定窗口守卫）。

    2–4 字纯中文 cue 额外支持轻度口语夹字（「拍板」↔「拍个板」「定下来」↔「定了下来」）；
    否定前缀始终映射回原句命中起点，防止「没拍个板」借归一化绕过守卫。
    """
    c = str(cue or "").strip().lower()
    if not c:
        return False
    start = 0
    while True:
        idx = text_lower.find(c, start)
        if idx < 0:
            break
        prefix = text_lower[max(0, idx - 6) : idx]
        if not _NEGATION_PREFIX_RE.search(prefix):
            return True
        start = idx + len(c)
    pat = _colloquial_cue_pattern(c)
    if pat is not None:
        for m in pat.finditer(text_lower):
            prefix = text_lower[max(0, m.start() - 6) : m.start()]
            if not _NEGATION_PREFIX_RE.search(prefix):
                return True
    return False


def _normalize_domain(raw: Any, fallback: str = "shared") -> str:
    val = str(raw or "").strip().lower()
    if val == "personal":
        return "daily"
    if val in VALID_DOMAINS:
        return val
    return fallback if fallback in VALID_DOMAINS else "shared"


def _normalize_stage(raw: Any, fallback: str = "hypothesis") -> str:
    val = str(raw or "").strip().lower()
    if val in VALID_STAGES:
        return val
    return fallback if fallback in VALID_STAGES else "hypothesis"


def _strip_prefix(key: str, prefix: str) -> str:
    s = str(key or "").strip()
    if s.lower().startswith(prefix.lower()):
        s = s[len(prefix) :].strip()
    return s


def _clean_single_line(text: Any, max_chars: int = 0) -> str:
    cleaned = " ".join(str(text or "").split()).strip()
    if max_chars > 0 and len(cleaned) > max_chars:
        return cleaned[: max_chars - 1].rstrip() + "…"
    return cleaned


def _as_clean_list(raw: Any, *, max_items: int = 24) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = [p.strip() for p in re.split(r"[、，,;；\n]+", raw) if p.strip()]
    elif isinstance(raw, (list, tuple, set)):
        parts = [str(x).strip() for x in raw if str(x).strip()]
    else:
        parts = []
    seen: set[str] = set()
    out: list[str] = []
    for item in parts:
        clean = item.strip("` ")
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
            if len(out) >= max_items:
                break
    return out


def cognition_note_path(config: AppConfig) -> Path:
    """解析认知真源笔记路径（优先读 `config.memory.persona.cognition_file`，默认 `COGNITION.md`）。"""
    persona = getattr(config.memory, "persona", None)
    fname = ""
    if persona is not None:
        fname = str(getattr(persona, "cognition_file", "") or "").strip()
    if not fname:
        fname = "COGNITION.md"
    safe_name = Path(fname).name
    if not safe_name.lower().endswith(".md"):
        safe_name = f"{safe_name}.md"
    if safe_name.lower() == "soul.md":
        raise PermissionError("cognition_file 严禁指向 SOUL.md")
    return config.profile_dir / "20_LongTerm" / "Entities" / safe_name


def synapses_state_path(config: AppConfig) -> Path:
    """返回 Oja 赫布共激活突触权重的原子快照路径。"""
    return config.profile_dir / "10_Working" / ".state" / "synapses.json"


def compute_soul_sha256(config: AppConfig) -> str | None:
    """计算 `SOUL.md` 当前字节级 SHA-256 哈希（未配置或不存在时返回 None）。"""
    soul_path = getattr(config.broker, "soul_path", None)
    if soul_path is None:
        return None
    p = Path(soul_path)
    if not p.is_file():
        return None
    return hashlib.sha256(p.read_bytes()).hexdigest()


@contextlib.contextmanager
def guard_soul_immutable(config: AppConfig, target_path: Path | None = None) -> Iterator[str | None]:
    """硬不变量守卫：任何写入前后强制校验 `SOUL.md` SHA-256 零改动，严禁触碰 `SOUL.md`。"""
    soul_path = getattr(config.broker, "soul_path", None)
    if target_path is not None:
        if target_path.name.lower() == "soul.md":
            raise PermissionError(f"禁止写入只读灵魂文件: {target_path}")
        if soul_path is not None and Path(target_path).resolve() == Path(soul_path).resolve():
            raise PermissionError(f"禁止写入只读灵魂文件: {target_path}")

    sha_before = compute_soul_sha256(config)
    yield sha_before
    sha_after = compute_soul_sha256(config)
    if sha_before != sha_after:
        raise RuntimeError(
            f"SOUL.md SHA-256 只读不变量被破坏: before={sha_before!r}, after={sha_after!r}"
        )


# ── 2. COGNITION.md 结构化真源模型、解析与渲染 ──────────────────────────────────


@dataclass
class AxiomRecord:
    axiom_key: str
    title: str
    domain: str = "shared"
    body: str = ""
    supporting_lenses: list[str] = field(default_factory=list)
    motifs: list[str] = field(default_factory=list)
    created: str = ""
    updated: str = ""


@dataclass
class LensRecord:
    lens_key: str
    title: str
    domain: str = "shared"
    stage: str = "hypothesis"
    human_anchors: int = 0
    s_stat: float = 1.0
    f_stat: float = 0.0
    motifs: list[str] = field(default_factory=list)
    transfer_hooks: list[str] = field(default_factory=list)
    inhibit_cues: list[str] = field(default_factory=list)
    inhibit_lenses: list[str] = field(default_factory=list)
    body: str = ""
    source_refs: list[str] = field(default_factory=list)
    trajectory: list[str] = field(default_factory=list)
    created: str = ""
    updated: str = ""
    flag_mitosis: bool = False
    needs_recheck: bool = False


@dataclass
class TensionRecord:
    tension_key: str
    title: str
    domain: str = "shared"
    status: str = "open"
    side_a: str = ""
    side_b: str = ""
    motifs: list[str] = field(default_factory=list)
    source_refs: list[str] = field(default_factory=list)
    created: str = ""


@dataclass
class CognitionDocument:
    frontmatter: dict[str, Any] = field(default_factory=dict)
    axioms: dict[str, AxiomRecord] = field(default_factory=dict)
    lenses: dict[str, LensRecord] = field(default_factory=dict)
    tensions: dict[str, TensionRecord] = field(default_factory=dict)


def _default_cognition_frontmatter(today_iso: str) -> dict[str, Any]:
    return {
        "type": "entity",
        "title": "认知拓扑与涌现透镜",
        "summary": "睡眠编译期沉淀的核心世界观支点（Axioms）、跨领域认知透镜（Lenses）与未决张力（Open Tensions）。",
        "domain": "shared",
        "proactive_owned": True,
        "status": "active",
        "created": today_iso,
        "updated": today_iso,
    }


def render_cognition_markdown(doc: CognitionDocument, *, today_iso: str) -> str:
    """将 CognitionDocument 序列化为规范、Obsidian 友好且可无损往返的 Markdown。"""
    fm = dict(_default_cognition_frontmatter(today_iso))
    for k, v in (doc.frontmatter or {}).items():
        fm[k] = v
    fm["type"] = "entity"
    fm["domain"] = _normalize_domain(fm.get("domain"), "shared")
    fm["proactive_owned"] = True
    fm.setdefault("created", today_iso)
    fm["updated"] = today_iso

    fm_yaml = yaml.safe_dump(
        fm,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    ).rstrip("\n")

    title_h1 = str(fm.get("title") or "认知拓扑与涌现透镜").strip()
    lines: list[str] = [
        "---",
        fm_yaml,
        "---",
        "",
        f"# {title_h1}",
        "",
        MANAGED_START,
        AXIOMS_HEADING,
    ]

    for ax_key in sorted(doc.axioms.keys()):
        ax = doc.axioms[ax_key]
        clean_key = _strip_prefix(ax.axiom_key, "axiom:")
        clean_key = _strip_prefix(clean_key, "axiom.")
        meta = {
            "axiom_key": clean_key,
            "domain": _normalize_domain(ax.domain, "shared"),
            "supporting_lenses": [_strip_prefix(x, "lens:") for x in ax.supporting_lenses],
            "motifs": list(ax.motifs),
            "created": ax.created or today_iso,
            "updated": ax.updated or today_iso,
        }
        lines.append("")
        lines.append(f"### {_clean_single_line(ax.title or clean_key, 80)}")
        lines.append(f"<!-- section_key: axiom.{clean_key} -->")
        lines.append(f"<!-- sera_axiom: {json.dumps(meta, ensure_ascii=False)} -->")
        lines.append("")
        lines.append(_clean_single_line(ax.body, 220))
        if meta["supporting_lenses"]:
            joined = "、".join(f"`{x}`" for x in meta["supporting_lenses"])
            lines.append(f"- 支撑透镜：{joined}")

    lines.append("")
    lines.append(LENSES_HEADING)

    for l_key in sorted(doc.lenses.keys()):
        ln = doc.lenses[l_key]
        clean_key = _strip_prefix(ln.lens_key, "lens:")
        clean_body = _clean_single_line(ln.body, MAX_LENS_BODY_CHARS)
        traj_lines = [
            _clean_single_line(re.sub(r"^>\s*(?:演化轨迹[：:]\s*)?", "", t), 90)
            for t in (ln.trajectory or [])
            if _clean_single_line(t)
        ][:MAX_TRAJECTORY_LINES]
        meta = {
            "lens_key": clean_key,
            "domain": _normalize_domain(ln.domain, "shared"),
            "stage": _normalize_stage(ln.stage, "hypothesis"),
            "human_anchors": max(0, int(ln.human_anchors)),
            "S": round(max(0.0, float(ln.s_stat)), 3),
            "F": round(max(0.0, float(ln.f_stat)), 3),
            "motifs": list(ln.motifs),
            "transfer_hooks": list(ln.transfer_hooks),
            "inhibit_cues": list(ln.inhibit_cues),
            "inhibit_lenses": [_strip_prefix(x, "lens:") for x in ln.inhibit_lenses if _strip_prefix(x, "lens:") != clean_key],
            "source_refs": list(ln.source_refs)[:24],
            "created": ln.created or today_iso,
            "updated": ln.updated or today_iso,
            "flag_mitosis": bool(ln.flag_mitosis),
            "needs_recheck": bool(ln.needs_recheck),
        }
        lines.append("")
        lines.append(f"### {_clean_single_line(ln.title or clean_key, 80)}")
        lines.append(f"<!-- section_key: lens.{clean_key} -->")
        lines.append(f"<!-- sera_lens: {json.dumps(meta, ensure_ascii=False)} -->")
        lines.append("")
        lines.append(clean_body)
        flags_txt = ""
        if meta["flag_mitosis"]:
            flags_txt += " · 待分裂校准"
        if meta["needs_recheck"]:
            flags_txt += " · 待复核"
        lines.append(
            f"- 领域与阶段：`{meta['domain']}` · `{meta['stage']}`"
            f"（真人锚点 {meta['human_anchors']} | S={meta['S']}, F={meta['F']}{flags_txt}）"
        )
        if meta["motifs"]:
            lines.append(f"- 结构母题：{'、'.join(meta['motifs'])}")
        if meta["transfer_hooks"]:
            lines.append(f"- 跨域症状云：{'、'.join(meta['transfer_hooks'])}")
        if meta["inhibit_cues"]:
            lines.append(f"- 边界抑制词：{'、'.join(meta['inhibit_cues'])}")
        if meta["inhibit_lenses"]:
            lines.append(f"- 互斥透镜：{'、'.join(f'`{x}`' for x in meta['inhibit_lenses'])}")
        if meta["source_refs"]:
            lines.append(f"- 来源锚点：{'、'.join(f'`{x}`' for x in meta['source_refs'][:8])}")
        for idx_t, t_line in enumerate(traj_lines):
            prefix = "> 演化轨迹：" if idx_t == 0 else "> "
            lines.append(f"{prefix}{t_line}")

    lines.append("")
    lines.append(TENSIONS_HEADING)

    for t_key in sorted(doc.tensions.keys()):
        tn = doc.tensions[t_key]
        if tn.status != "open":
            continue
        clean_key = _strip_prefix(tn.tension_key, "tension:")
        clean_key = _strip_prefix(clean_key, "tension.")
        meta = {
            "tension_key": clean_key,
            "domain": _normalize_domain(tn.domain, "shared"),
            "status": tn.status,
            "side_a": _clean_single_line(tn.side_a, 140),
            "side_b": _clean_single_line(tn.side_b, 140),
            "motifs": list(tn.motifs),
            "source_refs": list(tn.source_refs)[:16],
            "created": tn.created or today_iso,
        }
        lines.append("")
        lines.append(f"### {_clean_single_line(tn.title or clean_key, 80)}")
        lines.append(f"<!-- section_key: tension.{clean_key} -->")
        lines.append(f"<!-- sera_tension: {json.dumps(meta, ensure_ascii=False)} -->")
        lines.append("")
        if meta["side_a"]:
            lines.append(f"- 旧印象 A：{meta['side_a']}")
        if meta["side_b"]:
            lines.append(f"- 新反例 B：{meta['side_b']}")
        if meta["motifs"]:
            lines.append(f"- 关联母题：{'、'.join(meta['motifs'])}")

    lines.append(MANAGED_END)
    lines.append("")
    return "\n".join(lines)


def ensure_cognition_note(config: AppConfig, *, now_utc: dt.datetime | None = None) -> Path:
    """确保 `COGNITION.md` 存在；若不存在则原子创建干净初始受管笔记。"""
    path = cognition_note_path(config)
    if path.is_file():
        return path
    now_dt = ensure_utc(now_utc or dt.datetime.now(dt.timezone.utc))
    today_iso = now_dt.astimezone().date().isoformat()
    empty_doc = CognitionDocument(frontmatter=_default_cognition_frontmatter(today_iso))
    content = render_cognition_markdown(empty_doc, today_iso=today_iso)
    with guard_soul_immutable(config, path):
        atomic_write_text(path, content)
    invalidate_cognition_cache(config)
    return path


def parse_cognition_markdown(raw_text: str) -> CognitionDocument:
    """解析 `COGNITION.md`，同时尊重结构化注释与人类在 Obsidian 中对正文的直接手改。"""
    normalized = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n")
    fm, body = split_frontmatter(normalized)
    doc = CognitionDocument(frontmatter=dict(fm) if isinstance(fm, dict) else {})

    section_mode = ""
    cur_h3: str | None = None
    cur_lines: list[str] = []

    def _flush_block() -> None:
        nonlocal cur_h3, cur_lines
        if cur_h3 is None or not section_mode:
            cur_h3 = None
            cur_lines = []
            return
        heading = cur_h3.strip()
        block_lines = list(cur_lines)
        cur_h3 = None
        cur_lines = []

        sec_key = ""
        meta_json: dict[str, Any] = {}
        body_paragraphs: list[str] = []
        bullets: dict[str, str] = {}
        traj: list[str] = []

        for raw_ln in block_lines:
            s = raw_ln.strip()
            if not s or s in (MANAGED_START, MANAGED_END):
                continue
            m_sk = _SECTION_KEY_COMMENT_RE.match(s)
            if m_sk:
                sec_key = m_sk.group(1).strip()
                continue
            for rx in (_SERA_AXIOM_COMMENT_RE, _SERA_LENS_COMMENT_RE, _SERA_TENSION_COMMENT_RE):
                m_meta = rx.match(s)
                if m_meta:
                    try:
                        parsed = json.loads(m_meta.group(1))
                        if isinstance(parsed, dict):
                            meta_json = parsed
                    except json.JSONDecodeError:
                        pass
                    break
            else:
                if s.startswith("<!--"):
                    continue
                if s.startswith(">"):
                    cleaned_t = re.sub(r"^>\s*(?:演化轨迹[：:]\s*)?", "", s).strip()
                    if cleaned_t:
                        traj.append(cleaned_t)
                elif s.startswith("- ") and ("：" in s or ":" in s):
                    sep = "：" if "：" in s else ":"
                    k_part, v_part = s[2:].split(sep, 1)
                    bullets[k_part.strip()] = v_part.strip()
                elif not s.startswith("#"):
                    body_paragraphs.append(s)

        visible_body = _clean_single_line(" ".join(body_paragraphs))

        if section_mode == "axioms":
            ax_key = str(meta_json.get("axiom_key") or _strip_prefix(sec_key, "axiom.") or heading).strip()
            ax_key = _strip_prefix(_strip_prefix(ax_key, "axiom:"), "axiom.")
            sup = _as_clean_list(bullets.get("支撑透镜") or meta_json.get("supporting_lenses"))
            doc.axioms[ax_key] = AxiomRecord(
                axiom_key=ax_key,
                title=heading,
                domain=_normalize_domain(meta_json.get("domain"), "shared"),
                body=visible_body or str(meta_json.get("body") or ""),
                supporting_lenses=[_strip_prefix(x, "lens:") for x in sup],
                motifs=_as_clean_list(meta_json.get("motifs")),
                created=str(meta_json.get("created") or ""),
                updated=str(meta_json.get("updated") or ""),
            )
        elif section_mode == "lenses":
            l_key = str(meta_json.get("lens_key") or _strip_prefix(sec_key, "lens.") or heading).strip()
            l_key = _strip_prefix(l_key, "lens:")
            motifs = _as_clean_list(bullets["结构母题"]) if "结构母题" in bullets else _as_clean_list(meta_json.get("motifs"))
            hooks = _as_clean_list(bullets["跨域症状云"]) if "跨域症状云" in bullets else _as_clean_list(meta_json.get("transfer_hooks"))
            inh_cues = _as_clean_list(bullets["边界抑制词"]) if "边界抑制词" in bullets else _as_clean_list(meta_json.get("inhibit_cues"))
            inh_lenses = (
                [_strip_prefix(x, "lens:") for x in _as_clean_list(bullets["互斥透镜"])]
                if "互斥透镜" in bullets
                else [_strip_prefix(x, "lens:") for x in _as_clean_list(meta_json.get("inhibit_lenses"))]
            )
            refs = _as_clean_list(meta_json.get("source_refs")) or _as_clean_list(bullets.get("来源锚点"))
            dom = _normalize_domain(meta_json.get("domain"), "shared")
            stg = _normalize_stage(meta_json.get("stage"), "hypothesis")
            if "领域与阶段" in bullets:
                bt = bullets["领域与阶段"]
                backtick_tokens = re.findall(r"`([^`]+)`", bt)
                if len(backtick_tokens) >= 1 and backtick_tokens[0].strip().lower() in VALID_DOMAINS:
                    dom = backtick_tokens[0].strip().lower()
                if len(backtick_tokens) >= 2 and backtick_tokens[1].strip().lower() in VALID_STAGES:
                    stg = backtick_tokens[1].strip().lower()

            doc.lenses[l_key] = LensRecord(
                lens_key=l_key,
                title=heading,
                domain=dom,
                stage=stg,
                human_anchors=max(0, int(meta_json.get("human_anchors") or 0)),
                s_stat=max(0.0, float(meta_json.get("S", 1.0))),
                f_stat=max(0.0, float(meta_json.get("F", 0.0))),
                motifs=motifs,
                transfer_hooks=hooks,
                inhibit_cues=inh_cues,
                inhibit_lenses=inh_lenses,
                body=_clean_single_line(visible_body or meta_json.get("body") or "", MAX_LENS_BODY_CHARS),
                source_refs=refs,
                trajectory=traj[:MAX_TRAJECTORY_LINES],
                created=str(meta_json.get("created") or ""),
                updated=str(meta_json.get("updated") or ""),
                flag_mitosis=bool(meta_json.get("flag_mitosis", False)),
                needs_recheck=bool(meta_json.get("needs_recheck", False)),
            )
        elif section_mode == "tensions":
            t_key = str(meta_json.get("tension_key") or _strip_prefix(sec_key, "tension.") or heading).strip()
            t_key = _strip_prefix(_strip_prefix(t_key, "tension:"), "tension.")
            side_a = bullets.get("旧印象 A") or str(meta_json.get("side_a") or "")
            side_b = bullets.get("新反例 B") or str(meta_json.get("side_b") or visible_body)
            motifs = _as_clean_list(bullets.get("关联母题") or meta_json.get("motifs"))
            doc.tensions[t_key] = TensionRecord(
                tension_key=t_key,
                title=heading,
                domain=_normalize_domain(meta_json.get("domain"), "shared"),
                status=str(meta_json.get("status") or "open"),
                side_a=side_a,
                side_b=side_b,
                motifs=motifs,
                source_refs=_as_clean_list(meta_json.get("source_refs")),
                created=str(meta_json.get("created") or ""),
            )

    for line in body.splitlines():
        s = line.strip()
        if s.startswith("## "):
            _flush_block()
            if "核心支点" in s or "Axioms" in s:
                section_mode = "axioms"
            elif "认知透镜" in s or "Lenses" in s:
                section_mode = "lenses"
            elif "未决张力" in s or "Open Tensions" in s:
                section_mode = "tensions"
            else:
                section_mode = ""
            continue
        if s.startswith("### ") and section_mode:
            _flush_block()
            cur_h3 = s[4:].strip()
            cur_lines = []
            continue
        if cur_h3 is not None:
            cur_lines.append(line)
    _flush_block()
    return doc


def load_cognition_document(config: AppConfig) -> CognitionDocument:
    """读取并解析 `COGNITION.md`（文件不存在时返回空结构，不强制落盘）。"""
    path = cognition_note_path(config)
    if not path.is_file():
        return CognitionDocument()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return CognitionDocument()
    return parse_cognition_markdown(raw)


def save_cognition_document(
    config: AppConfig,
    doc: CognitionDocument,
    *,
    now_utc: dt.datetime | None = None,
) -> Path:
    """校验 `SOUL.md` 只读锁并原子写回 `COGNITION.md`。"""
    path = cognition_note_path(config)
    now_dt = ensure_utc(now_utc or dt.datetime.now(dt.timezone.utc))
    today_iso = now_dt.astimezone().date().isoformat()
    rendered = render_cognition_markdown(doc, today_iso=today_iso)
    with guard_soul_immutable(config, path):
        atomic_write_text(path, rendered)
    invalidate_cognition_cache(config)
    return path


# ── 3. Oja 赫布突触持久化快照 (`10_Working/.state/synapses.json`) ────────────────


def load_hebbian_synapses(config: AppConfig) -> dict[str, dict[str, float]]:
    path = synapses_state_path(config)
    out: dict[str, dict[str, float]] = defaultdict(dict)
    if not path.is_file():
        return out
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        edges = raw.get("edges") if isinstance(raw, dict) else None
        if isinstance(edges, dict):
            for u, nbrs in edges.items():
                if isinstance(nbrs, dict):
                    for v, w in nbrs.items():
                        fw = float(w)
                        if fw > 0.0:
                            out[str(u)][str(v)] = fw
    except Exception:  # noqa: BLE001
        _LOGGER.debug("synapses.json read failed, starting clean", exc_info=True)
    return out


def save_hebbian_synapses(
    config: AppConfig,
    hebb_adj: dict[str, dict[str, float]],
    *,
    now_utc: dt.datetime | None = None,
) -> Path:
    path = synapses_state_path(config)
    now_dt = ensure_utc(now_utc or dt.datetime.now(dt.timezone.utc))
    serializable: dict[str, dict[str, float]] = {}
    for u in sorted(hebb_adj.keys()):
        nbrs = hebb_adj[u]
        clean_nbrs = {v: round(float(w), 6) for v, w in sorted(nbrs.items()) if float(w) > 0.0}
        if clean_nbrs:
            serializable[u] = clean_nbrs
    payload = {
        "schema": 1,
        "updated_at": now_dt.isoformat(),
        "edges": serializable,
    }
    with guard_soul_immutable(config, path):
        atomic_write_json(path, payload)
    return path


# ── 4. SERA v2.1 稀疏双极图扩散核心引擎 ──────────────────────────────────────────


@dataclass
class CogNode:
    node_id: str
    kind: str  # "section" | "motif" | "lens" | "pursuit" | "axiom"
    title: str
    domain: str  # "work" | "daily" | "creative" | "shared"
    body: str
    motifs: list[str] = field(default_factory=list)
    transfer_hooks: list[str] = field(default_factory=list)
    inhibit_cues: list[str] = field(default_factory=list)
    stage: str = "validated"
    human_anchors: int = 2
    successes: float = 3.0
    failures: float = 0.0
    day_created: int = 0
    source_refs: list[str] = field(default_factory=list)


@dataclass
class SessionCognitiveState:
    """会话级工作记忆短时程钙离子余温与多域挂起恢复栈（0 LLM Tokens）。"""

    active_domain: str = "casual"
    trace: dict[str, float] = field(default_factory=dict)
    suspended_traces: dict[str, dict[str, float]] = field(default_factory=dict)
    last_injected_lenses: list[tuple[str, float]] = field(default_factory=list)
    last_coactivated_nodes: list[tuple[str, float]] = field(default_factory=list)
    updated_at_ts: float = 0.0


def _segment_sera_query(query: str) -> tuple[str, list[str]]:
    _fts_expr, all_tokens, evidence_tokens = segment_query(query)
    ev = [t for t in evidence_tokens if t not in CJK_STOP_TOKENS]
    if not ev:
        ev = [t for t in all_tokens if len(t) >= 2]
    capped = ev[:28]
    expr = " OR ".join(f'"{t}"' for t in capped)
    return expr, capped


def _infer_latent_motifs(text: str) -> list[str]:
    if not text:
        return []
    lower = text.lower()
    found: list[str] = []
    for motif_name, cues in _LATENT_STRUCTURAL_MOTIFS.items():
        if any(c in lower for c in cues):
            found.append(motif_name)
    return found


def _structural_motif_profile(node: CogNode) -> set[str]:
    """把节点的 motifs + title + body 映射到标准结构母题集合（含直接命名的母题键）。"""
    text = f"{node.title} {node.body} {' '.join(node.motifs)}"
    profile = set(_infer_latent_motifs(text))
    profile.update(m.strip() for m in node.motifs if m.strip() in _LATENT_STRUCTURAL_MOTIFS)
    return profile


class SERACognitiveEngine:
    """经过精确数学标定的 SERA v2.1 双极突触扩散与睡眠碰撞引擎。"""

    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._init_schema()
        self.nodes: dict[str, CogNode] = {}
        self.pos_adj: dict[str, dict[str, float]] = defaultdict(dict)
        self.neg_adj: dict[str, dict[str, float]] = defaultdict(dict)
        self.hebb_adj: dict[str, dict[str, float]] = defaultdict(dict)
        self._token_df: dict[str, int] = defaultdict(int)
        self._total_docs: int = 0
        self._norm_dirty: bool = True
        self._norm_pos_edges: list[tuple[str, str, float]] = []
        self._adj_out: dict[str, list[tuple[str, float]]] = defaultdict(list)

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                node_id TEXT UNIQUE NOT NULL,
                kind TEXT NOT NULL,
                domain TEXT NOT NULL,
                title TEXT NOT NULL,
                text TEXT NOT NULL,
                seg TEXT NOT NULL,
                hooks_seg TEXT NOT NULL DEFAULT ''
            );
            CREATE VIRTUAL TABLE chunks_fts USING fts5(
                seg,
                hooks_seg,
                content='chunks',
                content_rowid='id'
            );
            CREATE TRIGGER chunks_ai AFTER INSERT ON chunks BEGIN
                INSERT INTO chunks_fts(rowid, seg, hooks_seg) VALUES (new.id, new.seg, new.hooks_seg);
            END;
            CREATE TRIGGER chunks_ad AFTER DELETE ON chunks BEGIN
                INSERT INTO chunks_fts(chunks_fts, rowid, seg, hooks_seg)
                VALUES ('delete', old.id, old.seg, old.hooks_seg);
            END;
            """
        )

    def add_node(self, node: CogNode) -> None:
        with self._lock:
            if node.node_id in self.nodes:
                old = self.nodes[node.node_id]
                if old.kind != "motif":
                    self._total_docs = max(0, self._total_docs - 1)
                    for tok in set(segment_text(f"{old.title} {old.body}")):
                        if self._token_df[tok] > 0:
                            self._token_df[tok] -= 1
                self.conn.execute("DELETE FROM chunks WHERE node_id = ?", (node.node_id,))

            self.nodes[node.node_id] = node
            if node.kind != "motif":
                self._total_docs += 1
                for tok in set(segment_text(f"{node.title} {node.body}")):
                    self._token_df[tok] += 1

                seg = segment_for_index(f"{node.title} {node.body}")
                hooks_text = " ".join(node.transfer_hooks + node.motifs)
                hooks_seg = segment_for_index(hooks_text) if hooks_text else ""
                self.conn.execute(
                    "INSERT INTO chunks(node_id, kind, domain, title, text, seg, hooks_seg) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (node.node_id, node.kind, node.domain, node.title, node.body, seg, hooks_seg),
                )

            for m in node.motifs:
                m_clean = m.strip()
                if not m_clean:
                    continue
                m_id = f"motif:{m_clean}"
                if m_id not in self.nodes:
                    self.nodes[m_id] = CogNode(
                        node_id=m_id, kind="motif", title=m_clean, domain="shared", body=m_clean
                    )
                self.add_structural_edge(node.node_id, m_id, 0.85, bidirectional=True)
            self._norm_dirty = True

    def add_structural_edge(self, u: str, v: str, weight: float = 0.65, *, bidirectional: bool = True) -> None:
        if u == v:
            return
        with self._lock:
            if weight > 0:
                self.pos_adj[u][v] = max(self.pos_adj[u].get(v, 0.0), weight)
                if bidirectional:
                    self.pos_adj[v][u] = max(self.pos_adj[v].get(u, 0.0), weight)
            elif weight < 0:
                self.neg_adj[u][v] = max(self.neg_adj[u].get(v, 0.0), -weight)
            self._norm_dirty = True

    def add_lateral_inhibition(self, u: str, v: str, strength: float = 0.85, *, mutual: bool = True) -> None:
        if u == v:
            return
        with self._lock:
            self.neg_adj[u][v] = max(self.neg_adj[u].get(v, 0.0), strength)
            if mutual:
                self.neg_adj[v][u] = max(self.neg_adj[v].get(u, 0.0), strength)

    def _idf(self, tok: str) -> float:
        df = self._token_df.get(tok, 0)
        n = max(10, self._total_docs)
        return math.log((n + 1.0) / (df + 0.5)) / math.log(n + 1.0)

    def lens_reliability(self, node: CogNode) -> float:
        stage_cap = (
            HYPOTHESIS_STAGE_CAP
            if node.stage == "hypothesis"
            else (0.0 if node.stage == "retired" else 1.0)
        )
        posterior = (2.0 + node.successes) / (3.0 + node.successes + node.failures)
        return stage_cap * (0.45 + 0.55 * posterior)

    @staticmethod
    def format_compiled_stance(lens: CogNode, *, max_line_chars: int = 108) -> str:
        text = f"- [{lens.title}] {lens.body}"
        if len(text) > max_line_chars:
            return text[: max_line_chars - 1].rstrip() + "…"
        return text

    @staticmethod
    def format_pursuit_whisper(pursuit: CogNode, *, max_chars: int = MAX_PURSUIT_BLOCK_CHARS) -> str:
        slug = _strip_prefix(pursuit.node_id, "pursuit:")
        text = f"- [{slug}] {pursuit.body or pursuit.title}"
        if len(text) > max_chars:
            return text[: max_chars - 1].rstrip() + "…"
        return text

    def _rebuild_norm_cache(self) -> None:
        with self._lock:
            if not self._norm_dirty:
                return
            motif_members: dict[str, list[str]] = defaultdict(list)
            for nid, node in self.nodes.items():
                if node.kind == "motif":
                    continue
                for m in node.motifs:
                    if m.strip():
                        motif_members[m.strip()].append(nid)

            n_docs = max(10, self._total_docs)
            combined: dict[str, dict[str, float]] = defaultdict(dict)

            # 1) 显式结构边（跳过虚拟二部 motif 中转点）
            for u, nbrs in self.pos_adj.items():
                if u.startswith("motif:"):
                    continue
                for v, w in nbrs.items():
                    if not v.startswith("motif:") and u != v:
                        combined[u][v] = max(combined[u].get(v, 0.0), w)

            # 2) Motif-IDF 二部折叠共振桥：0.90 * idf(m)^1.2
            for _m, members in motif_members.items():
                df_m = len(members)
                if df_m <= 1 or df_m > 40:
                    continue
                motif_idf = math.log((n_docs + 1.0) / (df_m + 0.5)) / math.log(n_docs + 1.0)
                bridge_w = 0.90 * (motif_idf ** 1.2)
                for u in members:
                    for v in members:
                        if u != v:
                            combined[u][v] = combined[u].get(v, 0.0) + bridge_w

            # 3) Oja 赫布共激活突触
            for u, nbrs in self.hebb_adj.items():
                if u not in self.nodes:
                    continue
                for v, w in nbrs.items():
                    if v in self.nodes and u != v and w > 0.0:
                        combined[u][v] = combined[u].get(v, 0.0) + w

            out_sum: dict[str, float] = defaultdict(float)
            in_sum: dict[str, float] = defaultdict(float)
            for u, nbrs in combined.items():
                for v, w in nbrs.items():
                    out_sum[u] += w
                    in_sum[v] += w

            adj_out: dict[str, list[tuple[str, float]]] = defaultdict(list)
            edges: list[tuple[str, str, float]] = []
            for u, nbrs in combined.items():
                du = math.sqrt(max(1e-6, out_sum[u]))
                for v, w in nbrs.items():
                    dv = math.sqrt(max(1e-6, in_sum[v]))
                    nw = w / (du * dv)
                    edges.append((u, v, nw))
                    adj_out[u].append((v, nw))

            self._norm_pos_edges = edges
            self._adj_out = adj_out
            self._norm_dirty = False

    def recall_with_trace(
        self,
        query: str,
        session: SessionCognitiveState,
        *,
        work_focus: bool = False,
        explicit_resume: bool = False,
        trace_decay: float = 0.45,
        ppr_alpha: float = 0.62,
        ppr_steps: int = 4,
        inh_gamma: float = 0.85,
        stance_threshold: float = 0.14,
        max_stance_chars: int = MAX_STANCE_BLOCK_CHARS,
        max_pursuit_chars: int = MAX_PURSUIT_BLOCK_CHARS,
    ) -> dict[str, Any]:
        """清醒期 `< 2 ms` 稀疏双极图扩散与赢家通吃侧向抑制推理（0 LLM 调用）。"""
        t0 = time.perf_counter()
        with self._lock:
            self._rebuild_norm_cache()
            is_resume = bool(explicit_resume) or bool(_RESUME_CUE_RE.search(query or ""))
            target_domain = "work" if work_focus else "casual"

            if target_domain != session.active_domain:
                if session.trace:
                    session.suspended_traces[session.active_domain] = dict(session.trace)
                if is_resume and target_domain in session.suspended_traces:
                    session.trace = dict(session.suspended_traces[target_domain])
                else:
                    session.trace = {}
                session.active_domain = target_domain
            elif is_resume and target_domain in session.suspended_traces:
                for k, v in session.suspended_traces[target_domain].items():
                    session.trace[k] = max(session.trace.get(k, 0.0), v)

            expr, q_tokens = _segment_sera_query(query or "")
            seed: dict[str, float] = defaultdict(float)
            prior_trace = dict(session.trace)

            if expr:
                rows = self.conn.execute(
                    """
                    SELECT c.node_id, c.kind, c.domain, c.seg, c.hooks_seg, bm25(chunks_fts, 1.0, 1.25) AS rank
                    FROM chunks_fts f
                    JOIN chunks c ON c.id = f.rowid
                    WHERE chunks_fts MATCH ?
                    ORDER BY rank ASC
                    LIMIT 250
                    """,
                    (expr,),
                ).fetchall()
                q_set = set(q_tokens)
                for r in rows:
                    nid = str(r["node_id"])
                    if work_focus and str(r["domain"]) == "daily":
                        continue
                    body_hits = q_set & set(str(r["seg"]).split())
                    hook_hits = q_set & set(str(r["hooks_seg"]).split())
                    s_val = sum(self._idf(t) for t in body_hits) + 1.15 * sum(self._idf(t) for t in hook_hits)
                    if s_val >= 0.32:
                        seed[nid] += s_val

            direct_inhibit: dict[str, float] = {}
            q_lower = (query or "").lower()
            for nid, node in self.nodes.items():
                if node.kind not in ("lens", "pursuit"):
                    continue
                if node.kind == "lens" and node.stage == "retired":
                    direct_inhibit[nid] = 10.0
                    continue
                if work_focus and node.domain in ("daily", "creative"):
                    direct_inhibit[nid] = 10.0
                    continue
                hook_hits = sum(1 for h in node.transfer_hooks if has_unnegated_cue(q_lower, h))
                if hook_hits > 0:
                    seed[nid] += 1.45 * hook_hits
                inh_hits = sum(1 for c in node.inhibit_cues if has_unnegated_cue(q_lower, c))
                if inh_hits > 0 and inh_hits >= hook_hits:
                    direct_inhibit[nid] = 0.55 * (inh_hits - 0.5 * hook_hits)

            # 本轮查询直接种下的节点快照（不含后续跨轮 trace 余温），用于 pursuit 主题相关性门槛
            direct_seed_scores = {nid: float(val) for nid, val in seed.items() if val > 0.0}
            q_latent = set(_infer_latent_motifs(query or ""))

            def _pursuit_topic_relevant(node: CogNode) -> bool:
                """只有与当前查询存在结构母题/母题词面/直接命中节点同母题时才允许唤醒手稿。"""
                p_latent = _structural_motif_profile(node)
                if q_latent and p_latent and (q_latent & p_latent):
                    return True
                if any(len(m.strip()) >= 2 and has_unnegated_cue(q_lower, m) for m in node.motifs):
                    return True
                for ds_id, ds_score in direct_seed_scores.items():
                    # 只有与查询强相关的 section（非偶然 bigram 弱命中）才能作为母题桥接证据
                    if ds_score < 1.2:
                        continue
                    ds_node = self.nodes.get(ds_id)
                    if ds_node is None or ds_node.kind != "section":
                        continue
                    if p_latent and (_structural_motif_profile(ds_node) & p_latent):
                        return True
                return False

            def _pursuit_keep(nid: str, node: CogNode) -> bool:
                if _pursuit_topic_relevant(node):
                    return True
                # 仅允许紧邻的指代式追问承接上一轮真正命中过的手稿，禁止无关话题靠余温空转
                return bool(is_followup and nid in prior_trace)

            is_followup = (
                is_resume
                or len(q_tokens) <= 7
                or any(
                    w in (query or "")
                    for w in (
                        "哪版", "哪个", "第二", "刚才", "继续", "接着", "这两个", "那你", "回到", "后面这", "前面这", "为什么这么"
                    )
                )
            )

            if session.trace:
                carry_weight = 0.58 if is_followup else 0.16
                max_curr = max(seed.values(), default=1.0)
                for tid, tval in session.trace.items():
                    tnode = self.nodes.get(tid)
                    if tnode is None:
                        continue
                    if work_focus and tnode.domain in ("daily", "creative"):
                        continue
                    if direct_inhibit.get(tid, 0.0) < 1.0:
                        seed[tid] += carry_weight * max_curr * tval

            # 无关 pursuit 不得参与 max_seed 归一化压制 stance，也不得沿图扩散污染本轮召回
            for _pid in [
                k
                for k in list(seed)
                if self.nodes.get(k) is not None and self.nodes[k].kind == "pursuit"
            ]:
                if not _pursuit_keep(_pid, self.nodes[_pid]):
                    seed.pop(_pid, None)

            if not seed:
                session.last_injected_lenses = []
                session.last_coactivated_nodes = []
                return {
                    "sections": [],
                    "stances": [],
                    "pursuits": [],
                    "stance_block": "",
                    "stance_chars": 0,
                    "pursuit_block": "",
                    "pursuit_chars": 0,
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                }

            max_seed = max(seed.values())
            norm_seed = {k: v / max_seed for k, v in seed.items()}

            # 4 步活跃前沿稀疏 Signed PPR + 赢家通吃差分侧向抑制 max(0, a_u - a_v)
            act: dict[str, float] = dict(norm_seed)
            for _ in range(ppr_steps):
                prop: dict[str, float] = defaultdict(float)
                for u, au in act.items():
                    if au <= 1e-3:
                        continue
                    for v, nw in self._adj_out.get(u, ()):
                        prop[v] += nw * au

                inh: dict[str, float] = defaultdict(float)
                for u, nbrs in self.neg_adj.items():
                    au = act.get(u, 0.0)
                    if au <= 1e-3:
                        continue
                    for v, iw in nbrs.items():
                        av = act.get(v, 0.0)
                        if au > av:
                            inh[v] += iw * (au - av)

                next_act: dict[str, float] = {}
                for k_id in set(norm_seed.keys()) | set(prop.keys()):
                    node_obj = self.nodes.get(k_id)
                    if work_focus and node_obj and node_obj.domain == "daily":
                        continue
                    val = (
                        (1.0 - ppr_alpha) * norm_seed.get(k_id, 0.0)
                        + ppr_alpha * prop.get(k_id, 0.0)
                        - inh_gamma * inh.get(k_id, 0.0)
                        - direct_inhibit.get(k_id, 0.0)
                    )
                    if val > 1e-3:
                        next_act[k_id] = val
                act = next_act

            top_trace = sorted(act.items(), key=lambda x: x[1], reverse=True)[:12]
            max_act = top_trace[0][1] if top_trace else 1.0
            session.trace = {
                k: round((v / max_act) * (trace_decay + 0.45), 4)
                for k, v in top_trace
                if not (
                    (self.nodes.get(k) is not None and self.nodes[k].kind == "pursuit")
                    and not _pursuit_keep(k, self.nodes[k])
                )
            }
            session.updated_at_ts = time.time()

            sections: list[tuple[str, float]] = []
            raw_stances: list[tuple[str, float]] = []
            pursuits: list[tuple[str, float]] = []

            for nid, a_val in act.items():
                node = self.nodes.get(nid)
                if node is None:
                    continue
                if node.kind == "section":
                    sections.append((nid, round(a_val, 4)))
                elif node.kind == "lens":
                    if node.stage == "retired":
                        continue
                    if work_focus and node.domain != "work":
                        continue
                    final_s = a_val * self.lens_reliability(node)
                    if final_s >= stance_threshold:
                        raw_stances.append((nid, round(final_s, 4)))
                elif node.kind == "pursuit":
                    if not work_focus and a_val >= (stance_threshold * 0.72) and _pursuit_keep(nid, node):
                        pursuits.append((nid, round(a_val, 4)))

            sections.sort(key=lambda x: x[1], reverse=True)
            raw_stances.sort(key=lambda x: x[1], reverse=True)
            pursuits.sort(key=lambda x: x[1], reverse=True)

            # 硬预算封顶：至多 2 条透镜，stance_block <= 220 字
            selected_stances: list[tuple[str, float]] = []
            stance_lines: list[str] = []
            used_chars = 0
            for lid, lscore in raw_stances[:3]:
                per_line_cap = min(108, max_stance_chars)
                line = self.format_compiled_stance(self.nodes[lid], max_line_chars=per_line_cap)
                sep = 1 if stance_lines else 0
                if stance_lines and used_chars + sep + len(line) > max_stance_chars:
                    break
                if len(line) <= max_stance_chars:
                    stance_lines.append(line)
                    selected_stances.append((lid, lscore))
                    used_chars += sep + len(line)
                if len(selected_stances) >= 2:
                    break

            # 硬预算封顶：至多 1 条后台手稿轻语，pursuit_block <= 100 字
            selected_pursuits = pursuits[:1]
            pursuit_block = ""
            if selected_pursuits:
                pid = selected_pursuits[0][0]
                pursuit_block = self.format_pursuit_whisper(self.nodes[pid], max_chars=max_pursuit_chars)

            session.last_injected_lenses = list(selected_stances)
            coact: list[tuple[str, float]] = list(selected_stances) + sections[:4]
            session.last_coactivated_nodes = coact[:6]

            return {
                "sections": sections[:5],
                "stances": selected_stances,
                "pursuits": selected_pursuits,
                "stance_block": "\n".join(stance_lines),
                "stance_chars": used_chars,
                "pursuit_block": pursuit_block,
                "pursuit_chars": len(pursuit_block),
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            }

    def hebbian_update(
        self,
        active_nodes: list[tuple[str, float]],
        *,
        eta: float = 0.12,
        row_cap: float = OJA_ROW_CAP,
    ) -> None:
        """Oja 自限归一化赫布更新 + 每节点出边行和封顶 `<= 1.50`（彻底防毛球化爆炸）。"""
        with self._lock:
            top = [(nid, float(a)) for nid, a in active_nodes[:6] if nid and not nid.startswith("motif:")]
            for i in range(len(top)):
                u, au = top[i]
                for j in range(i + 1, len(top)):
                    v, av = top[j]
                    if u == v:
                        continue
                    co_act = min(1.0, max(0.0, au * av))
                    if co_act <= 0.0:
                        continue
                    for src, dst in ((u, v), (v, u)):
                        w_old = self.hebb_adj[src].get(dst, 0.0)
                        w_new = w_old + eta * co_act * (1.0 - w_old)
                        self.hebb_adj[src][dst] = min(1.0, max(0.0, w_new))

            for u, _ in top:
                nbrs = self.hebb_adj.get(u)
                if not nbrs:
                    continue
                total = sum(nbrs.values())
                if total > row_cap:
                    scale = row_cap / total
                    for dst in list(nbrs.keys()):
                        nbrs[dst] *= scale
            self._norm_dirty = True

    def nightly_homeostasis(self, *, decay: float = 0.04, prune_below: float = 0.025) -> dict[str, int]:
        """夜间 0-Token 突触稳态缩放（乘 0.96 衰减）与 `< 0.025` 弱边修剪。"""
        pruned = 0
        kept = 0
        with self._lock:
            for u in list(self.hebb_adj.keys()):
                nbrs = self.hebb_adj[u]
                for v in list(nbrs.keys()):
                    nbrs[v] *= (1.0 - decay)
                    if nbrs[v] < prune_below:
                        del nbrs[v]
                        pruned += 1
                    else:
                        kept += 1
                if not nbrs:
                    del self.hebb_adj[u]
            self._norm_dirty = True
        return {"pruned_edges": pruned, "remaining_edges": kept}

    def detect_axiom_clusters(self, *, min_lenses: int = 3, min_coupling: float = 0.30) -> list[list[str]]:
        """周度 0-Token 连通核检测：仅在 `stage == 'validated'` 且 `human_anchors >= 2` 的透镜子图上聚类。"""
        with self._lock:
            validated = [
                nid
                for nid, n in self.nodes.items()
                if n.kind == "lens" and n.stage == "validated" and n.human_anchors >= 2
            ]
            latent_map: dict[str, set[str]] = {}
            bigram_map: dict[str, set[str]] = {}
            anchor_map: dict[str, set[str]] = {}
            for lid in validated:
                nd = self.nodes[lid]
                latent_map[lid] = _structural_motif_profile(nd)
                bigram_map[lid] = set(segment_text(f"{nd.title} {nd.body} {' '.join(nd.motifs)}"))
                anchor_map[lid] = {
                    str(r).strip()
                    for r in nd.source_refs
                    if str(r).strip()
                    and not any(str(r).strip().lower().startswith(p) for p in _SELF_GENERATED_REF_PREFIXES)
                }
            adj_cluster: dict[str, set[str]] = defaultdict(set)
            for i in range(len(validated)):
                u = validated[i]
                mu = set(self.nodes[u].motifs)
                for j in range(i + 1, len(validated)):
                    v = validated[j]
                    mv = set(self.nodes[v].motifs)
                    shared_m = len(mu & mv) / max(1, min(len(mu), len(mv))) if (mu and mv) else 0.0
                    motif_sim = math.sqrt(shared_m) if shared_m > 0.0 else 0.0
                    # LLM 自造 motifs 字面常不重合：叠加标准结构母题交集与正文 CJK bigram 软耦合
                    lu, lv = latent_map[u], latent_map[v]
                    if lu and lv and (lu & lv):
                        shared_l = len(lu & lv) / max(1, min(len(lu), len(lv)))
                        motif_sim = max(motif_sim, math.sqrt(shared_l))
                    tu, tv = bigram_map[u], bigram_map[v]
                    if tu and tv:
                        jac = len(tu & tv) / max(1, len(tu | tv))
                        motif_sim = max(motif_sim, math.sqrt(jac))
                    au, av = anchor_map[u], anchor_map[v]
                    anchor_sim = (
                        len(au & av) / max(1, min(len(au), len(av)))
                        if (au and av and (au & av))
                        else 0.0
                    )
                    hebb_w = 0.5 * (
                        self.hebb_adj.get(u, {}).get(v, 0.0) + self.hebb_adj.get(v, {}).get(u, 0.0)
                    )
                    neg_w = max(
                        self.neg_adj.get(u, {}).get(v, 0.0),
                        self.neg_adj.get(v, {}).get(u, 0.0),
                    )
                    if (0.75 * motif_sim + 0.55 * hebb_w + 0.40 * anchor_sim - 0.50 * neg_w) >= min_coupling:
                        adj_cluster[u].add(v)
                        adj_cluster[v].add(u)

            visited: set[str] = set()
            clusters: list[list[str]] = []
            for lid in validated:
                if lid in visited or lid not in adj_cluster:
                    continue
                comp: list[str] = []
                queue = [lid]
                visited.add(lid)
                while queue:
                    curr = queue.pop()
                    comp.append(curr)
                    for nxt in adj_cluster[curr]:
                        if nxt not in visited:
                            visited.add(nxt)
                            queue.append(nxt)
                if len(comp) >= min_lenses:
                    clusters.append(sorted(comp))
            return clusters

    def sample_bisociation_pairs(
        self,
        recent_ids: list[str],
        pool_ids: list[str],
        *,
        top_k: int = 3,
    ) -> list[tuple[str, str, float]]:
        """Koestler 异质双轨碰撞算子：B(A, B) = Bridge_2(A, B) * (1 - Jaccard(A, B))^1.5 * Omega(domain)。"""
        with self._lock:
            self._rebuild_norm_cache()
            valid_recent = [nid for nid in recent_ids if nid in self.nodes]
            valid_pool = [nid for nid in pool_ids if nid in self.nodes]
            if not valid_recent or not valid_pool:
                return []

            tok_map = {
                nid: set(segment_text(f"{self.nodes[nid].title} {self.nodes[nid].body}"))
                for nid in set(valid_recent + valid_pool)
            }
            adj_map: dict[str, dict[str, float]] = defaultdict(dict)
            for u, v, nw in self._norm_pos_edges:
                adj_map[u][v] = nw

            scored: list[tuple[str, str, float]] = []
            for a in valid_recent:
                na = self.nodes[a]
                ta = tok_map[a]
                hop1 = adj_map.get(a, {})
                reach2: dict[str, float] = defaultdict(float)
                for mid, w1 in hop1.items():
                    for dst, w2 in adj_map.get(mid, {}).items():
                        if dst != a:
                            reach2[dst] += w1 * w2

                for b in valid_pool:
                    if a == b:
                        continue
                    nb = self.nodes[b]
                    if na.domain == nb.domain and abs(na.day_created - nb.day_created) < 5:
                        continue
                    bridge = reach2.get(b, 0.0) + 0.35 * hop1.get(b, 0.0)
                    if bridge <= 1e-5:
                        continue
                    tb = tok_map[b]
                    union_len = len(ta | tb)
                    jaccard = (len(ta & tb) / union_len) if union_len > 0 else 0.0
                    if jaccard > 0.48:
                        continue
                    domain_bonus = 1.35 if na.domain != nb.domain else 0.85
                    b_score = bridge * ((1.0 - jaccard) ** 1.5) * domain_bonus
                    if b_score > 1e-4:
                        pair = (a, b) if a < b else (b, a)
                        scored.append((pair[0], pair[1], round(b_score, 5)))

            best_by_pair: dict[tuple[str, str], float] = {}
            for u, v, s in scored:
                if s > best_by_pair.get((u, v), -1.0):
                    best_by_pair[(u, v)] = s
            ranked = [(u, v, s) for (u, v), s in best_by_pair.items()]
            ranked.sort(key=lambda x: x[2], reverse=True)
            return ranked[:top_k]


# ── 5. Vault 动态图谱镜像缓存（增量 mtime 感知，零文件锁滞留） ────────────────────


def _date_to_epoch_days(val: str | None) -> int:
    if not val:
        return 0
    try:
        d = dt.date.fromisoformat(str(val).strip()[:10])
        return (d - dt.date(2026, 1, 1)).days
    except ValueError:
        return 0


def _infer_note_domain(rel_path: str, title: str, fm: dict[str, Any], db_domain: str = "") -> str:
    if db_domain and db_domain.strip().lower() in VALID_DOMAINS:
        return db_domain.strip().lower()
    fm_dom = str(fm.get("domain") or "").strip().lower()
    if fm_dom == "personal":
        return "daily"
    if fm_dom in VALID_DOMAINS:
        return fm_dom
    low_p = rel_path.lower()
    low_t = title.lower()
    if low_p.endswith("/state.md") or "fact-02" in low_p or "日常" in low_t:
        return "daily"
    if "fact-03" in low_p or "创意" in low_t or "explore_log" in low_p:
        return "creative"
    if "fact-01" in low_p or "工作" in low_t or "/decisions/" in low_p or "/projects/" in low_p:
        return "work"
    return "shared"


def _stat_sig(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (0, 0)


def _compute_vault_signature(config: AppConfig) -> tuple[Any, ...]:
    db_p = config.broker.db_path
    wal_p = db_p.with_name(db_p.name + "-wal")
    cog_p = cognition_note_path(config)
    syn_p = synapses_state_path(config)
    exp_p = config.profile_dir / "10_Working" / "EXPLORE_LOG.md"
    act_dir = config.profile_dir / "10_Working" / "Activities"
    act_sigs: list[tuple[str, int, int]] = []
    if act_dir.is_dir():
        try:
            for idx_md in sorted(act_dir.glob("*/index.md")):
                st = idx_md.stat()
                act_sigs.append((idx_md.parent.name, int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            pass
    return (
        _stat_sig(db_p),
        _stat_sig(wal_p),
        _stat_sig(cog_p),
        _stat_sig(syn_p),
        _stat_sig(exp_p),
        tuple(act_sigs),
    )


@dataclass
class _CachedProfileGraph:
    signature: tuple[Any, ...]
    engine: SERACognitiveEngine
    doc: CognitionDocument


_CACHE_LOCK = threading.RLock()
_PROFILE_ENGINES: dict[str, _CachedProfileGraph] = {}
_SESSION_STATES: dict[tuple[str, str, str], SessionCognitiveState] = {}


def _profile_cache_key(config: AppConfig) -> str:
    return f"{config.profile_dir.resolve()}::{config.broker.db_path.resolve()}"


def invalidate_cognition_cache(config: AppConfig | None = None) -> None:
    """显式失效认知图谱内存缓存（写入 `COGNITION.md` / `Activities` / `synapses.json` 后自动触发）。"""
    with _CACHE_LOCK:
        if config is None:
            _PROFILE_ENGINES.clear()
        else:
            _PROFILE_ENGINES.pop(_profile_cache_key(config), None)


def reset_session_cognitive_states(config: AppConfig | None = None) -> None:
    """清理会话级余温与挂起栈（供测试隔离或显式重置调用）。"""
    with _CACHE_LOCK:
        if config is None:
            _SESSION_STATES.clear()
        else:
            pkey = _profile_cache_key(config)
            for k in [k for k in _SESSION_STATES if k[0] == pkey]:
                del _SESSION_STATES[k]


def get_session_cognitive_state(
    config: AppConfig,
    client_id: str = "",
    session_id: str = "",
) -> SessionCognitiveState:
    key = (_profile_cache_key(config), str(client_id or "default"), str(session_id or "default"))
    with _CACHE_LOCK:
        state = _SESSION_STATES.get(key)
        if state is None:
            state = SessionCognitiveState()
            _SESSION_STATES[key] = state
        return state


def _parse_explore_log_nodes(exp_path: Path) -> list[CogNode]:
    if not exp_path.is_file():
        return []
    try:
        raw = exp_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    _, body = split_frontmatter(raw)
    nodes: list[CogNode] = []
    cur_date = ""
    cur_title = ""
    cur_lines: list[str] = []
    idx = 0

    def _flush() -> None:
        nonlocal idx, cur_title, cur_lines
        if not cur_title:
            return
        text = " ".join(x.strip() for x in cur_lines if x.strip()).strip()
        full = f"{cur_title} {text}".strip()
        if full:
            idx += 1
            nodes.append(
                CogNode(
                    node_id=f"explore:{cur_date or 'log'}:{idx}",
                    kind="section",
                    title=cur_title,
                    domain="creative",
                    body=text or cur_title,
                    motifs=_infer_latent_motifs(full),
                    day_created=_date_to_epoch_days(cur_date),
                )
            )
        cur_title = ""
        cur_lines = []

    for ln in body.splitlines():
        s = ln.strip()
        if s.startswith("## "):
            _flush()
            cur_date = s[3:].strip()[:10]
            continue
        m_b = _EXPLORE_BULLET_RE.match(s)
        if m_b:
            _flush()
            cur_title = m_b.group("title").strip()
            cur_lines = []
            continue
        if cur_title and s:
            cur_lines.append(s)
    _flush()
    return nodes


def _build_profile_graph(config: AppConfig) -> _CachedProfileGraph:
    sig = _compute_vault_signature(config)
    eng = SERACognitiveEngine()
    doc = load_cognition_document(config)
    cog_rel_lower = cognition_note_path(config).relative_to(config.profile_dir).as_posix().lower()

    # 收集已知母题词表，便于将未显式打标的原始笔记/日记按母题词面自动桥接上共振通道
    known_motifs: set[str] = set()
    for ln in doc.lenses.values():
        known_motifs.update(m.strip() for m in ln.motifs if len(m.strip()) >= 2)
    for tn in doc.tensions.values():
        known_motifs.update(m.strip() for m in tn.motifs if len(m.strip()) >= 2)

    note_id_to_node_ids: dict[int, list[str]] = defaultdict(list)
    path_to_node_ids: dict[str, list[str]] = defaultdict(list)

    db_path = config.broker.db_path
    if db_path.is_file():
        try:
            with connect_db(db_path) as conn:
                note_cols = {
                    str(r["name"]) for r in conn.execute("PRAGMA table_info(notes)").fetchall()
                }
                has_domain_col = "domain" in note_cols
                sel_sql = (
                    "SELECT id, path, title, created, updated, fm_json, domain FROM notes"
                    if has_domain_col
                    else "SELECT id, path, title, created, updated, fm_json, '' AS domain FROM notes"
                )
                note_rows = conn.execute(sel_sql).fetchall()
                chunk_rows = conn.execute(
                    "SELECT note_id, idx, text, section_key, section_heading FROM chunks ORDER BY note_id ASC, idx ASC"
                ).fetchall()
                chunks_by_nid: dict[int, list[sqlite3.Row]] = defaultdict(list)
                for cr in chunk_rows:
                    chunks_by_nid[int(cr["note_id"])].append(cr)

                for nr in note_rows:
                    rel_p = str(nr["path"] or "")
                    low_p = rel_p.lower()
                    if low_p == cog_rel_lower or low_p.endswith("/explore_log.md") or low_p.startswith("10_working/activities/"):
                        continue
                    try:
                        fm = json.loads(nr["fm_json"] or "{}")
                        if not isinstance(fm, dict):
                            fm = {}
                    except (TypeError, json.JSONDecodeError):
                        fm = {}
                    if fm.get("superseded_by"):
                        continue

                    nid = int(nr["id"])
                    n_title = str(nr["title"] or Path(rel_p).stem)
                    dom = _infer_note_domain(rel_p, n_title, fm, str(nr["domain"] or ""))
                    day_c = _date_to_epoch_days(str(nr["updated"] or nr["created"] or ""))
                    fm_motifs = _as_clean_list(fm.get("motifs"))

                    c_list = chunks_by_nid.get(nid, [])
                    sec_buckets: dict[str, tuple[str, list[str]]] = {}
                    unkeyed_texts: list[str] = []
                    for cr in c_list:
                        s_key = str(cr["section_key"] or "").strip()
                        s_head = str(cr["section_heading"] or "").strip()
                        c_txt = str(cr["text"] or "").strip()
                        if not c_txt:
                            continue
                        if s_key:
                            if s_key not in sec_buckets:
                                sec_buckets[s_key] = (s_head or s_key, [])
                            sec_buckets[s_key][1].append(c_txt)
                        else:
                            unkeyed_texts.append(c_txt)

                    if sec_buckets:
                        for s_key, (s_head, texts) in sec_buckets.items():
                            joined = "\n".join(texts)[:900]
                            node_id = f"sec:{rel_p}#{s_key}"
                            auto_m = list(
                                dict.fromkeys(
                                    fm_motifs
                                    + _infer_latent_motifs(f"{s_head} {joined}")
                                    + [km for km in known_motifs if km in joined or km in s_head]
                                )
                            )
                            eng.add_node(
                                CogNode(
                                    node_id=node_id,
                                    kind="section",
                                    title=f"{n_title} › {s_head}",
                                    domain=dom,
                                    body=joined,
                                    motifs=auto_m,
                                    day_created=day_c,
                                )
                            )
                            note_id_to_node_ids[nid].append(node_id)
                            path_to_node_ids[rel_p].append(node_id)
                    else:
                        joined = "\n".join(unkeyed_texts)[:900] or n_title
                        node_id = f"note:{rel_p}"
                        auto_m = list(
                            dict.fromkeys(
                                fm_motifs
                                + _infer_latent_motifs(f"{n_title} {joined}")
                                + [km for km in known_motifs if km in joined or km in n_title]
                            )
                        )
                        eng.add_node(
                            CogNode(
                                node_id=node_id,
                                kind="section",
                                title=n_title,
                                domain=dom,
                                body=joined,
                                motifs=auto_m,
                                day_created=day_c,
                            )
                        )
                        note_id_to_node_ids[nid].append(node_id)
                        path_to_node_ids[rel_p].append(node_id)

                # 接入 Vault 双链结构边
                link_rows = conn.execute(
                    "SELECT src_id, dst_id FROM links WHERE dst_id IS NOT NULL"
                ).fetchall()
                for lr in link_rows:
                    srcs = note_id_to_node_ids.get(int(lr["src_id"]), ())
                    dsts = note_id_to_node_ids.get(int(lr["dst_id"]), ())
                    if len(srcs) <= 4 and len(dsts) <= 4:
                        for su in srcs:
                            for dv in dsts:
                                eng.add_structural_edge(su, dv, 0.55, bidirectional=True)

                # 接入情景记忆表 diary_entries（参与跨领域共振与睡眠碰撞）
                tables = {
                    str(r["name"])
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if "diary_entries" in tables:
                    d_rows = conn.execute(
                        "SELECT id, entry_date, kind, content FROM diary_entries ORDER BY entry_date DESC, id DESC LIMIT 1200"
                    ).fetchall()
                    for dr in d_rows:
                        d_content = str(dr["content"] or "").strip()
                        if not d_content:
                            continue
                        d_date = str(dr["entry_date"] or "")
                        d_kind = str(dr["kind"] or "daily").strip().lower()
                        d_dom = "creative" if d_kind == "wander" else "daily"
                        d_nid = f"diary:{d_date}:{int(dr['id'])}"
                        auto_m = list(
                            dict.fromkeys(
                                _infer_latent_motifs(d_content)
                                + [km for km in known_motifs if km in d_content]
                            )
                        )
                        eng.add_node(
                            CogNode(
                                node_id=d_nid,
                                kind="section",
                                title=f"日记 {d_date} ({d_kind})",
                                domain=d_dom,
                                body=d_content[:600],
                                motifs=auto_m,
                                day_created=_date_to_epoch_days(d_date),
                            )
                        )
        except sqlite3.Error:
            _LOGGER.debug("cognition graph db scan skipped", exc_info=True)

    # 接入 EXPLORE_LOG.md 独立漫游条目
    for exp_node in _parse_explore_log_nodes(config.profile_dir / "10_Working" / "EXPLORE_LOG.md"):
        eng.add_node(exp_node)

    # 接入 COGNITION.md 透镜与公理
    for ln in doc.lenses.values():
        if ln.stage == "retired":
            continue
        lid = f"lens:{ln.lens_key}"
        eng.add_node(
            CogNode(
                node_id=lid,
                kind="lens",
                title=ln.title,
                domain=ln.domain,
                body=ln.body,
                motifs=list(ln.motifs),
                transfer_hooks=list(ln.transfer_hooks),
                inhibit_cues=list(ln.inhibit_cues),
                stage=ln.stage,
                human_anchors=ln.human_anchors,
                successes=ln.s_stat,
                failures=ln.f_stat,
                day_created=_date_to_epoch_days(ln.created),
                source_refs=list(ln.source_refs),
            )
        )

    for ln in doc.lenses.values():
        if ln.stage == "retired":
            continue
        lid = f"lens:{ln.lens_key}"
        for sib in ln.inhibit_lenses:
            sib_id = f"lens:{_strip_prefix(sib, 'lens:')}"
            if sib_id in eng.nodes:
                eng.add_lateral_inhibition(lid, sib_id, strength=0.85, mutual=True)

        # 将透镜与其来源事件节点桥接，确保从具体旧事出发的一步/二跳扩散直达透镜
        for ref in ln.source_refs:
            r_clean = str(ref or "").strip()
            if not r_clean:
                continue
            if r_clean in eng.nodes:
                eng.add_structural_edge(lid, r_clean, 0.82, bidirectional=True)
                continue
            for cand_id in list(eng.nodes.keys()):
                if not cand_id.startswith(("sec:", "note:", "diary:", "explore:")):
                    continue
                if r_clean in cand_id:
                    eng.add_structural_edge(lid, cand_id, 0.80, bidirectional=True)

    for ax in doc.axioms.values():
        sup_ids = [f"lens:{_strip_prefix(s, 'lens:')}" for s in ax.supporting_lenses]
        valid_sup = [s for s in sup_ids if s in eng.nodes]
        for i in range(len(valid_sup)):
            for j in range(i + 1, len(valid_sup)):
                eng.add_structural_edge(valid_sup[i], valid_sup[j], 0.35, bidirectional=True)

    # 接入 10_Working/Activities/*/index.md 活跃研习手稿
    try:
        from agentbrain.pursuits import list_pursuits

        for p in list_pursuits(config, include_inactive=False):
            pid = f"pursuit:{p.slug}"
            eng.add_node(
                CogNode(
                    node_id=pid,
                    kind="pursuit",
                    title=p.title,
                    domain=p.domain,
                    body=p.whisper_summary or p.title,
                    motifs=list(p.motifs),
                    transfer_hooks=list(p.transfer_hooks),
                    inhibit_cues=list(p.inhibit_cues),
                    day_created=_date_to_epoch_days(p.updated or p.created),
                    source_refs=list(p.source_refs),
                )
            )
            if p.hypothesis_key:
                hk = f"lens:{_strip_prefix(p.hypothesis_key, 'lens:')}"
                if hk in eng.nodes:
                    eng.add_structural_edge(pid, hk, 0.78, bidirectional=True)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("pursuits scan in cognition graph skipped", exc_info=True)

    # 加载 Oja 赫布突触快照
    hebb = load_hebbian_synapses(config)
    for u, nbrs in hebb.items():
        for v, w in nbrs.items():
            eng.hebb_adj[u][v] = w
    eng._norm_dirty = True
    eng._rebuild_norm_cache()
    return _CachedProfileGraph(signature=sig, engine=eng, doc=doc)


def get_cached_profile_graph(config: AppConfig) -> _CachedProfileGraph:
    key = _profile_cache_key(config)
    sig = _compute_vault_signature(config)
    with _CACHE_LOCK:
        cached = _PROFILE_ENGINES.get(key)
        if cached is not None and cached.signature == sig:
            return cached
    built = _build_profile_graph(config)
    with _CACHE_LOCK:
        _PROFILE_ENGINES[key] = built
    return built


# ── 6. 公开契约 API（Wake-Time 召回 / 信用分配 / 睡眠熔炉 / 投影 / 稳态 / 撤回） ──


def recall_cognitive_overlay(
    config: AppConfig,
    query: str,
    *,
    client_id: str = "",
    session_id: str = "",
    focused_work: bool = False,
    explicit_resume: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    """清醒期认知覆盖层召回（`< 2 ms`，0 LLM 调用）。

    返回:
        dict 包含 `stance_block` (<=220字)、`pursuit_block` (<=100字)、
        `stances`、`pursuits`、`sections`、`stance_chars`、`pursuit_chars`、`latency_ms`。
    """
    work_flag = bool(kwargs["work_focus"]) if "work_focus" in kwargs else bool(focused_work)
    graph = get_cached_profile_graph(config)
    session = get_session_cognitive_state(config, client_id=client_id, session_id=session_id)
    return graph.engine.recall_with_trace(
        query or "",
        session,
        work_focus=work_flag,
        explicit_resume=explicit_resume,
        max_stance_chars=MAX_STANCE_BLOCK_CHARS,
        max_pursuit_chars=MAX_PURSUIT_BLOCK_CHARS,
    )


def observe_turn_feedback(
    config: AppConfig,
    user_text: str = "",
    *,
    client_id: str = "",
    session_id: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    """对上一轮注入的认知透镜执行 0-Token 信用分配与 Oja 赫布更新。"""
    text = str(user_text or kwargs.get("query") or "").strip()
    session = get_session_cognitive_state(config, client_id=client_id, session_id=session_id)
    injected = list(session.last_injected_lenses)
    coactivated = list(session.last_coactivated_nodes)

    if not injected or not text:
        return {
            "ok": True,
            "evaluated": False,
            "polarity": "none",
            "updated_lenses": [],
            "flagged_mitosis": [],
        }

    # 消费单次注入记录，防重复计分
    session.last_injected_lenses = []
    session.last_coactivated_nodes = []

    if _TOPIC_SWITCH_RE.search(text):
        return {
            "ok": True,
            "evaluated": False,
            "polarity": "topic_switch",
            "updated_lenses": [],
            "flagged_mitosis": [],
        }

    is_friction = bool(_FRICTION_FEEDBACK_RE.search(text))
    doc = load_cognition_document(config)
    graph = get_cached_profile_graph(config)

    updated_keys: list[str] = []
    flagged_mitosis: list[str] = []
    doc_dirty = False

    for lid, _score in injected:
        l_key = _strip_prefix(lid, "lens:")
        rec = doc.lenses.get(l_key)
        if rec is None or rec.stage == "retired":
            continue
        if is_friction:
            rec.f_stat = round(rec.f_stat + 1.5, 3)
            ratio = rec.f_stat / max(1.0, rec.s_stat + rec.f_stat)
            if rec.f_stat >= 1.5 and ratio >= 0.28:
                rec.flag_mitosis = True
                flagged_mitosis.append(l_key)
        else:
            rec.s_stat = round(rec.s_stat + 0.5, 3)
        updated_keys.append(l_key)
        doc_dirty = True

    if not is_friction and len(coactivated) >= 2:
        graph.engine.hebbian_update(coactivated, eta=0.12, row_cap=OJA_ROW_CAP)
        save_hebbian_synapses(config, graph.engine.hebb_adj)

    if doc_dirty:
        save_cognition_document(config, doc)

    return {
        "ok": True,
        "evaluated": True,
        "polarity": "friction" if is_friction else "smooth",
        "updated_lenses": updated_keys,
        "flagged_mitosis": flagged_mitosis,
    }


def detect_axiom_clusters(
    config: AppConfig,
    *,
    min_lenses: int = 3,
    min_coupling: float = 0.30,
) -> list[list[str]]:
    """在当前 Vault 认知图谱的 `validated` 透镜上运行 0-Token 连通核检测。"""
    graph = get_cached_profile_graph(config)
    return graph.engine.detect_axiom_clusters(min_lenses=min_lenses, min_coupling=min_coupling)


def _discover_episode_tensions(engine: SERACognitiveEngine, doc: CognitionDocument) -> list[str]:
    """0-Token 扫描近期情景与笔记节点中的预测误差（δ）与行为反差对。"""
    existing_corpus = " ".join(
        [f"{ln.title} {ln.body}" for ln in doc.lenses.values()]
        + [f"{tn.title} {tn.side_a} {tn.side_b}" for tn in doc.tensions.values()]
    )
    existing_toks = set(segment_text(existing_corpus)) if existing_corpus else set()

    episodes = [
        n
        for n in engine.nodes.values()
        if n.kind == "section" and not n.node_id.startswith("dist:")
    ]
    episodes.sort(key=lambda x: (x.day_created, x.node_id), reverse=True)

    discovered: list[str] = []
    pushback_eps: list[CogNode] = []
    praise_eps: list[CogNode] = []

    for ep in episodes[:120]:
        full = f"{ep.title} {ep.body}"
        ep_toks = set(segment_text(full))
        # 若该事件核心词已被现有透镜充分覆盖则不重复送审
        if ep_toks and existing_toks and (len(ep_toks & existing_toks) / max(1, len(ep_toks))) >= 0.65:
            continue

        if _SURPRISE_EPISODE_RE.search(full):
            # 尝试配对一条共享主题词但更早的前序印象事件
            partner: CogNode | None = None
            best_ov = 0
            for older in episodes:
                if older.node_id == ep.node_id or older.day_created > ep.day_created:
                    continue
                ov = len(ep_toks & set(segment_text(f"{older.title} {older.body}")) - CJK_STOP_TOKENS)
                if ov > best_ov and ov >= 2:
                    best_ov = ov
                    partner = older
            if partner is not None:
                discovered.append(
                    f"- [预测误差 δ 对] 旧印象({partner.node_id}: {_clean_single_line(partner.body, 85)}) "
                    f"⚡ 新反例({ep.node_id}: {_clean_single_line(ep.body, 95)})"
                )
            else:
                discovered.append(
                    f"- [预测误差 δ] ({ep.node_id} · {ep.domain}): {_clean_single_line(ep.body, 120)}"
                )

        if _PUSHBACK_EPISODE_RE.search(full):
            pushback_eps.append(ep)
        if _PRAISE_EPISODE_RE.search(full):
            praise_eps.append(ep)

    if pushback_eps and praise_eps:
        pb = pushback_eps[0]
        pr = praise_eps[0]
        if pb.node_id != pr.node_id:
            discovered.append(
                f"- [情境反差分裂候选] 碰壁场景({pb.node_id}: {_clean_single_line(pb.body, 85)}) "
                f"⚡ 获赞场景({pr.node_id}: {_clean_single_line(pr.body, 85)})"
            )
        else:
            discovered.append(
                f"- [情境反差分裂候选] ({pb.node_id}): {_clean_single_line(pb.body, 140)}"
            )

    return discovered[:4]


def build_crucible_context(
    config: AppConfig,
    *,
    now_utc: dt.datetime | None = None,
    is_nightly: bool | None = None,
    **kwargs: Any,
) -> str:
    """0-Token 睡眠期突触编译熔炉输入构建器（无值得编译的认知信号时返回空串 `""`）。"""
    _ = now_utc, kwargs
    full_sleep_mode = True if is_nightly is None else bool(is_nightly)
    graph = get_cached_profile_graph(config)
    doc = graph.doc
    eng = graph.engine

    blocks: list[str] = []

    # 1) 发生摩擦/待分裂或待复核的现有透镜
    friction_lines: list[str] = []
    for ln in doc.lenses.values():
        if ln.stage == "retired":
            continue
        if ln.flag_mitosis or ln.needs_recheck or ln.f_stat >= 1.5:
            tag = "flag_mitosis" if ln.flag_mitosis else ("needs_recheck" if ln.needs_recheck else "friction")
            friction_lines.append(
                f"- lens_key={ln.lens_key} ({tag}, S={ln.s_stat}, F={ln.f_stat}): {ln.body}"
            )
    if friction_lines:
        blocks.append("<lenses_with_friction>\n" + "\n".join(friction_lines[:5]) + "\n</lenses_with_friction>")

    # 2) 未决张力 + 原始事件预测误差对
    tension_lines: list[str] = []
    for tn in doc.tensions.values():
        if tn.status == "open":
            tension_lines.append(
                f"- tension_key={tn.tension_key} [{tn.domain}]: A={tn.side_a} ⚡ B={tn.side_b}"
            )
    tension_lines.extend(_discover_episode_tensions(eng, doc))
    if tension_lines:
        blocks.append("<open_tensions>\n" + "\n".join(tension_lines[:6]) + "\n</open_tensions>")

    # 3) Koestler 异质双轨碰撞采样 B(A, B)
    if full_sleep_mode:
        sec_nodes = [
            n
            for n in eng.nodes.values()
            if n.kind == "section" and not n.node_id.startswith("dist:")
        ]
        sec_nodes.sort(key=lambda x: (x.day_created, x.node_id), reverse=True)
        # 工作域机制类事实（命中标准结构母题）固定配额：避免被近期日记/创意反差对挤出采样池
        work_mech_nodes = [
            n
            for n in sec_nodes
            if n.node_id.startswith("sec:")
            and n.domain == "work"
            and _infer_latent_motifs(f"{n.title} {n.body}")
        ]
        recent_ids = [n.node_id for n in sec_nodes[:25]]
        pool_ids = [n.node_id for n in sec_nodes[:160]]
        for n in work_mech_nodes[:4]:
            if n.node_id not in recent_ids:
                recent_ids.append(n.node_id)
            if n.node_id not in pool_ids:
                pool_ids.append(n.node_id)
        biso_pairs = eng.sample_bisociation_pairs(recent_ids, pool_ids, top_k=3)
        if biso_pairs:
            b_lines: list[str] = []
            for u, v, b_score in biso_pairs:
                nu = eng.nodes[u]
                nv = eng.nodes[v]
                b_lines.append(
                    f"- B={b_score:.4f} | [{nu.domain}] {u} ({_clean_single_line(nu.title, 36)}: {_clean_single_line(nu.body, 75)}) "
                    f"⊗ [{nv.domain}] {v} ({_clean_single_line(nv.title, 36)}: {_clean_single_line(nv.body, 75)})"
                )
            blocks.append("<koestler_bisociations>\n" + "\n".join(b_lines) + "\n</koestler_bisociations>")

        # 3b) 工作域机制候选池（固定配额，不被纯日记反差挤出；供提炼正交组合/真实生效路径/幂等边界等机制透镜）
        covered_corpus = " ".join(
            f"{ln.title} {ln.body} {' '.join(ln.transfer_hooks)}" for ln in doc.lenses.values()
        )
        covered_toks = set(segment_text(covered_corpus)) if covered_corpus else set()
        mech_lines: list[str] = []
        for n in work_mech_nodes:
            sec_toks = set(segment_text(f"{n.title} {n.body}"))
            if sec_toks and covered_toks and (len(sec_toks & covered_toks) / max(1, len(sec_toks))) >= 0.65:
                continue
            motifs_txt = "、".join(_infer_latent_motifs(f"{n.title} {n.body}")[:3])
            mech_lines.append(
                f"- {n.node_id} ({_clean_single_line(n.title, 36)}: {_clean_single_line(n.body, 85)}) 结构母题={motifs_txt}"
            )
            if len(mech_lines) >= 4:
                break
        if mech_lines:
            blocks.append(
                "<mechanism_candidates>\n" + "\n".join(mech_lines) + "\n</mechanism_candidates>"
            )

        # 4) 周度已验证透镜连通核结晶候选
        clusters = eng.detect_axiom_clusters(min_lenses=3, min_coupling=0.30)
        covered_sets = [
            {f"lens:{_strip_prefix(x, 'lens:')}" for x in ax.supporting_lenses}
            for ax in doc.axioms.values()
        ]
        uncovered = [c for c in clusters if not any(set(c).issubset(cov) for cov in covered_sets)]
        if uncovered:
            c_lines: list[str] = []
            for comp in uncovered[:2]:
                desc = " + ".join(
                    f"{_strip_prefix(lid, 'lens:')}({eng.nodes[lid].title})"
                    for lid in comp
                    if lid in eng.nodes
                )
                c_lines.append(f"- 已验证高耦合透镜簇（>=3 条，可结晶为 axiom_crystallize）：{desc}")
            blocks.append("<axiom_candidates>\n" + "\n".join(c_lines) + "\n</axiom_candidates>")

    if not blocks:
        return ""

    guide = (
        "<compiler_protocol>\n"
        "若上述张力对、异质碰撞或工作域机制候选确有深层结构同构/可复用机制/边界分裂（牵强则绝不硬凑），可在 operations 中附带可选认知编译操作：\n"
        "0. 也可从 <mechanism_candidates> 提炼机制类透镜（如正交组合涌现替代枚举配置表、先查真实生效路径、幂等状态机边界），须引用其中真实出现的事件或笔记。\n"
        "1. lens_upsert: {\"op_type\":\"lens_upsert\",\"lens_key\":\"<域.简短键>\",\"title\":\"<标题>\",\"domain\":\"work|daily|creative|shared\","
        "\"body\":\"惯性陷阱：<默认毛病> → 校准支点：<精确支点(总长<=100字)>\",\"motifs\":[\"<抽象结构母题>\"],"
        "\"transfer_hooks\":[\"<8-16个未来在其他完全不同领域遇到同类结构问题时会说出的日常口语触发词>\"],"
        "\"inhibit_cues\":[\"<边界抑制词>\"],\"trajectory\":\"曾以为[...] → 因[...]修正为[...]\",\"source_refs\":[\"<事件或笔记引用>\"]}\n"
        "2. lens_split: {\"op_type\":\"lens_split\",\"parent_lens_key\":\"<可选父键>\",\"children\":[<2个互斥子透镜对象，自动建立双向侧向抑制>]}\n"
        "3. tension_capture: {\"op_type\":\"tension_capture\",\"tension_key\":\"<键>\",\"domain\":\"...\",\"side_a\":\"...\",\"side_b\":\"...\",\"motifs\":[...]}\n"
        "4. axiom_crystallize: {\"op_type\":\"axiom_crystallize\",\"axiom_key\":\"<键>\",\"title\":\"...\",\"body\":\"...\",\"supporting_lenses\":[\"<至少3条validated透镜>\"]}\n"
        "</compiler_protocol>"
    )
    return "<cognitive_crucible>\n" + "\n".join(blocks) + "\n" + guide + "\n</cognitive_crucible>"


def _filter_human_source_refs(refs: list[str]) -> list[str]:
    out: list[str] = []
    for r in refs:
        clean = str(r or "").strip()
        if not clean:
            continue
        low = clean.lower()
        if any(low.startswith(p) for p in _SELF_GENERATED_REF_PREFIXES):
            continue
        if clean not in out:
            out.append(clean)
    return out


def _compose_lens_body(op: dict[str, Any], fallback: str = "") -> str:
    raw_body = str(op.get("body") or op.get("stance") or op.get("content") or "").strip()
    trap = str(op.get("trap") or op.get("inertia_trap") or "").strip()
    pivot = str(op.get("pivot") or op.get("calibrated_pivot") or "").strip()
    if trap and pivot and "→" not in raw_body:
        raw_body = f"惯性陷阱：{trap} → 校准支点：{pivot}"
    return _clean_single_line(raw_body or fallback, MAX_LENS_BODY_CHARS)


def _extract_trajectory_lines(raw: Any, existing: list[str] | None = None) -> list[str]:
    if raw is None or raw == "":
        return list(existing or [])[:MAX_TRAJECTORY_LINES]
    if isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw if str(x).strip()]
    else:
        items = [ln.strip() for ln in str(raw).splitlines() if ln.strip()]
    cleaned = [
        _clean_single_line(re.sub(r"^>\s*(?:演化轨迹[：:]\s*)?", "", it), 90)
        for it in items
        if _clean_single_line(it)
    ]
    if not cleaned:
        return list(existing or [])[:MAX_TRAJECTORY_LINES]
    merged = (list(existing or []) + [c for c in cleaned if c not in (existing or [])])[-MAX_TRAJECTORY_LINES:]
    return merged


def _upsert_single_lens_in_doc(
    doc: CognitionDocument,
    op: dict[str, Any],
    *,
    has_human_source: bool,
    today_iso: str,
    inherited_human_anchors: int = 0,
    sibling_inhibitors: list[str] | None = None,
) -> str | None:
    raw_key = str(
        op.get("lens_key") or op.get("key") or op.get("node_id") or op.get("title") or ""
    ).strip()
    l_key = _strip_prefix(_strip_prefix(raw_key, "lens:"), "lens.")
    if not l_key:
        return None

    prev = doc.lenses.get(l_key)
    title = _clean_single_line(op.get("title") or (prev.title if prev else l_key), 80)
    domain = _normalize_domain(op.get("domain"), prev.domain if prev else "shared")
    body = _compose_lens_body(op, fallback=prev.body if prev else "")
    if not body:
        return None

    op_refs = _as_clean_list(op.get("source_refs"))
    merged_refs = list(dict.fromkeys((prev.source_refs if prev else []) + op_refs))[:24]
    human_refs = _filter_human_source_refs(op_refs)
    all_human_refs = _filter_human_source_refs(merged_refs)

    # 真人锚点防幻觉晋升铁壁：has_human_source=False 绝对禁止增加 human_anchors 或晋升 validated！
    prev_anchors = max(prev.human_anchors if prev else 0, inherited_human_anchors)
    if has_human_source:
        if prev is not None or inherited_human_anchors > 0:
            new_anchors = max(prev_anchors + 1, len(all_human_refs))
        else:
            new_anchors = len(human_refs) if len(human_refs) >= 2 else 1
    else:
        new_anchors = prev_anchors

    requested_stage = str(op.get("stage") or "").strip().lower()
    if requested_stage == "retired":
        stage = "retired"
    elif new_anchors >= 2 and (has_human_source or (prev is not None and prev.stage == "validated")):
        stage = "validated"
    else:
        stage = "hypothesis"

    motifs = _as_clean_list(op.get("motifs")) or (list(prev.motifs) if prev else [])
    hooks = _as_clean_list(
        op.get("transfer_hooks") or op.get("hooks") or op.get("symptom_cloud")
    ) or (list(prev.transfer_hooks) if prev else [])
    inh_cues = _as_clean_list(op.get("inhibit_cues") or op.get("boundary_inhibitors")) or (
        list(prev.inhibit_cues) if prev else []
    )
    raw_sibs = _as_clean_list(op.get("inhibit_lenses") or op.get("competing_lenses") or op.get("siblings"))
    all_sibs = list(
        dict.fromkeys(
            [_strip_prefix(x, "lens:") for x in (prev.inhibit_lenses if prev else [])]
            + [_strip_prefix(x, "lens:") for x in raw_sibs]
            + [_strip_prefix(x, "lens:") for x in (sibling_inhibitors or [])]
        )
    )
    all_sibs = [s for s in all_sibs if s and s != l_key]

    traj = _extract_trajectory_lines(
        op.get("trajectory") or op.get("evolution") or op.get("evolution_trajectory"),
        existing=prev.trajectory if prev else None,
    )

    doc.lenses[l_key] = LensRecord(
        lens_key=l_key,
        title=title,
        domain=domain,
        stage=stage,
        human_anchors=new_anchors,
        s_stat=prev.s_stat if prev else (3.0 if stage == "validated" else 1.0),
        f_stat=0.0 if (has_human_source and op.get("reset_friction")) else (prev.f_stat if prev else 0.0),
        motifs=motifs,
        transfer_hooks=hooks,
        inhibit_cues=inh_cues,
        inhibit_lenses=all_sibs,
        body=body,
        source_refs=merged_refs,
        trajectory=traj,
        created=(prev.created if (prev and prev.created) else today_iso),
        updated=today_iso,
        flag_mitosis=False,
        needs_recheck=False,
    )

    # 同步双向互斥边到兄弟透镜
    for sib_key in all_sibs:
        if sib_key in doc.lenses and l_key not in doc.lenses[sib_key].inhibit_lenses:
            doc.lenses[sib_key].inhibit_lenses.append(l_key)

    res_t = _strip_prefix(
        _strip_prefix(str(op.get("resolves_tension") or op.get("tension_key") or ""), "tension:"),
        "tension.",
    )
    if res_t and res_t in doc.tensions:
        doc.tensions[res_t].status = "resolved"

    return l_key


def apply_cognition_operations(
    config: AppConfig,
    ops: list[dict[str, Any]],
    *,
    has_human_source: bool = False,
    now_utc: dt.datetime | None = None,
    **kwargs: Any,
) -> int:
    """将慢脑输出的认知操作投影写入 `COGNITION.md`（死守 `SOUL.md` 哈希锁与真人锚点铁壁）。"""
    _ = kwargs
    if not ops:
        return 0

    now_dt = ensure_utc(now_utc or dt.datetime.now(dt.timezone.utc))
    today_iso = now_dt.astimezone().date().isoformat()
    cog_path = cognition_note_path(config)

    with guard_soul_immutable(config, cog_path):
        doc = load_cognition_document(config)
        applied = 0

        for raw_op in ops:
            if not isinstance(raw_op, dict):
                continue
            op_type = str(raw_op.get("op_type") or raw_op.get("type") or "").strip().lower()

            if op_type == "tension_capture":
                raw_tk = str(
                    raw_op.get("tension_key") or raw_op.get("key") or raw_op.get("id") or raw_op.get("title") or ""
                ).strip()
                t_key = _strip_prefix(_strip_prefix(raw_tk, "tension:"), "tension.")
                side_a = _clean_single_line(
                    raw_op.get("side_a")
                    or raw_op.get("prior_expectation")
                    or raw_op.get("old_impression")
                    or raw_op.get("expectation")
                    or "",
                    140,
                )
                side_b = _clean_single_line(
                    raw_op.get("side_b")
                    or raw_op.get("surprising_reality")
                    or raw_op.get("new_counterexample")
                    or raw_op.get("surprise")
                    or raw_op.get("summary")
                    or raw_op.get("content")
                    or "",
                    140,
                )
                if not t_key and (side_a or side_b):
                    t_key = (side_a[:10] or "张力") + "_" + (side_b[:10] or "反差")
                if not t_key or not (side_a or side_b):
                    continue
                title = _clean_single_line(
                    raw_op.get("title") or (f"{side_a[:18]} ⚡ {side_b[:18]}" if side_a and side_b else t_key),
                    80,
                )
                doc.tensions[t_key] = TensionRecord(
                    tension_key=t_key,
                    title=title,
                    domain=_normalize_domain(raw_op.get("domain"), "shared"),
                    status="open",
                    side_a=side_a,
                    side_b=side_b,
                    motifs=_as_clean_list(raw_op.get("motifs")),
                    source_refs=_as_clean_list(raw_op.get("source_refs")),
                    created=today_iso,
                )
                applied += 1

            elif op_type == "lens_upsert":
                l_key = _upsert_single_lens_in_doc(
                    doc,
                    raw_op,
                    has_human_source=bool(has_human_source),
                    today_iso=today_iso,
                )
                if l_key is not None:
                    applied += 1

            elif op_type == "lens_split":
                parent_raw = str(
                    raw_op.get("parent_lens_key")
                    or raw_op.get("parent_key")
                    or raw_op.get("source_lens")
                    or raw_op.get("lens_key")
                    or ""
                ).strip()
                parent_key = _strip_prefix(_strip_prefix(parent_raw, "lens:"), "lens.")
                children = raw_op.get("children") or raw_op.get("splits") or raw_op.get("sub_lenses")
                if not isinstance(children, list):
                    c_a = raw_op.get("left") or raw_op.get("child_a")
                    c_b = raw_op.get("right") or raw_op.get("child_b")
                    children = [x for x in (c_a, c_b) if isinstance(x, dict)]
                valid_children = [c for c in children if isinstance(c, dict)]
                if len(valid_children) < 2:
                    continue

                parent_rec = doc.lenses.get(parent_key) if parent_key else None
                parent_anchors = parent_rec.human_anchors if parent_rec is not None else 0
                if bool(has_human_source) and parent_anchors == 0:
                    # 来自真人交互正反场景对比直接分裂时，具备对比双侧真人基础锚点
                    op_human_refs = _filter_human_source_refs(_as_clean_list(raw_op.get("source_refs")))
                    if len(op_human_refs) >= 1 or any(
                        _filter_human_source_refs(_as_clean_list(c.get("source_refs"))) for c in valid_children
                    ):
                        parent_anchors = 1

                if parent_rec is not None:
                    parent_rec.stage = "retired"
                    parent_rec.flag_mitosis = False
                    parent_rec.updated = today_iso

                child_keys: list[str] = []
                for c in valid_children:
                    rk = str(c.get("lens_key") or c.get("key") or c.get("node_id") or c.get("title") or "").strip()
                    ck = _strip_prefix(_strip_prefix(rk, "lens:"), "lens.")
                    if ck:
                        child_keys.append(ck)

                if len(child_keys) < 2:
                    continue

                split_applied = 0
                shared_refs = _as_clean_list(raw_op.get("source_refs"))
                for c, ck in zip(valid_children, child_keys):
                    c_copy = dict(c)
                    if shared_refs and not c_copy.get("source_refs"):
                        c_copy["source_refs"] = shared_refs
                    if parent_key and not (c_copy.get("trajectory") or c_copy.get("evolution")):
                        c_copy["trajectory"] = f"由 [{parent_key}] 边界反差有丝分裂校准"
                    sibs = [other for other in child_keys if other != ck]
                    created_k = _upsert_single_lens_in_doc(
                        doc,
                        c_copy,
                        has_human_source=bool(has_human_source),
                        today_iso=today_iso,
                        inherited_human_anchors=parent_anchors if has_human_source else min(1, parent_anchors),
                        sibling_inhibitors=sibs,
                    )
                    if created_k is not None:
                        split_applied += 1

                res_t = _strip_prefix(
                    _strip_prefix(str(raw_op.get("resolves_tension") or raw_op.get("tension_key") or ""), "tension:"),
                    "tension.",
                )
                if res_t and res_t in doc.tensions:
                    doc.tensions[res_t].status = "resolved"

                if split_applied > 0:
                    applied += 1

            elif op_type == "axiom_crystallize":
                raw_ak = str(
                    raw_op.get("axiom_key") or raw_op.get("key") or raw_op.get("id") or raw_op.get("title") or ""
                ).strip()
                ax_key = _strip_prefix(_strip_prefix(raw_ak, "axiom:"), "axiom.")
                body = _clean_single_line(
                    raw_op.get("body") or raw_op.get("content") or raw_op.get("statement") or raw_op.get("principle") or "",
                    220,
                )
                raw_sup = _as_clean_list(
                    raw_op.get("supporting_lenses") or raw_op.get("lenses") or raw_op.get("source_lenses")
                )
                clean_sup = [_strip_prefix(_strip_prefix(s, "lens:"), "lens.") for s in raw_sup]
                validated_sup = [
                    s
                    for s in clean_sup
                    if s in doc.lenses and doc.lenses[s].stage == "validated" and doc.lenses[s].human_anchors >= 2
                ]
                # 公理结晶硬门槛：必须由 >= 3 条已通过双真人锚点验证的 validated 透镜支撑！
                if not ax_key or not body or len(validated_sup) < 3:
                    continue
                prev_ax = doc.axioms.get(ax_key)
                doc.axioms[ax_key] = AxiomRecord(
                    axiom_key=ax_key,
                    title=_clean_single_line(raw_op.get("title") or (prev_ax.title if prev_ax else ax_key), 80),
                    domain=_normalize_domain(raw_op.get("domain"), "shared"),
                    body=body,
                    supporting_lenses=validated_sup,
                    motifs=_as_clean_list(raw_op.get("motifs"))
                    or list(
                        dict.fromkeys(
                            m for s in validated_sup for m in doc.lenses[s].motifs
                        )
                    )[:8],
                    created=(prev_ax.created if (prev_ax and prev_ax.created) else today_iso),
                    updated=today_iso,
                )
                applied += 1

        if applied > 0:
            rendered = render_cognition_markdown(doc, today_iso=today_iso)
            atomic_write_text(cog_path, rendered)
            invalidate_cognition_cache(config)

    return applied


def run_nightly_homeostasis(
    config: AppConfig,
    *,
    now_utc: dt.datetime | None = None,
    max_unconfirmed_days: int = 21,
    **kwargs: Any,
) -> dict[str, Any]:
    """夜间突触稳态维护：赫布权重 `0.96` 衰减 + `< 0.025` 修剪 + 超 21 天单锚点假设自动退役。"""
    _ = kwargs
    now_dt = ensure_utc(now_utc or dt.datetime.now(dt.timezone.utc))
    today = now_dt.astimezone().date()

    graph = get_cached_profile_graph(config)
    syn_stats = graph.engine.nightly_homeostasis(decay=0.04, prune_below=0.025)
    if synapses_state_path(config).is_file() or graph.engine.hebb_adj or syn_stats["pruned_edges"] > 0:
        save_hebbian_synapses(config, graph.engine.hebb_adj, now_utc=now_dt)

    doc = load_cognition_document(config)
    retired_keys: list[str] = []
    for l_key, rec in doc.lenses.items():
        if rec.stage != "hypothesis" or rec.human_anchors >= 2:
            continue
        if not rec.created:
            continue
        try:
            created_date = dt.date.fromisoformat(rec.created[:10])
        except ValueError:
            continue
        if (today - created_date).days >= max_unconfirmed_days:
            rec.stage = "retired"
            rec.updated = today.isoformat()
            retired_keys.append(l_key)

    if retired_keys:
        save_cognition_document(config, doc, now_utc=now_dt)
    else:
        invalidate_cognition_cache(config)

    return {
        "ok": True,
        "pruned_edges": syn_stats["pruned_edges"],
        "remaining_edges": syn_stats["remaining_edges"],
        "retired_hypotheses": retired_keys,
    }


def _bigram_containment(target_text: str, old_text: str) -> float:
    if not target_text or not old_text:
        return 0.0
    t_grams = {t for t in segment_text(target_text) if len(t) >= 2 and t not in CJK_STOP_TOKENS}
    o_grams = {t for t in segment_text(old_text) if len(t) >= 2 and t not in CJK_STOP_TOKENS}
    if not t_grams or not o_grams:
        return 0.0
    return len(t_grams & o_grams) / max(1, min(len(t_grams), len(o_grams)))


def notify_retraction(
    config: AppConfig,
    *,
    note_path: str = "",
    section_key: str = "",
    old_text: str = "",
    **kwargs: Any,
) -> int:
    """事实撤回/覆写时的级联通知：将依赖旧事实的假设透镜与研习手稿标为 `needs_recheck`。"""
    _ = kwargs
    norm_path = str(note_path or "").replace("\\", "/").strip()
    clean_sec = str(section_key or "").strip()
    clean_old = str(old_text or "").strip()
    if not norm_path and not clean_sec and not clean_old:
        return 0

    flagged = 0
    doc = load_cognition_document(config)
    doc_dirty = False

    for rec in doc.lenses.values():
        if rec.stage == "retired" or rec.needs_recheck:
            continue
        ref_blob = " ".join(rec.source_refs)
        hit_ref = bool(
            (norm_path and norm_path in ref_blob)
            or (clean_sec and clean_sec in ref_blob)
        )
        hit_text = _bigram_containment(f"{rec.title} {rec.body}", clean_old) >= 0.42
        if hit_ref or (rec.stage == "hypothesis" and hit_text):
            rec.needs_recheck = True
            doc_dirty = True
            flagged += 1

    if doc_dirty:
        save_cognition_document(config, doc)

    try:
        from agentbrain.pursuits import flag_pursuits_for_retraction

        flagged += flag_pursuits_for_retraction(
            config,
            note_path=norm_path,
            section_key=clean_sec,
            old_text=clean_old,
        )
    except Exception:  # noqa: BLE001
        _LOGGER.debug("pursuits retraction cascade skipped", exc_info=True)

    invalidate_cognition_cache(config)
    return flagged
