# AgentBrain · mem-broker

> English: [README.en.md](README.en.md) · 中文说明即本页

跨端共享的本地记忆中枢：**Markdown 是唯一真源，SQLite FTS5 是可随时重建的索引，人格与热记忆按端预算注入。**

Hermes、Codex、Antigravity 这类 CLI/agent 各自只有自己那份会话记忆——换个端就断片，同一件事还可能留下两份互相矛盾的结论。mem-broker 把长期记忆放进一个 Obsidian vault（人可读、可手改、能用 git 版本化），由一个本机 broker 统一负责解析、增量索引、检索与原子写入。客户端只问一句"这次对话相关的是哪几条"，拿到的是按预算裁剪过的片段，而不是整个知识库。

![AgentBrain 架构图](docs/architecture.png)

> 交互版（可搜索、聚焦节点、导出）：[`docs/architecture.html`](docs/architecture.html)。图由 [`docs/architecture.json`](docs/architecture.json) 生成。

## 它到底能做什么

一句话：**给一群 AI 客户端造一个共同的、可读可改的记忆**——不是把聊天记录塞进向量库，而是把值得留下的东西写成 Markdown 笔记，谁问都能查到，你也能直接打开改。

| 能力 | 具体是什么 | 在哪看 |
|---|---|---|
| **跨端同一份记忆** | Hermes、Codex、Antigravity CLI 读同一份 vault。换端不断片，同一件事不会留下两份互相矛盾的结论。 | `GET /v1/boot`、`/v1/search` |
| **自动整理，不用手记** | 每 **5 轮真人对话** 增量复盘一次，每晚 **22:30** 再补一次夜间复盘：把事实、决定、坑、进展写成笔记，写成日记，顺手更新状态页。模型可拒绝（没有可记的就空跑）。 | `proactive.py` / `proactive_worker.py` |
| **公私两本日记，可按年/月归档** | 公账写协作与日常（60–220 字），私账写情绪与漫游念头（40–180 字），每天至少各一条；目录可开 `2026/11/2026-11-29.md`；日记**永不进检索**，只能经受门控的 `diary_read` 取。 | `30_Diary/`、`POST /v1/diary` |
| **状态页：一个 agent 的"生活"** | `Entities/STATE.md` 五节——现在、这几天、我的空间、想添的东西、攒着的念头，由复盘维护；写作要求是"只改变化的那一两句，别推倒重写"。 | `Entities/STATE.md` |
| **交换盒 BOX** | `Entities/BOX.md` 三节：**收件**（用户放东西给 agent，收到打勾并写"放在哪了"）、**发件**（agent 留给用户的字条/念头/屋里物件的描写）、**保险柜**（agent 只写给自己，进索引与复盘都排除）。收件/发件用 Obsidian 勾选框标已读，每条带日期。 | `Entities/BOX.md` |
| **记忆不会越长越乱** | 事实收成少数几本"大类页"，写入靠 `section_key` 槽位就地替换；夜间小节体检用模型裁决同义小节并合并（旧的降级留痕，不硬删）；`entity` 页是白名单，复盘不许随便开新页。 | `proactive_apply.py`、`section_audit.py` |
| **中文检索可解释** | CJK 重叠二元组 + 标题/编号加权 + 触发键（笔记自己声明"听到什么话该想起我"），命中带证据分与弱证据标记；闲聊不会灌进一堆无关记忆。 | `retrieve.py`、`POST /v1/search` |
| **边界是机制，不是自觉** | 日记、归档、`BOX.md` 在**扫描阶段**就被排除——"能进检索"等于"能进上下文"，所以宁可不让它进；人格只放指针，不复制进 vault；每次调用有审计。 | `index.py`、`audit/` |
| **提示词可手改** | 复盘提示词是 `prompt_assets/*.md`，按 mtime 热读——改完下一轮就生效，不用重启。 | `agentbrain/prompt_assets/` |

### 一天是怎么过的（示例）

```text
07:30  用户在 Hermes 里问事 → prefetch 命中 3 条记忆（≤1200 字硬顶）
09:12  第 5 轮对话完成 → broker 建增量任务 → 模型输出 6 个操作：
        1 条写成工作页的「会话超时」小节、2 条日记（一公一私）、
        1 条更新状态页「现在」、1 条把 BOX 收件打勾（"放在窗台罐子旁"）
22:30  夜间复盘：读近 7 天日记 + 今日证据 → 补公私账、刷新状态页、
        做一次小节体检，把两个说法不同的同义小节合并成一条
```

## 和其他做法比

| 做法 | 它解决不了的 | AgentBrain 怎么处理 |
|---|---|---|
| 向量库 / RAG | 记不住"为什么这么定"；改一条要重算 embedding；中文二字词召回不稳；无法审计"为什么想起这条" | Markdown 是真源，检索是可解释的 FTS5；每条结论带来源与可手改的正文 |
| 客户端自带记忆 | 换端就断片，容量有硬顶，多端各存一份互相矛盾 | 一份 vault + 一个 broker，所有端读同一份；注入按端预算裁剪 |
| 全自动 agent 写记忆 | 越写越乱、近义重复、旧结论不退役、模型自述不可信 | 受限操作 + `section_key` 槽位 + 小节体检 + 冲突哈希 + 审计；写入失败会明说 |
| 同步盘共享笔记 | 两端同时写会丢条目、生成冲突副本 | 双端自治 + 确定性冲突裁决（日记 union、handoff 按 task_key 取新、兜不住的整份备份） |

## 核心设计

| 决定 | 理由 |
|---|---|
| 真源与索引分离 | Vault 里只有 Markdown。索引库、版本戳、审计、锁、日志全在运行时目录（`AGENTBRAIN_HOME`，否则 Windows 的 `%LOCALAPPDATA%/agentbrain`，否则 POSIX 的 `${XDG_DATA_HOME:-~/.local/share}/agentbrain`），随时可删可重建，不进 vault、不进 git。 |
| broker 是唯一中枢 | 各端不直接读写 vault 的索引结构，只走 HTTP / MCP。谁能读什么、注入多少预算，只在 broker 一处定义。 |
| 中文用重叠二元组 | 不依赖 jieba 和外部词典：任意连续二字词（"幂等""幂等设计"）都确定性成词，没有版本漂移与冷加载开销。 |
| 索引层排除，而不是接口层门控 | "能进检索"就等于"能进上下文"。日记、归档与 `BOX.md`（含私密「保险柜」段）在扫描阶段就被排除，不靠下游接口自觉。 |
| 按端预算渲染 | 同一份记忆渲成 `boot` / `delta` / `prefetch` 三种块，每段有硬顶字数，超了先裁剪再注入。 |
| 事实层收口成大类页 | `Facts/` 只留工作 / 日常 / 创意等少数几本，写入靠 `section_key` 在页内增删，细节下沉 ADR 与项目页——否则同一件事会在三个文件里各写一份。 |

## 架构走一遍

1. **接入层**：`server.py` 起标准库 HTTP 服务（默认 `127.0.0.1:18765`，只绑本地），`mcp_server.py` 起 MCP stdio 服务给 Codex / Antigravity 用；`agy_rules.py` 是第三条通道——把身份与热记忆渲染进 `~/.gemini/GEMINI.md`（路径可用 `broker.yaml` 的 `agy_rules_path` 覆盖，且只有 `role: primary` 才写），因为 agy 每次会话都会读这个文件。渲染的身份块含**自我陈述 + 特质 + 语气 + 外观**（不是只有特质清单），并把「运行于 X 框架」按端改写。该文件在服务启动时刷一次，之后**任一写操作（`memory_write` / `handoff_upsert` / `diary_append`）改变 revision 就立即重渲染**（文件级 diff，变了才写），所以 agy 下次开会话拿到的是最新热记忆，而不是上个阶段的快照。
2. **鉴权**：`tokens.json` 只存 token 的 sha256，`Bearer` → `client_id` → `memory.yaml` 里的 `domain` 与 `can_casual`。私账读取额外受 `diary.gate` 约束。
3. **服务层** `BrokerService`：`boot` / `delta` / `search` / `read` / `write` / `handoff` / `diary` 七个动作，写入走"原子替换 + 重新索引"。
4. **内核**：`parse.py` 解析 frontmatter 与 `[[wikilink]]`（含类型化关系），`segment.py` 做 CJK 重叠二元组，`index.py` 维护 FTS5 增量索引与事实键收敛，`retrieve.py` 做证据打分 + 1 跳图谱扩散 + 预算裁剪，`render.py` 负责三段渲染。

## 快速开始

前提：Python ≥ 3.11，一份 Markdown 目录（Obsidian vault 最佳）。

```bash
git clone https://github.com/ghoststarz/agentbrain.git
cd agentbrain
python -m venv .venv
.venv/Scripts/activate          # POSIX: source .venv/bin/activate
pip install -e ".[dev]"
```

两份配置，都在 vault 之外：

```bash
# 1) 机器配置：vault 根 + 可选人格指针；运行时目录可省略（走跨平台默认值）
RUNTIME_ROOT="${AGENTBRAIN_HOME:-${LOCALAPPDATA:-${XDG_DATA_HOME:-$HOME/.local/share}}/agentbrain}"
mkdir -p "$RUNTIME_ROOT"
cp examples/broker.yaml.example "$RUNTIME_ROOT/broker.yaml"
#    然后只改 vault_root —— 不需要写 index_dir / state_dir 这类绝对路径
# 2) 记忆域策略：ACL、注入预算、检索参数
cp examples/memory.yaml.example "<vault_root>/profiles/<profile>/memory.yaml"
```

然后：

```bash
python -m agentbrain init       # 建运行时目录 + 索引库
python -m agentbrain reindex    # 扫描 vault，增量建索引
python -m agentbrain search "中文检索 二元组"
python -m agentbrain status     # 笔记数、revision、索引年龄
python -m agentbrain doctor     # 环境检查 + SOUL 漂移诊断
```

起服务：

```bash
python -m agentbrain serve --host 127.0.0.1 --port 18765   # HTTP
python -m agentbrain mcp-stdio --client-id codex           # MCP over stdio
python -m agentbrain sync-agy                              # 重渲染 ~/.gemini/GEMINI.md
```

配置路径可用环境变量覆盖：`AGENTBRAIN_HOME`（运行时目录根）、`AGENTBRAIN_BROKER_CONFIG`（broker.yaml）、`AGENTBRAIN_TOKENS_PATH`（tokens.json）、`AGENTBRAIN_CLIENT_ID` / `AGENTBRAIN_TOKEN`（stdio 进程身份）。

## HTTP API

除 `/healthz` 外都要求 `Authorization: Bearer <token>`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 存活探针，返回当前 revision（不鉴权） |
| GET | `/v1/status` | 索引计数、revision、索引年龄 |
| POST | `/v1/boot` | 启动块：人格摘要 + 协议 + 热记忆，按 `inject.<client>.boot_chars` 裁剪 |
| POST | `/v1/delta` | 自某个 revision 以来的增量块 |
| POST | `/v1/search` | FTS5 + 1 跳图谱扩散检索；按会话返回一次性后台评审完成回执 `review_receipts` |
| POST | `/v1/read` | 读整篇笔记或指定标题块 |
| POST | `/v1/write` | 原子写入笔记并重新索引 |
| POST | `/v1/handoff` | 读/写结构化接力卡 |
| POST | `/v1/diary` | 公账/私账日记追加与读取（目录按 `diary.layout` 展开为 `<ledger>/<年>/<月>/<日期>.md`） |
| POST | `/v1/note` | 记忆工具用的整篇读取（白名单只放 `20_LongTerm/` 与 `10_Working/`） |
| POST | `/v1/review/status` · `/v1/review/tick` · `/v1/review/cli-event` | 主动整理的状态、手动 tick、CLI 参考事件投递 |
| POST | `/v1/review/events` · `/v1/review/receipts/ack` · `/v1/notices/ack` | 事件入库、评审回执与同步冲突回执确认 |

## MCP 工具

`memory_boot`、`memory_delta`、`memory_search`、`memory_read`、`memory_write`、`memory_status`、`handoff_read`、`handoff_upsert`、`diary_append`、`diary_read`。

## 当作第三方 agent 的记忆后端

它不绑定 Hermes，也不要求客户端用同一套人格。**任何能发 HTTP 或说 MCP 的东西**都可以把它当自己的长期记忆：

| 你的东西 | 接法 | 你要写的代码 |
|---|---|---|
| 自研 agent / 脚本 | `POST /v1/boot` 拿启动块（人格摘要+协议+热记忆，按预算裁剪）→ 每轮 `POST /v1/search` 拿召回 → 结束时 `POST /v1/write` 或 `POST /v1/diary` 回写 | 一个 HTTP 客户端，几十行 |
| 支持 MCP 的客户端（Claude Desktop、Cursor、Cherry Studio…） | `python -m agentbrain mcp-stdio` 当 MCP server，暴露 10 个记忆工具 | 配置里加一行 |
| IDE 插件 / VSCode 扩展 | 同 HTTP；`/v1/read` 读指定标题块，`/v1/write` 原子写 | 直接用 |
| 桌面宠物 / QQ·微信 bot / 语音助手 | 每轮 `search` + 需要时 `write`；日记与私有状态可以走 `diary` 接口并开门控 | 同上 |
| LangChain / LlamaIndex / 自己的 RAG | 把 `POST /v1/search` 包成 retriever：输入 query，输出带 `path` 与 `score` 的文档片段 | 一个 adapter 类 |

几条设计上已经替你定好的事：

- **一个 vault 可以服务多个 agent**：`profiles/<id>/` 是**记忆域**，不是框架 profile；同一个域可以用 `clients` 表挂多个客户端（配额、域与 `can_casual` 在 `memory.yaml` 里配）。
- **人格可选**：`identity.mode: pointer` 时不复制任何人格，只读宿主 `SOUL.md`；第三方客户端完全可以不带人格，只取事实与日记。
- **写入有两种语义**：自由客户端用 `/v1/write`（原子写 + 立即重索引，可选 `upsert` 按 `mirror_hash`/`previous_content` 原地更新）；自动化管线才用受限操作（`longterm_upsert` 等）走校验层。
- **读的重活都替你做完了**：中文分词、标题加权、1 跳图扩散、按端预算裁剪、弱证据标记——客户端只要会用返回的片段。

## 宿主接入：Hermes MemoryProvider

MCP 是"agent 主动来查"的通道，Hermes 需要的是"每轮自动送过去"。这两种语义不一样，所以仓库里另带一份 Hermes 插件：[`integrations/hermes/agentbrain/`](integrations/hermes/agentbrain/)——单文件、无第三方依赖的 `MemoryProvider` 实现：

- `prefetch` 在每次用户输入前打 `POST /v1/search`，命中注入成 `[MEMORY_PREFETCH]` 块（1200 字硬顶，revision 变了多带一行 delta）；仅当后台记忆整理任务完成时，在下一轮注入一次性 `[PREVIOUS_REVIEW_RESULT]` 完成回执并立即 ack，其余轮次保持静默；
- `system_prompt_block` 给出静态协议，这是每轮都在上下文里的那一层；
- `on_pre_compress` 在上下文压缩前把当前任务 upsert 成 `handoff` 槽位，压缩后不丢线；
- `get_tool_schemas` 返回空——不往会话里塞额外工具面；
- 每个钩子 fail-open，broker 没起时静默降级，对话不受影响。

装法、token 来源、排查看该目录的 README。

另外还有一个纯 UI 的桌面插件 [`integrations/hermes/diary-note/`](integrations/hermes/diary-note/)：日记写完后在会话里渲染一行 `📔 公账已记 16:11 · …`，用的是桌面端的 `transcript.directives` 贡献区（和核心 `::preview` 同一套机制），所以没有后端、不发请求、不轮询——一个单文件、100 行。内置那条金色「自我改进回顾」行属于核心的 `review.summary` 事件，插件无法写入，这里用 directive 在消息内复刻同样的观感。

## 检索是怎么排序的

召回分三段，按价从高到低：

- **第 0 段 常驻**：人格摘要 + 跨端仲裁协议 + `HOT.md` 热记忆，每轮必带，固定预算。
- **第 1 段 触发**：笔记 frontmatter 自带的 `keys` / `keys2` 命中即注入——精确、可解释、不吃 FTS。
- **第 2 段 检索**：FTS5 + CJK 二元组 + 标题加权兜底，命中带 `weak_evidence` 标记。

打分组成：token IDF 稀有度 × 标题/键权重 × 时效衰减（半衰期默认 30 天）× 作废惩罚（`superseded_penalty`），低于 `min_evidence` 的命中不会伪装成强证据，客户端可以选择整段不注入。

## 三条安全边界

1. **索引层排除**：`30_Diary`（只写不读的账本，唯一读取路径是受 gate 控制的 `diary_read`）、`90_Archive` 与 `50_Inbox/new`（已下线功能的遗留安全护栏）在扫描阶段硬排除。
2. **鉴权**：`tokens.json` 只存哈希，映射到 `client_id` 后按 `memory.yaml` 的 `domain` / `can_casual` 判权。
3. **审计**：每次调用记 `client / tool / scope / allowed / digest`，落在运行时的 `audit/` 目录下。

## 仓库结构

```
agentbrain/            内核与服务
├── config.py          broker.yaml + memory.yaml 加载与路径解析
├── parse.py           frontmatter 契约、Wikilink 与类型化关系提取
├── segment.py         CJK 重叠二元组 / ASCII 小写分词
├── index.py           SQLite FTS5 增量索引、事实键收敛、永不索引目录
├── retrieve.py        证据打分、1 跳图谱扩散、预算裁剪
├── render.py          boot / delta / prefetch 三段渲染
├── server.py          BrokerService + 标准库 HTTP 服务
├── mcp_server.py      MCP stdio 服务
├── acl.py             Bearer → client_id → domain
├── diary.py           公/私账日记（gate 门控、flat / year_month 布局、同日与跨天去重）
├── box.py             BOX.md 交换盒（收件打勾、发件追加、保险柜不参与）
├── handoff.py         接力卡（handoff.json）读写
├── agy_rules.py       渲染 ~/.gemini/GEMINI.md
├── atomic.py          原子写 + 跨进程文件锁（Windows 占用时退避重试）
├── proactive.py       主动整理调度核心（事件/分块/窗口/租约）
├── proactive_clock.py 本地时钟与时区换算
├── proactive_adapters.py  Hermes / agy IDE / CLI 事件适配器
├── proactive_hermes.py    Hermes 运行时发现与安全桥接调用
├── proactive_worker.py    后台评审分段、模型路由与提示词组装（含 `<box>` / `<my_state>` 注入）
├── proactive_apply.py     受限操作校验与原子投影写入（含 entity 白名单、summary 保护）
├── section_audit.py       夜间小节体检（粗筛 → 模型裁决 → 应用）
├── conflicts.py       双机同步的确定性冲突裁决
├── proactive_runner.py    单写者耐久租约后台循环
├── integrations/      随包发布的桥接脚本（hermes_review_bridge.py）
├── serve.py           serve / mcp-stdio 子命令
└── cli.py             命令行入口

tests/                 单元与隔离性回归测试
docs/                  架构图规格（architecture.json）与渲染产物
examples/              配置样例
integrations/          宿主侧接入（hermes/agentbrain 记忆 provider；hermes/diary-note 桌面插件）
scripts/               Windows 计划任务自愈脚本
```

vault 侧约定（`<vault_root>/profiles/<profile>/`）：

```
memory.yaml            记忆域策略（含 diary.layout: flat | year_month）
00_Identity/           USER.md 用户画像、RULES.md 跨端仲裁协议
10_Working/            HOT.md 热记忆（硬顶字数）、.state/handoff.json 接力卡
20_LongTerm/           Projects / Decisions / Facts（大类页） / Entities（STATE.md 状态页、BOX.md 交换盒） / MOC
30_Diary/              Public 公账、Private 私账（不进索引；year_month 布局为 2026/11/2026-11-29.md）
```

## 测试

```bash
pip install -e ".[dev]"
pytest -q                                                                 # 242 passed, 9 skipped（插件测试默认跳过）
AGENTBRAIN_PLUGIN_PATH=integrations/hermes/agentbrain/__init__.py pytest -q  # 插件侧用例一并跑
```

跳过的是 Hermes 插件侧需要宿主环境的用例。其中一组是隔离性回归：日记写入后检索 0 命中、启动块不含日记、`reindex` 后笔记数不因日记增长；另有 `BOX.md` 不进索引、保险柜段逐字不变、`entity` 页拒绝新建等护栏。

## 主动记忆整理（Proactive Review，默认关闭）

在 `memory.yaml` 中显式开启 `proactive.enabled: true` 后，broker 可在后台按**每 5 轮人类对话增量触发**与**本地 22:30 夜间窗口**整理对话证据并受限投影到长期记忆与日记：

- **默认复用 Hermes 框架路由**：通过随包发布的隔离桥接脚本（[`agentbrain/integrations/hermes_review_bridge.py`](agentbrain/integrations/hermes_review_bridge.py)）发现 Hermes 受管 Python（`installs/*/facts.json`），以 `HERMES_DISABLE_LAZY_INSTALLS=1`、无工具、纯结构化 JSON 模式调用 `agent.auxiliary_client.call_llm(task="background_review", ...)`，复用 `auxiliary.background_review` 或主 profile 模型与框架鉴权，无需额外配置端点或密钥（也保留可选 `model_backend: "openai_compatible"` 向后兼容）。
- **多源基线采集**：支持 Hermes `agentbrain` 插件持久化 outbox、可选 `agy` IDE `transcript.jsonl` 增量扫描（首次默认从 EOF 建立基线，不追溯历史），以及 `review-cli-event`。
- **受限安全投影**：允许 `longterm_upsert` / `project_update` / `hot_update` / `handoff_upsert` / `diary_append` / `box_send` / `box_receive`；其中 `entity` 页默认关闭（`Entities/` 是白名单，只有 `Lily.md` 与 `STATE.md`，校验层直接拒绝新建），`state` 只写 `Entities/STATE.md` 的五个槽位（现在 / 这几天 / 空间 / 想添 / 念头）。禁止修改 `SOUL.md` / `USER.md` / `RULES.md` 与配置文件，并发冲突由 `expected_hash` 拦截，详情见 [`docs/proactive-stage2-handoff.md`](docs/proactive-stage2-handoff.md)。
- **状态页与交换盒**：`Entities/STATE.md` 是 Lily 自己的生活状态（复盘五节），`Entities/BOX.md` 是与用户交换小东西的盒子（收件 / 发件 / 保险柜）——每次复盘把未读收件做成 `<box>` 注入、把三节生活描写做成 `<my_state>` 注入；整篇不进索引，保险柜既不进检索也不进复盘。
- **提示词外置为 Markdown**：所有可调提示词放在 [`agentbrain/prompt_assets/`](agentbrain/prompt_assets/)，代码按 mtime 热读取——改完**不必重启** broker，下一次复盘就生效：

  | 文件 | 作用 |
  | --- | --- |
  | `review_system.md` | 复盘主提示词（5 轮增量与 22:30 夜间**共用**） |
  | `review_nightly_addendum.md` | 夜间整轮追加要求（必须公账+私账） |
| `review_nightly_segment.md` | 夜间多分段时的分段要求（只出 digest，不写日记） |
| `review_nightly_work.md` / `review_nightly_diary.md` / `review_nightly_idle.md` | 证据过长时的工作/日记分路提示，以及空窗口日记提示 |
| `review_repair.md` | 批量校验失败后的一次「只修格式」重试指令 |
| `review_retry_compact.md` | 模型输出被截断时的重试指令 |
| `section_audit.md` | 夜间小节体检（同一件事的两个小节合并） |
  | `agy_tool_rules.md` | 写进 agy `GEMINI.md` 的记忆工具规则（改后执行 `agentbrain sync-agy`） |

## 已知边界

- Windows 优先：文件锁走 `msvcrt`，脚本是计划任务；POSIX 分支有实现但未实测。
- 单人单 vault：两端都在写时靠确定性裁决兜底，`HOT.md` / `handoff.json` 仍可能「内容都在但语义打架」。私账与 `BOX.md` 保险柜段会以明文同步到第二台设备。
- `integrations/hermes/agentbrain/` 只依赖 HTTP 契约，不 import broker 的包；契约变了必须两边一起改，这是唯一的耦合点。本机是通过目录联接（junction）把 profile 的 plugins 目录指到这里的，删掉仓库那份插件就会一起消失。
- 已完成真实 Hermes 框架模型桥接调用，并在本机启用采集、5 轮与夜间复盘；复盘写入的真实质量仍在持续调。

## 跨机同步（双端自治）

`scripts/memory-sync.ps1` 每 10 分钟跑一轮：`commit → fetch → pull --rebase → 冲突裁决（resolve-conflicts）→ reindex → push`。
`scripts/setup-memory-sync-task.ps1` 注册计划任务 `AgentBrainMemorySync`，带登录触发与「错过补跑」。

- 两端各跑完整 broker（各自索引、各自跑 5 轮复盘），所以是**双写者**：冲突由 `conflicts.py` 的确定性规则裁决（日记 union、handoff 按 task_key 取新、HOT 段落并集、同号笔记远端优先、兜不住的整份备份到 `90_Archive/_conflicts/`），不调用模型。
- 机器差异走 `memory.local.yaml`（例如笔记本 `proactive.nightly_enabled: false`），vault 里的 `memory.yaml` 两端共享。
- 推送被拒说明另一台先推了：rebase 后重试，最长拖到下一轮（10 分钟）。
- 脚本必须存成 UTF-8 **with BOM**：Windows PowerShell 5.1 按 ANSI 读无 BOM 文件，中文注释会把语法拆坏。
- 建任务用 `schtasks.exe`，别用 `Register-ScheduledTask`（非管理员账户会 `Access Denied 0x80070005`）。
- 任务动作要经 `wscript.exe` 跑 `memory-sync-hidden.vbs`：直接起 `powershell.exe` 时 `-WindowStyle Hidden` 拦不住控制台窗口，会每 10 分钟闪一次黑框。

## License

MIT
