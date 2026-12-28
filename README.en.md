# AgentBrain · mem-broker

> 中文说明：[README.md](README.md) · English below

**A local, drop-in long-term memory backend for AI clients.** Markdown is the single source of truth, SQLite FTS5 is a rebuildable index, and every client gets a budgeted slice of the vault instead of the whole thing.

Hermes, Codex, Claude Desktop, Cursor, Antigravity CLI, your own agent — each of them normally keeps its own session memory, so switching clients means losing the thread, and the same decision ends up written twice with two different conclusions. AgentBrain puts long-term memory in an Obsidian vault (human-readable, hand-editable, git-versionable) and runs one local broker that owns parsing, incremental indexing, retrieval and atomic writes. A client asks one question — "what is relevant to this turn?" — and gets a trimmed fragment set, not the whole knowledge base.

![Architecture](docs/architecture.png)

> Interactive version (searchable, focusable, exportable): [`docs/architecture.html`](docs/architecture.html), generated from [`docs/architecture.json`](docs/architecture.json).

## What it actually does

One line: **a shared, readable, editable memory for a fleet of AI clients** — not chat logs stuffed into a vector store, but Markdown notes you can open, diff and fix.

| Capability | What it is | Where |
|---|---|---|
| **One memory, many clients** | Hermes, Codex, Antigravity CLI read the same vault. No more split-brain between clients or two contradicting conclusions. | `GET /v1/boot`, `POST /v1/search` |
| **Writes itself, no manual note-taking** | An incremental review runs every **5 human turns**, plus a nightly review at **22:30**: facts, decisions, pitfalls and progress become notes, diary entries and state updates. The model may decline (nothing worth recording → empty batch). | `proactive.py`, `proactive_worker.py` |
| **Two diary ledgers, year/month layout** | Public ledger for collaboration and daily life (60–220 chars), private ledger for moods and wandering thoughts (40–180 chars), at least one of each per day. Optional `2026/11/2026-11-29.md` layout. Diaries are **not in the main memory index**; episodic recall uses a separate path (below). | `30_Diary/`, `POST /v1/diary` |
| **A state page — an agent's "life"** | `Entities/STATE.md` with five slots: right now, these days, my room, things I want to add, thoughts I keep. Maintained by the review; the prompt requires minimal edits, not a rewrite. | `Entities/STATE.md` |
| **Cognitive source of truth: COGNITION.md** | `Entities/COGNITION.md` is maintained as three managed sections — Axioms, Lenses, Open Tensions — hand-editable in Obsidian; the engine only projects structured ops into it and never overwrites the persona. | `Entities/COGNITION.md`, `cognition.py` |
| **BOX — an exchange box** | `Entities/BOX.md` with three sections: **inbox** (the user leaves something for the agent; the agent ticks it and notes where it went), **outbox** (notes, one-liners and object descriptions the agent leaves for the user), **safe** (agent-only writing; excluded from indexing *and* from review). Inbox/outbox use Obsidian checkboxes and carry dates. | `Entities/BOX.md` |
| **Memory that doesn't rot** | Facts collapse into a few hub pages, writes replace `section_key` slots in place; a nightly section audit merges synonymous sections through model adjudication (old text is demoted, never hard-deleted); `entity` pages are whitelisted so the review can't invent new ones. | `proactive_apply.py`, `section_audit.py` |
| **Explainable retrieval, Chinese-first** | CJK overlapping bigrams + title/identifier weighting + trigger keys (each note declares "what someone would say to recall me"), evidence scores and weak-evidence flags; small talk won't drag in irrelevant memories. | `retrieve.py`, `POST /v1/search` |
| **Boundaries are enforced, not promised** | Diaries, archive and `BOX.md` are excluded at **scan time** from the main memory index — if it can be retrieved, it can reach the context, so it never enters that index. Diary *episodic* recall goes through a separate per-entry table gated by `focus_guard`. Personas are referenced by pointer, never copied into the vault. Every call is audited. | `index.py`, `focus_guard.py`, `audit/` |
| **Prompts you can edit by hand** | Review prompts live in `prompt_assets/*.md`, read by mtime — edit and the next review picks it up, no restart. | `agentbrain/prompt_assets/` |
| **Dual-track episodic memory** | Besides the Markdown files, every diary entry gets a per-entry row in `diary_entries` / `diary_fts`; a 0-LLM `focus_guard` decides whether the current turn looks like a personal/emotional moment and physically cuts off diary and creative recall during focused work; matches are injected as 2–5 `[RECALLED_MOMENTS]` lines. | `diary.py`, `focus_guard.py`, `POST /v1/diary/search` |
| **Cognitive lenses & SERA emergence engine** | `Entities/COGNITION.md` is the cognitive source of truth: the slow brain compiles real diary entries and work facts into lenses, open tensions and axioms during a nightly "sleep crucible" (the LLM only proposes structured ops; the engine validates and projects); the fast brain runs 0-LLM sparse graph diffusion at wake time for cross-domain transfer and injects `[INTERNAL_STANCE]` (≤220 chars, ≤2 lenses) and `[PURSUIT_WHISPER]` (≤100 chars) on demand. | `cognition.py`, `pursuits.py`, `Entities/COGNITION.md` |
| **Multimodal memory: 40_Media** | Curated images / short videos / audio live outside the text index under `40_Media/YYYY/MM/` with searchable cards in isolated `media_assets` / `media_fts` tables; compression, monthly quotas and `media_save` / `media_search` / `media_delete` all go through the broker. | `media.py`, `POST /v1/media/*` |
| **Supply side for autonomous outreach** | The `impulse` pool curates cross-client events, wandering notes and long-horizon threads into candidate cards scored by motivation, cooldowns and feedback weights; the explorer sweeps pursuit vs. serendipity sources on a 70/30 quota. | `impulse.py`, `explorer.py`, `POST /v1/impulse/*` |

### A day in the life

```text
07:30  user asks something → prefetch returns 3 memories (hard cap 1200 chars)
09:12  5th turn completes → broker schedules an incremental review → model emits 6 ops:
        1 fact into the work page's "session timeout" slot, 2 diary entries (public+private),
        1 state update ("right now"), 1 BOX inbox tick ("placed on the windowsill")
22:30  nightly review: last 7 days of diary + today's evidence → tops up both ledgers,
        refreshes the state page, runs a section audit merging two synonymous sections
```

## How it compares

| Approach | What it doesn't solve | What AgentBrain does |
|---|---|---|
| Vector DB / RAG | Can't record *why* a decision was made; re-embedding on every edit; unreliable recall for short CJK terms; no audit trail for "why this memory" | Markdown as the source of truth, explainable FTS5 retrieval, every conclusion traceable to its source |
| Client built-in memory | Lost on client switch, hard capacity caps, N contradicting copies | One vault + one broker, all clients read the same thing, injection trimmed per client |
| Fully autonomous memory agents | Memory rot: near-duplicates, stale conclusions never retired, model self-reports are not evidence | Constrained operations + `section_key` slots + section audit + conflict hashes + audit log |
| Shared sync folder | Concurrent writes lose entries and produce conflict copies | Two autonomous brokers + deterministic conflict resolution (diary union, handoff by `task_key`, full backups when undecidable) |

## Core design

| Decision | Why |
|---|---|
| Source of truth separated from index | The vault holds only Markdown. Index DB, revision stamps, audit, locks and logs live in the runtime root (`AGENTBRAIN_HOME`, else `%LOCALAPPDATA%/agentbrain` on Windows, else `${XDG_DATA_HOME:-~/.local/share}/agentbrain`), deletable and rebuildable, never in the vault or git. |
| One broker as the only hub | Clients never touch the index directly, they speak HTTP / MCP. Who reads what and how much budget each client gets is defined in one place. |
| Overlapping bigrams for Chinese | No jieba, no dictionary versions to drift: any two-character run is a deterministic token, so "幂等" or "幂等设计" both match. |
| Exclusion at the index layer | "Retrievable" means "reachable from the context". Diaries, archive and `BOX.md` (which holds a private safe) are skipped during scanning, not gated downstream. |
| Budgeted rendering per client | The same memory renders into `boot` / `delta` / `prefetch` blocks with hard character caps; over-budget content is trimmed before injection. |
| Facts collapse into hub pages | `Facts/` keeps a handful of hubs (work / daily / creative); writes replace `section_key` slots and details move down into ADRs and project pages — otherwise one decision gets written three times. |
| Persona decoupled from memory | The host `SOUL.md` is read by pointer only (SHA-256 read-only lock); names, self-pronoun, user label, cognition filename and entity whitelist live in `profiles/<profile>/persona.yaml`, so code and prompts hardcode no persona and one engine can serve several. |

## Architecture walkthrough

1. **Edge layer** — `server.py` runs a stdlib HTTP service (default `127.0.0.1:18765`, loopback only); `mcp_server.py` exposes MCP over stdio for Codex / Antigravity and any MCP client; `agy_rules.py` is a third channel: it renders identity + hot memory into `~/.gemini/GEMINI.md` (path overridable via `agy_rules_path`, only `role: primary` writes it) because agy reads that file on every session. The rendered identity block contains a self-introduction, traits, tone and appearance, with "running on framework X" rewritten per target. The file is refreshed at service start and again on every write that bumps the revision (file-level diff, write only if changed), so agy's next session sees current hot memory.
2. **Auth** — `tokens.json` stores sha256 of tokens only; `Bearer → client_id → domain/can_casual` from `memory.yaml`. Private diary reads are additionally gated by `diary.gate`.
3. **Service layer** `BrokerService` — `boot` / `delta` / `search` / `read` / `write` / `handoff` / `diary`, plus `diary/search`, `persona/context`, `media/*`, `impulse/*`, `rhythm`; writes go through atomic replace + reindex and refresh the agy rules file when the revision changes.
4. **Kernel** — `parse.py` handles frontmatter and `[[wikilinks]]` (typed relations included), `segment.py` does CJK bigram segmentation, `index.py` maintains the FTS5 index and fact-key convergence, `retrieve.py` scores evidence, expands one hop over the graph and trims to budget, `render.py` renders the three blocks; `cognition.py` builds the SERA cognitive graph and runs 0-LLM recall and compile-op projection on both wake and sleep sides, `focus_guard.py` gates episodic recall, and `media.py` handles multimodal collections.

## Quick start

Requires Python ≥ 3.11 and a Markdown directory (an Obsidian vault works best).

```bash
git clone https://github.com/ghoststarz/agentbrain.git
cd agentbrain
python -m venv .venv
.venv/Scripts/activate          # POSIX: source .venv/bin/activate
pip install -e ".[dev]"
```

Two config files, both outside the vault:

```bash
# 1) machine config: vault root + optional persona pointer; runtime dirs have cross-platform defaults
RUNTIME_ROOT="${AGENTBRAIN_HOME:-${LOCALAPPDATA:-${XDG_DATA_HOME:-$HOME/.local/share}}/agentbrain}"
mkdir -p "$RUNTIME_ROOT"
cp examples/broker.yaml.example "$RUNTIME_ROOT/broker.yaml"
#    then edit vault_root only — no absolute index_dir / state_dir paths needed
# 2) memory domain policy: ACL, injection budgets, retrieval params
cp examples/memory.yaml.example "<vault_root>/profiles/<profile>/memory.yaml"
```

Then:

```bash
python -m agentbrain init       # runtime dirs + index DB
python -m agentbrain reindex    # scan the vault, incremental index
python -m agentbrain search "中文检索 二元组"
python -m agentbrain status     # note count, revision, index age
python -m agentbrain doctor     # environment check + SOUL drift diagnosis
```

Run the services:

```bash
python -m agentbrain serve --host 127.0.0.1 --port 18765   # HTTP
python -m agentbrain mcp-stdio --client-id codex           # MCP over stdio
python -m agentbrain sync-agy                              # re-render ~/.gemini/GEMINI.md
```

Paths can be overridden with `AGENTBRAIN_HOME`, `AGENTBRAIN_BROKER_CONFIG`, `AGENTBRAIN_TOKENS_PATH`, `AGENTBRAIN_CLIENT_ID` / `AGENTBRAIN_TOKEN`.

## HTTP API

Everything except `/healthz` requires `Authorization: Bearer ***`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/healthz` | Liveness probe, returns the current revision (no auth) |
| GET | `/v1/status` | Index counts, revision, index age |
| POST | `/v1/boot` | Startup block: persona summary + protocol + hot memory, trimmed by `inject.<client>.boot_chars` |
| POST | `/v1/delta` | Changes since a given revision |
| POST | `/v1/search` | FTS5 + 1-hop graph expansion; also returns one-shot background-review receipts per session |
| POST | `/v1/read` | Read a whole note or a specific heading block |
| POST | `/v1/write` | Atomic write + reindex (`upsert` supported via `mirror_hash` / `previous_content`) |
| POST | `/v1/handoff` | Read/write structured handoff slots |
| POST | `/v1/diary` | Append/read public or private diary (`diary.layout` expands to `<ledger>/<year>/<month>/<date>.md`) |
| POST | `/v1/diary/search` | Per-entry diary search (backs `diary_search` and episodic recall) |
| GET/POST | `/v1/persona/context` | Cross-client persona context rendering (budgeted per target) |
| POST | `/v1/media/save` · `/v1/media/search` · `/v1/media/delete` · GET `/v1/media/stats` | Save, search, delete and inspect curated multimodal memories |
| GET/POST | `/v1/impulse/pool` · `/v1/impulse/curate` · `/v1/impulse/explore` · `/v1/impulse/next` · `/v1/impulse/sent` · `/v1/impulse/feedback` · `/v1/impulse/thread` | Autonomous-outreach impulse pool: pool state, silent curation, source exploration, card claims, sent log and feedback loop |
| GET | `/v1/rhythm` | Dynamic rhythm profile (confidence + suggested quiet window) |
| POST | `/v1/note` | Full-note read for memory tools (whitelisted to `20_LongTerm/` and `10_Working/`) |
| POST | `/v1/review/status` · `/v1/review/tick` · `/v1/review/cli-event` | Review status, manual tick, CLI reference events |
| POST | `/v1/review/events` · `/v1/review/receipts/ack` · `/v1/notices/ack` | Event ingest, review receipts, sync-conflict receipts |

## MCP tools

`memory_boot`, `memory_delta`, `memory_search`, `memory_read`, `memory_write`, `memory_status`, `handoff_read`, `handoff_upsert`, `diary_append`, `diary_read`, `diary_search`, `media_save`, `media_search`, `media_delete`.

## Using it as a memory backend for third-party agents

It is not tied to Hermes, and it does not require the client to share a persona. **Anything that can speak HTTP or MCP** can use it as long-term memory:

| Your thing | How to wire it | Code you write |
|---|---|---|
| Your own agent / script | `POST /v1/boot` for the startup block → `POST /v1/search` each turn → `POST /v1/write` or `/v1/diary` to write back | An HTTP client, a few dozen lines |
| MCP-capable clients (Claude Desktop, Cursor, Cherry Studio, …) | Run `python -m agentbrain mcp-stdio` as an MCP server exposing 14 memory / diary / multimodal tools | One config entry |
| IDE extensions / VS Code | Same HTTP: `/v1/read` for a heading block, `/v1/write` to write | Direct |
| Desktop pets / QQ·WeChat bots / voice assistants | `search` per turn, `write` when needed; diaries and private state go through the gated `diary` API | Same as above |
| LangChain / LlamaIndex / your own RAG | Wrap `POST /v1/search` as a retriever: query in, documents with `path` and `score` out | One adapter class |

Things already settled for you:

- **One vault, many agents.** `profiles/<id>/` is a *memory domain*, not a framework profile; one domain can serve several clients through the `clients` table (budgets, domains and `can_casual` live in `memory.yaml`).
- **Persona is optional.** With `identity.mode: pointer` nothing is copied, the host's `SOUL.md` is only read; third-party clients can skip personas entirely and use facts + diaries.
- **Two write semantics.** Free clients use `/v1/write` (atomic write + immediate reindex, optional `upsert`); only the automation pipeline uses constrained operations (`longterm_upsert`, …) that pass the validation layer.
- **The hard reading work is done for you**: CJK segmentation, title weighting, one-hop graph expansion, per-client budgets and weak-evidence flags.

## Host integration: Hermes MemoryProvider

MCP is a "the agent comes and asks" channel; Hermes needs "deliver it every turn". Those are different semantics, so the repo ships a Hermes plugin: [`integrations/hermes/agentbrain/`](integrations/hermes/agentbrain/) — a single-file, dependency-free `MemoryProvider`:

- `prefetch` calls `POST /v1/search` before each user input and injects `[MEMORY_INDEX]` hits plus `[RECALLED_MOMENTS]` episodic memories within budget; SERA hits add `[INTERNAL_STANCE]` (≤220 chars, ≤2 lenses) and `[PURSUIT_WHISPER]` (≤100 chars, ≤1 lens); focused-work turns physically cut off diary/creative/pursuit context; a one-shot `[PREVIOUS_REVIEW_RESULT]` receipt is injected only after a background review finishes, then acked — all other turns stay silent;
- `system_prompt_block` provides the static protocol;
- `on_pre_compress` upserts the current task as a handoff slot so context compression doesn't lose the thread;
- `get_tool_schemas` returns nothing — no extra tool surface in the session;
- every hook fails open; if the broker is down the conversation is unaffected.

There is also a UI-only desktop plugin [`integrations/hermes/diary-note/`](integrations/hermes/diary-note/) that renders a `📔 公账已记 16:11 · …` line after a diary write, using the desktop's `transcript.directives` contribution area — no backend, no polling, one file.

## How ranking works

Recall is three tiers, cheapest first:

- **Tier 0 — resident**: persona summary + cross-client protocol + `HOT.md` hot memory, every turn, fixed budget.
- **Tier 1 — trigger**: each note declares `keys` / `keys2`; a hit injects immediately — precise, explainable, costs no FTS.
- **Tier 2 — retrieval**: FTS5 + CJK bigrams + title weighting, with `weak_evidence` flags.
- **Tier 3 — cognitive overlay (SERA)**: `[RECALLED_MOMENTS]` episodic diary lines (gated by `focus_guard`), `[INTERNAL_STANCE]` lenses (≤220 chars, ≤2) and `[PURSUIT_WHISPER]` pursuit-draft lines (≤100 chars, ≤1); shares the injection budget with Tier 2 and is hard-cut on `focused_work`.

Scoring: token IDF rarity × title/key weight × time decay (30-day half-life by default) × supersession penalty. Hits below `min_evidence` never masquerade as strong evidence, and clients may skip a weak block entirely.

## Cognitive layer: SERA v2.1 emergence engine (Phase 4)

`Entities/COGNITION.md` (hand-editable in Obsidian) is the cognitive source of truth, maintained as three managed sections: **Axioms / Lenses / Open Tensions**.

- **Fast brain (wake time, 0 LLM calls)**: assembles note sections, diary entries, explore-log records, lenses/axioms and active pursuit drafts into a sparse signed graph; seeds from query lexemes + `transfer_hooks` matching + short-term session trace + 4-step signed PPR (winner-take-all lateral inhibition) + `Beta(2+S,1+F)` reliability weighting. Hook matching has a 6-character negation-prefix guard (`还没想好定稿` does not fire) and light colloquial particle tolerance for 2–4 CJK cues (`拍板` ↔ `拍个板`, `定下来` ↔ `定了下来`), with negation mapped back to the original span so `没拍个板` is still blocked.
- **Slow brain (nightly sleep crucible, LLM proposes only)**: `build_crucible_context` zero-token builds `<cognitive_crucible>` — open tensions, prediction-error δ pairs, situational-contrast split candidates, Koestler bisociations `B(A,B)`, a fixed quota of work-domain mechanism facts in `<mechanism_candidates>` (so facts like "orthogonal combination emergence", "check the real effective path first", "idempotency/state-machine boundaries" aren't crowded out by diary contrasts), and validated-lens connected-core candidates. The model may only emit `lens_upsert` / `lens_split` / `tension_capture` / `axiom_crystallize`; the engine validates and projects them.
- **Anti-hallucination / anti-self-doping firewall**: `SOUL.md` is protected by a SHA-256 read-only lock; `validated` requires at least two human anchors (self-generated or hypothesis lenses never promote); retracted facts cascade `needs_recheck`; Oja self-limited Hebbian weights decay 0.96 nightly and prune weak edges; hypotheses without two human anchors expire.
- **Axiom connected-core detection**: clusters only over `validated` lenses with `human_anchors >= 2`; coupling combines literal motif overlap, `_LATENT_STRUCTURAL_MOTIFS` structural-motif overlap, CJK bigram soft similarity over motifs+title+body, and shared human-anchor coupling, then subtracts lateral inhibition — so synonymous-but-differently-worded LLM motifs no longer yield an empty core.
- **Pursuit draft relevance gate**: `PURSUIT_WHISPER` fires only when the current query shares a structural motif / motif phrase / strongly matched section motif with the pursuit, or when an adjacent anaphoric follow-up continues a pursuit that genuinely matched last turn; irrelevant pursuit nodes take no part in `max_seed` normalization (so they can't suppress a stance) and can't diffuse into this turn's recall.
- **Work firewall**: `focused_work` turns physically block daily/creative lenses, diaries, pursuit drafts and cross-domain diffusion; hard budgets unchanged: `stance_block <= 220` chars (max 2 lenses), `pursuit_block <= 100` chars (max 1).

## Three safety boundaries

1. **Exclusion at scan time (main memory)**: `30_Diary` (never in the main chunks index; the separate per-entry diary table is only reachable through `focus_guard`-gated episodic recall and `diary_read` / `diary_search`), `90_Archive`, `50_Inbox/new` (legacy guard) and `BOX.md` are hard-excluded while scanning; the safe section is never indexed or reviewed.
2. **Auth**: `tokens.json` stores hashes only; `Bearer` maps to a `client_id`, then to `domain` / `can_casual` from `memory.yaml`.
3. **Audit**: every call records `client / tool / scope / allowed / digest` under the runtime `audit/` directory.

## Repository layout

```
agentbrain/            kernel and services
├── config.py          broker.yaml + memory.yaml loading and path resolution
├── parse.py           frontmatter contract, wikilinks, typed relations
├── segment.py         CJK overlapping bigrams / lowercase ASCII tokens
├── index.py           SQLite FTS5 incremental index, fact-key convergence, never-index lists
├── retrieve.py        evidence scoring, 1-hop expansion, budget trimming
├── render.py          boot / delta / prefetch rendering
├── server.py          BrokerService + stdlib HTTP service
├── mcp_server.py      MCP stdio server
├── acl.py             Bearer → client_id → domain
├── diary.py           public/private diaries (gate, flat|year_month layout, same-day and cross-day dedupe)
├── box.py             BOX.md exchange box (inbox ticks, outbox appends, safe untouched)
├── handoff.py         handoff.json read/write
├── agy_rules.py       renders ~/.gemini/GEMINI.md
├── atomic.py          atomic writes + cross-process locks (retry on Windows file locks)
├── proactive.py       review scheduler (events / chunks / windows / leases)
├── proactive_clock.py local clock and timezone helpers
├── proactive_adapters.py  Hermes / agy IDE / CLI event adapters
├── proactive_hermes.py    Hermes runtime discovery and safe bridge calls
├── proactive_worker.py    segmenting, model routing, prompt assembly (`<box>` / `<my_state>`)
├── proactive_apply.py     constrained-op validation and atomic projection (entity whitelist, summary protection)
├── section_audit.py       nightly section audit (coarse filter → model adjudication → apply)
├── cognition.py           SERA cognitive graph, wake-time sparse recall overlay, sleep crucible and op projection (incl. axiom-core detection, anti-hallucination firewall)
├── pursuits.py            controlled micro-contrast pursuit drafts (EIG ranking, dual drafts, `PURSUIT_WHISPER` source)
├── impulse.py             autonomous-outreach impulse pool + silent curation + motivation scoring and feedback loop
├── impulse_ferment.py     impulse fermentation / long-horizon threads
├── explorer.py            source explorer (70/30 pursuit / serendipity quota and daily caps)
├── rhythm.py              dynamic rhythm profile (suggested quiet window)
├── focus_guard.py         episodic-memory gate (work vs. personal cues, diary decision)
├── media.py               40_Media multimodal collections (transcode, isolated index, quotas)
├── prompt_lib.py          dynamic persona / prompt loading (zero hardcoded persona fields)
├── lifelog.py             LifeLog sentence-level diff and diary-containment dedupe
├── archive.py             section archive and cold archive
├── links.py               wikilink audit, rename cascade and managed-section upsert
├── conflicts.py       deterministic conflict resolution for two-machine sync
├── proactive_runner.py    durable single-writer background loop
├── integrations/      shipped bridge scripts (hermes_review_bridge.py)
├── serve.py           serve / mcp-stdio subcommands
└── cli.py             command line entry point

tests/                 unit and isolation regression tests
docs/                  architecture spec (architecture.json) and rendered output
examples/              sample configs
integrations/          host-side integrations (hermes memory provider, diary-note desktop plugin)
scripts/               Windows scheduled-task helpers
```

Vault conventions (`<vault_root>/profiles/<profile>/`):

```
memory.yaml            memory domain policy (incl. diary.layout: flat | year_month)
persona.yaml           persona fields (agent_name / self_pronoun / user label / cognition filename & entity whitelist)
00_Identity/           USER.md profile, RULES.md cross-client protocol
10_Working/            HOT.md hot memory (hard cap), EXPLORE_LOG.md wander notes, Activities/ pursuit drafts, .state/handoff.json handoff slots
20_LongTerm/           Projects / Decisions / Facts (hub pages) / Entities (STATE.md, BOX.md, COGNITION.md cognitive source of truth) / MOC
30_Diary/              Public and Private ledgers (not in the main index; episodic recall uses the separate diary_entries index gated by focus_guard; year_month layout: 2026/11/2026-11-29.md)
40_Media/              curated multimodal memory cards (YYYY/MM/, isolated index, outside main retrieval)
```

## Tests

```bash
pip install -e ".[dev]"
pytest -q                                                                 # 496 passed, 9 skipped
AGENTBRAIN_PLUGIN_PATH=integrations/hermes/agentbrain/__init__.py pytest -q  # also runs plugin tests
```

Skipped tests need a live Hermes host. Isolation and safety regressions cover: diary writes stay out of main search / the boot block, `reindex` doesn't grow when diaries are added; `BOX.md` stays unindexed, the safe section stays byte-identical, `entity` page creation is rejected; plus the SERA cognitive layer's `SOUL.md` read-only lock, human-anchor anti-hallucination firewall, 3000-node `<5 ms` latency with hard budget caps, work firewall, hook negation guard & colloquial-particle normalization, pursuit topic-relevance gate, and axiom connected-core detection.

## Proactive review (off by default)

With `proactive.enabled: true` in `memory.yaml`, the broker runs reviews in the background — **every 5 human turns** and **nightly at 22:30 local** — and projects constrained operations into long-term memory and diaries:

- **Reuses the Hermes framework route**: through the shipped isolated bridge ([`agentbrain/integrations/hermes_review_bridge.py`](agentbrain/integrations/hermes_review_bridge.py)) it discovers the managed Hermes Python (`installs/*/facts.json`) and calls `agent.auxiliary_client.call_llm(task="background_review", ...)` with `HERMES_DISABLE_LAZY_INSTALLS=1`, no tools, structured JSON — reusing the framework's auth and model routing. `model_backend: "openai_compatible"` remains available.
- **Multiple capture sources**: the Hermes `agentbrain` plugin's durable outbox, optional incremental scanning of agy IDE `transcript.jsonl` (baseline at EOF by default), and `review-cli-event`.
- **Constrained projection**: `longterm_upsert` / `project_update` / `hot_update` / `handoff_upsert` / `diary_append` / `box_send` / `box_receive`, plus SERA cognitive compile ops `lens_upsert` / `lens_split` / `tension_capture` / `axiom_crystallize`. `entity` creation is refused (whitelisted directory such as `STATE.md` / `BOX.md` / `COGNITION.md`), `state` writes only target `Entities/STATE.md`'s five slots. `SOUL.md` / `USER.md` / `RULES.md` and configs are off-limits; concurrent edits are caught by `expected_hash`.
- **State page and exchange box**: `Entities/STATE.md` is the agent's own life state (five slots), `Entities/BOX.md` is the exchange box — each review injects unread inbox items as `<box>` and the three descriptive slots as `<my_state>`; the whole file is unindexed, and the safe section is never read or reviewed.
- **Prompts are external Markdown**: everything tunable lives in [`agentbrain/prompt_assets/`](agentbrain/prompt_assets/), read by mtime — no restart needed:

  | File | Purpose |
  | --- | --- |
  | `review_system.md` | Main review prompt (shared by incremental and nightly) |
  | `review_nightly_addendum.md` | Nightly requirements (public + private entries mandatory) |
  | `review_nightly_segment.md` | Per-segment requirements when the night is split (digest only) |
  | `review_nightly_work.md` / `review_nightly_diary.md` / `review_nightly_idle.md` | Split work/diary channels and the quiet-day diary |
  | `review_repair.md` | One-shot "fix the format" retry after validation failure |
  | `review_retry_compact.md` | Retry instruction when model output is truncated |
  | `section_audit.md` | Nightly section audit (merge synonymous sections) |
  | `agy_tool_rules.md` | Memory-tool rules written into agy's `GEMINI.md` (run `agentbrain sync-agy` after edits) |

## Known limitations

- Windows first: file locking uses `msvcrt`, scripts are scheduled tasks. POSIX branches exist but are untested.
- Single user, single vault: with both machines writing, deterministic resolution is a safety net, not magic — `HOT.md` / `handoff.json` can still be "all content present, semantics fighting". Private diaries and the `BOX.md` safe section sync to the second device in plaintext.
- `integrations/hermes/agentbrain/` depends only on the HTTP contract, never imports the broker package; if the contract changes, both sides must change. Locally the profile's plugins directory is a junction to the repo copy.
- Real Hermes framework model bridging, 5-turn reviews and nightly reviews are running in production here; review and cognitive-compile *quality* is still being tuned.
- Small-sample self-judged A/B tests of the cognitive layer (SERA) are a sanity check only, not an emergence acceptance; `PURSUIT_WHISPER` / `INTERNAL_STANCE` value still needs long-run human feedback calibration.

## Sync between machines (two autonomous brokers)

`scripts/memory-sync.ps1` runs every 10 minutes: `commit → fetch → pull --rebase → resolve-conflicts → reindex → push`.
`scripts/setup-memory-sync-task.ps1` registers `AgentBrainMemorySync` with a logon trigger and start-when-available.

- Both machines run a full broker (own index, own 5-turn reviews), so this is **multi-writer**: conflicts are resolved deterministically in `conflicts.py` (diary union, handoff by `task_key` newest, HOT paragraph union, same-number notes keep the remote, undecidable cases are backed up under `90_Archive/_conflicts/`), no model calls.
- Machine-specific settings go into `memory.local.yaml` (e.g. the laptop sets `proactive.nightly_enabled: false`); `memory.yaml` in the vault is shared.
- Save the scripts as UTF-8 **with BOM** — PowerShell 5.1 reads BOM-less files as ANSI and Chinese comments break syntax.
- Create tasks with `schtasks.exe`, not `Register-ScheduledTask` (non-admin accounts get `Access Denied 0x80070005`).
- Wrap the action with `wscript.exe` + `memory-sync-hidden.vbs`: `powershell.exe -WindowStyle Hidden` still flashes a console window every 10 minutes.

## License

MIT
