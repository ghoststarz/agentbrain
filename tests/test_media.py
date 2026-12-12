"""精选多模态记忆（40_Media）单元测试：压缩、裁剪、去重、配额、隔离索引、权限与端到端服务。"""

from __future__ import annotations

import datetime as dt
import io
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from PIL import Image

from agentbrain.acl import AuthIdentity
from agentbrain.archive import plan_archive
from agentbrain.config import AppConfig, load_config
from agentbrain.index import connect_db, reindex, reindex_media_only
from agentbrain.media import (
    MediaQuotaError,
    delete_media,
    get_media_stats,
    parse_media_card,
    save_media,
)
from agentbrain.retrieve import search_media
from agentbrain.server import BrokerService, ServiceError


def _make_large_png(path: Path, width: int = 2400, height: int = 1800) -> Path:
    """生成一张高分辨率彩色渐变 PNG 用于测试缩边与 WebP 压缩。"""
    img = Image.new("RGB", (width, height))
    pixels = img.load()
    for y in range(0, height, 4):
        for x in range(0, width, 4):
            val = ((x * 255) // width, (y * 255) // height, ((x + y) * 127) // (width + height))
            for dy in range(min(4, height - y)):
                for dx in range(min(4, width - x)):
                    pixels[x + dx, y + dy] = val
    img.save(path, format="PNG")
    return path


def _make_small_png(path: Path, color: tuple[int, int, int]) -> Path:
    img = Image.new("RGB", (320, 240), color=color)
    img.save(path, format="PNG")
    return path


def test_image_compression_dedupe_and_card_schema(isolated_env: AppConfig, tmp_path: Path) -> None:
    src = _make_large_png(tmp_path / "car_model.png")
    now = dt.datetime(2026, 12, 12, 13, 45, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))

    res = save_media(
        isolated_env,
        source_path=src,
        title="银灰车模开箱",
        reason="新收的 1:64 银灰跑车模型，灯光下质感非常棒。",
        visual_summary="桌面自然光下的银灰色跑车模型，配有透明亚克力展示盒。",
        tags=["车模", "日常"],
        related=["FACT-02-日常", "[[2026-12-12]]"],
        source_client="agy",
        now=now,
    )
    assert res["status"] == "saved"
    assert res["deduplicated"] is False
    assert res["media_type"] == "image"
    assert res["asset_rel_path"].startswith("40_Media/2026/12/20261212-")
    assert res["asset_rel_path"].endswith(".webp")
    assert res["size_bytes"] <= isolated_env.memory.media.max_image_bytes

    # 验证压缩后分辨率长边 <= 1600
    asset_abs = Path(res["asset_abs_path"])
    assert asset_abs.is_file()
    with Image.open(asset_abs) as compressed:
        assert max(compressed.size) <= isolated_env.memory.media.max_image_edge

    # 验证卡片解析
    card_path = isolated_env.profile_dir / res["card_rel_path"]
    card = parse_media_card(card_path, isolated_env.profile_dir)
    assert card is not None
    assert card.title == "银灰车模开箱"
    assert card.tags == ("车模", "日常")
    assert card.related == ("[[FACT-02-日常]]", "[[2026-12-12]]")

    # 重复保存同一张图应幂等去重
    dup = save_media(
        isolated_env,
        source_path=src,
        title="银灰车模开箱重复",
        reason="重复提交",
        visual_summary="重复速写",
        now=now,
    )
    assert dup["status"] == "deduplicated"
    assert dup["deduplicated"] is True
    assert dup["media_id"] == res["media_id"]


def test_monthly_quota_and_force_override(isolated_env: AppConfig, tmp_path: Path) -> None:
    # 将当月配额临时调为 2 条以验证软上限与 force 放行
    mem_path = isolated_env.memory_config_path
    raw_mem = yaml.safe_load(mem_path.read_text(encoding="utf-8"))
    raw_mem["media"] = {"monthly_max_items": 2}
    mem_path.write_text(yaml.safe_dump(raw_mem, allow_unicode=True), encoding="utf-8")
    cfg = load_config(broker_path=isolated_env.broker_config_path, profile="lily")

    now = dt.datetime(2026, 12, 12, 14, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    for idx, color in enumerate([(220, 40, 40), (40, 220, 40)]):
        p = _make_small_png(tmp_path / f"img_{idx}.png", color)
        save_media(
            cfg,
            source_path=p,
            title=f"瞬间{idx}",
            reason=f"理由{idx}",
            visual_summary=f"画面{idx}",
            now=now,
        )

    p3 = _make_small_png(tmp_path / "img_3.png", (40, 40, 220))
    with pytest.raises(MediaQuotaError):
        save_media(
            cfg,
            source_path=p3,
            title="超额瞬间",
            reason="超过当月软上限",
            visual_summary="蓝色测试图",
            now=now,
        )

    # force=True 放行
    forced = save_media(
        cfg,
        source_path=p3,
        title="用户钦点瞬间",
        reason="用户明确要求收藏",
        visual_summary="蓝色测试图",
        force=True,
        now=now,
    )
    assert forced["status"] == "saved"
    stats = get_media_stats(cfg, now=now)
    assert stats["total_items"] == 3
    assert stats["monthly"]["item_count"] == 3


def test_isolated_index_search_privacy_archive_and_delete(
    isolated_env: AppConfig,
    tmp_path: Path,
) -> None:
    now = dt.datetime(2026, 12, 12, 15, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    p_pub = _make_small_png(tmp_path / "sunset.png", (250, 120, 60))
    p_priv = _make_small_png(tmp_path / "secret.png", (30, 30, 60))

    r_pub = save_media(
        isolated_env,
        source_path=p_pub,
        title="阳台的橘色晚霞",
        reason="散步回来正好赶上火烧云，想留住这片天色。",
        visual_summary="橘红色与紫蓝交织的傍晚天空，右下角有阳台栏杆剪影。",
        tags=["晚霞", "风景"],
        private=False,
        now=now,
    )
    r_priv = save_media(
        isolated_env,
        source_path=p_priv,
        title="深夜手写纸条",
        reason="一句只给彼此看的悄悄话。",
        visual_summary="昏黄台灯下的一张手写便利贴。",
        tags=["私密", "晚霞"],
        private=True,
        now=now,
    )

    reindex(isolated_env)

    # 1. 验证物理隔离：notes 表中绝不出现 40_Media
    with connect_db(isolated_env.broker.db_path) as conn:
        leaked = conn.execute("SELECT COUNT(*) FROM notes WHERE path LIKE '40_Media/%'").fetchone()[0]
        assert leaked == 0
        media_cnt = conn.execute("SELECT COUNT(*) FROM media_assets").fetchone()[0]
        assert media_cnt == 2

    # 2. 验证检索与隐私门控
    work_res = search_media(isolated_env, "晚霞", can_casual=False)
    assert len(work_res["hits"]) == 1
    assert work_res["hits"][0]["media_id"] == r_pub["media_id"]
    assert Path(work_res["hits"][0]["asset_abs_path"]).is_file()

    casual_res = search_media(isolated_env, "悄悄话", can_casual=True)
    assert len(casual_res["hits"]) == 1
    assert casual_res["hits"][0]["media_id"] == r_priv["media_id"]

    # 3. 验证归档豁免（即使未来 60 天后扫描，40_Media 也绝不进入归档候选）
    future_us = int((now + dt.timedelta(days=60)).timestamp() * 1_000_000)
    candidates = plan_archive(isolated_env, future_us, days=14)
    assert all(not c.rel_path.startswith("40_Media/") for c in candidates)

    # 4. 验证删除与索引清理
    del_res = delete_media(isolated_env, r_pub["media_id"])
    assert del_res["deleted"] is True
    reindex_media_only(isolated_env)
    after_del = search_media(isolated_env, "火烧云", can_casual=True)
    assert after_del["hits"] == []


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_video_clip_and_compression(isolated_env: AppConfig, tmp_path: Path) -> None:
    """使用 ffmpeg 生成 18 秒测试视频，验证自动截断至 <= 15s 且体积 <= 3MB。"""
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    raw_mp4 = tmp_path / "demo_18s.mp4"
    proc = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=18:size=1280x720:rate=24",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=18",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(raw_mp4),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    res = save_media(
        isolated_env,
        source_path=raw_mp4,
        title="设计导航器实机片段",
        reason="第一次完整跑通覆盖提示交互的高光几秒。",
        visual_summary="界面演示短视频，展示节点展开与覆盖提示切换动画。",
        clip_start=2.0,
        clip_duration=20.0,  # 故意超限，应被钳位至 <= 15s
        tags=["原型", "里程碑"],
    )
    assert res["status"] == "saved"
    assert res["media_type"] == "video"
    assert res["asset_rel_path"].endswith(".mp4")
    assert res["size_bytes"] <= isolated_env.memory.media.max_video_bytes
    if res["duration_sec"] is not None:
        assert res["duration_sec"] <= isolated_env.memory.media.max_video_seconds + 0.5


def test_broker_service_media_flow_and_prefetch_attach(
    isolated_env: AppConfig,
    tmp_path: Path,
) -> None:
    svc = BrokerService(isolated_env)
    identity = AuthIdentity(client_id="agy", domain="work", can_casual=True)
    img = _make_small_png(tmp_path / "galaxy.png", (20, 60, 140))

    saved = svc.save_media(
        {
            "source_path": str(img),
            "title": "星舰概念草图",
            "reason": "Galaxy Attacker 早期舰体剪影定稿。",
            "visual_summary": "深蓝背景下的锐利三角形星舰剪影草图。",
            "tags": ["星舰", "概念图"],
        },
        identity=identity,
    )
    assert saved["status"] == "saved"

    # 通过 BrokerService 检索
    found = svc.search_media({"query": "星舰概念", "k": 3}, can_casual=True)
    assert len(found["hits"]) == 1
    assert found["hits"][0]["media_id"] == saved["media_id"]

    # 通过 /v1/search inject=True 验证伴随召回挂载 media_hits
    search_res = svc.search(
        {"query": "星舰概念草图", "inject": True},
        client_id="hermes",
        can_casual=True,
    )
    assert "media_hits" in search_res
    assert search_res["media_hits"][0]["media_id"] == saved["media_id"]

    # status 概览含 media 统计
    st = svc.status()
    assert st["media"]["total_items"] == 1

    # 删除
    deleted = svc.delete_media({"media_id": saved["media_id"]}, identity=identity)
    assert deleted["deleted"] is True

    # 空 media_id 返回 400
    with pytest.raises(ServiceError) as exc_info:
        svc.delete_media({"media_id": ""}, identity=identity)
    assert exc_info.value.status_code == 400
