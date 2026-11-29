"""BOX.md 解析与增改：收件打勾、发件追加、保险柜不参与。"""

from __future__ import annotations

from agentbrain.box import (
    append_outbox,
    format_box_block,
    mark_received,
    parse_box,
    unread_items,
)

SAMPLE = """---
type: box
title: BOX
---

# BOX

### 收件

- [x] 2026-11-28 — 一枚白石子 · 已收
- [ ] 2026-11-30 — 今天的雨像有人在很远的地方翻书
- 2026-12-01 一株不知道能不能活的薄荷

### 发件

- [ ] 2026-11-29 — 怀表比谁都慢

### 保险柜

- 2026-11-29 — 这句不该被任何人看到
"""


def test_parse_only_reads_inbox_and_outbox() -> None:
    items = parse_box(SAMPLE)
    assert [it.section for it in items] == ["收件", "收件", "收件", "发件"]
    assert all("保险柜" not in it.text for it in items)
    assert items[0].checked is True and items[0].date == "2026-11-28"
    assert items[1].checked is False and items[1].text.startswith("今天的雨")
    # 裸条目（无勾选框、日期与正文用空格分隔）也要认出来
    assert items[2].has_box is False and items[2].date == "2026-12-01"


def test_box_block_lists_only_unread_in_order() -> None:
    block = format_box_block(SAMPLE)
    assert "#1 [2026-11-30] 今天的雨像有人在很远的地方翻书" in block
    assert "#2 [2026-12-01] 一株不知道能不能活的薄荷" in block
    assert "白石子" not in block
    assert "保险柜" not in block and "不该被任何人看到" not in block


def test_box_block_empty_when_all_read() -> None:
    text = SAMPLE.replace("- [ ] 2026-11-30", "- [x] 2026-11-30").replace(
        "- 2026-12-01", "- [x] 2026-12-01"
    )
    assert format_box_block(text) == ""


def test_mark_received_ticks_and_notes_without_touching_safe() -> None:
    out, picked = mark_received(SAMPLE, [1], "已收：放在窗台玻璃罐里")
    assert picked == ["[2026-11-30] 今天的雨像有人在很远的地方翻书"]
    assert "- [x] 2026-11-30 — 今天的雨像有人在很远的地方翻书 · 已收：放在窗台玻璃罐里" in out
    # 序号 2 的裸条目没被动
    assert "- 2026-12-01 一株不知道能不能活的薄荷" in out
    # 保险柜字节不变
    assert SAMPLE.split("### 保险柜", 1)[1] == out.split("### 保险柜", 1)[1]
    # 已读的不重复打勾
    assert out.count("[x] 2026-11-28") == 1


def test_mark_received_bare_item_gains_checkbox() -> None:
    out, _ = mark_received(SAMPLE, [2])
    assert "- [x] 2026-12-01 一株不知道能不能活的薄荷" in out


def test_mark_received_rejects_unknown_index() -> None:
    import pytest

    with pytest.raises(ValueError):
        mark_received(SAMPLE, [9])


def test_append_outbox_keeps_sections_and_safe_intact() -> None:
    out = append_outbox(SAMPLE, "一句没有上下文的话：雨停得比预报早。", "2026-12-01")
    assert "- [ ] 2026-12-01 — 一句没有上下文的话：雨停得比预报早。" in out
    outbox_block = out.split("### 发件", 1)[1].split("### 保险柜", 1)[0]
    assert outbox_block.count("- [ ]") == 2
    assert SAMPLE.split("### 保险柜", 1)[1] == out.split("### 保险柜", 1)[1]
    # 收件区没被插入发件条目
    assert out.split("### 收件", 1)[1].split("### 发件", 1)[0].count("一句没有上下文") == 0


def test_append_outbox_creates_section_when_missing() -> None:
    text = "# BOX\n\n### 收件\n\n- [ ] 2026-12-01 — 你好\n"
    out = append_outbox(text, "回一句", "2026-12-01")
    assert "### 发件" in out
    assert "- [ ] 2026-12-01 — 回一句" in out
    assert out.index("### 收件") < out.index("### 发件")
