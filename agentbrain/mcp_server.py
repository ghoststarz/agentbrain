"""MCP 传输层：基于官方 mcp SDK 的 stdio server，封装在 BrokerService 之上。"""

from __future__ import annotations

import json
import os
import sys
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from agentbrain.acl import AuthError, AuthIdentity, authenticate_bearer
from agentbrain.config import AppConfig
from agentbrain.server import BrokerService


def _build_stdio_identity(config: AppConfig, client_id: str) -> AuthIdentity:
    client_cfg = config.memory.clients.get(client_id)
    if isinstance(client_cfg, dict) and client_cfg.get("domain"):
        return AuthIdentity(
            client_id=client_id,
            domain=str(client_cfg["domain"]),
            can_casual=bool(client_cfg.get("can_casual", False)),
        )
    return AuthIdentity(client_id=client_id, domain="work", can_casual=False)


def _resolve_stdio_identity(config: AppConfig, fallback_client_id: str) -> AuthIdentity:
    """stdio 进程的身份解析顺序：token > AGENTBRAIN_CLIENT_ID > 参数默认值。

    之前硬编码默认 'codex'，导致 agy 的调用全被记成 codex——
    日记作者错标、cooldown 键也串在一起。
    """
    raw_token = os.environ.get("AGENTBRAIN_TOKEN", "").strip()
    if raw_token:
        try:
            return authenticate_bearer(f"Bearer {raw_token}", config)
        except AuthError as exc:
            print(f"WARN: AGENTBRAIN_TOKEN 无效（{exc}），回退到 client_id={fallback_client_id}", file=sys.stderr)

    env_client = os.environ.get("AGENTBRAIN_CLIENT_ID", "").strip()
    if env_client:
        return _build_stdio_identity(config, env_client)

    return _build_stdio_identity(config, fallback_client_id)


def _to_json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)


def create_mcp_server(config: AppConfig, client_id: str = "codex") -> MCPServer:
    """构建并注册全部 14 个 AgentBrain MCP 工具的 MCPServer 实例。"""
    service = BrokerService(config)
    identity = _resolve_stdio_identity(config, client_id)
    mcp = MCPServer("agentbrain")

    _ro = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)
    _rw_idem = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True)
    _rw_append = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False)

    @mcp.tool(name="memory_boot", description="Render budget-trimmed shared brain boot block", annotations=_ro)
    def memory_boot(target: str = "codex") -> str:
        return _to_json(service.boot({"target": target}))

    @mcp.tool(name="memory_delta", description="Fetch memory changes since a given revision", annotations=_ro)
    def memory_delta(since_rev: int = 0, target: str = "codex") -> str:
        return _to_json(service.delta({"since_rev": since_rev, "target": target}))

    @mcp.tool(name="memory_search", description="Search memory notes with FTS5 + 1-hop graph expansion", annotations=_ro)
    def memory_search(
        query: str,
        k: int = 5,
        hops: int = 1,
        note_types: list[str] | None = None,
        path_prefix: str | None = None,
    ) -> str:
        payload: dict[str, Any] = {"query": query, "k": k, "hops": hops}
        if note_types is not None:
            payload["note_types"] = note_types
        if path_prefix is not None:
            payload["path_prefix"] = path_prefix
        return _to_json(
            service.search(
                payload,
                client_id=identity.client_id,
                can_casual=identity.can_casual,
            )
        )

    @mcp.tool(name="memory_read", description="Read a note or specific heading block from the vault", annotations=_ro)
    def memory_read(note: str, block: str | None = None) -> str:
        return _to_json(service.read_note({"note": note, "block": block}, can_casual=identity.can_casual))

    @mcp.tool(
        name="memory_write",
        description=(
            "Atomically write a memory note and reindex. "
            "type=fact 默认并入 FACT-01-工作 / FACT-02-日常 / FACT-03-创意 三本大类页的小节"
            "（路由顺序：fact_key 命中已有页 → merge_into → section_key 首段 → 标题 → 工作页）；"
            "稳定更新请传 section_key（同键覆盖）；不要自造 FACT-NN 编号，也不要指望传 fact_key 另开新页。"
            "只有他明确要求新开独立 FACT 大类页时才传 create_page=true。"
        ),
        annotations=_rw_append,
    )
    def memory_write(
        content: Annotated[str, Field(description="要写入的小节/笔记正文（Markdown）。")],
        type: Annotated[str, Field(description="笔记类型，默认 fact；fact 并入三本大类页。")] = "fact",
        links: Annotated[list[str] | None, Field(description="相关笔记标题列表（建双链）。")] = None,
        tags: Annotated[list[str] | None, Field(description="标签列表。")] = None,
        supersedes: Annotated[str | None, Field(description="被本条取代的旧笔记标题。")] = None,
        fact_key: Annotated[
            str | None,
            Field(description="可选主题键；仅用于命中已带同 fact_key 的已有笔记（大类页默认无此字段，一般不用传）；稳定更新请用 section_key。"),
        ] = None,
        title: Annotated[
            str | None,
            Field(description="小节标题（fact 默认）；不要带 FACT-NN- 前缀，也不要把整段正文写成 # 标题。"),
        ] = None,
        section_key: Annotated[
            str | None,
            Field(description="小节键，如 工具.win-fast-exec；首段决定归属页（工作/工具/通道/桌面/自主行动/记忆系统/人格/环境/设备→工作，日常→日常，创意→创意），同键覆盖更新。"),
        ] = None,
        merge_into: Annotated[
            str | None,
            Field(description="显式并入的页标题（工作 / 日常 / 创意）；与 section_key 首段冲突时以 section_key 首段为准。"),
        ] = None,
        create_page: Annotated[
            bool,
            Field(description="仅当他明确要求新开独立 FACT 大类页时才设 true；默认 false（并入大类页）。"),
        ] = False,
    ) -> str:
        return _to_json(
            service.write_note_mcp(
                {
                    "content": content,
                    "type": type,
                    "links": links or [],
                    "tags": tags or [],
                    "supersedes": supersedes,
                    "fact_key": fact_key,
                    "title": title,
                    "section_key": section_key,
                    "merge_into": merge_into,
                    "create_page": create_page,
                },
                identity=identity,
            )
        )

    @mcp.tool(name="handoff_read", description="Read structured handoff task slots", annotations=_ro)
    def handoff_read() -> str:
        return _to_json(service.handoff({"action": "read"}, identity=identity))

    @mcp.tool(name="handoff_upsert", description="Atomically upsert a structured handoff task slot", annotations=_rw_idem)
    def handoff_upsert(
        task_key: str,
        status: str,
        summary: str,
        next_steps: list[str] | None = None,
        touched_files: list[str] | None = None,
    ) -> str:
        return _to_json(
            service.handoff(
                {
                    "action": "upsert",
                    "task_key": task_key,
                    "status": status,
                    "summary": summary,
                    "next_steps": next_steps or [],
                    "touched_files": touched_files or [],
                },
                identity=identity,
            )
        )

    @mcp.tool(name="diary_append", description="Append an entry to public or private diary ledger", annotations=_rw_append)
    def diary_append(ledger: str, content: str, kind: str = "daily") -> str:
        return _to_json(service.diary({"action": "append", "ledger": ledger, "content": content, "kind": kind}, identity=identity))

    @mcp.tool(name="diary_read", description="Read recent days from public or private diary ledger", annotations=_ro)
    def diary_read(ledger: str = "public", recent_days: int = 3) -> str:
        return _to_json(service.diary({"action": "read", "ledger": ledger, "recent_days": recent_days}, identity=identity))

    @mcp.tool(name="diary_search", description="Search public or private diary entries by keyword", annotations=_ro)
    def diary_search(
        query: str,
        ledger: str = "all",
        days: int | None = None,
        k: int = 5,
    ) -> str:
        return _to_json(
            service.search_diary(
                {"query": query, "ledger": ledger, "days": days, "k": k},
                can_casual=identity.can_casual,
            )
        )

    @mcp.tool(name="memory_status", description="Inspect vault index counts, revision, process fingerprint, and index age", annotations=_ro)
    def memory_status() -> str:
        return _to_json(service.status())

    @mcp.tool(
        name="media_save",
        description="Save a curated high-value image, short video (<=15s), or audio keepsake into 40_Media/ with auto-compression and indexing",
        annotations=_rw_append,
    )
    def media_save(
        source_path: str,
        title: str,
        reason: str,
        visual_summary: str,
        media_type: str = "auto",
        clip_start: float | None = None,
        clip_duration: float | None = None,
        tags: list[str] | None = None,
        related: list[str] | None = None,
        private: bool = False,
        force: bool = False,
    ) -> str:
        return _to_json(
            service.save_media(
                {
                    "source_path": source_path,
                    "title": title,
                    "reason": reason,
                    "visual_summary": visual_summary,
                    "media_type": media_type,
                    "clip_start": clip_start,
                    "clip_duration": clip_duration,
                    "tags": tags or [],
                    "related": related or [],
                    "private": private,
                    "force": force,
                },
                identity=identity,
            )
        )

    @mcp.tool(
        name="media_search",
        description="Search curated multimodal memory keepsakes in 40_Media/ by keyword (or '*' for latest) and return local asset paths",
        annotations=_ro,
    )
    def media_search(
        query: str = "*",
        media_type: str | None = None,
        k: int = 5,
    ) -> str:
        return _to_json(
            service.search_media(
                {"query": query, "media_type": media_type, "k": k},
                can_casual=identity.can_casual,
            )
        )

    @mcp.tool(
        name="media_delete",
        description="Delete a curated multimodal memory keepsake (both asset and card) by media_id",
        annotations=_rw_idem,
    )
    def media_delete(media_id: str) -> str:
        return _to_json(service.delete_media({"media_id": media_id}, identity=identity))

    return mcp


def run_mcp_stdio(config: AppConfig, client_id: str = "codex") -> int:
    """以 stdio 传输模式启动 MCP 服务。"""
    mcp = create_mcp_server(config, client_id=client_id)
    try:
        mcp.run(transport="stdio")
    except KeyboardInterrupt:
        pass
    return 0
