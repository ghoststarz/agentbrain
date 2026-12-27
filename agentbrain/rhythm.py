"""统一自适应作息分析引擎（Adaptive Rhythm Profile）。

设计目标：
- 不把一天各时段写死成固定钟点，也不死板硬切“工作日 vs 周末”；
- 融合两类纯本地信号（零模型开销）：
  1) 跨端真人活跃时间戳（ProactiveStore.events 最近 21 天，按 05:00 为作息日界限处理跨午夜）；
  2) 对话文本中的显式作息/时间陈述（刚醒、昨晚两点才睡、刚吃午饭、明天早八、今晚熬夜等）；
- 将作息相似的日期自动归簇（均差 <= 1.5h 合并，最多 4 个典型作息簇），再结合昨晚睡点、
  昨日预告与今日实时信号动态匹配今日时段表与建议免打扰区间；
- 对外统一提供 compute_rhythm_profile() 与 slot_match_multiplier()，供 impulse.py、
  autonomous-chat 插件、夜间复盘及任何需要作息感知的模块复用。
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from agentbrain.config import AppConfig
from agentbrain.proactive_clock import dt_to_us, ensure_utc

_LOGGER = logging.getLogger(__name__)

# 作息日切分点：凌晨 05:00 之前算作“前一个作息日的晚间/熬夜”
_DAY_CUTOFF_HOUR = 5

_DEFAULT_WAKE = 9.0
_DEFAULT_LUNCH = 12.2
_DEFAULT_DINNER = 18.5
_DEFAULT_SLEEP = 23.5

_USER_PREFIX_RE = re.compile(r"^(?:User:|\[[^\]:\n]+/用户\]:)\s*", re.IGNORECASE)
_ASSISTANT_SPLIT_RE = re.compile(r"\n(?:Assistant:|\[我/[^\]:\n]+\]:)", re.IGNORECASE)


def _assistant_split_re_for_config(config: AppConfig | None = None) -> re.Pattern[str]:
    if config is None:
        return _ASSISTANT_SPLIT_RE
    persona = getattr(getattr(config, "memory", None), "persona", None)
    self_p = str(getattr(persona, "self_pronoun", "我") or "我").strip()
    if not self_p or self_p == "我":
        return _ASSISTANT_SPLIT_RE
    return re.compile(
        rf"\n(?:Assistant:|\[(?:我|{re.escape(self_p)})/[^\]:\n]+\]:)",
        re.IGNORECASE,
    )
_META_NOISE_RE = re.compile(r"\[内部触发|NO_REPLY|ticker|触发器", re.IGNORECASE)

# 汉字数字到小时的轻量映射
_CN_NUM_MAP: dict[str, int] = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12,
}

_EXPLICIT_TIME_RE = re.compile(
    r"(?:(凌晨|早上|清晨|上午|中午|下午|傍晚|晚上|夜里|半夜)\s*)?"
    r"(?:(\d{1,2})\s*[:：点时]\s*(\d{1,2}|半)?|(十一|十二|[一二两三四五六七八九十])\s*点\s*(半)?)"
)

_WAKE_CUE_RE = re.compile(r"刚醒|刚起床|才起床|睡醒了|起晚了|睡到中午|睡到.{0,4}点|早起|起床了")
_SLEEP_PAST_RE = re.compile(r"昨晚.{0,8}(?:才睡|睡的|睡着)|熬(?:夜)?到.{0,6}(?:点|才睡)|通宵了|失眠到")
_SLEEP_NOW_RE = re.compile(r"准备睡了|去睡了|睡觉去了|先睡了|熬不住了.*睡|晚安")
_LUNCH_CUE_RE = re.compile(r"吃午饭|吃中饭|午饭吃了|吃完午饭|点了个午饭|去吃午饭|刚吃完中饭")
_DINNER_CUE_RE = re.compile(r"吃晚饭|晚饭吃了|吃完晚饭|点了个晚饭|去吃晚饭|刚吃完晚饭")
_TOMORROW_EARLY_RE = re.compile(r"明天.{0,6}(?:早八|早起|早课|早班|一早)")
_TOMORROW_LATE_RE = re.compile(r"(?:今晚|今天晚上).{0,8}(?:熬夜|通宵|晚睡|赶稿)|明天.{0,6}(?:睡懒觉|晚起)")


def _parse_hour_mention(text: str, *, expect_late_night: bool = False) -> float | None:
    """从中文短句里解析一个小时数（0.0–29.0，expect_late_night 时把 0–5 点映射到 24–29）。"""
    m = _EXPLICIT_TIME_RE.search(text)
    if not m:
        return None
    period, d_hour, d_min, cn_hour, cn_half = m.groups()
    if d_hour is not None:
        hour = int(d_hour)
        minute = 30 if d_min == "半" else (int(d_min) if d_min and d_min.isdigit() else 0)
    elif cn_hour is not None:
        hour = _CN_NUM_MAP.get(cn_hour, -1)
        minute = 30 if cn_half == "半" else 0
    else:
        return None
    if hour < 0 or hour > 24 or minute < 0 or minute >= 60:
        return None

    val = hour + minute / 60.0
    if period in ("下午", "傍晚", "晚上", "夜里") and 1 <= hour <= 11:
        val += 12.0
    elif period in ("凌晨", "半夜") and 0 <= hour <= 5:
        val = (val + 24.0) if expect_late_night else val
    elif expect_late_night and 0 <= hour <= 5:
        val += 24.0
    elif expect_late_night and 6 <= hour <= 11:
        # 类似“昨晚十一点才睡”有时没带“晚上”
        val += 12.0 if hour >= 9 else 0.0
    return round(val, 2)


def _rhythm_day_and_hour(local_dt: dt.datetime) -> tuple[dt.date, float]:
    """把本地时间映射到「作息日」与「扩展小时（5.0–29.0）」；凌晨 0–5 点归前一日。"""
    h = local_dt.hour + local_dt.minute / 60.0
    if local_dt.hour < _DAY_CUTOFF_HOUR:
        return local_dt.date() - dt.timedelta(days=1), round(h + 24.0, 2)
    return local_dt.date(), round(h, 2)


def _fmt_hhmm(hour_val: float) -> str:
    """把扩展小时（如 24.5）格式化成 HH:MM（00:30）。"""
    total_mins = int(round((hour_val % 24.0) * 60)) % (24 * 60)
    return f"{total_mins // 60:02d}:{total_mins % 60:02d}"


def extract_dialogue_rhythm_cues(
    text: str,
    local_dt: dt.datetime,
) -> list[dict[str, Any]]:
    """从一条真人发言中提取显式作息/时间线索。

    返回列表元素形如：{"day": date, "kind": "wake"|"sleep"|"lunch"|"dinner"|"plan_early"|"plan_late", "hour": float}
    """
    clean = " ".join(str(text or "").split()).strip()
    if not clean or len(clean) < 2 or _META_NOISE_RE.search(clean):
        return []

    rday, ext_hour = _rhythm_day_and_hour(local_dt)
    cues: list[dict[str, Any]] = []

    # 1) 昨晚熬夜/睡点回顾（归属前一个作息日的 sleep）
    if _SLEEP_PAST_RE.search(clean):
        if "通宵" in clean:
            cues.append({"day": rday - dt.timedelta(days=1), "kind": "sleep", "hour": 28.0})
        else:
            parsed = _parse_hour_mention(clean, expect_late_night=True)
            if parsed is not None and 20.0 <= parsed <= 29.5:
                cues.append({"day": rday - dt.timedelta(days=1), "kind": "sleep", "hour": parsed})

    # 2) 当下准备睡了
    if _SLEEP_NOW_RE.search(clean) and ext_hour >= 20.0:
        cues.append({"day": rday, "kind": "sleep", "hour": min(29.0, ext_hour)})

    # 3) 起床/刚醒
    if _WAKE_CUE_RE.search(clean):
        if "睡到中午" in clean:
            cues.append({"day": rday, "kind": "wake", "hour": 12.0})
        else:
            parsed = _parse_hour_mention(clean, expect_late_night=False)
            if parsed is not None and 5.0 <= parsed <= 16.0:
                cues.append({"day": rday, "kind": "wake", "hour": parsed})
            elif 5.0 <= ext_hour <= 15.5:
                cues.append({"day": rday, "kind": "wake", "hour": ext_hour})

    # 4) 午饭
    if _LUNCH_CUE_RE.search(clean):
        parsed = _parse_hour_mention(clean, expect_late_night=False)
        if parsed is not None and 10.5 <= parsed <= 15.5:
            cues.append({"day": rday, "kind": "lunch", "hour": parsed})
        elif 10.5 <= ext_hour <= 15.5:
            cues.append({"day": rday, "kind": "lunch", "hour": ext_hour})

    # 5) 晚饭
    if _DINNER_CUE_RE.search(clean):
        parsed = _parse_hour_mention(clean, expect_late_night=False)
        if parsed is not None and 16.5 <= parsed <= 22.5:
            cues.append({"day": rday, "kind": "dinner", "hour": parsed})
        elif 16.5 <= ext_hour <= 22.5:
            cues.append({"day": rday, "kind": "dinner", "hour": ext_hour})

    # 6) 明日作息预告（归属下一作息日）
    if _TOMORROW_EARLY_RE.search(clean):
        parsed = _parse_hour_mention(clean, expect_late_night=False)
        target_wake = parsed if (parsed is not None and 5.5 <= parsed <= 10.0) else 7.5
        cues.append({"day": rday + dt.timedelta(days=1), "kind": "plan_early", "hour": target_wake})
    if _TOMORROW_LATE_RE.search(clean):
        cues.append({"day": rday + dt.timedelta(days=1), "kind": "plan_late", "hour": 11.0})

    return cues


@dataclass
class DailyRhythmSample:
    day: dt.date
    wake: float
    lunch: float
    dinner: float
    sleep: float
    has_explicit_wake: bool = False
    has_explicit_sleep: bool = False


def _vector_distance(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    """4 维作息加权均差（wake 与 sleep 权重略高于午晚饭）。"""
    weights = (0.35, 0.15, 0.15, 0.35)
    return sum(w * abs(x - y) for w, x, y in zip(weights, a, b))


def _label_cluster(wake: float, sleep: float) -> str:
    if wake <= 8.2 and sleep <= 23.3:
        return "early_bird"
    if wake >= 10.5 or sleep >= 25.0:
        return "late_owl"
    return "regular"


def cluster_daily_schedules(
    samples: list[DailyRhythmSample],
    *,
    merge_threshold: float = 1.5,
    max_clusters: int = 4,
) -> list[dict[str, Any]]:
    """将作息相似的日期自动归并成 1–4 个典型作息簇（不死板按工作日/周末硬切）。"""
    if not samples:
        return []

    clusters: list[list[DailyRhythmSample]] = []

    def _center(items: list[DailyRhythmSample]) -> tuple[float, float, float, float]:
        n = len(items)
        return (
            sum(s.wake for s in items) / n,
            sum(s.lunch for s in items) / n,
            sum(s.dinner for s in items) / n,
            sum(s.sleep for s in items) / n,
        )

    for s in samples:
        vec = (s.wake, s.lunch, s.dinner, s.sleep)
        best_idx = -1
        best_dist = 999.0
        for idx, cl in enumerate(clusters):
            d = _vector_distance(vec, _center(cl))
            if d < best_dist:
                best_dist = d
                best_idx = idx
        if best_idx >= 0 and best_dist <= merge_threshold:
            clusters[best_idx].append(s)
        elif len(clusters) < max_clusters:
            clusters.append([s])
        else:
            clusters[best_idx].append(s)

    # 二次合并中心过于接近的簇（避免碎片化）
    merged = True
    while merged and len(clusters) > 1:
        merged = False
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                if _vector_distance(_center(clusters[i]), _center(clusters[j])) <= 1.2:
                    clusters[i].extend(clusters[j])
                    del clusters[j]
                    merged = True
                    break
            if merged:
                break

    clusters.sort(key=len, reverse=True)
    out: list[dict[str, Any]] = []
    seen_labels: dict[str, int] = {}
    for cl in clusters:
        cw, clu, cdi, csl = _center(cl)
        base_label = _label_cluster(cw, csl)
        seen_labels[base_label] = seen_labels.get(base_label, 0) + 1
        label = base_label if seen_labels[base_label] == 1 else f"{base_label}_{seen_labels[base_label]}"
        weekdays = sorted({s.day.weekday() for s in cl})
        out.append({
            "label": label,
            "days": len(cl),
            "weekdays": weekdays,
            "wake": round(cw, 2),
            "lunch": round(clu, 2),
            "dinner": round(cdi, 2),
            "sleep": round(csl, 2),
        })
    return out


def _build_slots(wake: float, lunch: float, dinner: float, sleep: float) -> dict[str, list[float]]:
    """根据四锚点生成互不重叠且覆盖全天的动态时段表（扩展小时 5.0–29.0）。"""
    w = max(5.5, min(14.0, wake))
    lu_start = max(w + 1.0, min(14.0, lunch - 0.8))
    lu_end = min(16.0, lu_start + 2.2)
    di_start = max(lu_end + 1.0, min(20.5, dinner - 0.8))
    di_end = min(22.5, di_start + 2.5)
    sl_start = max(di_end + 1.0, min(28.0, sleep))
    return {
        "morning": [round(w, 2), round(lu_start, 2)],
        "lunch": [round(lu_start, 2), round(lu_end, 2)],
        "afternoon": [round(lu_end, 2), round(di_start, 2)],
        "dinner": [round(di_start, 2), round(di_end, 2)],
        "late_evening": [round(di_end, 2), round(sl_start, 2)],
        "sleep": [round(sl_start, 2), round(w + 24.0, 2)],
    }


def _resolve_current_slot(ext_hour: float, slots: dict[str, list[float]]) -> str:
    for name in ("morning", "lunch", "afternoon", "dinner", "late_evening"):
        lo, hi = slots[name]
        if lo <= ext_hour < hi:
            return name
    return "sleep"


def _collect_rhythm_events(
    config: AppConfig,
    *,
    now_utc: dt.datetime,
    lookback_days: int = 21,
) -> list[tuple[dt.datetime, str]]:
    """从 ProactiveStore.events 读取最近 lookback_days 天的跨端真人发言。"""
    proactive_db = config.proactive_db_path
    if not proactive_db.is_file():
        return []
    cutoff_us = dt_to_us(now_utc - dt.timedelta(days=max(1, lookback_days)))
    out: list[tuple[dt.datetime, str]] = []
    try:
        con = sqlite3.connect(f"file:{proactive_db.as_posix()}?mode=ro", uri=True, timeout=3)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                """
                SELECT occurred_at_us, content
                FROM events
                WHERE event_kind = 'human_turn'
                  AND countable = 1
                  AND occurred_at_us >= ?
                ORDER BY occurred_at_us ASC
                """,
                (cutoff_us,),
            ).fetchall()
        finally:
            con.close()
        split_re = _assistant_split_re_for_config(config)
        for r in rows:
            ts_us = int(r["occurred_at_us"] or 0)
            if ts_us <= 0:
                continue
            local_dt = dt.datetime.fromtimestamp(ts_us / 1_000_000, tz=dt.timezone.utc).astimezone()
            raw = str(r["content"] or "")
            user_part = split_re.split(raw, maxsplit=1)[0]
            user_part = _USER_PREFIX_RE.sub("", user_part).strip()
            out.append((local_dt, user_part[:300]))
    except Exception:  # noqa: BLE001
        _LOGGER.debug("rhythm events scan failed", exc_info=True)
    return out


def compute_rhythm_profile(
    config: AppConfig,
    *,
    now_utc: dt.datetime | None = None,
    lookback_days: int = 21,
) -> dict[str, Any]:
    """计算当前时刻的自适应作息画像与今日动态时段表。"""
    now_dt = ensure_utc(now_utc or dt.datetime.now(dt.timezone.utc))
    local_now = now_dt.astimezone()
    today_rday, now_ext_hour = _rhythm_day_and_hour(local_now)
    yesterday_rday = today_rday - dt.timedelta(days=1)

    events = _collect_rhythm_events(config, now_utc=now_dt, lookback_days=lookback_days)

    # 按作息日聚合活跃小时 + 显式对话线索
    day_hours: dict[dt.date, list[float]] = {}
    explicit_cues: dict[dt.date, dict[str, list[float]]] = {}
    for ev_dt, user_text in events:
        rday, ext_h = _rhythm_day_and_hour(ev_dt)
        day_hours.setdefault(rday, []).append(ext_h)
        for cue in extract_dialogue_rhythm_cues(user_text, ev_dt):
            explicit_cues.setdefault(cue["day"], {}).setdefault(cue["kind"], []).append(float(cue["hour"]))

    # 构建历史完整日样本（不含今天）
    history_samples: list[DailyRhythmSample] = []
    for rday in sorted(set(day_hours.keys()) | set(explicit_cues.keys())):
        if rday >= today_rday:
            continue
        hrs = sorted(day_hours.get(rday) or [])
        cues = explicit_cues.get(rday) or {}
        if not hrs and not cues:
            continue

        wake_cues = cues.get("wake") or []
        sleep_cues = cues.get("sleep") or []
        lunch_cues = cues.get("lunch") or []
        dinner_cues = cues.get("dinner") or []

        if wake_cues:
            wake = min(wake_cues)
        elif hrs and hrs[0] <= 13.5:
            wake = max(5.5, hrs[0])
        else:
            wake = _DEFAULT_WAKE

        if sleep_cues:
            sleep = max(sleep_cues)
        elif hrs:
            sleep = max(20.5, min(28.5, hrs[-1] + 0.5))
        else:
            sleep = _DEFAULT_SLEEP

        lunch = sum(lunch_cues) / len(lunch_cues) if lunch_cues else max(11.2, min(14.5, wake + 3.2))
        dinner = sum(dinner_cues) / len(dinner_cues) if dinner_cues else max(17.5, min(21.0, lunch + 6.2))
        history_samples.append(
            DailyRhythmSample(
                day=rday,
                wake=round(wake, 2),
                lunch=round(lunch, 2),
                dinner=round(dinner, 2),
                sleep=round(sleep, 2),
                has_explicit_wake=bool(wake_cues),
                has_explicit_sleep=bool(sleep_cues),
            )
        )

    clusters = cluster_daily_schedules(history_samples)

    # 选择今日基准簇：优先看昨日睡点、今日预告、今日实际醒点
    today_cues = explicit_cues.get(today_rday) or {}
    today_hrs = sorted(day_hours.get(today_rday) or [])
    yest_sample = next((s for s in reversed(history_samples) if s.day == yesterday_rday), None)
    yest_sleep = yest_sample.sleep if yest_sample else None

    if clusters:
        chosen = clusters[0]
        # 若有显式预告或今日实际醒点或昨晚睡点，挑最匹配的簇
        best_score = 999.0
        for cl in clusters:
            dist = 0.0
            checks = 0
            if today_cues.get("plan_early"):
                dist += abs(cl["wake"] - min(today_cues["plan_early"])) * 1.5
                checks += 1
            if today_cues.get("plan_late"):
                dist += abs(cl["wake"] - max(today_cues["plan_late"])) * 1.5
                checks += 1
            if today_cues.get("wake"):
                dist += abs(cl["wake"] - min(today_cues["wake"])) * 1.5
                checks += 1
            elif today_hrs:
                dist += abs(cl["wake"] - today_hrs[0])
                checks += 1
            if yest_sleep is not None:
                dist += abs(cl["sleep"] - yest_sleep) * 0.8
                checks += 1
            if checks == 0:
                # 无实时信号时，优先同星期常落的簇
                dist = 0.0 if local_now.weekday() in cl["weekdays"] else 1.0
            if dist < best_score:
                best_score = dist
                chosen = cl
        wake, lunch, dinner, sleep = chosen["wake"], chosen["lunch"], chosen["dinner"], chosen["sleep"]
        matched_cluster = chosen["label"]
    else:
        wake, lunch, dinner, sleep = _DEFAULT_WAKE, _DEFAULT_LUNCH, _DEFAULT_DINNER, _DEFAULT_SLEEP
        matched_cluster = "default"

    # 今日实时漂移微调（显式线索优先）
    today_signals: list[str] = []
    if today_cues.get("plan_early"):
        wake = min(wake, min(today_cues["plan_early"]))
        today_signals.append(f"预告早起({_fmt_hhmm(wake)})")
    if today_cues.get("plan_late"):
        wake = max(wake, max(today_cues["plan_late"]))
        today_signals.append("预告晚起/熬夜")
    if yest_sleep is not None and yest_sleep >= 25.0 and not today_cues.get("plan_early"):
        # 昨晚熬过 01:00，今日醒点自然顺延
        shifted = min(13.0, (yest_sleep - 24.0) + 8.5)
        if shifted > wake:
            wake = round(0.6 * shifted + 0.4 * wake, 2)
            today_signals.append(f"昨晚晚睡({_fmt_hhmm(yest_sleep)})顺延醒点")
    if today_cues.get("wake"):
        wake = min(today_cues["wake"])
        today_signals.append(f"对话提及起床({_fmt_hhmm(wake)})")
    elif today_hrs:
        first_today = today_hrs[0]
        if first_today < wake:
            wake = first_today
            today_signals.append(f"今日已于{_fmt_hhmm(first_today)}活跃")
    if today_cues.get("lunch"):
        lunch = sum(today_cues["lunch"]) / len(today_cues["lunch"])
        today_signals.append(f"对话提及午饭({_fmt_hhmm(lunch)})")
    if today_cues.get("dinner"):
        dinner = sum(today_cues["dinner"]) / len(today_cues["dinner"])
        today_signals.append(f"对话提及晚饭({_fmt_hhmm(dinner)})")

    slots = _build_slots(wake, lunch, dinner, sleep)
    current_slot = _resolve_current_slot(now_ext_hour, slots)
    quiet_start = _fmt_hhmm(slots["sleep"][0])
    quiet_end = _fmt_hhmm(slots["morning"][0])
    sample_days = len(history_samples)
    confidence = round(min(1.0, sample_days / 10.0), 2)

    return {
        "ok": True,
        "rhythm_day": today_rday.isoformat(),
        "local_time": local_now.strftime("%Y-%m-%d %H:%M"),
        "current_slot": current_slot,
        "is_likely_sleeping": current_slot == "sleep" and not bool(today_hrs and now_ext_hour < slots["morning"][0]),
        "matched_cluster": matched_cluster,
        "sample_days": sample_days,
        "confidence": confidence,
        "anchors": {
            "wake": round(wake, 2),
            "lunch": round(lunch, 2),
            "dinner": round(dinner, 2),
            "sleep": round(sleep, 2),
            "wake_hhmm": _fmt_hhmm(wake),
            "lunch_hhmm": _fmt_hhmm(lunch),
            "dinner_hhmm": _fmt_hhmm(dinner),
            "sleep_hhmm": _fmt_hhmm(sleep),
        },
        "slots": slots,
        "slots_hhmm": {k: [_fmt_hhmm(v[0]), _fmt_hhmm(v[1])] for k, v in slots.items()},
        "suggested_quiet": [quiet_start, quiet_end],
        "today_signals": today_signals,
        "clusters": clusters,
    }


def slot_match_multiplier(
    hint: str,
    *,
    profile: dict[str, Any] | None,
    local_hour: int,
    user_state: str = "idle",
) -> float:
    """结合动态作息画像计算卡片 trigger_hint 的时段适配系数。"""
    h = str(hint or "any").lower()
    if h in ("", "any"):
        return 1.0

    if profile and isinstance(profile.get("slots"), dict):
        cur_slot = str(profile.get("current_slot") or "")
        if h in ("morning", "lunch", "afternoon", "dinner", "late_evening"):
            if cur_slot == h:
                return 1.30 if h in ("lunch", "dinner") else 1.22
            if h in ("lunch", "dinner"):
                return 0.25
            return 0.40
        if h == "evening":
            return 1.15 if cur_slot in ("dinner", "late_evening") else 0.70

    # 无动态画像时退回温和默认
    if h == "lunch":
        return 1.30 if (11 <= local_hour <= 13) else 0.25
    if h == "afternoon":
        return 1.20 if (14 <= local_hour <= 17) else 0.45
    if h == "dinner":
        return 1.30 if (17 <= local_hour <= 20) else 0.25
    if h == "late_evening":
        return 1.25 if (21 <= local_hour <= 23) else 0.30
    if h == "morning":
        return 1.20 if (8 <= local_hour <= 11) else 0.40
    if user_state and user_state != "any" and h == user_state:
        return 1.15
    if h == "evening" and (19 <= local_hour <= 23):
        return 1.10
    return 1.0
