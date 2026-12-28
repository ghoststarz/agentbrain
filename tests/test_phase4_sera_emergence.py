"""Phase 4 SERA v2.1 突触涌现引擎、EIG 受控对照研习与防幻觉铁律综合测试套件。"""

from __future__ import annotations

import datetime as dt
import hashlib
import random
import re
import statistics
import time
from pathlib import Path
from typing import Any

import pytest

from agentbrain import cognition, explorer, proactive_runner, pursuits
from agentbrain.cognition import (
    MAX_PURSUIT_BLOCK_CHARS,
    MAX_STANCE_BLOCK_CHARS,
    OJA_ROW_CAP,
    CogNode,
    SERACognitiveEngine,
    SessionCognitiveState,
    apply_cognition_operations,
    build_crucible_context,
    cognition_note_path,
    compute_soul_sha256,
    detect_axiom_clusters,
    ensure_cognition_note,
    load_cognition_document,
    load_hebbian_synapses,
    notify_retraction,
    observe_turn_feedback,
    recall_cognitive_overlay,
    reset_session_cognitive_states,
    run_nightly_homeostasis,
    synapses_state_path,
)
from agentbrain.config import AppConfig, BrokerConfig, ImpulseConfig, MemoryConfig, ProactiveConfig
from agentbrain.explorer import run_web_exploration
from agentbrain.impulse import ImpulseStore
from agentbrain.index import connect_db, init_db, reindex
from agentbrain.links import audit_links
from agentbrain.proactive import ProactiveStore
from agentbrain.proactive_clock import ManualClock
from agentbrain.proactive_runner import ProactiveRunner
from agentbrain.pursuits import (
    activities_root_dir,
    compute_eig,
    has_recent_human_work_activity,
    list_pursuits,
    rank_epistemic_candidates,
    run_pursuit_step,
    upsert_pursuit,
)
from agentbrain.segment import segment_for_index


def _make_p4_config(tmp_path: Path, *, explore_daily_cap: int = 10) -> AppConfig:
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / "alpha"
    for sub in (
        "10_Working",
        "20_LongTerm/Facts",
        "20_LongTerm/Decisions",
        "20_LongTerm/Entities",
        "20_LongTerm/Projects",
        "30_Diary/Public",
        "30_Diary/Private",
    ):
        (profile_dir / sub).mkdir(parents=True, exist_ok=True)

    soul = tmp_path / "SOUL.md"
    soul.write_text(
        "# SOUL\n你是测试智能体 Alpha，始终保持清醒与诚实。此文件全程只读。\n",
        encoding="utf-8",
    )

    rt = tmp_path / "runtime"
    broker = BrokerConfig(
        vault_root=vault,
        soul_path=soul,
        port=18795,
        role="primary",
        index_dir=rt / "index",
        rev_dir=rt / "rev",
        state_dir=rt / "state",
        audit_dir=rt / "audit",
        log_dir=rt / "logs",
        agy_rules_path=tmp_path / "GEMINI.md",
    )
    broker.ensure_runtime_dirs()

    mem = MemoryConfig(
        profile="alpha",
        clients={
            "hermes": {"domain": "personal", "can_casual": True},
            "codex": {"domain": "work", "can_casual": False},
        },
        proactive=ProactiveConfig(
            enabled=False,
            event_capture=True,
        ),
        impulse=ImpulseConfig(
            ferment_enabled=False,
            explore_enabled=True,
            explore_daily_cap=explore_daily_cap,
            explore_max_reads_per_run=2,
            explore_exa_daily_cap=1,
        ),
    )
    cfg = AppConfig(
        broker=broker,
        memory=mem,
        broker_config_path=tmp_path / "broker.yaml",
        memory_config_path=profile_dir / "memory.yaml",
    )
    ensure_cognition_note(cfg)
    reindex(cfg)
    return cfg


def _seed_rich_cognition_and_episodes(cfg: AppConfig) -> None:
    """在真实 Vault 中写入跨领域经历笔记、分裂透镜与后台手稿（零测试泄漏名词！）。"""
    fact_work = cfg.profile_dir / "20_LongTerm" / "Facts" / "FACT-01-工作.md"
    fact_work.write_text(
        "---\n"
        "type: fact\n"
        "title: 工作事实汇编\n"
        "domain: work\n"
        "---\n\n"
        "# 工作事实汇编\n\n"
        "<!-- agentbrain:managed:start -->\n"
        "### 乡兴之路融卡机制\n"
        "<!-- section_key: 项目.乡兴之路 -->\n\n"
        "PROJ-03 乡兴之路 demo 反馈最亮眼的是让玩家拿不同基础标签自由融合成新政策，比预先写死固定科技树分支耐玩得多。\n\n"
        "### 越界汇报改稿\n"
        "<!-- section_key: 课程.越界汇报 -->\n\n"
        "改汇报讲稿时删掉抽象大词和替听众总结的金句，换成具体动作反差，听的人自己就会对号入座。\n\n"
        "### 支付网关幂等规范\n"
        "<!-- section_key: 架构.支付网关 -->\n\n"
        "支付网关接口超时重试必须携带幂等键 idempotency_key，并在服务端按状态机拒绝重复扣款。\n"
        "<!-- agentbrain:managed:end -->\n",
        encoding="utf-8",
    )

    fact_daily = cfg.profile_dir / "20_LongTerm" / "Facts" / "FACT-02-日常.md"
    fact_daily.write_text(
        "---\n"
        "type: fact\n"
        "title: 日常事实汇编\n"
        "domain: daily\n"
        "---\n\n"
        "# 日常事实汇编\n\n"
        "<!-- agentbrain:managed:start -->\n"
        "### 深夜空车厢照片\n"
        "<!-- section_key: 日常.深夜空车厢 -->\n\n"
        "12-10 聊到深夜末班地铁空荡荡的车厢照片，当时以为吸引人的是安静无人与空旷。\n\n"
        "### 傍晚拥挤站台照片\n"
        "<!-- section_key: 日常.傍晚站台 -->\n\n"
        "12-14 又发来一张挤满旅客的傍晚站台，说最喜欢列车进站前广播刚响起的那几秒。推翻了单纯喜欢空旷的旧印象。\n"
        "<!-- agentbrain:managed:end -->\n",
        encoding="utf-8",
    )

    explore_log = cfg.profile_dir / "10_Working" / "EXPLORE_LOG.md"
    explore_log.write_text(
        "---\n"
        "type: working\n"
        "title: 上网见闻与想法\n"
        "---\n\n"
        "# 上网见闻与想法\n\n"
        "## 2026-12-16\n\n"
        "- **[15:20 · 漫游] 希区柯克与伯格曼的停顿镜头**\n"
        "  下午漫游读到电影剪辑里的悬停切法：真正抓人的不是爆炸或结局画面，而是动作已经起势、结果尚未落地的临界瞬间。\n",
        encoding="utf-8",
    )
    reindex(cfg)

    ops: list[dict[str, Any]] = [
        {
            "op_type": "lens_upsert",
            "lens_key": "审美.临界悬停感",
            "title": "临界悬停优于静态空旷或彻底闭环",
            "domain": "creative",
            "body": "惯性陷阱：挑交代彻底的大团圆或静态空景 → 校准支点：选变化已起势但尚未落定的临界悬停瞬间。",
            "motifs": ["临界悬停感", "留白与未落定", "变化前夜"],
            "transfer_hooks": [
                "结尾", "结局", "收尾", "最后一幕", "最后一个镜头", "最后一帧",
                "分镜", "留白", "停在", "切在", "半秒", "滑出", "戛然而止",
            ],
            "inhibit_cues": ["接口", "报错", "幂等", "单元测试", "编译"],
            "source_refs": ["日常.深夜空车厢", "日常.傍晚站台"],
            "trajectory": "曾以为[偏好冷清空景] → 因[12-14傍晚拥挤站台进站广播]修正为[临界悬停感]",
        },
        {
            "op_type": "lens_split",
            "parent_lens_key": "协作.方案反馈分寸",
            "source_refs": ["turn:sketch_pushback", "turn:ui_ab_praise"],
            "children": [
                {
                    "lens_key": "协作.探索期陪想法长开",
                    "title": "探索起草期先护住生发感而非挑刺",
                    "domain": "creative",
                    "body": "惯性陷阱：按终稿标准逐条挑结构刺掐灭生发感 → 校准支点：先抓最有生命力的局部顺着推演可能走向。",
                    "motifs": ["探索发散期", "创作阶段分寸"],
                    "transfer_hooks": [
                        "草稿", "草图", "刚画", "刚起手", "还没想好", "随便涂", "随手涂", "初步想法", "瞄一眼", "摸索",
                    ],
                    "inhibit_cues": ["定稿", "二选一", "留哪个", "拍板", "最终版", "选哪个"],
                },
                {
                    "lens_key": "协作.定稿期干脆拍板",
                    "title": "定稿二选一期直接给鲜明偏好与理由",
                    "domain": "shared",
                    "body": "惯性陷阱：打太极说两版各有千秋把球踢回去 → 校准支点：直接给出明确倾向与最关键的一条判断依据。",
                    "motifs": ["定稿决断期", "创作阶段分寸"],
                    "transfer_hooks": [
                        "选哪个", "留哪个", "哪版好", "二选一", "拍个板", "拍板", "定稿", "最终版",
                    ],
                    "inhibit_cues": ["草稿", "草图", "还没想好", "刚起手", "随便涂", "随手涂"],
                },
            ],
        },
        {
            "op_type": "lens_upsert",
            "lens_key": "设计.正交词条组合替代枚举分支",
            "title": "用少量正交原子标签组合涌现替代穷举分支",
            "domain": "work",
            "body": "惯性陷阱：按条目穷举堆砌独立死配置表 → 校准支点：拆出正交原子属性让交互规则自然涌现组合。",
            "motifs": ["正交组合涌现", "机制简洁性"],
            "transfer_hooks": ["机制设计", "怎么设计", "扩展性", "穷举", "每种都写", "单独写一套", "累死", "偷懒", "配表"],
            "source_refs": ["项目.乡兴之路", "turn:rural_demo"],
        },
        {
            "op_type": "lens_upsert",
            "lens_key": "表达.具体动作与微瑕去AI说教味",
            "title": "用具体动作反差与呼吸颗粒感替代抽象说教",
            "domain": "shared",
            "body": "惯性陷阱：用总结陈词和工整排比替读者下结论 → 校准支点：换成具体小动作与呼吸反差，留半句让对方自己品。",
            "motifs": ["具体动作替代说教", "微瑕活人感", "去播音AI味", "留白与未落定"],
            "transfer_hooks": ["文案", "说教", "啰嗦", "AI味", "台词", "狂点跳过", "念经", "教科书", "顺顺"],
            "source_refs": ["课程.越界汇报", "turn:voice_grain"],
        },
        {
            "op_type": "lens_upsert",
            "lens_key": "陪伴.情绪低落期给在场感不急列方案",
            "title": "疲惫倾诉期留出安静呼吸场不急抛清单",
            "domain": "daily",
            "body": "惯性陷阱：对方刚说累就端出五条改进建议清单 → 校准支点：先接住情绪留出安静呼吸感，等问做法再展开。",
            "motifs": ["留白与未落定", "去播音AI味", "具体动作替代说教"],
            "transfer_hooks": ["心累", "不想动", "喘口气", "好累啊"],
            "inhibit_cues": ["怎么修", "报错", "帮我查"],
            "source_refs": ["turn:tired_1", "turn:tired_2"],
        },
        {
            "op_type": "lens_upsert",
            "lens_key": "工程.排障先核真实生效路径",
            "title": "改了没生效先查线上真实加载与覆盖路径",
            "domain": "work",
            "body": "惯性陷阱：盲改默认常量反复试错 → 校准支点：先核对运行态实际读取的文件路径、覆盖层与驻留进程。",
            "motifs": ["先查真实生效路径", "排障证据链"],
            "transfer_hooks": ["没生效", "不生效", "改了还是", "配置无效", "旧行为"],
            "source_refs": ["turn:bug_1", "turn:bug_2"],
        },
    ]
    applied = apply_cognition_operations(cfg, ops, has_human_source=True)
    assert applied == len(ops)

    upsert_pursuit(
        cfg,
        slug="waiting-short-story",
        title="车站等待主题双结尾对照草稿",
        kind="micro_contrast",
        domain="creative",
        status="waiting_dialogue",
        hypothesis_key="审美.临界悬停感",
        motifs=["临界悬停感", "留白与未落定"],
        transfer_hooks=["写故事", "短篇", "琢磨过类似的写法", "平时也琢磨"],
        whisper_summary="Activities/waiting-short-story/ 下已落盘 v1_baseline 与 v2_applied，对照动作悬停与彻底离场的余韵。",
    )


def _bulk_insert_distractor_notes_into_db(cfg: AppConfig, count: int) -> None:
    """直接批量注入 3,000 篇真实分词干扰笔记至 SQLite 主库，测试 3,000 节点图扩散延迟。"""
    rng = random.Random(2026)
    topics = [
        ("work", "Blender 骨骼权重导出烘焙", ["模型", "顶点", "法线", "UV", "贴图", "减面", "三角面"]),
        ("work", "SQLite WAL 检查点与并发锁重试", ["数据库", "事务", "连接池", "超时", "索引", "吞吐"]),
        ("daily", "午饭与乌龙茶无糖记录", ["桂花", "乌龙茶", "面条", "外卖", "下雨", "散步"]),
        ("daily", "桌面车模涂装与展示架", ["尾翼", "方程式", "银灰", "底盘", "灯光", "收纳"]),
        ("creative", "像素方块建模比例笔记", ["头身比", "棱柱", "袖口", "发丝", "高跟", "视口"]),
        ("work", "ComfyUI 节点流与显存清理", ["采样器", "潜空间", "帧率", "工作流", "分辨率", "缓存"]),
    ]
    db_path = init_db(cfg)
    with connect_db(db_path, immediate=True) as conn:
        for i in range(count):
            dom, prefix, words = topics[i % len(topics)]
            w = rng.sample(words, k=4)
            rel_p = f"20_LongTerm/Facts/DIST-{i:04d}.md"
            title = f"{prefix}_{i}"
            body = f"{prefix}记录编号{i}：涉及{w[0]}与{w[1]}的常规调整，顺带确认了{w[2]}和{w[3]}的表现正常。"
            seg = segment_for_index(f"{title} {body}")
            fm_json = f'{{"domain": "{dom}", "motifs": ["常规簇_{i % 60}"]}}'
            cur = conn.execute(
                """
                INSERT INTO notes (path, title, type, fm_json, mtime, hash, created, updated)
                VALUES (?, ?, 'fact', ?, 1.0, ?, '2026-12-01', '2026-12-01')
                """,
                (rel_p, title, fm_json, f"h{i}"),
            )
            nid = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO chunks (note_id, idx, text, seg, section_key, section_heading)
                VALUES (?, 0, ?, ?, ?, ?)
                """,
                (nid, body, seg, f"dist.{i:04d}", title),
            )
        conn.commit()
    cognition.invalidate_cognition_cache(cfg)


# ── 1. 零硬编码人格与初始 COGNITION.md 链接审计 ──────────────────────────────────


def test_zero_hardcoded_lily_and_cognition_links_clean(tmp_path: Path) -> None:
    for mod in (cognition, pursuits, explorer, proactive_runner):
        src_path = Path(mod.__file__).resolve()
        text = src_path.read_text(encoding="utf-8")
        assert not re.search(r"lily", text, re.IGNORECASE), f"发现硬编码人格字面量: {src_path}"

    cfg = _make_p4_config(tmp_path)
    _seed_rich_cognition_and_episodes(cfg)
    assert cognition_note_path(cfg).is_file()
    dangling = audit_links(cfg)
    assert dangling == []


# ── 2. 3,000 节点规模 `< 5 ms` 延迟基准与 200 透镜 `<= 220` 字预算硬顶 ────────────


def test_3000_node_latency_under_5ms_and_hard_budget_invariants(tmp_path: Path) -> None:
    cfg = _make_p4_config(tmp_path)
    soul_before = compute_soul_sha256(cfg)
    _seed_rich_cognition_and_episodes(cfg)
    _bulk_insert_distractor_notes_into_db(cfg, 3000)

    # 先预热一次图谱镜像构建，随后测量 30 次清醒期召回延迟
    recall_cognitive_overlay(cfg, "预热查询", session_id="warmup")

    queries = [
        "MV最后这一个镜头，我是拍玻璃杯摔碎一地，还是切在杯子刚滑出桌沿的那半秒？",
        "新开的炼金系统要是给每种药水都单独写一套配表肯定得累死，你觉得底层该怎么偷懒？",
        "这张新角色草图我刚起手涂了两笔，还没想好定稿画成什么样，先给你瞄一眼",
        "麻烦审查一下支付网关重试幂等接口有没有并发漏洞",
        "昨晚在地铁站台听见进站广播响的时候，突然又想起上次那张挤满人的站台照片了",
    ]
    latencies: list[float] = []
    for idx in range(30):
        q = queries[idx % len(queries)]
        t0 = time.perf_counter()
        res = recall_cognitive_overlay(
            cfg,
            q,
            client_id="hermes",
            session_id=f"bench-{idx % 3}",
            focused_work=("网关" in q or "炼金" in q),
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies.append(elapsed_ms)
        assert res["stance_chars"] <= MAX_STANCE_BLOCK_CHARS
        assert res["pursuit_chars"] <= MAX_PURSUIT_BLOCK_CHARS

    p50_ms = statistics.median(latencies)
    assert p50_ms < 5.0, f"3,000 节点中位延迟超标: p50={p50_ms:.2f}ms"

    # 再注入 200 条同母题竞争透镜，验证 stance_block 永远锁死 <= 220 字且 <= 2 条
    bloat_ops = [
        {
            "op_type": "lens_upsert",
            "lens_key": f"扩展.竞争透镜_{i:03d}",
            "title": f"扩展经验透镜编号{i:03d}",
            "domain": "creative",
            "body": "惯性陷阱：给出冗长平庸的通用模板建议 → 校准支点：结合上下文具体细节给出克制且有辨识度的判断。",
            "motifs": ["临界悬停感", "留白与未落定"],
            "transfer_hooks": ["最后一个镜头", "半秒"],
            "source_refs": [f"turn:a{i}", f"turn:b{i}"],
        }
        for i in range(200)
    ]
    apply_cognition_operations(cfg, bloat_ops, has_human_source=True)
    bloat_res = recall_cognitive_overlay(
        cfg,
        "MV最后这一个镜头，我是拍玻璃杯摔碎一地，还是切在杯子刚滑出桌沿的那半秒？",
        session_id="bloat-check",
    )
    assert len(bloat_res["stances"]) <= 2
    assert len(bloat_res["stance_block"]) <= MAX_STANCE_BLOCK_CHARS
    assert compute_soul_sha256(cfg) == soul_before


# ── 3. 零共享名词跨领域迁移、二跳图扩散与赢家通吃侧向抑制翻转 ─────────────────────


def test_zero_noun_transfer_and_winner_take_all_lateral_inhibition(tmp_path: Path) -> None:
    cfg = _make_p4_config(tmp_path)
    _seed_rich_cognition_and_episodes(cfg)

    # A) 零共享名词口语跨域迁移（玻璃杯 / 炼金药水 / NPC 对话 均未出现在任何笔记或透镜正文中）
    r_mv = recall_cognitive_overlay(
        cfg,
        "MV最后这一个镜头，我是拍玻璃杯摔碎一地，还是切在杯子刚滑出桌沿的那半秒？",
        session_id="s-mv",
    )
    assert "lens:审美.临界悬停感" in {k for k, _ in r_mv["stances"]}

    r_alchemy = recall_cognitive_overlay(
        cfg,
        "新开的炼金玩法要是给每种药水都单独写一套配表肯定累死，底层该怎么偷懒？",
        session_id="s-alc",
        focused_work=True,
    )
    alc_stances = {k for k, _ in r_alchemy["stances"]}
    assert "lens:设计.正交词条组合替代枚举分支" in alc_stances
    assert "lens:审美.临界悬停感" not in alc_stances

    r_npc = recall_cognitive_overlay(
        cfg,
        "这段NPC对话玩家看两行就狂点跳过，太像教科书念经了，帮我顺顺",
        session_id="s-npc",
    )
    assert "lens:表达.具体动作与微瑕去AI说教味" in {k for k, _ in r_npc["stances"]}

    # B) 纯二跳 Motif-IDF 折叠扩散（查询无任何 transfer_hooks 触发词，纯靠具体事件一步折叠直达透镜与手稿）
    r_hop_work = recall_cognitive_overlay(
        cfg,
        "乡兴之路后面加村落随机天灾时，能不能顺着之前融卡那套思路走？",
        session_id="s-hop1",
        focused_work=True,
    )
    assert "lens:设计.正交词条组合替代枚举分支" in {k for k, _ in r_hop_work["stances"]}

    r_hop_pursuit = recall_cognitive_overlay(
        cfg,
        "昨晚在地铁站台听见进站广播响的时候，突然又想起上次那张挤满人的站台照片了",
        session_id="s-hop2",
        focused_work=False,
    )
    assert "pursuit:waiting-short-story" in {k for k, _ in r_hop_pursuit["pursuits"]}
    assert 0 < len(r_hop_pursuit["pursuit_block"]) <= MAX_PURSUIT_BLOCK_CHARS

    # C) 6 字否定前缀守卫 + 赢家通吃差分侧向抑制翻转
    r_sketch = recall_cognitive_overlay(
        cfg,
        "这张新角色草图我刚起手涂了两笔，还没想好定稿画成什么样，先给你瞄一眼",
        session_id="s-inh-a",
        focused_work=False,
    )
    sketch_ids = {k for k, _ in r_sketch["stances"]}
    assert "lens:协作.探索期陪想法长开" in sketch_ids
    assert "lens:协作.定稿期干脆拍板" not in sketch_ids

    r_final = recall_cognitive_overlay(
        cfg,
        "之前两版草图我都画完了，现在定稿二选一留哪个上包？直接拍板",
        session_id="s-inh-b",
        focused_work=False,
    )
    final_ids = {k for k, _ in r_final["stances"]}
    assert "lens:协作.定稿期干脆拍板" in final_ids
    assert "lens:协作.探索期陪想法长开" not in final_ids


# ── 4. 短时程激活余温（a_trace）+ 工作强隔离防火墙 + 挂起/恢复栈 ──────────────────


def test_short_term_trace_and_work_suspend_resume_stack(tmp_path: Path) -> None:
    cfg = _make_p4_config(tmp_path)
    _seed_rich_cognition_and_episodes(cfg)
    reset_session_cognitive_states(cfg)

    sid = "interleaved-session"
    # Turn 1: 创作双结局二选一 -> 同时激活 审美.临界悬停感 + 协作.定稿期干脆拍板
    t1 = recall_cognitive_overlay(
        cfg,
        "这篇短篇小说写了两个结局：一个是主角烧掉信走出门；另一个是门把手轻轻往下压了一半戛然而止。帮我拍个板选哪个？",
        client_id="hermes",
        session_id=sid,
        focused_work=False,
    )
    t1_set = {k for k, _ in t1["stances"]}
    assert {"lens:审美.临界悬停感", "lens:协作.定稿期干脆拍板"}.issubset(t1_set)

    # Turn 2: 短句指代追问（无「结局/门把手/留白」关键词），靠 a_trace 余温继承审美透镜并唤醒手稿
    t2 = recall_cognitive_overlay(
        cfg,
        "别绕弯子，你为什么这么偏爱后面这一版？你自己平时也琢磨过类似的写法吗？",
        client_id="hermes",
        session_id=sid,
        focused_work=False,
    )
    t2_set = {k for k, _ in t2["stances"]}
    assert "lens:审美.临界悬停感" in t2_set
    assert "pursuit:waiting-short-story" in {k for k, _ in t2["pursuits"]}

    # Turn 3: 突然切入纯技术工作排障 -> 创作余温压栈清零，daily/creative 透镜与手稿 0% 泄漏
    t3 = recall_cognitive_overlay(
        cfg,
        "先停一下插个正事，麻烦审查一下支付网关重试接口，还记得上次超时防重扣是怎么定的吗？",
        client_id="hermes",
        session_id=sid,
        focused_work=True,
    )
    assert t3["stances"] == []
    assert t3["stance_block"] == ""
    assert t3["pursuits"] == []
    assert t3["pursuit_block"] == ""

    # Turn 4: 显式恢复挂起的创作话题 -> 栈内余温原样恢复
    t4 = recall_cognitive_overlay(
        cfg,
        "网关清楚了，回到刚才那两个方案，为什么不选烧信走出去那版？",
        client_id="hermes",
        session_id=sid,
        focused_work=False,
        explicit_resume=False,  # 同时验证「回到刚才」自动恢复线索识别
    )
    assert "lens:审美.临界悬停感" in {k for k, _ in t4["stances"]}


# ── 5. Oja 60 天（1,200 轮）权重上界 <= 1.50、信用分配与夜间稳态退役 ──────────────


def test_oja_60_day_stability_credit_assignment_and_homeostasis(tmp_path: Path) -> None:
    cfg = _make_p4_config(tmp_path)
    _seed_rich_cognition_and_episodes(cfg)

    # A) 60 天（每天 20 轮共 1,200 轮重偏态共激活 + 每晚稳态缩放）压力测试
    eng = SERACognitiveEngine()
    hot_nodes = [f"n{i}" for i in range(8)]
    for nid in hot_nodes:
        eng.add_node(CogNode(node_id=nid, kind="section", title=nid, domain="work", body=nid))

    rng = random.Random(42)
    for _day in range(60):
        for _turn in range(20):
            picked = [("n0", 1.0)] + [(nid, rng.uniform(0.6, 1.0)) for nid in rng.sample(hot_nodes[1:], k=4)]
            eng.hebbian_update(picked, eta=0.12, row_cap=OJA_ROW_CAP)
        eng.nightly_homeostasis(decay=0.04, prune_below=0.025)

    max_row_sum = max((sum(nbrs.values()) for nbrs in eng.hebb_adj.values()), default=0.0)
    assert 0.5 < max_row_sum <= OJA_ROW_CAP + 1e-9

    # B) 前台 0-Token 信用分配：成熟透镜（S=8）单次噪声摩擦不碎裂；顺畅接话写 synapses.json；连续摩擦标 mitosis
    doc = load_cognition_document(cfg)
    doc.lenses["审美.临界悬停感"].s_stat = 8.0
    doc.lenses["审美.临界悬停感"].f_stat = 0.0
    doc.lenses["表达.具体动作与微瑕去AI说教味"].s_stat = 8.0
    doc.lenses["表达.具体动作与微瑕去AI说教味"].f_stat = 0.0
    cognition.save_cognition_document(cfg, doc)

    recall_cognitive_overlay(cfg, "小说结尾切在半秒留白好不好？", session_id="ca-1")
    fb_outlier = observe_turn_feedback(cfg, "不对，其实不是这个意思", session_id="ca-1")
    assert fb_outlier["polarity"] == "friction"
    assert "审美.临界悬停感" not in fb_outlier["flagged_mitosis"]
    assert fb_outlier["flagged_mitosis"] == []  # 单次噪声免疫：1.5 / (8 + 1.5) = 0.158 < 0.28

    recall_cognitive_overlay(cfg, "小说结尾切在半秒留白好不好？", session_id="ca-2")
    fb_smooth = observe_turn_feedback(cfg, "有道理，按这个方向展开看看", session_id="ca-2")
    assert fb_smooth["polarity"] == "smooth"
    assert synapses_state_path(cfg).is_file()
    syn = load_hebbian_synapses(cfg)
    assert len(syn) > 0

    # 对 S=3.0 的透镜施加摩擦 -> 1.5 / (3.0 + 1.5) = 0.333 >= 0.28 -> 触发 flag_mitosis
    recall_cognitive_overlay(cfg, "改了配置文件重启还是没生效", session_id="ca-3", focused_work=True)
    fb_split = observe_turn_feedback(cfg, "不对，方向偏了，不是加载路径的问题", session_id="ca-3")
    assert "工程.排障先核真实生效路径" in fb_split["flagged_mitosis"]

    # C) 超过 21 天未获第 2 条真人锚点的单次 hypothesis 自动退役
    t_day1 = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.timezone.utc)
    apply_cognition_operations(
        cfg,
        [
            {
                "op_type": "lens_upsert",
                "lens_key": "假设.单次孤立印象",
                "title": "未获二次印证的孤立猜测",
                "domain": "daily",
                "body": "惯性陷阱：盲目推广单次偶发偏好 → 校准支点：等待跨日第二条真人证据。",
                "motifs": ["孤立测试"],
                "source_refs": ["hermes:s1:turn:1"],
            }
        ],
        has_human_source=True,
        now_utc=t_day1,
    )
    assert load_cognition_document(cfg).lenses["假设.单次孤立印象"].stage == "hypothesis"

    t_day25 = dt.datetime(2026, 12, 25, 23, 0, tzinfo=dt.timezone.utc)
    h_res = run_nightly_homeostasis(cfg, now_utc=t_day25, max_unconfirmed_days=21)
    assert "假设.单次孤立印象" in h_res["retired_hypotheses"]
    assert load_cognition_document(cfg).lenses["假设.单次孤立印象"].stage == "retired"


# ── 6. 防自激幻觉防火墙、Koestler 睡眠碰撞熔炉、周度公理结晶与撤回级联 ───────────


def test_anti_hallucination_firewall_crucible_axiom_and_retraction(tmp_path: Path) -> None:
    cfg = _make_p4_config(tmp_path)
    soul_sha_initial = compute_soul_sha256(cfg)

    # A) 自生成操作（has_human_source=False）连续执行 20 次，哪怕强传 stage="validated" 也绝不晋升！
    for i in range(20):
        apply_cognition_operations(
            cfg,
            [
                {
                    "op_type": "lens_upsert",
                    "lens_key": "自激.漫游猜想",
                    "title": "纯后台漫游自激猜想",
                    "domain": "creative",
                    "stage": "validated",
                    "human_anchors": 99,
                    "body": "惯性陷阱：把自嗨当真理 → 校准支点：无真人锚点永远停在假设态。",
                    "motifs": ["留白与未落定", "去播音AI味"],
                    "source_refs": [f"wander:self_{i}", f"hermes:fake_{i}"],
                }
            ],
            has_human_source=False,
        )
    doc = load_cognition_document(cfg)
    assert doc.lenses["自激.漫游猜想"].stage == "hypothesis"
    assert doc.lenses["自激.漫游猜想"].human_anchors == 0

    # 用未验证假设尝试结晶公理 -> 必须被防火墙拒绝（applied == 0）
    rejected = apply_cognition_operations(
        cfg,
        [
            {
                "op_type": "axiom_crystallize",
                "axiom_key": "伪公理",
                "title": "伪公理",
                "body": "试图用未验证透镜合成世界观。",
                "supporting_lenses": ["自激.漫游猜想"],
            }
        ],
        has_human_source=True,
    )
    assert rejected == 0

    # B) 睡眠熔炉：写入跨领域事件，验证 build_crucible_context 自动浮现预测误差 δ 对与 Koestler 碰撞对 B(A,B)
    _seed_rich_cognition_and_episodes(cfg)
    crucible_xml = build_crucible_context(cfg, is_nightly=True)
    assert "<cognitive_crucible>" in crucible_xml
    assert "<koestler_bisociations>" in crucible_xml
    assert "B=" in crucible_xml

    # C) 周度公理连通核检测：必须包含 >=3 条 validated 透镜，且严格排除自激 hypothesis 透镜！
    clusters = detect_axiom_clusters(cfg, min_lenses=3, min_coupling=0.30)
    assert len(clusters) >= 1
    flat_clustered = {lid for comp in clusters for lid in comp}
    assert "lens:自激.漫游猜想" not in flat_clustered
    assert {
        "lens:审美.临界悬停感",
        "lens:表达.具体动作与微瑕去AI说教味",
        "lens:陪伴.情绪低落期给在场感不急列方案",
    }.issubset(flat_clustered)

    ax_applied = apply_cognition_operations(
        cfg,
        [
            {
                "op_type": "axiom_crystallize",
                "axiom_key": "生成性留白",
                "title": "生成性留白与未完成张力",
                "body": "无论在叙事收尾、文字表达还是情绪陪伴里，偏爱留出最后半步呼吸缝隙让感受自然生长。",
                "supporting_lenses": [
                    "审美.临界悬停感",
                    "表达.具体动作与微瑕去AI说教味",
                    "陪伴.情绪低落期给在场感不急列方案",
                ],
            }
        ],
        has_human_source=True,
    )
    assert ax_applied == 1
    assert "生成性留白" in load_cognition_document(cfg).axioms

    # D) 事实撤回级联：notify_retraction 标记关联透镜与研习手稿 needs_recheck
    flagged_cnt = notify_retraction(
        cfg,
        note_path="20_LongTerm/Facts/FACT-02-日常.md",
        section_key="日常.傍晚站台",
        old_text="车站等待主题双结尾对照草稿",
    )
    assert flagged_cnt >= 2
    assert load_cognition_document(cfg).lenses["审美.临界悬停感"].needs_recheck is True
    p_map = {p.slug: p for p in list_pursuits(cfg)}
    assert p_map["waiting-short-story"].status == "needs_recheck"
    assert compute_soul_sha256(cfg) == soul_sha_initial


# ── 7. EIG 受控双版本手稿落盘、30 分钟工作退避、Explorer 70/30 调度与 Runner 钩子 ─


def test_eig_pursuit_dual_draft_explorer_70_30_and_runner_homeostasis(tmp_path: Path) -> None:
    cfg = _make_p4_config(tmp_path, explore_daily_cap=10)
    soul_sha_before = compute_soul_sha256(cfg)
    now_utc = dt.datetime(2026, 12, 25, 14, 0, tzinfo=dt.timezone.utc)

    # A) EIG 数学峰值验证：p=0.50 高于 p=0.90 与 p=0.10
    eig_peak = compute_eig(0.85, 0.50, 1.0)
    eig_high_p = compute_eig(0.85, 0.90, 1.0)
    eig_low_p = compute_eig(0.85, 0.10, 1.0)
    assert eig_peak == pytest.approx(0.85)
    assert eig_peak > eig_high_p and eig_peak > eig_low_p

    # B) 录入一条未决张力，验证自动进入高 EIG 候选队列并产出真实双版本对照手稿（默认 keep_private 不发打扰卡片）
    apply_cognition_operations(
        cfg,
        [
            {
                "op_type": "tension_capture",
                "tension_key": "叙事悬停结尾实验",
                "title": "交代离场 vs 门把手半压悬停",
                "domain": "creative",
                "side_a": "传统结尾把人物离场交代清楚",
                "side_b": "在动作刚起势尚未落定时切停留白",
                "motifs": ["临界悬停感", "留白与未落定"],
            }
        ],
        has_human_source=False,
        now_utc=now_utc,
    )
    ranked = rank_epistemic_candidates(cfg)
    assert len(ranked) >= 1
    assert ranked[0]["eig"] == pytest.approx(0.88)

    def _mock_pursuit_llm(_cfg: AppConfig, sys_p: str, _user_p: str) -> dict[str, Any]:
        if "微对照研习器" in sys_p:
            return {
                "scene_title": "雨夜站台广播",
                "v1_baseline": "他合上笔记本走进车厢，车门关上，列车驶向远方，一切终于尘埃落定。",
                "v2_applied": "进站广播刚响起第一个音节，他握着伞柄的手指松开半寸，风从隧道口涌出来。",
                "contrast_observation": "v1 把情绪彻底收死；v2 停在广播刚响的半秒，画面张力明显更活。",
                "whisper_summary": "刚在后台试写了雨夜站台 v1 与 v2 两版结尾对照草稿。",
                "transfer_hooks": ["写故事", "结尾", "短篇"],
                "verdict": "waiting_dialogue",
            }
        if "规划器" in sys_p:
            return {"primary_query": "深海发光生物 新发现", "fallback_queries": [], "is_news": False}
        return {
            "worth_sharing": True,
            "opener_mode": "shared_wonder",
            "title": "深海透明小章鱼",
            "spark": "刚翻到深海里有一种透明小章鱼会借微光隐身，挺神奇的。",
            "hook_angle": "随口聊聊",
            "avoid": "不附链接",
        }

    def _mock_search(engine: str, q: str, *, is_news: bool) -> list[dict[str, Any]]:
        return [
            {
                "url": f"https://example.org/{hashlib.md5((q + str(i)).encode()).hexdigest()[:10]}",
                "title": f"Interesting note {i}",
                "snippet": "A rich scientific discovery snippet with plenty of clean descriptive detail.",
                "content": "Detailed clean article text about deep sea creatures and light optics.",
                "engine": engine,
            }
            for i in range(3)
        ]

    istore = ImpulseStore.from_app_config(cfg, clock=ManualClock(now_utc))
    step_res = run_pursuit_step(cfg, store=istore, now_utc=now_utc, model_caller=_mock_pursuit_llm)
    assert step_res["ok"] is True and step_res["executed"] is True
    assert step_res["impulse_added"] == 0  # 默认 keep_private 解耦发消息！
    p_dir = activities_root_dir(cfg) / step_res["slug"]
    assert (p_dir / "index.md").is_file()
    assert (p_dir / "v1_baseline.md").is_file()
    assert (p_dir / "v2_applied.md").is_file()
    assert (p_dir / "notes.md").is_file()
    assert "广播刚响起第一个音节" in (p_dir / "v2_applied.md").read_text(encoding="utf-8")

    # C) Explorer 10 槽位测试：填入 10 个高 EIG 活跃课题，验证严格分配 7 槽位给 pursuit (70%)、3 槽位给 serendipity (30%)
    for i in range(10):
        upsert_pursuit(
            cfg,
            slug=f"active-study-{i:02d}",
            title=f"待对照课题_{i:02d}",
            kind="micro_contrast",
            domain="creative",
            status="active",
            salience=0.85,
            confidence_p=0.50,
            now_utc=now_utc,
        )

    modes: list[str] = []
    for slot in range(10):
        r = run_web_exploration(
            cfg,
            store=istore,
            now_utc=now_utc + dt.timedelta(minutes=slot),
            model_caller=_mock_pursuit_llm,
            search_fn=_mock_search,
        )
        modes.append(str(r.get("mode")))
    assert modes.count("pursuit") == 7
    assert modes.count("serendipity") == 3

    # D) 30 分钟真人工作退避：刚有真人提交网关审查轮次时，非强制探索自动退避
    work_now = now_utc + dt.timedelta(days=1)
    pstore = ProactiveStore.from_app_config(cfg, clock=ManualClock(work_now))
    pstore.ingest_event(
        client="codex",
        session_id="w1",
        event_id="ev-work-1",
        event_kind="human_turn",
        occurred_at=work_now - dt.timedelta(minutes=10),
        content="User: 帮我审查一下支付网关数据库接口报错\nAssistant: 好的",
    )
    assert has_recent_human_work_activity(cfg, now_utc=work_now, window_minutes=30.0) is True
    backed_off = run_web_exploration(
        cfg,
        store=istore,
        now_utc=work_now,
        model_caller=_mock_pursuit_llm,
        search_fn=_mock_search,
    )
    assert backed_off["skipped_reason"] == "recent_human_work_backoff"

    # E) ProactiveRunner 每日单次 homeostasis 钩子验证（同日第 2 个 cycle 不重复衰减）
    proactive_cfg = ProactiveConfig(
        enabled=True,
        event_capture=True,
        model_backend="openai_compatible",
        model_endpoint="http://127.0.0.1:19999/v1/chat/completions",
        model_name="test-model",
    )
    runner_cfg = AppConfig(
        broker=cfg.broker,
        memory=MemoryConfig(
            profile=cfg.memory.profile,
            clients=cfg.memory.clients,
            proactive=proactive_cfg,
            impulse=ImpulseConfig(ferment_enabled=False, explore_enabled=False),
        ),
        broker_config_path=cfg.broker_config_path,
        memory_config_path=cfg.memory_config_path,
    )
    homeostasis_calls: list[dt.datetime] = []
    orig_homeostasis = cognition.run_nightly_homeostasis

    def _spy_homeostasis(c: AppConfig, *, now_utc: dt.datetime | None = None, **kw: Any) -> dict[str, Any]:
        homeostasis_calls.append(now_utc or work_now)
        return orig_homeostasis(c, now_utc=now_utc, **kw)

    cognition.run_nightly_homeostasis = _spy_homeostasis  # type: ignore[assignment]
    try:
        mclock = ManualClock(work_now)
        runner = ProactiveRunner(runner_cfg, clock=mclock)
        runner.run_cycle(max_jobs=0)
        runner.run_cycle(max_jobs=0)
        assert len(homeostasis_calls) == 1  # 同一自然日绝不二次衰减
        # 新进程重启在同一自然日仍读取耐久游标幂等跳过
        runner2 = ProactiveRunner(runner_cfg, clock=mclock)
        runner2.run_cycle(max_jobs=0)
        assert len(homeostasis_calls) == 1
        # 推进到次日后再次触发 1 次
        mclock.advance(seconds=86400)
        runner2.run_cycle(max_jobs=0)
        assert len(homeostasis_calls) == 2
    finally:
        cognition.run_nightly_homeostasis = orig_homeostasis  # type: ignore[assignment]

    assert compute_soul_sha256(cfg) == soul_sha_before


# ── 8. Phase 4 体检后定点修复回归（hook 归一化 / pursuit 门槛 / 公理簇 / 熔炉配额） ──


def test_transfer_hook_colloquial_normalization_and_negation_guard() -> None:
    from agentbrain.cognition import has_unnegated_cue

    assert has_unnegated_cue("你帮我拍个板选哪个", "拍板")
    assert has_unnegated_cue("你帮我拍板选哪个", "拍板")
    assert has_unnegated_cue("先把这个定下来", "定下来")
    assert has_unnegated_cue("定了下来就别再改", "定下来")
    assert not has_unnegated_cue("这个还没定下来", "定下来")
    assert not has_unnegated_cue("这个还没定下来", "拍板")
    assert not has_unnegated_cue("他没拍个板就散了", "拍板")
    assert not has_unnegated_cue("别急着拍个板", "拍板")


def test_pursuit_relevance_gate_blocks_unrelated_turns_and_allows_thematic() -> None:
    eng = SERACognitiveEngine()
    eng.add_node(
        CogNode(
            node_id="sec:短篇小说",
            kind="section",
            title="短篇集",
            domain="creative",
            body="最近在读一本短篇集，每篇只写一个瞬间，看完总想自己试写两段。",
        )
    )
    eng.add_node(
        CogNode(
            node_id="lens:审美.悬停",
            kind="lens",
            title="停在临界的几秒",
            domain="creative",
            body="惯性陷阱：把吸引力归给结果画面 → 校准支点：抓住起势已起、结果未落地的临界几秒。",
            motifs=["留白与未落定"],
            transfer_hooks=["戛然而止", "门把手"],
            stage="validated",
            human_anchors=2,
        )
    )
    eng.add_node(
        CogNode(
            node_id="pursuit:review-timing",
            kind="pursuit",
            title="生发碰壁：草图 ⚡ 定稿获赞：配色二选一",
            domain="shared",
            body="我记得小周摊开的两张纸：配色那页食指一落就定了，草图那页笔尖悬着，没能落下。手快的被夸省心，手停的那个连问号都还没落地。",
            motifs=["探索与决断分寸"],
            transfer_hooks=["短篇", "两个结局", "拍板"],
            stage="validated",
            human_anchors=2,
        )
    )
    eng.add_structural_edge("lens:审美.悬停", "pursuit:review-timing", 0.85)

    # 1) 炼金配表：旧行为靠 body bigram「开的」误命中硬塞 82 字手稿 → 必须不触发
    r_alchemy = eng.recall_with_trace(
        "新开的炼金系统要是给几百种药水每种都单独写一套死配表肯定得累死，你觉得底层该怎么偷懒？",
        SessionCognitiveState(),
    )
    assert r_alchemy["pursuits"] == []
    assert r_alchemy["pursuit_block"] == ""

    # 2) 普通短篇结局讨论：字面 hook「短篇」命中但结构母题不重合 → 不触发，且不影响 stance 命中
    r_story = eng.recall_with_trace(
        "我这篇短篇小说写了两个结局：一个是主角把信烧掉推门走出；另一个是门把手压到一半，全篇戛然而止。你帮我选哪个？",
        SessionCognitiveState(),
    )
    assert "pursuit:review-timing" not in {k for k, _ in r_story["pursuits"]}
    assert "lens:审美.悬停" in {k for k, _ in r_story["stances"]}

    # 3) 主题贴近（定稿/拍板）→ 正常触发
    r_related = eng.recall_with_trace(
        "两版已经定稿了，别再绕，直接拍板选一个",
        SessionCognitiveState(),
    )
    assert "pursuit:review-timing" in {k for k, _ in r_related["pursuits"]}
    assert r_related["pursuit_block"]


def test_detect_axiom_clusters_synonymous_llm_motifs() -> None:
    eng = SERACognitiveEngine()
    specs = [
        (
            "lens:a",
            "临界瞬间里的停住",
            "惯性陷阱：把吸引力给结果画面 → 校准支点：停在起势已起、尚未落定的临界几秒，留白让人自己补。",
            ["临界瞬间"],
        ),
        (
            "lens:b",
            "未落地悬停",
            "惯性陷阱：把吸引力归给空旷安静 → 校准支点：抓住起势已起、结果未落地的悬停临界，留白半步。",
            ["未落地悬停"],
        ),
        (
            "lens:c",
            "留白停顿",
            "惯性陷阱：把结尾写满说透 → 校准支点：停在临界悬停的留白里，等观众自己接后半步。",
            ["留白停顿"],
        ),
    ]
    for lid, title, body, motifs in specs:
        eng.add_node(
            CogNode(
                node_id=lid,
                kind="lens",
                title=title,
                domain="creative",
                body=body,
                motifs=motifs,
                stage="validated",
                human_anchors=2,
            )
        )
    eng.add_node(
        CogNode(
            node_id="lens:hyp",
            kind="lens",
            title="自激猜想",
            domain="creative",
            body="完全自造的假透镜",
            motifs=["临界瞬间"],
            stage="hypothesis",
            human_anchors=0,
        )
    )
    clusters = eng.detect_axiom_clusters(min_lenses=3, min_coupling=0.30)
    assert len(clusters) >= 1
    flat = {lid for comp in clusters for lid in comp}
    assert {"lens:a", "lens:b", "lens:c"} <= flat
    assert "lens:hyp" not in flat


def test_detect_axiom_clusters_anchor_and_bigram_bridge() -> None:
    eng = SERACognitiveEngine()
    rows = [
        (
            "lens:x",
            "惯性陷阱：把吸引力给结果画面 → 校准支点：停在起势已起、尚未落定的临界几秒。",
            ["临界悬停感"],
            ["diary:2026-12-14:4", "sec:分镜"],
        ),
        (
            "lens:y",
            "惯性陷阱：按条目穷举独立死配置 → 校准支点：拆出正交原子属性让规则自然涌现组合。",
            ["正交组合涌现"],
            ["sec:分镜"],
        ),
        (
            "lens:z",
            "惯性陷阱：对刚起笔草图按终稿标准挑刺 → 校准支点：探索期先问清路数只保生发。",
            ["探索与决断分寸"],
            ["sec:分镜"],
        ),
    ]
    for lid, body, motif, refs in rows:
        eng.add_node(
            CogNode(
                node_id=lid,
                kind="lens",
                title="桥接透镜",
                domain="shared",
                body=body,
                motifs=motif,
                stage="validated",
                human_anchors=2,
                source_refs=refs,
            )
        )
    clusters = eng.detect_axiom_clusters(min_lenses=3, min_coupling=0.30)
    assert any({"lens:x", "lens:y", "lens:z"} <= set(comp) for comp in clusters)


def test_crucible_quota_includes_work_mechanism_candidates(tmp_path: Path) -> None:
    cfg = _make_p4_config(tmp_path)
    _seed_rich_cognition_and_episodes(cfg)
    xml = build_crucible_context(cfg, is_nightly=True)
    assert "<mechanism_candidates>" in xml
    assert "乡兴之路融卡机制" in xml
