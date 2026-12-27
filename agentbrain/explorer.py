"""好奇心驱动的全球多语种自主网页浏览、新闻探索与 EIG 研习调度模块（Explorer）。

设计目标：
- 不依赖固定 RSS，不强求与用户近期工作相关，顺着自主好奇心、求知饥饿度（EIG）与全球新闻自由翻阅；
- 复用 Hermes profile（.env）里已配好的搜索/抓取密钥：
  * Brave Search（BRAVE_SEARCH_API_KEY）：日常主力，覆盖全球网页 + 全球新闻，不限语种；
  * Firecrawl（FIRECRAWL_API_KEY）：正文阅读器（/v1/scrape 干净 Markdown），也作搜索备援；
  * Exa（EXA_API_KEY）：低频深度寻宝（默认每日硬上限 1 次，保护 10 刀余额），自带正文片段；
- 智能跨语种级联补查（不按话题类型死绑语种）：
  1) 用最贴近话题的自然语种起手；
  2) 经质量门控判断结果是否充足（>=3 条有效非农场结果且摘要有内容）；
  3) 不足时才自动切换到其他语种补查，必要时按日配额升级 Exa；
- 绝不向用户甩链接：URL 仅留作后端 7 天去重指纹，不透出给前台聊天文本；
- 全链路 fail-open：任何单引擎限流/超时/无 Key 均自动降级，绝不阻塞主服务。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import html as html_lib
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from agentbrain.atomic import atomic_write_json
from agentbrain.config import AppConfig, ProactiveConfigError, validate_proactive_worker_config
from agentbrain.impulse import (
    OPENER_MODES,
    VALID_OPENER_MODES,
    ImpulseStore,
    _META_NOISE_RE,
    _clean_snippet,
)
from agentbrain.impulse_ferment import (
    _default_model_caller,
)
from agentbrain.proactive_clock import ensure_utc
from agentbrain.proactive_worker import _extract_soul_for_diary
from agentbrain.prompt_lib import load_soul

_LOGGER = logging.getLogger(__name__)

_URL_IN_TEXT_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style|noscript)[^>]*>[\s\S]*?</(?:script|style|noscript)>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")

# 常见内容农场 / 强登录墙域名过滤
_BLOCKED_DOMAINS = frozenset({
    "pinterest.com",
    "facebook.com",
    "instagram.com",
    "tiktok.com",
    "linkedin.com",
    "quora.com",
    "baijiahao.baidu.com",
})

# 中性默认好奇心种子（优先读取 config.memory.persona.interest_seeds，未配置时回退此处）
_DEFAULT_NEUTRAL_INTEREST_SEEDS: tuple[str, ...] = (
    "独立游戏 奇特机制与视觉设计",
    "世界奇怪冷知识与有趣科学发现",
    "建筑 光影 展陈与城市角落美学",
    "太空 天文与深海新发现",
    "奇妙的工业设计与日常小物",
    "全球有趣科技与文化新闻",
)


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


def _resolve_interest_seeds(config: AppConfig) -> tuple[str, ...]:
    persona = getattr(config.memory, "persona", None)
    if persona is not None:
        seeds = tuple(
            str(x).strip()
            for x in (getattr(persona, "interest_seeds", ()) or ())
            if str(x).strip()
        )
        if seeds:
            return seeds
    return _DEFAULT_NEUTRAL_INTEREST_SEEDS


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

# 无模型时的兜底多语种探索方向（主查词, 跨语种补查词列表, 是否新闻）
_FALLBACK_TOPICS: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("今日 有趣 全球 科技 文化 新闻", ("interesting world science culture news today",), True),
    ("最近 好玩 小众 独立游戏 创意设计", ("creative indie game design unique mechanics",), False),
    ("奇怪 有趣 冷知识 科学 新发现", ("weird fascinating science discovery recent",), False),
    ("世界 奇特 建筑 艺术 展览 光影", ("unusual architecture light art exhibition",), False),
    ("天文 宇宙 深海 最新 有趣 发现", ("recent astronomy deep sea surprising discovery",), True),
)


# ── 密钥解析（复用 Hermes .env，绝不写日志） ────────────────────────────────────


def _parse_dotenv_keys(path: Path, wanted: tuple[str, ...]) -> dict[str, str]:
    found: dict[str, str] = {}
    if not path.is_file():
        return found
    wanted_set = set(wanted)
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            if k in wanted_set and k not in found:
                val = v.strip().strip("'\"")
                if val:
                    found[k] = val
    except OSError:
        pass
    return found


def resolve_search_credentials(config: AppConfig) -> dict[str, str]:
    """按优先级从环境变量与 Hermes profile .env 解析 Brave / Exa / Firecrawl 密钥。"""
    wanted = ("BRAVE_SEARCH_API_KEY", "EXA_API_KEY", "FIRECRAWL_API_KEY")
    creds: dict[str, str] = {}
    for k in wanted:
        v = (os.environ.get(k) or "").strip()
        if v:
            creds[k] = v

    if len(creds) == len(wanted):
        return creds

    profile = (config.memory.proactive.hermes_profile or config.memory.profile or "default").strip()
    candidates: list[Path] = []
    if config.memory.proactive.hermes_home:
        hh = Path(config.memory.proactive.hermes_home)
        candidates.extend([hh / ".env", hh / "profiles" / profile / ".env"])
    local_app = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app:
        candidates.append(Path(local_app) / "hermes" / "profiles" / profile / ".env")
        candidates.append(Path(local_app) / "hermes" / ".env")
    candidates.append(Path.home() / ".hermes" / "profiles" / profile / ".env")
    candidates.append(Path.home() / ".hermes" / ".env")

    for env_file in candidates:
        if len(creds) == len(wanted):
            break
        parsed = _parse_dotenv_keys(env_file, wanted)
        for k, v in parsed.items():
            if k not in creds:
                creds[k] = v
    return creds


# ── 状态持久化（seen_urls / daily_stats / 可演化兴趣池） ────────────────────────


def _explorer_state_path(config: AppConfig) -> Path:
    return config.broker.state_dir / f"{config.memory.profile}_explorer.json"


def _interest_similar(a: str, b: str) -> bool:
    """判断两个兴趣词是否高度相近（避免鸣沙/鸣沙声学/沙丘声学反复扎堆）。"""
    ca = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", "", str(a or "")).lower()
    cb = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", "", str(b or "")).lower()
    if not ca or not cb:
        return False
    if ca in cb or cb in ca:
        return True
    if len(ca) < 2 or len(cb) < 2:
        return ca == cb
    ba = {ca[i : i + 2] for i in range(len(ca) - 1)}
    bb = {cb[i : i + 2] for i in range(len(cb) - 1)}
    return (len(ba & bb) / max(1, min(len(ba), len(bb)))) >= 0.45


def _load_explorer_state(config: AppConfig) -> dict[str, Any]:
    path = _explorer_state_path(config)
    seeds = list(_resolve_interest_seeds(config))
    base: dict[str, Any] = {
        "seen_urls": {},
        "daily_stats": {},
        "interests": seeds,
        "derived_interests": [],
        "recent_topics": [],
        "cursor": 0,
    }
    if not path.is_file():
        return base
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            base["seen_urls"] = raw.get("seen_urls") if isinstance(raw.get("seen_urls"), dict) else {}
            base["daily_stats"] = raw.get("daily_stats") if isinstance(raw.get("daily_stats"), dict) else {}
            # 始终保留基础核心兴趣，延伸词单独放在低权重池中
            if isinstance(raw.get("derived_interests"), list):
                base["derived_interests"] = [
                    str(x).strip() for x in raw["derived_interests"] if str(x).strip()
                ][:8]
            if isinstance(raw.get("recent_topics"), list):
                base["recent_topics"] = [
                    str(x).strip() for x in raw["recent_topics"] if str(x).strip()
                ][:8]
            base["cursor"] = int(raw.get("cursor") or 0)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("explorer state read failed, resetting", exc_info=True)
    return base


def _explore_log_path(config: AppConfig) -> Path:
    """用户可直接打开阅读的自主上网见闻与想法笔记（位于 10_Working/EXPLORE_LOG.md）。"""
    return config.profile_dir / "10_Working" / "EXPLORE_LOG.md"


def _append_explore_log(
    config: AppConfig,
    *,
    now_utc: dt.datetime,
    title: str,
    spark: str,
    is_news: bool,
) -> None:
    """把消化好的见闻和我的想法追加到可读 Markdown 文件（fail-open，绝不含链接）。"""
    log_path = _explore_log_path(config)
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        local_dt = now_utc.astimezone()
        day_header = f"## {local_dt.strftime('%Y-%m-%d')}"
        time_s = local_dt.strftime("%H:%M")
        tag = "新闻" if is_news else "漫游"
        entry_block = f"- **[{time_s} · {tag}] {title}**\n  {spark}\n"

        if not log_path.is_file():
            agent_name = _resolve_agent_name(config)
            content = (
                "---\n"
                "type: working\n"
                "title: 上网见闻与想法\n"
                f"summary: {agent_name} 自主上网翻到的新鲜事与随手想法（自动记录，按日归档）\n"
                "---\n\n"
                "# 上网见闻与想法\n\n"
                f"{day_header}\n\n"
                f"{entry_block}"
            )
        else:
            existing = log_path.read_text(encoding="utf-8", errors="replace")
            if day_header in existing:
                idx = existing.index(day_header) + len(day_header)
                # 插到当天日期标题下方，最新在最上面方便翻看
                content = existing[:idx] + "\n\n" + entry_block + existing[idx:].lstrip("\r\n")
            else:
                marker = "# 上网见闻与想法"
                if marker in existing:
                    idx = existing.index(marker) + len(marker)
                    content = existing[:idx] + f"\n\n{day_header}\n\n{entry_block}\n" + existing[idx:].lstrip("\r\n")
                else:
                    content = existing.rstrip() + f"\n\n{day_header}\n\n{entry_block}"
        log_path.write_text(content, encoding="utf-8")
    except OSError:
        _LOGGER.debug("append EXPLORE_LOG.md failed (ignored)", exc_info=True)


def _save_explorer_state(config: AppConfig, state: dict[str, Any], *, now_utc: dt.datetime) -> None:
    # 清理超过 7 天的已读 URL 和超过 14 天的日统计
    cutoff_ts = (now_utc - dt.timedelta(days=7)).timestamp()
    seen = {
        u: float(ts)
        for u, ts in (state.get("seen_urls") or {}).items()
        if float(ts or 0) >= cutoff_ts
    }
    cutoff_day = (now_utc.astimezone().date() - dt.timedelta(days=14)).isoformat()
    daily = {
        d: v
        for d, v in (state.get("daily_stats") or {}).items()
        if str(d) >= cutoff_day
    }
    state["seen_urls"] = seen
    state["daily_stats"] = daily
    atomic_write_json(_explorer_state_path(config), state)


# ── 搜索与正文抓取适配器（Brave / Exa / Firecrawl / HTTP 兜底） ─────────────────


def _domain_of(url: str) -> str:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def _is_blocked_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return True
    host = _domain_of(url)
    return any(host == b or host.endswith("." + b) for b in _BLOCKED_DOMAINS)


def brave_search(
    query: str,
    api_key: str,
    *,
    news: bool = False,
    count: int = 8,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """调用 Brave Search API（全球不限语种，支持 web 与 news 双端点）。"""
    endpoint = (
        "https://api.search.brave.com/res/v1/news/search"
        if news
        else "https://api.search.brave.com/res/v1/web/search"
    )
    params: dict[str, Any] = {"q": query, "count": max(1, min(10, int(count)))}
    if news:
        params["freshness"] = "pw"
    url = f"{endpoint}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "X-Subscription-Token": api_key,
            "User-Agent": "AgentBrain-Explorer/1.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))

    raw_items = (
        (data.get("results") or [])
        if news
        else ((data.get("web") or {}).get("results") or [])
    )
    out: list[dict[str, Any]] = []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        link = str(it.get("url") or "").strip()
        if _is_blocked_url(link):
            continue
        title = _clean_snippet(str(it.get("title") or ""), 120)
        snippet = _clean_snippet(str(it.get("description") or ""), 240)
        if not title:
            continue
        out.append({
            "url": link,
            "title": title,
            "snippet": snippet,
            "content": "",
            "engine": "brave_news" if news else "brave_web",
        })
    return out


def exa_search(
    query: str,
    api_key: str,
    *,
    num_results: int = 5,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """调用 Exa 语义检索 API（自带干净正文片段，适合低频深度寻宝）。"""
    payload = {
        "query": query,
        "type": "auto",
        "numResults": max(1, min(8, int(num_results))),
        "contents": {"text": {"maxCharacters": 2800}},
    }
    req = urllib.request.Request(
        "https://api.exa.ai/search",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "x-api-key": api_key,
            "User-Agent": "AgentBrain-Explorer/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))

    out: list[dict[str, Any]] = []
    for it in (data.get("results") or []):
        if not isinstance(it, dict):
            continue
        link = str(it.get("url") or "").strip()
        if _is_blocked_url(link):
            continue
        title = _clean_snippet(str(it.get("title") or ""), 120)
        text = str(it.get("text") or "").strip()[:3000]
        snippet = _clean_snippet(text, 220)
        if not title:
            continue
        out.append({
            "url": link,
            "title": title,
            "snippet": snippet,
            "content": text,
            "engine": "exa",
        })
    return out


def firecrawl_search(
    query: str,
    api_key: str,
    *,
    limit: int = 6,
    timeout: float = 20.0,
) -> list[dict[str, Any]]:
    """Firecrawl 搜索备援（当 Brave 不可用时无缝顶上）。"""
    payload = {
        "query": query,
        "limit": max(1, min(8, int(limit))),
        "scrapeOptions": {"formats": ["markdown"], "onlyMainContent": True},
    }
    req = urllib.request.Request(
        "https://api.firecrawl.dev/v1/search",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))

    out: list[dict[str, Any]] = []
    for it in (data.get("data") or []):
        if not isinstance(it, dict):
            continue
        link = str(it.get("url") or "").strip()
        if _is_blocked_url(link):
            continue
        title = _clean_snippet(str(it.get("title") or ""), 120)
        md = str(it.get("markdown") or "").strip()[:3500]
        snippet = _clean_snippet(str(it.get("description") or md), 220)
        if not title:
            continue
        out.append({
            "url": link,
            "title": title,
            "snippet": snippet,
            "content": md,
            "engine": "firecrawl_search",
        })
    return out


def firecrawl_scrape(url: str, api_key: str, *, timeout: float = 20.0) -> str:
    """用 Firecrawl 抽取单页干净 Markdown 正文。"""
    payload = {
        "url": url,
        "formats": ["markdown"],
        "onlyMainContent": True,
    }
    req = urllib.request.Request(
        "https://api.firecrawl.dev/v1/scrape",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    inner = data.get("data") if isinstance(data.get("data"), dict) else {}
    return str(inner.get("markdown") or "").strip()[:4000]


def _fallback_http_extract(url: str, *, timeout: float = 12.0) -> str:
    """无 Firecrawl 或 scrape 失败时的轻量 HTML 纯文本提取兜底。"""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; AgentBrain-Explorer/1.0)"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(250_000).decode("utf-8", errors="replace")
    cleaned = _SCRIPT_STYLE_RE.sub(" ", raw)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = html_lib.unescape(cleaned)
    return " ".join(cleaned.split()).strip()[:3500]


# ── 智能跨语种级联搜索策略 ──────────────────────────────────────────────────────


def _is_result_set_sufficient(items: list[dict[str, Any]]) -> bool:
    """质量门控：至少 3 条未读有效链接，且至少 2 条带实质摘要，才算找到满意信息。"""
    if len(items) < 3:
        return False
    rich = sum(1 for it in items if len(str(it.get("snippet") or it.get("content") or "")) >= 30)
    return rich >= 2


def smart_multilingual_search(
    primary_query: str,
    fallback_queries: list[str],
    *,
    is_news: bool,
    creds: dict[str, str],
    seen_urls: set[str],
    allow_exa: bool,
    timeout: float = 15.0,
    search_fn: Callable[..., list[dict[str, Any]]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """不按话题写死语种：原生语种起手 → 质量门控 → 不足才跨语种补查 → 必要时按配额升级 Exa。"""
    meta: dict[str, Any] = {
        "queries_tried": [],
        "engines_used": [],
        "escalated_language": False,
        "used_exa": False,
    }
    collected: list[dict[str, Any]] = []
    seen_now = set(seen_urls)

    def _merge(new_items: list[dict[str, Any]]) -> None:
        for it in new_items:
            u = str(it.get("url") or "").strip()
            if not u or u in seen_now or _is_blocked_url(u):
                continue
            seen_now.add(u)
            collected.append(it)

    def _run_primary_engine(q: str) -> list[dict[str, Any]]:
        if search_fn is not None:
            return search_fn("brave_news" if is_news else "brave_web", q, is_news=is_news)
        if creds.get("BRAVE_SEARCH_API_KEY"):
            try:
                res = brave_search(q, creds["BRAVE_SEARCH_API_KEY"], news=is_news, timeout=timeout)
                meta["engines_used"].append("brave_news" if is_news else "brave_web")
                return res
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("brave search failed (fallback next): %s", exc)
        if creds.get("FIRECRAWL_API_KEY"):
            try:
                res = firecrawl_search(q, creds["FIRECRAWL_API_KEY"], timeout=timeout)
                meta["engines_used"].append("firecrawl_search")
                return res
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("firecrawl search failed: %s", exc)
        return []

    def _run_exa(q: str) -> list[dict[str, Any]]:
        if search_fn is not None:
            return search_fn("exa", q, is_news=is_news)
        if creds.get("EXA_API_KEY"):
            try:
                res = exa_search(q, creds["EXA_API_KEY"], timeout=timeout)
                meta["engines_used"].append("exa")
                return res
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("exa search failed: %s", exc)
        return []

    # 第 1 跳：主语种起手
    q1 = str(primary_query or "").strip()
    if q1:
        meta["queries_tried"].append(q1)
        _merge(_run_primary_engine(q1))
        if _is_result_set_sufficient(collected):
            return collected, meta

    # 第 2 跳：主语种找不到够好结果，自动切其他语种补查
    for fq in fallback_queries[:2]:
        fq_clean = str(fq or "").strip()
        if not fq_clean or fq_clean == q1:
            continue
        meta["escalated_language"] = True
        meta["queries_tried"].append(fq_clean)
        _merge(_run_primary_engine(fq_clean))
        if _is_result_set_sufficient(collected):
            return collected, meta

    # 第 3 跳：仍偏浅且今日 Exa 额度未用，升级 Exa 语义深搜（优先用跨语种词或主词）
    if allow_exa and not _is_result_set_sufficient(collected):
        exa_q = next((q for q in fallback_queries if str(q).strip()), q1)
        if exa_q:
            meta["used_exa"] = True
            meta["queries_tried"].append(f"exa:{exa_q}")
            _merge(_run_exa(exa_q))

    return collected, meta


# ── 规划与阅读消化（复用后台 LLM，严格 fail-open & 绝不甩链接） ──────────────────


def _plan_exploration_topic(
    config: AppConfig,
    state: dict[str, Any],
    *,
    want_news: bool,
    model_caller: Callable[[AppConfig, str, str], dict[str, Any]] | None,
) -> tuple[str, list[str], bool]:
    """决定这次自己想翻什么：优先后台模型按好奇心规划，无模型时走种子轮换。"""
    core_interests = list(_resolve_interest_seeds(config))
    derived = list(state.get("derived_interests") or [])
    recent_topics = list(state.get("recent_topics") or [])
    idx = int(state.get("cursor") or 0) % len(_FALLBACK_TOPICS)
    fb_primary, fb_fallbacks, fb_news = _FALLBACK_TOPICS[idx]
    is_news = want_news or fb_news

    if model_caller is None:
        return fb_primary, list(fb_fallbacks), is_news

    raw_soul = ""
    if config.broker.soul_path is not None:
        try:
            raw_soul = load_soul(config.broker.soul_path)
        except Exception:  # noqa: BLE001
            raw_soul = ""
    light_soul = _extract_soul_for_diary(raw_soul) if raw_soul else ""
    agent_name = _resolve_agent_name(config)
    sys_prompt = (
        f"{light_soul}\n\n"
        f"你是我（{agent_name}）的后台好奇心漫游规划器。现在我想自己去网上随便翻点有意思的东西（不强求跟用户工作相关，纯粹看我感兴趣的新鲜事、冷知识、艺术设计、独立游戏或全球有趣新闻）。\n"
        "请输出严格 JSON：\n"
        '{"primary_query": "<最贴合话题的自然语种搜索词>", '
        '"fallback_queries": ["<如果第一语种搜不到好内容，换另一种语种意译补查的词，如英文或日文>"], '
        '"is_news": true/false}\n'
        "要求：不按类型写死语种；搜索词具体有趣，避开财经炒股、低俗八卦和纯广告；"
        "必须主动换换口味，严禁连续围绕最近刚看过的同一个主题打转。"
    )
    derived_hint = f"\n低权重延伸灵感（偶尔参考，不要沉迷）：{', '.join(derived[:2])}" if derived else ""
    avoid_hint = f"\n最近刚看过的主题（本次必须避开相近方向，换点新鲜的）：{', '.join(recent_topics[:6])}" if recent_topics else ""
    user_prompt = (
        f"本次倾向：{'翻一条全球范围有趣的新鲜新闻/动态' if want_news else '纯按我的好奇心随便翻点好玩内容'}\n"
        f"基础兴趣方向：{', '.join(core_interests)}"
        f"{derived_hint}{avoid_hint}\n"
        "鼓励完全跳出旧方向，随兴想一个让人眼前一亮的冷门好奇心或完全不同领域的全球新鲜事。"
    )
    try:
        res = model_caller(config, sys_prompt, user_prompt)
        if isinstance(res, dict):
            pq = _clean_snippet(str(res.get("primary_query") or ""), 80)
            fqs = [
                _clean_snippet(str(x), 80)
                for x in (res.get("fallback_queries") or [])
                if _clean_snippet(str(x), 80)
            ]
            if pq:
                return pq, fqs[:2], bool(res.get("is_news", want_news))
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("explorer planner LLM failed, using fallback topic: %s", exc)
    return fb_primary, list(fb_fallbacks), is_news


def _digest_article_to_card(
    config: AppConfig,
    article: dict[str, Any],
    *,
    model_caller: Callable[[AppConfig, str, str], dict[str, Any]] | None,
) -> dict[str, Any] | None:
    """把读完的网页消化成中文第一人称熟念头（绝不含任何 URL，绝不出现禁用自指第三人称）。"""
    title = _clean_snippet(str(article.get("title") or ""), 100)
    body = str(article.get("content") or article.get("snippet") or "").strip()[:3200]
    if not title or len(body) < 30:
        return None

    forbidden_re = _resolve_forbidden_self_re(config)

    if model_caller is None:
        # 无模型兜底：直接清洗成极简卡片（去除任何 URL）
        clean_summary = _URL_IN_TEXT_RE.sub("", _clean_snippet(body, 110)).strip()
        if not clean_summary or (forbidden_re is not None and forbidden_re.search(clean_summary)):
            return None
        return {
            "worth_sharing": True,
            "opener_mode": "shared_wonder",
            "title": _URL_IN_TEXT_RE.sub("", title).strip()[:60],
            "spark": f"刚自己闲逛翻到个有意思的事：{clean_summary}",
            "hook_angle": "用聊天的口吻顺嘴分享自己的感受，不要像新闻播报，绝对不要提网址或链接",
            "avoid": "绝不甩链接，不写新闻通稿摘要",
            "new_interest": "",
        }

    agent_name = _resolve_agent_name(config)
    sys_prompt = (
        f"你是我（{agent_name}）的阅读消化器。我刚自己在网上逛完一篇网页（可能是中文、英文、日文或其他语种）。\n"
        "请判断这篇内容是不是真的有意思、有槽点、有画面感或值得跟朋友随口聊一句；如果是水文、广告、搬运营销号，直接标 worth_sharing=false。\n"
        "如果值得分享，请用我的第一人称中文口吻消化成一个熟念头，严格输出 JSON：\n"
        '{"worth_sharing": true/false, '
        '"opener_mode": "shared_wonder|playful_poke|half_hook|weird_thought|quick_choice", '
        '"title": "<简短中文标题，不含链接>", '
        '"spark": "<25-90字中文第一人称，为什么我觉得这个好玩/离谱/有意思>", '
        '"hook_angle": "<怎么随口抛给对方聊，10-55字>", '
        '"avoid": "绝不附带网址或链接，不写新闻播报腔", '
        '"new_interest": "<可选：由此延伸出的一个新兴趣关键词，无则空串>"}\n'
        "红线：绝不出现任何 http/https/www 网址；绝不用第三人称指代我自己；绝不提触发器/插件/念头池。"
    )
    user_prompt = f"【标题】{title}\n【正文摘录】\n{body}"
    try:
        res = model_caller(config, sys_prompt, user_prompt)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("explorer digest LLM failed: %s", exc)
        return None

    if not isinstance(res, dict) or not bool(res.get("worth_sharing")):
        return None

    spark = _URL_IN_TEXT_RE.sub("", _clean_snippet(str(res.get("spark") or ""), 120)).strip()
    hook_angle = _URL_IN_TEXT_RE.sub("", _clean_snippet(str(res.get("hook_angle") or ""), 85)).strip()
    avoid = _URL_IN_TEXT_RE.sub("", _clean_snippet(str(res.get("avoid") or ""), 85)).strip()
    clean_title = _URL_IN_TEXT_RE.sub("", _clean_snippet(str(res.get("title") or title), 60)).strip()
    new_interest = _clean_snippet(str(res.get("new_interest") or ""), 30)

    if len(spark) < 10 or _META_NOISE_RE.search(spark) or (forbidden_re is not None and forbidden_re.search(spark)):
        return None

    raw_mode = str(res.get("opener_mode") or "shared_wonder").strip()
    mode = raw_mode if raw_mode in VALID_OPENER_MODES else "shared_wonder"
    return {
        "worth_sharing": True,
        "opener_mode": mode,
        "title": clean_title or "刚翻到的新鲜事",
        "spark": spark,
        "hook_angle": hook_angle or "像随口跟朋友聊刚看到的新鲜事一样抛出去，不要甩链接",
        "avoid": avoid or "绝不附带网址或链接，不写新闻通稿",
        "new_interest": new_interest,
    }


# ── 主入口：run_web_exploration() ───────────────────────────────────────────────


def run_web_exploration(
    config: AppConfig,
    store: ImpulseStore | None = None,
    *,
    now_utc: dt.datetime | None = None,
    force: bool = False,
    want_news: bool | None = None,
    allow_pursuit: bool = True,
    model_caller: Callable[[AppConfig, str, str], dict[str, Any]] | None = None,
    search_fn: Callable[..., list[dict[str, Any]]] | None = None,
    scrape_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """执行一次后台闲时探索：存在高 EIG 课题时按 ~70% 配额推进受控研习，~30% 自由偶遇漫游（严格 fail-open）。"""
    imp_cfg = config.memory.impulse
    if not imp_cfg.explore_enabled and not force:
        return {"ok": True, "added": 0, "skipped_reason": "disabled"}

    target_store = store or ImpulseStore.from_app_config(config)
    now_dt = ensure_utc(now_utc or target_store.clock.now_utc())
    local_day = now_dt.astimezone().date().isoformat()

    # 近 30 分钟内有真人工作轮次时主动退避，绝不抢占工作期后台资源
    if not force:
        try:
            from agentbrain.pursuits import has_recent_human_work_activity

            if has_recent_human_work_activity(config, now_utc=now_dt, window_minutes=30.0):
                return {"ok": True, "added": 0, "skipped_reason": "recent_human_work_backoff"}
        except Exception:  # noqa: BLE001
            pass

    state = _load_explorer_state(config)
    day_stat = state["daily_stats"].setdefault(local_day, {"runs": 0, "exa_calls": 0, "added": 0})
    if not force and int(day_stat.get("runs") or 0) >= int(imp_cfg.explore_daily_cap):
        return {"ok": True, "added": 0, "skipped_reason": "daily_cap_reached", "runs_today": day_stat["runs"]}

    # 解析后台 LLM 调用器（无配置时自动退回无模型轻量模式，不报错）
    active_model_caller = model_caller
    if active_model_caller is None and config.memory.proactive.enabled:
        try:
            validate_proactive_worker_config(config.memory.proactive)
            active_model_caller = _default_model_caller
        except ProactiveConfigError:
            active_model_caller = None

    # EIG 驱动配额接管：当存在高 EIG 待印证假设/未决张力/活跃手稿时，分配 ~70% 槽位执行 1 步有界研习
    cursor_val = int(state.get("cursor") or 0)
    if allow_pursuit and want_news is not True and (cursor_val % 10) < 7:
        try:
            from agentbrain.pursuits import rank_epistemic_candidates, run_pursuit_step

            eig_candidates = rank_epistemic_candidates(config)
            if eig_candidates:
                p_res = run_pursuit_step(
                    config,
                    eig_candidates[0],
                    store=target_store,
                    now_utc=now_dt,
                    model_caller=active_model_caller,
                    search_fn=search_fn,
                    force=True,
                )
                if p_res.get("executed"):
                    day_stat["runs"] = int(day_stat.get("runs") or 0) + 1
                    imp_added = int(p_res.get("impulse_added") or 0)
                    day_stat["added"] = int(day_stat.get("added") or 0) + imp_added
                    state["cursor"] = cursor_val + 1
                    _save_explorer_state(config, state, now_utc=now_dt)
                    return {
                        "ok": True,
                        "mode": "pursuit",
                        "added": imp_added,
                        "pursuit": p_res,
                        "runs_today": day_stat["runs"],
                        "exa_calls_today": day_stat["exa_calls"],
                    }
        except Exception:  # noqa: BLE001
            _LOGGER.debug("pursuit slot fallback to serendipity web explore", exc_info=True)

    creds = resolve_search_credentials(config)
    if search_fn is None and not any(creds.get(k) for k in ("BRAVE_SEARCH_API_KEY", "FIRECRAWL_API_KEY", "EXA_API_KEY")):
        return {"ok": True, "added": 0, "skipped_reason": "no_search_credentials"}

    # 每天 2 次漫游里交替安排“兴趣乱翻”与“全球新闻”
    resolved_news = bool(want_news) if want_news is not None else (int(day_stat.get("runs") or 0) % 2 == 1)
    primary_q, fallback_qs, is_news = _plan_exploration_topic(
        config,
        state,
        want_news=resolved_news,
        model_caller=active_model_caller,
    )

    allow_exa = int(day_stat.get("exa_calls") or 0) < int(imp_cfg.explore_exa_daily_cap)
    seen_set = set((state.get("seen_urls") or {}).keys())
    items, search_meta = smart_multilingual_search(
        primary_q,
        fallback_qs,
        is_news=is_news,
        creds=creds,
        seen_urls=seen_set,
        allow_exa=allow_exa,
        timeout=min(20.0, float(imp_cfg.explore_timeout_s)),
        search_fn=search_fn,
    )

    day_stat["runs"] = int(day_stat.get("runs") or 0) + 1
    if search_meta.get("used_exa"):
        day_stat["exa_calls"] = int(day_stat.get("exa_calls") or 0) + 1
    state["cursor"] = int(state.get("cursor") or 0) + 1

    max_reads = max(1, int(imp_cfg.explore_max_reads_per_run))
    added = 0
    read_count = 0
    for item in items[:max_reads]:
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        state["seen_urls"][url] = now_dt.timestamp()

        # 如搜索结果尚未带正文，调用 Firecrawl Scrape（失败回退轻量 HTTP 抽取）
        if not str(item.get("content") or "").strip():
            extracted = ""
            if scrape_fn is not None:
                try:
                    extracted = scrape_fn(url)
                except Exception:  # noqa: BLE001
                    extracted = ""
            else:
                if creds.get("FIRECRAWL_API_KEY"):
                    try:
                        extracted = firecrawl_scrape(
                            url,
                            creds["FIRECRAWL_API_KEY"],
                            timeout=min(20.0, float(imp_cfg.explore_timeout_s)),
                        )
                    except Exception as exc:  # noqa: BLE001
                        _LOGGER.debug("firecrawl scrape failed (fallback http): %s", exc)
                if not extracted:
                    try:
                        extracted = _fallback_http_extract(url, timeout=12.0)
                    except Exception:  # noqa: BLE001
                        extracted = ""
            if extracted:
                item["content"] = extracted

        read_count += 1
        digested = _digest_article_to_card(config, item, model_caller=active_model_caller)
        if digested is None:
            continue
        if target_store.has_similar_recent_world_watch(
            digested["title"],
            digested["spark"],
            days=3,
            now_utc=now_dt,
        ):
            _LOGGER.debug("explorer skipped similar recent world_watch: %s", digested["title"])
            continue

        url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        opener_mode = digested["opener_mode"]
        meta_mode = OPENER_MODES.get(opener_mode, OPENER_MODES["shared_wonder"])
        card_id = target_store.enqueue_impulse(
            topic_type="world_watch",
            title=digested["title"],
            grounding=f"url:{url_hash}",
            context_bundle={
                "summary": digested["spark"],
                "background": [],
                "is_world_watch": True,
                "is_news": is_news,
                "no_link": True,
            },
            salience=0.84 if is_news else 0.80,
            trigger_hint="any",
            ttl_hours=36.0,
            requires_casual=True,
            opener_mode=opener_mode,
            energy_level=meta_mode["energy_level"],
            now_utc=now_dt,
        )
        if card_id is not None:
            target_store.apply_fermentation(
                impulse_id=card_id,
                opener_mode=opener_mode,
                energy_level=meta_mode["energy_level"],
                fermented={
                    "spark": digested["spark"],
                    "hook_angle": digested["hook_angle"],
                    "avoid": digested["avoid"],
                },
                now_utc=now_dt,
            )
            added += 1
            day_stat["added"] = int(day_stat.get("added") or 0) + 1
            _append_explore_log(
                config,
                now_utc=now_dt,
                title=digested["title"],
                spark=digested["spark"],
                is_news=is_news,
            )
            recent_topics = list(state.get("recent_topics") or [])
            if digested["title"] not in recent_topics:
                state["recent_topics"] = ([digested["title"]] + recent_topics)[:8]
            new_int = str(digested.get("new_interest") or "").strip()
            derived = list(state.get("derived_interests") or [])
            core_seeds = list(_resolve_interest_seeds(config))
            if new_int and not any(_interest_similar(new_int, old) for old in derived + core_seeds):
                # 延伸词低权重追加到队尾，最多保留 8 个，绝不霸占核心兴趣前排
                state["derived_interests"] = (derived + [new_int])[-8:]

    _save_explorer_state(config, state, now_utc=now_dt)
    return {
        "ok": True,
        "mode": "serendipity",
        "added": added,
        "read_count": read_count,
        "candidates_found": len(items),
        "is_news": is_news,
        "search_meta": search_meta,
        "runs_today": day_stat["runs"],
        "exa_calls_today": day_stat["exa_calls"],
    }
