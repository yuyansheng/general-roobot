# 通用人格机器人 — Windows 实现方案与防偏移规范

本文档是通用人格机器人全套架构文档（底座 `general-personality-bot-arch.md`、工具体系 `general-personality-bot-tools-arch.md`、qq来源SDK `general-personality-bot-qq-sdk-arch.md`、桌宠SDK `general-personality-bot-desktop-pet-sdk-arch.md`）的工程落地实现规范。目标宿主环境为 **Windows 10/11（i5-12600KF / RTX 4070 Ti Super 16GB VRAM / 32GB RAM / 4TB SSD）**。

执行本方案的 AI 或工程师必须逐字遵守本文档的全部结构、契约、选型与约束，不得做任何架构级自由发挥、删减或降级。

---

## 第1章 AI 实现铁律与 Windows 工程总约束

### 1.1 防偏移铁律（最高优先级，违反任意一条视为实现失败）

#### 1.1.1 进程与通信边界铁律

规则：

- **铁律 1（严禁跨进程模块直接 import）**：数据流转中心、数据存储模块、文件模块、表情包库模块、日志模块、机器人核心模块、qq来源SDK、桌宠SDK 各自是独立的操作系统进程。**严禁**在一个进程的代码中 import 另一个业务模块的内部类或函数直接调用；跨进程唯一合法交互方式是通过数据流转中心收发信包（本地小模型服务的 HTTP 推理调用除外）。
- **铁律 2（严禁篡改信包外壳与内置协议）**：所有跨进程信包外壳必须严格包含五字段（`type`、`from_module`、`to_module`、`payload`、`timestamp`）。内置协议（消息协议 `proto.message`、动作协议 `proto.action`、主工程控制协议 `proto.hub`、留痕推送协议 `proto.trace`）的协议标识与字段结构严禁增删改名。
- **铁律 3（严禁篡改对外动作名与入参出参）**：四份架构文档中定义的所有对外动作名称、入参字段名、出参字段名必须原样实现，严禁按个人习惯改名、合并或省略。

#### 1.1.2 模块职责与私有数据铁律

规则：

- **铁律 4（私有数据严禁走数据存储模块）**：机器人的记忆条目、记忆边、关系、态度、画像文件、长会话状态、人格设定文件、演化日志、人格历史版本快照、反思日记、工具白名单、自建工具注册表、费用记录，全部属于机器人核心模块的**私有数据**，由机器人核心模块在自己的私有目录内持久化自管，**严禁**存入数据存储模块。
- **铁律 5（记忆与数据存储严禁调大模型）**：从对话或日记抽取记忆条目、判断关系与态度变更、画像归并拆分，全部由机器人组装层调用大模型完成后，再调用记忆模块写入接口入库。记忆模块和数据存储模块内部**严禁**包含任何大模型调用代码。
- **铁律 6（渠道 SDK 严禁越界）**：qq来源SDK与桌宠SDK **严禁**调用大模型、**严禁**读写记忆、**严禁**读写人格设定文件、**严禁**自己写数据库留痕、**严禁**做白名单过滤。

#### 1.1.3 绝对灵活性铁律（架构明确不做、严禁擅自添加的机制）

规则：

- **铁律 7（严禁添加工具级场景白名单）**：外部工具运行时发现后全量注入给大模型，**严禁**在组装层或协议层按当前渠道过滤工具（例如严禁在 qq 群聊场景下隐藏桌宠嘀咕工具，必须允许人格收到群消息后通过桌宠向主人嘀咕吐槽）。
- **铁律 8（严禁在组装层写死出口账号路由）**：发送动作的机器人账号参数由大模型自主决定传入（大模型可通过数据存储查询人格绑定的账号），组装层**严禁**强制覆盖或限制大模型只能往原入站账号回复。
- **铁律 9（严禁对群扇出消息留痕做合并去重）**：群消息按绑定人格扇出多条信包后，每条信包代表不同接收人格的独立处理流，数据存储模块按每条信包独立留痕，**严禁**合并成单条记录。
- **铁律 10（严禁实现聊天框管理命令）**：**严禁**在对话消息处理中解析以叹号或斜杠开头的管理命令（如踢人、改设定、删记忆、改白名单），防止对话层被命令注入污染。

#### 1.1.4 严禁假实现与静默降级铁律

规则：

- **铁律 11（零 TODO / 零 Mock / 零空壳）**：业务代码中**严禁**出现未实现的占位符、空函数体、假返回或写死固定返回值的桩代码。
- **铁律 12（Windows 沙盒严禁静默降级）**：自建工具沙盒必须使用 Windows Job Object 实施内核级内存、CPU 时间、子进程数与进程树连坐终止限制。若 Job Object 绑定失败，必须直接抛异常拒绝执行代码，**严禁**捕获异常后裸跑子进程。
- **铁律 13（文件编码与路径硬约束）**：Windows 下所有文件读写、子进程标准输入输出管道必须显式指定 UTF-8 编码，**严禁**依赖系统默认编码（GBK）。所有入库路径统一归一化为正斜杠相对路径，文件操作前必须解析真实绝对路径并校验处于允许根目录内。

---

### 1.2 目标硬件与 Windows 软件技术栈选型

目标机器配置为 i5-12600KF / RTX 4070 Ti Super (16GB VRAM) / 32GB RAM / 4TB SSD，具备充裕的本地 CUDA 算力与磁盘空间。全套技术栈固定如下，实现时不得替换核心库：

```python
tech_stack = {
    # 基础运行时
    "os": "Windows 10/11 x64",
    "python": "Python 3.11.x (64-bit 官方安装包，支持 sqlite3.enable_load_extension)",
    "cuda": "CUDA 12.1+ & cuDNN 8.9+",

    # 跨进程信包网络 & HTTP 服务
    "ipc_transport": "websockets >= 12.0 (本地环回 127.0.0.1 WebSocket 长连接)",
    "http_framework": "FastAPI >= 0.110.0 + uvicorn >= 0.29.0 + httpx >= 0.27.0",
    "validation": "pydantic >= 2.7.0",

    # 数据库与检索（数据存储模块 + 记忆模块）
    "sqlite": "内置 sqlite3 (开启 WAL 模式) + aiosqlite >= 0.20.0",
    "vector_index": "sqlite-vec >= 0.1.1 (Windows 预编译 wheel，1024维 float32 向量 KNN)",
    "bm25_index": "SQLite 内置 FTS5 + jieba == 0.42.1 (写入与查询前中文分词空格拼接，避开 PyPI 0.20 Python2 sdist)",
    "math": "numpy >= 1.26.0 (用于 MMR 多样性重排矩阵计算与艾宾浩斯衰减计算)",

    # 本地小模型服务（常驻 RTX 4070 Ti Super 显存，总计约 8.8GB VRAM）
    "embedding_model": "BAAI/bge-m3 (sentence-transformers >= 3.0.0, FP16 CUDA, 1024维, ~1.2GB VRAM)",
    "asr_model": "faster-whisper >= 1.0.2 (large-v3-turbo, CUDA float16, ~1.8GB VRAM) 或 SenseVoiceSmall",
    "vision_model": "Qwen2.5-VL-7B-Instruct-AWQ (通过本地 Ollama 或 vLLM 暴露 OpenAI 兼容接口, ~5.8GB VRAM)",

    # Windows 沙盒与进程/文件锁控制
    "windows_api": "pywin32 >= 306 (win32job, win32process, win32api, win32con — 强制用于沙盒 Job Object)",
    "locks": "filelock >= 3.14.0 (跨进程文件锁)",
    "web_extract": "readability-lxml >= 0.8.1 + beautifulsoup4 >= 4.12.0 + lxml >= 5.2.0",
}
```

规则：

- **SQLite 并发模式**：所有 SQLite 数据库连接创建后必须立即执行开启预写日志（WAL）、设置同步级别为 NORMAL、开启外键约束、设置忙等待超时（5000毫秒），并加载 `sqlite-vec` 扩展。
- **本地小模型常驻**：语义向量模型、语音转写模型、识图视觉模型统一由独立的本地小模型服务进程加载至 RTX 4070 Ti Super 显存，对本机暴露统一 HTTP 接口（监听 `127.0.0.1:18791`）。数据存储模块、记忆模块、机器人组装层通过本地 HTTP 调用该服务。

---

### 1.3 全工程目录结构蓝图（锁死路径）

工程根目录固定结构如下。除自建工具在运行时动态生成的代码文件外，实现者必须严格按此目录结构组织代码文件：

```python
project_tree = {
    "config/": {
        "system.yaml": "全局端口、路径、大模型单价表、重试策略、本地小模型服务地址配置",
        "personas/": "各人格初始种子配置与账号身份配置（含主人绑定关系，只读冻结）",
        "qq_sdk.yaml": "qq来源SDK配置：OneBot实例列表、账号绑人格、群绑人格、高危动作开关、前置过滤",
        "desktop_pet.yaml": "桌宠SDK配置：可见人格列表、皮资产路径、情绪节流间隔、观察采集频率",
    },
    "common/": {                          # 唯一允许被所有进程共享 import 的纯数据结构与协议包
        "packet.py": "信包五元组 Pydantic 模型、序列化/反序列化、内置协议标识常量",
        "hub_client.py": "通用模块端 WebSocket 客户端（自动注册、心跳协程、发信包、收信包回调、请求-响应等待）",
        "embedding_client.py": "调用本地小模型服务计算 1024 维语义向量的客户端封装",
        "logging_helper.py": "构造日志信包推给数据流转中心的辅助函数",
        "path_utils.py": "Windows 路径归一化、UTF-8 读写封装、安全路径前缀校验",
    },
    "hub/": {                             # 进程1：数据流转中心
        "main.py": "进程入口",
        "server.py": "WebSocket 服务端、在线模块注册表、心跳超时摘除、路由转发、留痕副本推 data、日志推 log",
    },
    "modules/": {
        "data_store/": {                  # 进程2：数据存储模块 (module_id = 'data')
            "main.py": "进程入口",
            "schema.py": "SQLite + sqlite-vec 建表语句（留痕表、消息表、消息向量虚拟表、动作表、用户/群/成员/同一人表）",
            "repository.py": "表增删改查与向量 KNN 检索实现",
            "handlers.py": "对外动作分发与留痕信包消费入库",
        },
        "file_store/": {                  # 进程3：文件模块 (module_id = 'file')
            "main.py": "进程入口",
            "storage.py": "SHA256 哈希去重存储、引用计数、目录沙盒校验、附件存入/拉取与读写改列删实现",
            "handlers.py": "对外动作分发（file.store、file.fetch、file.read、file.write、file.edit、file.list、file.delete）",
        },
        "emoji_store/": {                 # 进程4：表情包库模块 (module_id = 'emoji')
            "main.py": "进程入口",
            "storage.py": "SQLite + sqlite-vec 按人格隔离存储表情包描述与向量、文件模块句柄引用管理",
            "handlers.py": "对外动作分发（emoji.add、emoji.list 分页、emoji.search、emoji.get、emoji.delete）",
        },
        "log_store/": {                   # 进程5：日志模块 (module_id = 'log')
            "main.py": "进程入口",
            "writer.py": "按日期与级别滚动写入本地日志文件 + SQLite 索引查询",
            "handlers.py": "日志信包接收落盘与 log.write、log.add_tag、log.query 动作实现",
        },
    },
    "services/local_models/": {           # 进程6：本地小模型服务 (HTTP 127.0.0.1:18791)
        "main.py": "FastAPI 入口",
        "embedding_engine.py": "BAAI/bge-m3 CUDA 推理封装",
        "asr_engine.py": "faster-whisper / SenseVoice CUDA 推理封装",
        "vision_engine.py": "Qwen2.5-VL 本地推理封装（概览模式 + 追问模式）",
    },
    "bot_core/": {                        # 进程7：机器人核心模块 (module_id = 'bot')
        "main.py": "进程入口与后台定时任务调度（反思定时器、睡眠状态机、长会话降级）",
        "memory/": {
            "schema.py": "记忆私有库建表（facts、vec_facts、fts_facts、edges、relations、attitudes）",
            "ebbinghaus.py": "艾宾浩斯懒计算权重公式与命中强化逻辑",
            "recall.py": "四路径召回（向量+jieba FTS5 BM25+最近+边联想）+ MMR 多样性重排 + 参数表",
            "profile_manager.py": "画像 Markdown 文件读写、超过字数阈值调组装层归并拆分",
            "service.py": "memory.query、memory.context、memory.write、profile.* 内部组件接口",
        },
        "session/": {
            "manager.py": "长会话四态机、私人/公开单向隔离规则、上下文追加与超限压缩总结",
        },
        "persona/": {
            "files.py": "人格四文件（身份/风格/价值观/兴趣）读写、core 段冻结解析、异步读写锁、历史版本快照与回滚",
            "evolution.py": "定期深度反思重模式、三道校验（core/字数/漂移阈值）、演化日志、日记四步闭环",
            "spontaneous.py": "自发想法轻模式（定时/事件/空闲触发）、情绪状态维护与节流推送、暂存想法缓冲",
            "sleep_machine.py": "睡眠状态机（清醒/犯困/睡眠）与延迟回复控制",
            "identity.py": "身份识别（主人判定）与同一人认知触发",
        },
        "whitelist/": {
            "manager.py": "per-user-per-persona 内置工具白名单持久化与过滤",
        },
        "cost/": {
            "tracker.py": "Token 费用计算、持久化记录与统计查询",
        },
        "tools/": {
            "registry.py": "四类工具（外部运行时发现、原生工具、内部组件动作、人格自建工具）汇总与注入构建",
            "validators.py": "原生工具运行时校验层（NetValidator 防 SSRF/DNS 重绑定、PathValidator 防越权与符号链接逃逸）",
            "native_tools.py": "recognize_image、transcribe_audio、web_search、fetch_url 实现",
            "selfbuilt/": {
                "ast_scanner.py": "Python AST 静态黑名单扫描器",
                "sandbox_win.py": "Windows Job Object 受限子进程沙盒执行器",
                "runner_bootstrap.py": "子进程内部启动外壳（hook open/socket，限制工作目录与网络域名白名单）",
                "manager.py": "create_tool 代码生成+审查+注册持久化、exec_code 临时执行与清理、list_my_tools、retire_tool 与过期注销",
            },
        },
        "assembler/": {
            "context_builder.py": "五路并行拉取、语音自动转写回写、观察事件背景缓冲区、来源标注格式化、系统提示词拼装",
            "llm_client.py": "大模型统一调用适配、指数退避重试与降级、费用自动记账",
            "loop.py": "主循环（步数上限、死循环检测、多工具并发分发、跨渠道动作自由路由、错误三分类回喂、强制收尾、轮后记忆与画像异步沉淀）",
        },
    },
    "sdks/": {
        "qq_sdk/": {                      # 进程8：qq来源SDK (module_id = 'qq_sdk')
            "main.py": "进程入口",
            "onebot_manager.py": "多账号 OneBot v11 反向 WebSocket 连接管理",
            "inbound.py": "前置过滤、消息段映射、私聊账号路由、群消息按绑定人格扇出信包",
            "outbound.py": "发消息类动作（say/send_media/send_emoji/send_file）与多句发送节奏队列",
            "social_actions.py": "好友/群/消息/互动/信息查询 13 个社交动作与高低危开关控制",
        },
        "desktop_pet_sdk/": {             # 进程9：桌宠SDK (module_id = 'desktop_pet')
            "main.py": "进程入口（基于 dsh-pet 改造）",
            "skin_ui.py": "桌宠动画渲染、对话输入框、desktop_whisper 嘀咕气泡、多人格皮资产切换、情绪消费",
            "observer.py": "屏幕观察采集（gaze/posture/idle/screen_scene）、public/private 敏感度分级与双路分发",
        },
    },
    "runtime_data/": {                    # 运行时数据目录（按进程严格物理隔离）
        "data_store/": "数据存储模块 SQLite 数据库文件",
        "file_store/": "文件模块 SHA256 内容存储池与元数据表",
        "emoji_store/": "表情包库模块 SQLite + sqlite-vec 数据库文件",
        "log_store/": "日志文件与日志索引库",
        "bot_private/": "机器人核心私有数据（每个 persona 独立子目录：记忆库、画像、人格四文件、历史版本、日记、自建工具代码与工作目录、白名单、会话、费用）",
    },
        "scripts/launcher.py": "Windows 主控守护脚本（按序拉起所有进程、绑定主控 Job Object、健康检查、优雅停机）",
    "tests/": "M1 ~ M6 自动化门禁验收测试套件",
}
```

---

### 1.4 跨目录 Import 白名单规则（静态检查门禁）

为防止执行的 AI 破坏进程隔离，自动化验收脚本会扫描全部 Python 文件的 AST `Import` / `ImportFrom` 节点，强制执行以下规则：

| 所在目录 | 允许 import 的工程内模块 | 严禁 import 的工程内模块 |
|---|---|---|
| `common/` | 仅 `common.*` | `hub`、`modules`、`bot_core`、`sdks`、`services` |
| `hub/` | `common.*`、`hub.*` | `modules`、`bot_core`、`sdks`、`services` |
| `modules/data_store/` | `common.*`、`modules.data_store.*` | 其他所有目录 |
| `modules/file_store/` | `common.*`、`modules.file_store.*` | 其他所有目录 |
| `modules/emoji_store/` | `common.*`、`modules.emoji_store.*` | 其他所有目录 |
| `modules/log_store/` | `common.*`、`modules.log_store.*` | 其他所有目录 |
| `services/local_models/` | `services.local_models.*` | 其他所有目录 |
| `bot_core/` | `common.*`、`bot_core.*` | `hub`、`modules`、`sdks`、`services` |
| `sdks/qq_sdk/` | `common.*`、`sdks.qq_sdk.*` | 其他所有目录 |
| `sdks/desktop_pet_sdk/` | `common.*`、`sdks.desktop_pet_sdk.*` | 其他所有目录 |

---

## 第2章 信包协议与数据流转中心实现

本章对应底座第 1 章（底座协议）与第 2 章（数据流转主工程），落地为 `common/packet.py`、`common/hub_client.py`、`hub/server.py`、`hub/main.py` 四个文件。

### 2.1 信包结构与协议编号体系（`common/packet.py`）

系统内所有跨进程通信统一封装为信包。信包外壳只含五个路由字段，业务标识（单次调用配对标识、消息标识等）全部在负载内。

```python
# 固定协议编号常量（主工程启动即加载，不可禁用、不可卸载）
PROTOCOL_MESSAGE = "proto.message"           # 内置协议：消息流转
PROTOCOL_ACTION = "proto.action"             # 内置协议：动作请求与回喂
PROTOCOL_HUB_CONTROL = "proto.hub"           # 主工程控制协议：注册/注销/心跳/查模块清单/不可达反馈/留痕订阅
PROTOCOL_TRACE_PUSH = "proto.trace"          # 主工程向数据存储模块推送留痕副本

# 信包外壳（严格五字段，对应底座 1.1.1）
packet_schema = {
    "type": "str",             # 协议编号：固定编号 或 动态编号（"{module_name}.{sub_id}"）
    "from_module": "str",      # 发送方模块名（全局唯一，如 "qq.adapter"、"bot"、"data"）
    "to_module": "str | None", # 接收方模块名（空字符串或 None 表示广播给所有在线模块）
    "payload": "dict",         # 负载内容（对数据流转中心透明，不解析）
    "timestamp": "float",      # Unix 时间戳（秒，浮点数）
}
```

#### 2.1.1 内置消息协议负载（`type = "proto.message"`）

```python
message_payload_schema = {
    "platform": "str",         # 来源平台："qq" / "desktop" / ...
    "scene": "str",            # 场景："group" / "private" / "observation" / ...
    "session_id": "str",       # 平台原始会话标识（群聊=群号，私聊=用户号，桌宠=桌皮标识）
    "message_id": "str",       # 消息标识（平台提供或 UUID 生成）
    "sender": {
        "platform": "str",
        "ref": "str",          # 平台内账号/标识
        "name": "str",         # 显示名
        "kind": "str",         # "user" / "persona" / "event_source"
    },
    "receiver": {
        "platform": "str",
        "ref": "str",          # 目标人格标识或目标用户号
        "name": "str",
        "kind": "str",         # "user" / "persona"
    },
    "segments": [              # 段落数组，保留文字与附件交错顺序
        # 文本段: {"type": "text", "content": "..."}
        # 文件段: {"type": "file", "file_ref": {"category": "image|audio|video|document", "handle": "...", "name": "..."}}
        # 链接段: {"type": "link", "url": "https://..."}
        # 提及段: {"type": "mention", "user": {"platform": "...", "ref": "..."}, "display_name": "..."}
        # 引用段: {"type": "quote", "quote_ref": "被引用消息留痕标识"}
    ],
    "raw": "dict",             # 平台原始事件字典（OneBot 原始 JSON 等）
}
```

#### 2.1.2 内置动作协议负载（`type = "proto.action"`）

```python
action_payload_schema = {
    "action_name": "str",      # 动作名称（如 "list_actions"、"say"、"data.query"、"file.read"）
    "call_id": "str",          # 调用方生成的 UUID，回喂时原样带回配对
    "kind": "str",             # "request"（请求） / "response"（回喂）
    "payload": "dict",         # request 时为入参字典；response 时为出参字典（含 status / error_kind / data）
}

# 错误回喂标准结构（当动作执行失败时，response 的 payload 格式，对应底座 5.1 错误三分类）
action_error_response = {
    "ok": False,
    "error_kind": "bad_payload | permission_denied | execution_failed", # 三分类，供大模型决策重试或放弃
    "error_message": "具体错误原因描述",
}

# 每个模块必须实现的标准发现动作：action_name = "list_actions"
list_actions_return_spec = {
    "ok": True,
    "actions": [
        {
            "action_name": "str",
            "description": "str",
            "params": "dict (JSON Schema 格式的入参定义)",
            "returns": "dict | None (JSON Schema 格式的出参定义，None 表示单向不回喂)",
            "permission": "str",
        }
    ]
}
```

#### 2.1.3 动态协议编号与持久化规则

规则：

- **动态编号格式**：模块自定义协议编号固定为 `"{module_name}.{sub_id}"`。
- **子编号分配表本地持久化**：需要注册动态协议的模块在本地私有目录下维护 `protocol_sub_ids.json`（键为协议语义名，值为分配的子编号），模块重启时先读该文件恢复原编号，严禁每次重启重新编号导致历史留痕无法解析。
- **格式握手与失效通知**：接收方首次收到未知动态协议编号时，向前缀对应的注册方模块发送格式查询信包并本地缓存；注册方下线或更新格式时，数据流转中心向握过手的接收方推送缓存失效通知。

---

### 2.2 数据流转中心服务端实现（`hub/server.py`）

数据流转中心是一个纯异步 WebSocket 服务端（基于 `websockets.serve`，默认监听 `127.0.0.1:18790`），只做模块注册管理、存活检测、信包路由转发与留痕推送，**绝不解析业务负载、绝不执行业务动作、绝不落盘存储业务数据**。

#### 2.2.1 内存状态表

```python
hub_state = {
    "modules": {
        "module_name": {
            "module_name": "str",
            "description": "str",
            "ws": "WebSocketServerProtocol",
            "status": "online | offline",
            "last_heartbeat": "float",       # 最近一次收到心跳或信包的时间戳
            "trace_subscriber": "bool",      # 是否订阅全量信包留痕（data 模块为 True）
            "registered_protocols": ["str"], # 该模块注册的动态协议编号列表
            "handshake_peers": ["str"],      # 曾向该模块握过动态协议手的接收方模块名列表
        }
    },
    "heartbeat_interval_sec": 5.0,           # 模块心跳发送间隔（可配）
    "heartbeat_timeout_sec": 15.0,           # 超时判定下线阈值（可配）
}
```

#### 2.2.2 对外控制接口与转运流程

规则：

- **模块注册（`op = "register"`）**：连接建立后首条信包必须为注册信包（携带 `module_name`、`description`、`trace_subscriber`）。若 `module_name` 当前处于 `online` 状态，立即拒绝注册并关闭连接（防重名冲突）；若不存在或处于 `offline` 状态，登记连接并置为 `online`。
- **主动注销（`op = "unregister"`）**：模块正常退出前发送注销信包，中心将其状态置为 `offline`，并向 `handshake_peers` 中的模块广播协议失效通知。
- **心跳检测协程**：中心后台每 2 秒扫描一次 `modules` 表，若当前时间减去 `last_heartbeat` 超过 `heartbeat_timeout_sec`，判定该模块异常下线，关闭其 WebSocket 连接、置为 `offline`、通知 `handshake_peers`。
- **查询在线模块清单（`op = "list_modules"`）与代理查询动作清单（`op = "list_actions"`）**：`list_modules` 返回所有 `status == "online"` 的模块名与描述列表；中心收到 `hub.list_actions(module=...)` 代理查询时，必须启动独立后台协程（`asyncio.create_task`）转发 `list_actions` 请求并等待回喂，严禁在当前 WebSocket 接收循环内同步 `await`（防止请求方查询自身或并发收包时阻塞连接导致自锁）。
- **路由转发与不可达反馈**：
  1. 收到模块发来的信包后，更新发送方 `last_heartbeat`。
  2. **环路检测（`hop_count`）**：中心对经过路由的信包维护跳数计数（每经过中心一跳 `+1`，若 `+1` 后 `hop_count > 8`，即入站 `hop_count >= 8`，立即丢弃该信包并记告警日志，防止死循环风暴；模块端校验业务负载前剥离路由元数据）。
  3. **推留痕副本**：若在线模块中存在 `trace_subscriber == True` 的模块（即 `data` 模块），且当前信包本身不是 `PROTOCOL_TRACE_PUSH` 或 `PROTOCOL_HUB_CONTROL` 心跳包，立即将原始信包完整包装进 `PROTOCOL_TRACE_PUSH` 异步推给 `data` 模块（不阻塞主转发）。
  4. **广播路由**：若 `to_module` 为空，遍历所有 `status == "online"` 且非发送方自身的模块逐个发送。
  5. **单播路由**：若 `to_module` 非空，查找目标模块。若目标模块不存在、处于 `offline`、或 `ws.send()` 抛出连接异常，将目标标记为 `offline`，并立即向 `from_module` 回发一条 `PROTOCOL_HUB_CONTROL`（`op = "unreachable"`，带原信包信息与 `call_id`）反馈信包，使调用方立即获知目标不可达而不必死等超时。

```mermaid
flowchart TB
    A[模块发信包到 Hub] --> B[更新发送方 last_heartbeat]
    B --> C{非心跳/非留痕包?}
    C -->|是| D[异步推 PROTOCOL_TRACE_PUSH 副本给 data 模块]
    C -->|否| E{to_module 是否为空?}
    D --> E
    E -->|为空: 广播| F[并发推给所有其他 online 模块]
    E -->|非空: 单播| G{目标模块 online 且发送成功?}
    G -->|是| H[投递完成]
    G -->|否| I[标记目标 offline + 回发 unreachable 反馈信包给 from_module]
```

---

### 2.3 通用模块客户端 SDK 实现（`common/hub_client.py`）

所有独立进程模块（`data`、`file`、`log`、`bot`、`qq.adapter`、`desktop.pet`）统一使用 `HubClient` 连接数据流转中心，避免每个模块重复编写 WebSocket 重连、心跳与 `call_id` 异步配对逻辑。

```python
class HubClient:
    def __init__(
        self,
        module_name: str,
        description: str,
        hub_url: str = "ws://127.0.0.1:18790",
        trace_subscriber: bool = False,
    ):
        ...
```

规则：

- **生命周期管理**：
  - `start()`：建立 WebSocket 连接 → 发送 `register` 信包 → 启动后台收包循环协程与定时 `heartbeat` 协程（每 5 秒发一次心跳） → 自动注册内置动作 `"list_actions"` 的处理器。断线时按指数退避（1s、2s、4s）自动重连并重新注册。
  - `stop()`：发送 `unregister` 注销信包 → 取消后台协程 → 关闭 WebSocket 连接。
- **动作注册装饰器（`register_action`）**：
  - 模块内部通过 `client.register_action(action_name, description, params_schema, returns_schema, permission)(handler_func)` 登记自己支持的动作。
  - 当收到 `action_name == "list_actions"` 的请求信包时，`HubClient` 自动汇总已登记的动作契约清单并回喂，无需业务代码手动拼装。
- **异步请求-回喂配对（`call_action`）**：
  - `await client.call_action(to_module, action_name, payload, timeout=30.0)`：自动生成 `call_id = uuid4().hex`，在内存字典 `_pending_calls[call_id]` 中创建 `asyncio.Future`，发送 `kind="request"` 的动作信包。
  - 若目标动作契约声明无出参（单向动作，如 `desktop_whisper`），发出信包即返回。
  - 若有出参，等待对应 `call_id` 的 `kind="response"` 信包或中心的 `unreachable` 反馈信包唤醒 `Future`。超时未收到则抛出超时错误并清理 `_pending_calls[call_id]`。
- **发消息与收消息回调**：
  - `await client.send_message(to_module, message_payload)`：发送 `PROTOCOL_MESSAGE` 信包。
  - `client.on_message(callback)` / `client.on_trace(callback)`：注册收到消息信包或留痕副本信包时的异步回调函数。

---

## 第3章 公共底层模块与本地小模型服务实现

本章对应底座第 3 章（数据存储层、文件模块、表情包库、日志模块）及本地 CUDA 小模型服务，落地为 `services/local_models/`、`modules/data_store/`、`modules/file_store/`、`modules/emoji_store/`、`modules/log_store/` 五个独立进程目录。

### 3.1 本地小模型推理服务（`services/local_models/`）

独立 FastAPI 进程（监听 `127.0.0.1:18791`），在进程启动时将三个模型一次性加载到 RTX 4070 Ti Super（16GB VRAM）显存中常驻，对外提供无状态的本地 HTTP 接口。

```python
local_model_endpoints = {
    "POST /v1/embeddings": {
        "request": {"texts": ["str"]},
        "response": {"embeddings": [["float (1024维 L2 归一化向量)"]]},
    },
    "POST /v1/asr/transcribe": {
        "request": {"audio_path": "str (本地音频文件绝对路径)"},
        "response": {"text": "str"},
    },
    "POST /v1/vision/understand": {
        "request": {
            "image_path": "str (本地图片文件绝对路径)",
            "ask": "str | None (None 为结构化概览模式，非空为追问模式)",
        },
        "response": "dict (概览模式返回 {description, ocr, scene, objects}，追问模式返回 {answer})",
    },
    "GET /health": {
        "response": {"status": "ok", "vram_allocated_mb": "float"},
    },
}
```

规则：

- **语义向量（`embedding_engine.py`）**：使用 `sentence-transformers` 加载 `BAAI/bge-m3`（`device="cuda"`, `torch_dtype=torch.float16`），推理时开启 `normalize_embeddings=True`，输出固定 1024 维 `float32` 数组。
- **语音转写（`asr_engine.py`）**：使用 `faster-whisper` 加载 `large-v3-turbo`（`device="cuda"`, `compute_type="float16"`），开启 `vad_filter=True` 过滤静音段，拼接所有段落文本返回。
- **视觉理解（`vision_engine.py`）**：调用本机 `Qwen2.5-VL-7B-Instruct-AWQ` 服务。当 `ask` 为空时，固定注入 JSON Schema 约束提示词，强制模型输出含 `description`、`ocr`、`scene`、`objects` 四字段的 JSON 并解析返回；当 `ask` 非空时，直接将 `ask` 作为问题传入并返回 `{"answer": ...}`。
- **并发互斥保护**：GPU 推理通过进程内 `asyncio.Semaphore(2)` 限制并发度，防止突发大量图片/音频同时推理撑爆显存。

---

### 3.2 数据存储模块（`modules/data_store/`，`module_id = "data"`）

数据存储模块连接数据流转中心时设置 `trace_subscriber = True`，接收中心推送的全部信包留痕副本并拆表入库（留痕表、消息表、动作表、用户/群/成员/同一人边表），同时向外提供**动态协议数据集的建表（`data.define_dataset`）、存数据（`data.store`）与通用查询（`data.query`）**能力。

#### 3.2.1 SQLite + sqlite-vec 数据库表结构（`schema.py`）

数据库文件位于 `runtime_data/data_store/data.db`。初始化时必须开启 `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000;` 并调用 `db.enable_load_extension(True)` 加载 `sqlite_vec`。

```sql
-- 1. 原始信包留痕总表（对应底座 3.1.1，所有经过中心的信包一视同仁永不删）
CREATE TABLE IF NOT EXISTS records (
    record_id TEXT PRIMARY KEY,
    timestamp REAL NOT NULL,
    ptype TEXT NOT NULL,            -- 'message' | 'action' | 'action_response' | 动态协议编号
    from_module TEXT NOT NULL,
    to_module TEXT,
    packet_json TEXT NOT NULL       -- 原始信包完整 JSON
);
CREATE INDEX IF NOT EXISTS idx_records_ts ON records(timestamp);
CREATE INDEX IF NOT EXISTS idx_records_type ON records(ptype, timestamp);
CREATE INDEX IF NOT EXISTS idx_records_modules ON records(from_module, to_module, timestamp);

-- 2. 消息详细字段表（对应底座 3.1.2，从 proto.message 负载提取）
CREATE TABLE IF NOT EXISTS messages (
    record_id TEXT PRIMARY KEY REFERENCES records(record_id),
    timestamp REAL NOT NULL,
    platform TEXT NOT NULL,
    session TEXT NOT NULL,
    sender_platform TEXT NOT NULL,
    sender_ref TEXT NOT NULL,
    sender_name TEXT NOT NULL,
    sender_kind TEXT NOT NULL,
    receiver_platform TEXT NOT NULL,
    receiver_ref TEXT NOT NULL,
    receiver_name TEXT NOT NULL,
    receiver_kind TEXT NOT NULL,
    plain_text TEXT NOT NULL        -- 提取自文本段与语音转写回写，供生成语义向量
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(platform, session, timestamp);
CREATE INDEX IF NOT EXISTS idx_messages_sender ON messages(sender_platform, sender_ref, timestamp);
CREATE INDEX IF NOT EXISTS idx_messages_receiver ON messages(receiver_platform, receiver_ref, timestamp);

-- 3. 消息语义向量虚拟表（sqlite-vec 1024维 float32）
CREATE VIRTUAL TABLE IF NOT EXISTS vec_messages USING vec0(
    record_id TEXT PRIMARY KEY,
    embedding float[1024]
);

-- 4. 动作详细字段表（对应底座 3.1.3，请求和回喂各建一条，按 call_id 配对）
CREATE TABLE IF NOT EXISTS actions (
    record_id TEXT PRIMARY KEY REFERENCES records(record_id),
    timestamp REAL NOT NULL,
    action_name TEXT NOT NULL,
    call_id TEXT NOT NULL,
    kind TEXT NOT NULL,             -- 'request' | 'response'
    caller TEXT NOT NULL,
    callee TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_actions_call_id ON actions(call_id);
CREATE INDEX IF NOT EXISTS idx_actions_name_ts ON actions(action_name, timestamp);
CREATE INDEX IF NOT EXISTS idx_actions_caller_callee ON actions(caller, callee, timestamp);

-- 5. 用户表（对应底座 3.1.4，含普通用户与人格账号）
CREATE TABLE IF NOT EXISTS users (
    platform TEXT NOT NULL,
    ref TEXT NOT NULL,
    name TEXT NOT NULL,
    is_persona INTEGER NOT NULL DEFAULT 0,
    raw_json TEXT NOT NULL DEFAULT '{}',
    first_seen_ts REAL NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (platform, ref)
);

-- 6. 群/会话表（对应底座 3.1.4）
CREATE TABLE IF NOT EXISTS groups (
    platform TEXT NOT NULL,
    ref TEXT NOT NULL,
    name TEXT NOT NULL,
    is_group INTEGER NOT NULL DEFAULT 1,
    raw_json TEXT NOT NULL DEFAULT '{}',
    ts REAL NOT NULL,
    PRIMARY KEY (platform, ref)
);

-- 7. 群成员归属表（对应底座 3.1.4）
CREATE TABLE IF NOT EXISTS memberships (
    platform TEXT NOT NULL,
    group_ref TEXT NOT NULL,
    user_ref TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',
    card TEXT NOT NULL DEFAULT '',
    joined_at REAL,
    raw_json TEXT NOT NULL DEFAULT '{}',
    ts REAL NOT NULL,
    PRIMARY KEY (platform, group_ref, user_ref)
);

-- 8. 同一人关联边表（对应底座 3.1.4，只增不改，当前状态 = link 边 - unlink 边动态算）
CREATE TABLE IF NOT EXISTS same_person_edges (
    edge_id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_a_platform TEXT NOT NULL,
    account_a_ref TEXT NOT NULL,
    account_b_platform TEXT NOT NULL,
    account_b_ref TEXT NOT NULL,
    kind TEXT NOT NULL,             -- 'link' | 'unlink'
    reason TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_same_person_a ON same_person_edges(account_a_platform, account_a_ref, ts);
CREATE INDEX IF NOT EXISTS idx_same_person_b ON same_person_edges(account_b_platform, account_b_ref, ts);

-- 9. 动态协议数据集注册元数据表（对应底座 3.1.5，记录外部模块动态创建的表结构）
CREATE TABLE IF NOT EXISTS _dataset_schemas (
    dataset TEXT PRIMARY KEY,       -- 物理表名固定为 "ds_{dataset}"
    owner_module TEXT NOT NULL,     -- 创建该表的模块名
    fields_json TEXT NOT NULL,      -- 字段定义与向量配置 JSON（如 {"fields": [...], "vector_field": "..."}）
    indexes_json TEXT NOT NULL,     -- 索引字段列表 JSON
    has_vector INTEGER NOT NULL DEFAULT 0,
    created_ts REAL NOT NULL
);
```

#### 3.2.2 留痕入库与拆表规则（`handlers.py`）

规则：

- **全量留痕**：收到 `PROTOCOL_TRACE_PUSH` 信包后，生成 `record_id = uuid4().hex`，先把被包裹的原始信包完整写入 `records` 表（`ptype` 对消息填 `"message"`、对动作请求填 `"action"`、对动作回喂填 `"action_response"`、对动态协议填其协议编号 `packet["type"]`）。
- **消息拆表与异步向量化**：
  1. 若原始信包 `type == "proto.message"`，解析 `payload`，写入 `messages` 表（群扇出的多条消息各自拥有独立的 `record_id` 和不同的 `receiver_ref`，严禁合并去重）。
  2. 从消息流自动提取骨架维护 `users`、`groups`、`memberships` 表（发送方或接收方 `kind` 为 `"user"` 或 `"persona"` 时自动入 `users` 表；`"event_source"` 不入 `users` 表）。
  3. 若 `plain_text` 非空，异步调用 `common/embedding_client.py` 获取 1024 维向量，以 `struct.pack("1024f", *vec)` 序列化后插入 `vec_messages` 虚拟表。
- **动作拆表**：若原始信包 `type == "proto.action"`，提取 `action_name`、`call_id`、`kind`、`from_module`（`caller`）、`to_module`（`callee`）插入 `actions` 表，通过 `record_id` 关联回 `records` 表取原始入参出参。

#### 3.2.3 动态协议建表与数据存储实现（`repository.py`，对应底座 3.1.5）

除了内置的消息和动作协议外，任何模块注册的动态协议（如桌宠的观察事件、情绪记录，或未来新增模块的自定义协议）都可通过数据存储模块提供的通用接口**动态建表、存数据和按条件查询**。

```python
# 1. data.define_dataset — 动态建表入参格式
define_dataset_params = {
    "dataset": "str",               # 数据集名（仅允许小写字母、数字、下划线，如 "desktop_observations"）
    "fields": [                     # 字段定义列表（系统自动附带 row_id, record_id, ts 三列，无需重复声明）
        {
            "name": "str",          # 列名（符合 ^[a-z][a-z0-9_]{0,63}$）
            "type": "TEXT | INTEGER | REAL | JSON",
            "primary_key": "bool (可选，默认 False)",
            "not_null": "bool (可选，默认 False)",
        }
    ],
    "indexes": [                    # 需要建立 B-Tree 索引的列名列表或复合列名列表
        ["kind", "ts"],
        ["sensitivity"],
    ],
    "vector_field": "str | None",   # 可选：若指定某 TEXT 字段名，自动同步创建 sqlite-vec 1024维向量虚拟表 "vec_ds_{dataset}"
}

# 2. data.store — 动态协议数据写入入参格式（严格对齐底座 3.1.5）
store_dataset_params = {
    "dataset": "str",               # 数据集名
    "record_id": "str | None",      # 可选：单行标识或关联留痕 record_id（缺省自动生成 UUID）
    "data": {                       # 写入的数据字典（或单批次字典列表）
        "kind": "gaze",
        "sensitivity": "public",
        "content": {"looking": True},
    },
}
# 出参：{"record_id": "str"}

# 3. data.query (type="dataset") — 动态协议数据集查询入参格式
query_dataset_params = {
    "type": "dataset",
    "dataset": "str",
    "filters": {                    # 字段过滤条件（支持精确相等，或 {"$gte": ..., "$lte": ..., "$in": [...]}）
        "kind": "gaze",
        "ts": {"$gte": 1730000000.0},
    },
    "semantic_query": "str | None", # 若建表时开启了 vector_field，支持传语义文本做 KNN 混合检索
    "order_by": "str (默认 'ts DESC')",
    "limit": "int (默认 50)",
    "offset": "int (默认 0)",
}
```

规则：

- **SQL 注入硬防御（标识符白名单正则）**：动态建表与查询拼接表名、列名时，**严禁**直接使用未校验的字符串；所有 `dataset` 名与字段 `name` 必须先通过正则 `^[a-z][a-z0-9_]{0,63}$` 严格校验，字段类型严格限定在 `{"TEXT", "INTEGER", "REAL", "JSON"}` 四种枚举内（`JSON` 底层映射为 SQLite `TEXT` 并在读写时自动 `json.dumps / json.loads`）。物理表名统一加前缀 `ds_{dataset}`，与系统内置表完全隔离。
- **幂等建表与结构演进（`data.define_dataset`）**：
  - 若 `ds_{dataset}` 表尚不存在，生成 `CREATE TABLE IF NOT EXISTS ds_{dataset} (_row_id INTEGER PRIMARY KEY AUTOINCREMENT, record_id TEXT, ts REAL NOT NULL, ...)` 及对应的 `CREATE INDEX IF NOT EXISTS` 语句执行，并将结构（`fields` 与 `vector_field` 封装进 `fields_json`）写入 `_dataset_schemas`。
  - 若表已存在且新传入的 `fields` 包含新增列，自动执行 `ALTER TABLE ds_{dataset} ADD COLUMN ...` 平滑扩列。
  - 若指定了 `vector_field`，同步创建 `CREATE VIRTUAL TABLE IF NOT EXISTS vec_ds_{dataset} USING vec0(embedding float[1024])`（适配 `sqlite-vec 0.1.9`，使用 `vec0` 隐式 `rowid` 对齐主表 `_row_id`，查询时 `ON d._row_id = v.rowid WHERE v.embedding MATCH ? AND k = ?`）。
- **数据写入（`data.store`）**：校验 `dataset` 已在 `_dataset_schemas` 注册后，使用参数化占位符（`?`）批量插入或 `INSERT OR REPLACE` 数据行；若该表配置了 `vector_field` 且写入行对应字段非空，异步调用本地小模型服务计算 1024 维向量并以 `_row_id` 作为 `rowid` 写入 `vec_ds_{dataset}`。
- **`sqlite-vec 0.1.9` KNN + JOIN 语法规范**：凡 `vec0` 虚拟表与主表 `JOIN` 的语义查询（含 `vec_messages`、`vec_ds_{dataset}`、`vec_emojis`、`vec_facts`），统一使用 `WHERE v.embedding MATCH ? AND k = ?` 约束返回数量（`sqlite-vec` 在 `JOIN` 场景下不接受外层 `LIMIT ?` 下推）。

#### 3.2.4 数据存储模块对外动作汇总（严格对齐底座 3.1.1 ~ 3.1.5）

```python
data_store_actions = [
    "data.query",                 # 统一查询入口，通过 params["type"] 分发：
                                  #   type="packet"  -> 查 records 留痕表（按时间范围、ptype、from_module、to_module）
                                  #   type="message" -> 查 messages + vec_messages（按时间范围、platform、user、session、message_id、semantic_query；支持 message_id 精确过滤供语音转写写回定位 record_id）
                                  #   type="action"  -> 查 actions（按时间范围、action_name、call_id、caller、callee）
                                  #   type="dataset" -> 查动态协议表 ds_{dataset}（按 filters、semantic_query、order_by、limit、offset）
    "data.define_dataset",        # 动态协议建表与索引定义（见 3.2.3）
    "data.store",                 # 动态协议数据集写入（见 3.2.3）
    "data.query_user",            # 查用户 / 群 / 成员 / 同一人同组账号列表（按 platform, ref, group_ref）
    "data.link_identity",         # 建同一人关联（往 same_person_edges 追加 kind='link' 边）
    "data.unlink_identity",       # 撤销同一人关联（往 same_person_edges 追加 kind='unlink' 边）
    "data.write_back_transcript", # 语音转写结果写回对应 record_id 的消息留痕并重算 plain_text 与向量
]
```

规则：

- **同一人动态图计算（`data.query_user`）**：由于 `same_person_edges` 只增不改，查询某账号 `(platform, ref)` 的同一人组时，按时间顺序重放涉及该连通分量的 `link` 与 `unlink` 边，得出当前有效的无向连通子图；取连通子图中 `users.first_seen_ts` 最小的账号作为组代表返回。

---

### 3.3 文件模块（`modules/file_store/`，`module_id = "file"`）

文件模块管理所有二进制附件与工作区文档，提供基于 SHA256 内容寻址的去重存储、引用计数保护与路径安全沙盒。

#### 3.3.1 存储结构与元数据表（`storage.py`）

物理目录：`runtime_data/file_store/blobs/`（按哈希前两位分桶，如 `blobs/a3/a3f9...`）与 `runtime_data/file_store/workspace/`（供读写改列删的相对路径沙盒根目录），数据库 `runtime_data/file_store/files.db`。

```sql
CREATE TABLE IF NOT EXISTS file_blobs (
    handle TEXT PRIMARY KEY,        -- 格式: "sha256:{hex}"
    sha256 TEXT UNIQUE NOT NULL,
    category TEXT NOT NULL,         -- 'image' | 'audio' | 'video' | 'document'
    original_name TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    blob_rel_path TEXT NOT NULL,    -- 相对 runtime_data/file_store 的正斜杠路径
    ref_count INTEGER NOT NULL DEFAULT 1,
    created_ts REAL NOT NULL
);

-- 工作区相对路径到 CAS 句柄的映射表（供 file.write / file.list / file.edit 维护路径级引用迁移）
CREATE TABLE IF NOT EXISTS workspace_files (
    rel_path TEXT PRIMARY KEY,      -- workspace 内标准化正斜杠相对路径
    handle TEXT NOT NULL REFERENCES file_blobs(handle),
    updated_ts REAL NOT NULL
);
```

#### 3.3.2 对外动作实现契约（严格对齐底座 3.2.1 & 3.2.2）

```python
file_store_actions = {
    # 1. 附件存入、拉取与元数据查询（底座 3.2.1）
    "file.store": {
        "params": {"content": "bytes | str(base64)", "type": "'image'|'audio'|'video'|'document'", "name": "str"},
        "returns": {"handle": "str"},  # 算 SHA256 去重存入 blobs，已存在则 ref_count + 1 并返回已有 handle
    },
    "file.fetch": {
        "params": {"url": "str? (外部链接，存文件时传)", "handle": "str? (已有句柄，取二进制时传)", "type": "'image'|'audio'|'video'|'document'?", "name": "str?"},
        "returns": {"handle": "str", "content": "str(base64)?", "type": "str?"},
    },
    "file.info": {
        "params": {"handle": "str"},
        "returns": {"handle": "str", "type": "str", "name": "str", "mime_type": "str", "size": "int", "local_path": "str"},
    },
    # 2. 文件读写改列删（底座 3.2.2）
    "file.read": {
        "params": {"handle": "str", "offset": "int? (可选起始偏移)", "length": "int? (可选读取长度)"},
        "returns": {"content": "str | bytes(base64)", "type": "str", "name": "str", "size": "int"},
    },
    "file.write": {
        "params": {"path": "str? (workspace内相对路径)", "content": "str | bytes", "handle": "str? (已有文件句柄，覆盖写时传)"},
        "returns": {"handle": "str"},  # CAS 内容不可变：覆盖写生成新内容句柄并迁移 workspace_files 引用（旧句柄扣减 ref_count）
    },
    "file.edit": {
        "params": {"handle": "str", "old_text": "str", "new_text": "str"},
        "returns": {"status": "str", "handle": "str"},  # 局部精确替换文本内容，生成新 CAS 句柄并迁移关联的 workspace_files 引用
    },
    "file.list": {
        "params": {"path": "str (workspace内相对目录路径)"},
        "returns": {"files": "list[dict]"},  # 返回目录下 [{handle, name, type, size, updated_ts}]
    },
    "file.delete": {
        "params": {"handle": "str"},
        "returns": {"status": "str"},  # 扣减 ref_count，当 ref_count <= 0 时物理删除文件与记录
    },
}
```

规则：

- **路径防逃逸**：所有涉及路径的动作必须先调 `common/path_utils.py` 的 `safe_resolve_path(root_dir, rel_path)`，校验 `Path(root_dir, rel_path).resolve()` 严格位于 `root_dir.resolve()` 之内，防止 `..` 或 Windows 符号链接/目录联接（Junction）越界。

---

### 3.4 表情包库模块（`modules/emoji_store/`，`module_id = "emoji"`）

表情包库模块是独立进程（对应底座 `3.2.3`），按人格隔离管理收藏的表情包。**是否收录由对应人格（大模型）自主决定**，不设数量上限，支持分页一页一页浏览、按意图语义检索、取句柄与删除。

#### 3.4.1 数据库表结构（`storage.py`）

数据库文件位于 `runtime_data/emoji_store/emoji.db`（开启 WAL 并加载 `sqlite-vec`）。

```sql
CREATE TABLE IF NOT EXISTS emojis (
    emoji_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    handle TEXT NOT NULL,           -- 指向文件模块的句柄
    description TEXT NOT NULL,      -- 识图模型生成的画面与梗含义描述
    tags_json TEXT NOT NULL,        -- JSON 数组，用于分类浏览
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_emojis_persona_ts ON emojis(persona_id, ts DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_emojis_persona_handle ON emojis(persona_id, handle);

CREATE VIRTUAL TABLE IF NOT EXISTS vec_emojis USING vec0(
    emoji_id TEXT PRIMARY KEY,
    persona_id TEXT PARTITION KEY,  -- 按 persona_id 分区隔离向量检索
    embedding float[1024]
);
```

#### 3.4.2 对外动作实现契约（严格对齐底座 3.2.3）

```python
emoji_store_actions = {
    "emoji.add": {
        "params": {"persona_id": "str", "handle": "str", "tags": "list[str] (可选)"},
        "returns": {"emoji_id": "str", "description": "str"},
    },
    "emoji.list": {
        "params": {"persona_id": "str", "page": "int (默认 1)", "page_size": "int (默认 20)", "tag": "str | None"},
        "returns": {"items": "list[dict]", "total": "int", "has_more": "bool"},
    },
    "emoji.search": {
        "params": {"persona_id": "str", "query": "str", "limit": "int (默认 5)"},
        "returns": {"items": "list[dict] (含 emoji_id, handle, description, distance)"},
    },
    "emoji.get": {
        "params": {"persona_id": "str", "emoji_id": "str"},
        "returns": {"handle": "str", "description": "str", "tags": "list[str]"},
    },
    "emoji.delete": {
        "params": {"persona_id": "str", "emoji_id": "str"},
        "returns": {"status": "ok"},
    },
}
```

规则：

- **收录流程（`emoji.add`）**：
  1. 校验 `(persona_id, handle)` 是否已存在，若已存在直接返回已有 `emoji_id` 与 `description`。
  2. 通过 `HubClient` 调 `file` 模块的 `file.info` 获取该 `handle` 对应的本地图片路径（或调 `file.read` / `file.fetch` 取图片字节）。
  3. 调本地小模型服务 `POST /v1/vision/recognize`（传入 `{image_b64, ask}` 追问模式，使用表情包专用 `ask` 提取画面神态、文字与适用情绪场景，取返回的 `answer` 作为 `description`）。
  4. 调 `POST /v1/embeddings` 计算 `description` 的 1024 维向量，写入 `emojis` 与 `vec_emojis` 表。
- **分页浏览（`emoji.list`）**：按 `persona_id` 过滤（若传了 `tag` 则额外过滤 `tags_json`），按 `ts DESC` 排序，使用 `LIMIT ? OFFSET ?`（`offset = (page - 1) * page_size`）分页返回当前页列表、总条数 `total` 及 `has_more = (offset + len(items) < total)`，不设总数上限。
- **语义检索（`emoji.search`）**：将意图 `query` 转为 1024 维向量，在 `vec_emojis` 中按 `persona_id` 分区做 KNN 检索（`WHERE embedding MATCH ? AND k = ?`），返回最匹配的表情包列表（含 `handle` 供大模型直接传给渠道的 `send_emoji` 或 `send_media` 动作）。
- **删除（`emoji.delete`）**：校验归属 `persona_id` 后删除 `emojis` 与 `vec_emojis` 中的记录，并异步调用 `file.delete` 扣减一次文件句柄引用。

---

### 3.5 日志模块（`modules/log_store/`，`module_id = "log"`）

日志模块负责收集全系统各模块的运行事件（模型调用摘要与耗时、模块上下线、错误失败、安全拦截、配置变更），采用 **`tag` 键注册制**，支持创建时组合初始化多个 `tag` 以及后续按 `log_id` 追加 `tag`，落盘为 SQLite 并支持按级别/时间轮转清理（对应底座 `3.3.2`）。

```sql
-- runtime_data/log_store/logs.db
-- 1. 已注册的 tag 键定义表（tag 键必须先注册才能用，可扩展）
CREATE TABLE IF NOT EXISTS registered_tag_keys (
    tag_key TEXT PRIMARY KEY,       -- 如 'module', 'event', 'phase', 'result', 'persona_id'
    allowed_values_json TEXT,       -- NULL 表示自由取值；JSON 数组表示枚举约束（如 '["start","end","error"]'）
    created_ts REAL NOT NULL
);

-- 2. 日志主表
CREATE TABLE IF NOT EXISTS logs (
    log_id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    level TEXT NOT NULL,            -- 'debug' | 'info' | 'warn' | 'error'
    tags_json TEXT NOT NULL,        -- 结构化键值对 JSON，如 {"module": "memory", "event": "recall"}
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_logs_level_ts ON logs(level, ts DESC);

-- 3. 日志 tag 倒排索引表（加速多 tag 组合筛选与追加）
CREATE TABLE IF NOT EXISTS log_tags (
    log_id TEXT NOT NULL REFERENCES logs(log_id) ON DELETE CASCADE,
    tag_key TEXT NOT NULL,
    tag_value TEXT NOT NULL,
    PRIMARY KEY (log_id, tag_key)
);
CREATE INDEX IF NOT EXISTS idx_log_tags_kv ON log_tags(tag_key, tag_value);
```

对外动作（严格对齐底座 3.3.2）：

- `log.register_tag`：入参 `{tag_key, allowed_values?}`（`permission="admin"`）。注册或更新一个允许使用的 `tag` 键及其可选枚举值范围，写入 `registered_tag_keys` 表，返回 `{status: "ok"}`。
- `log.list_tags`：入参 `{}`。返回当前已在 `registered_tag_keys` 注册的全部 `tag` 键及枚举约束 `{tags}`。
- `log.write`：入参 `{level, tags, message}`。校验 `tags` 中所有键均已在 `registered_tag_keys` 注册（且值符合枚举约束，否则返回 `bad_payload`），写入 `logs` 与 `log_tags` 表，返回 `{log_id}`。
- `log.add_tag`：入参 `{log_id, tags}`。校验 `tags` 键合法性后，合并更新该 `log_id` 的 `tags_json` 并插入/更新 `log_tags` 表，返回 `{status: "ok"}`。
- `log.query`：入参 `{tags?, level?, time_range?}`。按 `tags` 键值组合交集、`level`、`time_range` 筛选，返回 `{items}`。

---

## 第4章 机器人核心模块实现（上）—— 记忆、白名单、长会话与费用计算（`modules/bot_core/`）

机器人核心模块（`module_id = "bot"`）向数据流转中心注册为一个模块，内部包含组装层、记忆、白名单、长会话、人格、费用计算六个组件，组件间进程内直接调用、不走信包路由。本章规定记忆（`4.1`）、白名单（`4.2`）、长会话（`4.4`）与费用计算（`4.7`）四个内部私有数据组件的 SQLite 表结构、核心算法与动作契约。

**硬边界（防偏移红线）**：
1. 记忆条目/关系/态度/用户画像、白名单、长会话状态、人格设定与费用记录全部是机器人模块**私有数据**，存 `runtime_data/bot_core/` 私有库或本地目录，**严禁**存入外部 `data` 模块。
2. 客观记录（消息留痕）存 `data` 模块，组装层直接调 `data.query` 取，**不经过**记忆模块。

### 4.1 记忆组件（`memory_manager.py`，对应底座 4.1）

记忆组件按人格隔离管理四类私有数据：**记忆条目（`fact`）与记忆边（`edge`）**、**社会关系（`relation`）**、**单向态度（`attitude`）**、**用户画像（`user_profile`）**。记忆组件只管存储、索引、四路召回与查询，**不调大模型做记忆抽取**（从对话或日记抽取记忆归组装层，见第 5 章；唯一例外是建/撤同一人关联时的画像归并/拆分，由记忆组件直接调组装层调大模型完成认知整合）。

#### 4.1.1 数据库表结构（按人格隔离）

每个 `persona_id` 对应独立 SQLite 数据库：`runtime_data/bot_core/personas/{persona_id}/memory.db`（开启 WAL，加载 `sqlite-vec` 与内置 `fts5` 全文索引扩展）。

```sql
-- 1. 记忆条目表（对应底座 4.1.1，永不物理删除，核心记忆 source='core' 常驻系统提示不参与召回）
CREATE TABLE IF NOT EXISTS facts (
    fact_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    subject_json TEXT NOT NULL,     -- 认知对象：人列表 JSON（如 ["qq:123456"]，0或多个，与 topic 至少一个非空）
    topic TEXT,                     -- 认知对象：事/主题（可选文本）
    content TEXT NOT NULL,          -- 一句话认知内容
    source TEXT NOT NULL,           -- 'dialog' | 'diary' | 'core' | 'seed' | 'self'
    S REAL NOT NULL DEFAULT 1.0,    -- 艾宾浩斯记忆强度（牢固度，召回命中时增大）
    last_reinforce REAL NOT NULL,   -- 上次强化时间戳（入库时=timestamp，命中时更新）
    access_count INTEGER NOT NULL DEFAULT 0, -- 被召回命中次数
    timestamp REAL NOT NULL,        -- 入库时间
    event_time REAL NOT NULL,       -- 事件发生时间（时间感知检索用）
    emb_version TEXT NOT NULL       -- 生成向量时的模型版本（如 'bge-m3-v1'，换模型触发全量重建）
);
CREATE INDEX IF NOT EXISTS idx_facts_source_ts ON facts(source, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_facts_event_time ON facts(event_time DESC);

-- 2. 记忆条目语义向量虚拟表（sqlite-vec 1024维 float32，仅存 source != 'core' 的条目）
CREATE VIRTUAL TABLE IF NOT EXISTS vec_facts USING vec0(
    fact_id TEXT PRIMARY KEY,
    embedding float[1024]
);

-- 3. 记忆条目 BM25 倒排索引表（SQLite FTS5，使用 unicode61 + 结巴分词预处理词元）
CREATE VIRTUAL TABLE IF NOT EXISTS fts_facts USING fts5(
    fact_id UNINDEXED,
    tokenized_text                  -- 入库时对 content + topic + subject 用 jieba.cut_for_search 分词后空格拼接
);

-- 4. 记忆边表（对应底座 4.1.1，双向遍历，只增不改）
CREATE TABLE IF NOT EXISTS fact_edges (
    edge_id INTEGER PRIMARY KEY AUTOINCREMENT,
    persona_id TEXT NOT NULL,
    from_fact TEXT NOT NULL REFERENCES facts(fact_id),
    to_fact TEXT NOT NULL REFERENCES facts(fact_id),
    relation TEXT NOT NULL,         -- 'causal'(因果) | 'temporal'(时序) | 'topical'(主题) | 'co_occurrence'(人物共现)
    weight REAL NOT NULL DEFAULT 1.0,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_edges_from ON fact_edges(from_fact);
CREATE INDEX IF NOT EXISTS idx_edges_to ON fact_edges(to_fact);

-- 5. 社会关系表（对应底座 4.1.2，两方对称结构，只增不改，当前状态取同类型最新一条）
CREATE TABLE IF NOT EXISTS relations (
    relation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    persona_id TEXT NOT NULL,
    from_subject TEXT NOT NULL,     -- 标准化排序后较小的一方 "platform:ref"（保证对称性）
    to_subject TEXT NOT NULL,       -- 标准化排序后较大的一方 "platform:ref"
    kind TEXT NOT NULL,             -- 关系类型（朋友/夫妻/熟人/同事/主人...）
    weight REAL NOT NULL,           -- 强度
    source TEXT NOT NULL,           -- 'core' | 'seed' | 'self'
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_relations_pair ON relations(from_subject, to_subject, kind, ts DESC);

-- 6. 单向态度表（对应底座 4.1.3，人格对某人的单向倾向，只增不改，当前状态取同类型最新一条）
CREATE TABLE IF NOT EXISTS attitudes (
    attitude_id INTEGER PRIMARY KEY AUTOINCREMENT,
    persona_id TEXT NOT NULL,
    subject TEXT NOT NULL,          -- 被态度的对象 "platform:ref"
    attitude TEXT NOT NULL,         -- 态度类型（信任/警惕/喜欢/讨厌...）
    weight REAL NOT NULL,           -- 强度
    source TEXT NOT NULL,           -- 'core' | 'seed' | 'self'
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attitudes_subj ON attitudes(subject, attitude, ts DESC);

-- 7. 用户画像表（对应底座 4.1.4，按同一人组 group_key 存一份，大模型通过工具自主查改，不进自动召回）
CREATE TABLE IF NOT EXISTS user_profiles (
    persona_id TEXT NOT NULL,
    group_key TEXT NOT NULL,        -- 同一人组代表账号 "platform:ref"（由 data.query_user 查得）
    content TEXT NOT NULL,          -- 性格、偏好、背景综合描述
    ts REAL NOT NULL,
    PRIMARY KEY (persona_id, group_key)
);
```

#### 4.1.2 艾宾浩斯懒计算、四路混合召回与 MMR 多样性重排（对应底座 4.1.5）

规则：

- **艾宾浩斯当前权重懒计算公式**：
  不设后台定时全表衰减扫描，仅在召回计算时对候选条目动态计算保持率 $R(f)$：
  $$R(f) = \exp\left(-\frac{\max(0, t_{\text{now}} - f.\text{last\_reinforce})}{86400 \cdot f.S}\right)$$
  （其中 $86400$ 为一天的秒数，$f.S$ 为以天为单位的艾宾浩斯记忆强度，初始入库 $S_0 = 3.0$）。
- **召回命中强化（Reinforcement）**：
  无论是由组装层自动调 `memory.query` 还是大模型通过工具调 `memory.query`，最终入选返回的每条 `fact` 均触发一次强化写回：
  $$S_{\text{new}} = f.S \times 1.25 + 1.0, \quad \text{last\_reinforce} = t_{\text{now}}, \quad \text{access\_count} = f.\text{access\_count} + 1$$
- **`memory.query` 四路召回与重排流水线**（当传入语义基准 `context` 时）：
  1. **路径 1（语义向量召回）**：调本地小模型服务算 `context` 的 1024 维向量，在 `vec_facts` 中取前 `semantic_top_k`（默认 30）条，得余弦相似度 $S_{\text{sem}}(f) \in [0, 1]$。
  2. **路径 2（BM25 精确匹配）**：用 `jieba.cut_for_search(context)` 分词后查询 `fts_facts` 表，取 BM25 得分最高的 `bm25_top_k`（默认 30）条，归一化得 $S_{\text{bm25}}(f) \in [0, 1]$。
  3. **路径 3（最近记忆）**：从 `facts`（排除 `source = 'core'`）按 `timestamp DESC` 取最近 `recent_count`（默认 10）条。
  4. **路径 4（记忆边双向联想）**：对路径 1 和路径 2 排名前 10 的高分种子节点，查询 `fact_edges`（`from_fact = seed OR to_fact = seed`），每个种子按边权重 `weight DESC` 顺边取出最多 `edge_per_node`（默认 5）条关联 `fact`。
  5. **候选合并与综合权重计算**：四路候选按 `fact_id` 去重（若同时传入了 `subject` 参数，则过滤出 `subject_json` 包含该用户同一人组任一账号的条目）。对每个候选计算相关性与艾宾浩斯综合权重：
     $$W(f) = \left(0.55 \cdot S_{\text{sem}}(f) + 0.25 \cdot S_{\text{bm25}}(f) + 0.20 \cdot S_{\text{edge\_or\_recent}}(f)\right) \times \left(0.4 + 0.6 \cdot R(f)\right)$$
  6. **MMR 多样性重排 + 同一认知对象硬上限（`per_subject_cap`）**：
     维护已选集合 $Selected = \emptyset$ 及各认知对象（`subject` 或 `topic`）计数表。每步从剩余候选中跳过已达 `per_subject_cap`（默认 5）的条目，选取最大化下式的条目加入 $Selected$，直至满 `final_top_n`（默认 15）：
     $$\arg\max_{f \in Cand \setminus Selected} \left[ \lambda \cdot W(f) - (1 - \lambda) \cdot \max_{f_j \in Selected} \text{CosSim}(f, f_j) \right] \quad (\lambda = \text{mmr\_lambda} = 0.7)$$
- **关系与态度展开查询（`memory.context`）**：
  输入当前说话人 `subject`（`platform:ref`），先调 `data.query_user` 拿到该说话人所属同一人组的**全部关联账号列表** $G$；然后在 `relations` 表中查 `from_subject IN G OR to_subject IN G`、在 `attitudes` 表中查 `subject IN G`，对每一对 `(对方, kind)` 或 `attitude` 取 `ts` 最新的一条返回（不靠语义筛选，确保 `主人` 等核心关系每轮 100% 注入）。

#### 4.1.3 记忆写入与用户画像归并/拆分规则（对应底座 4.1.4 & 4.1.6）

规则：

- **写入拦截主人关系（`memory.write`）**：写入 `relations` 前硬性检查 `relation["kind"]`，若为 `"主人"`（或 `"master"` / `"owner"`）且 `source != "seed"`，**直接拒绝该条关系写入**（主人只能由初始种子配置录入，运行时严禁人格自己认新主人或篡改主人）。
- **关系与态度按原账号存**：写入 `relations` 与 `attitudes` 时直接存当前对话的 `platform:ref`，不展开同一人组（读取 `memory.context` 时才动态展开）。
- **用户画像工具化与归并/拆分（`4.1.4`）**：
  - **组装层钩子依赖注入（`ProfileManager`）**：为遵守铁律 5（记忆组件内部严禁调大模型），`ProfileManager(merger=..., splitter=..., compressor=...)` 在初始化或由组装层启动时接收三个异步回调函数（分别负责画像归并整合、画像按各自记忆拆分、超长画像压缩精简）。若钩子未注入时调用触发大模型整合的分支，直接抛出 `ProfileIntegrationUnavailable` 异常，严禁用字符串拼接冒充大模型认知整合。
  - 大模型调 `profile.query(subject)` 或 `profile.update(subject, content)` 时，记忆组件内部调 `data.query_user` 把 `subject` 映射为同一人组代表账号 `group_key` 读写 `user_profiles` 表；若 `content` 超过长度上限（默认 1500 字），触发组装层注入的 `compressor` 钩子调大模型精简压缩后再落盘。
  - 当人格模块建同一人关联时，调内部动作 `memory.merge_profile(account_a, account_b, previous_group_keys=None)`：记忆组件按 `account_a`、`account_b`、两端当前 `group_key` 及可选传入的 `previous_group_keys`（多人连通分量合并时，在 `data.link_identity` 前记录的旧组代表键）定位旧画像，调用组装层注入的 `merger` 钩子让大模型整合成一份存入新 `group_key` 并事务性删旧画像。
  - 当撤同一人关联时，调内部动作 `memory.split_profile(account_a, account_b, previous_group_keys=None)`：记忆组件取原合并画像加两人各自的 `facts`，调用组装层注入的 `splitter` 钩子让大模型按各自记忆重新生成两份画像分别落盘并清理原合并键。

#### 4.1.4 记忆组件动作汇总（严格对齐底座 4.1.4 / 4.1.5 / 4.1.6）

```python
memory_actions = {
    # 组装层每轮调 & 大模型按白名单工具调
    "memory.query": {
        "params": {"context": "str | None", "subject": "str | None", "time": "float", "limit": "int (默认 15)"},
        "returns": {"facts": "list[dict]"},
    },
    # 组装层每轮调
    "memory.context": {
        "params": {"subject": "str"},
        "returns": {"relations": "list[dict]", "attitudes": "list[dict]"},
    },
    # 组装层对话/日记抽取后调
    "memory.write": {
        "params": {"facts": "list[dict]", "edges": "list[dict]?", "relations": "list[dict]?", "attitudes": "list[dict]?"},
        "returns": {"fact_ids": "list[str]"},
    },
    # 大模型按白名单工具自主调（不走组装层自动注入）
    "profile.query": {
        "params": {"subject": "str"},
        "returns": {"content": "str"},
    },
    "profile.update": {
        "params": {"subject": "str", "content": "str"},
        "returns": {"status": "ok"},
    },
    # 内部动作：建/撤同一人关联时由人格组件调用（previous_group_keys 供多人组再并入时定位旧代表键）
    "memory.merge_profile": {
        "params": {"account_a": "str", "account_b": "str", "previous_group_keys": "list[str]?"},
        "returns": {"status": "ok"},
    },
    "memory.split_profile": {
        "params": {"account_a": "str", "account_b": "str", "previous_group_keys": "list[str]?"},
        "returns": {"status": "ok"},
    },
}
```

---

### 4.2 白名单组件（`whitelist.py`，对应底座 4.2）

白名单用于按需限制大模型在组装时能拿到哪些**内置工具（预置工具 + 人格自建工具）**。核心原则是：**只有当某个工具显式配置了白名单时才启用白名单过滤；如果一个工具没有配置白名单（无记录，或 `allowed` 与 `denied` 均为空），则该工具默认对所有用户全部开放注入！** 外部工具、组装层自动调用的内部动作、消息流转均不走白名单。

#### 4.2.1 数据库表结构

数据库文件位于 `runtime_data/bot_core/whitelist.db`。

```sql
CREATE TABLE IF NOT EXISTS whitelist (
    persona_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,        -- 受控的内置工具名（如 'exec_code'、'create_tool' 等）
    allowed_json TEXT NOT NULL,     -- 允许使用该工具的用户 "platform:ref" JSON 数组（为空表示不按允许列表限制）
    denied_json TEXT NOT NULL,      -- 显式禁止使用该工具的用户 "platform:ref" JSON 数组（优先于 allowed）
    ts REAL NOT NULL,
    PRIMARY KEY (persona_id, tool_name)
);
```

#### 4.2.2 过滤规则与对外动作

规则：

- **无白名单即全开放（Default Open When Unconfigured）**：
  判定某个内置工具 `tool_name` 在 `(persona_id, speaker)` 下是否可注入时（查询前将 `speaker` 按同一人组展开为账号集合 $S$）：
  1. 若 `whitelist` 表中不存在 `(persona_id, tool_name)` 记录，或该记录的 `allowed` 与 `denied` 均为空列表 $\implies$ **直接允许注入（全部开放）**。
  2. 若 `S` 与 `denied` 有交集 $\implies$ **拒绝注入（显式禁止优先）**。
  3. 若 `allowed` 非空 $\implies$ 当且仅当 `S` 与 `allowed` 有交集时允许注入，否则拒绝注入。
  4. 若 `allowed` 为空且 `S` 不在 `denied` 中 $\implies$ **允许注入**。
- **向后兼容用户级配置**：若实现中同时保留了按用户配置的表或接口，同样必须遵守“未配置白名单限制的工具默认全开放”原则，绝不能因为白名单表为空就把所有预置工具和自建工具全部拦截掉。
- **组装时过滤注入**：组装层在构造前缀稳定区的工具表时，将通过上述判定的预置工具与该人格 `active` 自建工具放入 `tools_schema`。

对外动作（严格对齐底座 4.2）：

```python
# whitelist.set — 为指定内置工具设置白名单（allowed 和 denied 均传空列表即解除限制恢复全开放）
params = {"persona_id": "str", "tool_name": "str", "allowed": "list[str]", "denied": "list[str]"}
returns = {"status": "ok"}
```

---

### 4.3 长会话组件（`session_manager.py`，对应底座 4.4）

长会话管理跨多轮持续工作上下文，具备**四态转换（活跃 / 激活 / 不活跃 / 归档）**、**多人参与人列表**、**私人/公开单向场景隐私隔离**、**原始消息映射回溯**与**超阈值自动摘要压缩**。

#### 4.3.1 数据库表结构

数据库文件位于 `runtime_data/bot_core/sessions.db`。

```sql
-- 1. 长会话主表（对应底座 4.4.1 ~ 4.4.5）
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,
    title TEXT NOT NULL,            -- 标题（活跃态每轮注入标题供大模型判断是否激活）
    kind TEXT NOT NULL,             -- 'long_task'(长任务) | 'continuous_watch'(持续关注) | 'open_collab'(开放式协作)
    participants_json TEXT NOT NULL,-- 参与人账号 JSON 数组，如 ["qq:123456"]（匹配时按同一人组展开）
    scene TEXT NOT NULL,            -- 创建场景（如 "qq:group:987654" 或 "qq:private:123456"）
    scene_type TEXT NOT NULL,       -- 'private'(私人) | 'public'(公开)
    status TEXT NOT NULL,           -- 'active'(活跃) | 'activated'(激活/进行中) | 'inactive'(不活跃) | 'archived'(归档)
    context_json TEXT NOT NULL,     -- 持续上下文 JSON: {"summary": "...", "recent": [...]}
    state_json TEXT NOT NULL,       -- 任务进度/关注点/协作阶段 JSON
    last_active REAL NOT NULL,      -- 最后激活时间（每天零点定时降级依据）
    ts REAL NOT NULL                -- 创建时间
);
CREATE INDEX IF NOT EXISTS idx_sessions_persona_status ON sessions(persona_id, status, last_active DESC);

-- 2. 会话原始消息映射表（对应底座 4.4.4，关联数据存储模块 records.record_id 供回溯）
CREATE TABLE IF NOT EXISTS session_messages (
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    record_id TEXT NOT NULL,        -- 指向 data 模块留痕表 record_id
    ts REAL NOT NULL,
    PRIMARY KEY (session_id, record_id)
);
CREATE INDEX IF NOT EXISTS idx_session_msgs_ts ON session_messages(session_id, ts ASC);
```

#### 4.3.2 激活校验、场景隐私与自动降级规则（对应底座 4.4.1 ~ 4.4.6）

规则：

- **三项激活硬条件（`session.activate` 校验）**：
  1. **参与人匹配**：调 `data.query_user` 将当前说话人 `speaker` 展开为同一人组账号集合，必须与 `participants_json` 有交集。
  2. **私人/公开单向场景规则**：`session.activate` 从入参 `scene` 字符串推断当前场景类型（含 `group` 段如 `qq:group:...` 判定为 `"public"`，含 `private` 段如 `qq:private:...` / `desktop:private:...` 判定为 `"private"`）。若长会话 `scene_type == "private"`，则只允许在当前场景类型为 `"private"` 时激活（**私人创建的严禁带到公开群聊激活防泄密**）；若长会话 `scene_type == "public"`，则在公开和私人场景均可激活（**公开可下到私人，私人不能上到公开**）。唯当用户通过显式指令携带 `force_cross_scene = True` 时才允许参与人自主确认跨场景。
  3. **激活唯一**：每个参与人在同一人格下同时只能有 **1 个** `status == "activated"` 的长会话；激活新会话前必须先将旧会话 `session.deactivate` 回 `active`。归档（`archived`）状态不可激活。
- **每日零点定时自动降级**：
  后台定时任务每天 `00:00` 扫描 `sessions` 表：`status == "active"` 且距 `last_active` 超过 `inactive_days`（默认 7 天）的自动降为 `"inactive"`；`status == "inactive"` 且距 `last_active` 超过 `archive_days`（默认 90 天）的自动降为 `"archived"`。
- **上下文增长与压缩（`4.4.5`）**：
  处于 `activated` 的长会话，每轮将当前消息 `record_id` 记入 `session_messages` 表，并将本轮对话追加到 `context.recent`；当组装层检测到 `context` 占上下文预算超阈值（默认 80%）时，调大模型将 `summary + recent` 总结为新 `summary`、清空 `recent` 只留最近 3 轮，调 `session.update_context` 写回。

#### 4.3.3 长会话组件动作汇总（严格对齐底座 4.4.2 ~ 4.4.6）

```python
session_actions = {
    "session.create": {
        "params": {"persona_id": "str", "speaker": "str", "kind": "str", "scene": "str", "scene_type": "str", "title": "str"},
        "returns": {"session_id": "str"},
    },
    "session.activate": {
        "params": {"session_id": "str", "speaker": "str", "scene": "str", "force_cross_scene": "bool (默认 False)"},
        "returns": {"status": "activated"},
    },
    "session.deactivate": {
        "params": {"session_id": "str"},
        "returns": {"status": "active"},
    },
    "session.add_participant": {
        "params": {"session_id": "str", "account": "str"},
        "returns": {"status": "ok"},
    },
    "session.get_messages": {
        "params": {"session_id": "str"},
        "returns": {"record_ids": "list[str]"},
    },
    "session.update_context": {
        "params": {"session_id": "str", "context": "dict", "state": "dict?"},
        "returns": {"status": "ok"},
    },
    # 以下三个为用户主导动作，大模型不主动调用，仅在用户表达查询/查看/导出意愿时代调
    "session.list": {
        "params": {"speaker": "str"},
        "returns": {"items": "list[dict]"},
    },
    "session.view": {
        "params": {"session_id": "str"},
        "returns": {"detail": "dict"},
    },
    "session.export": {
        "params": {"session_id": "str"},
        "returns": {"exported": "str"},
    },
}
```

---

### 4.4 费用计算组件（`budget_tracker.py`，对应底座 4.7）

组装层作为所有模型调用的统一入口，每次调完模型后按返回的 `input_tokens`、`output_tokens` 与配置文件 `config/system.yaml` 中的 `llm.pricing` 单价表计算费用并记入私有库，供用户按时间、场景、模型查询统计（大模型不查费用）。若被调用的 `model` 未在 `llm.pricing` 中配置单价，`budget_tracker` 必须直接报错（抛异常拒绝静默记账），**严禁静默按 0 计费**。

```sql
-- runtime_data/bot_core/costs.db
CREATE TABLE IF NOT EXISTS cost_entries (
    cost_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    model TEXT NOT NULL,            -- 调用的模型名
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost REAL NOT NULL,             -- input_tokens * input_price + output_tokens * output_price
    scene TEXT NOT NULL,            -- 'external_message'(外部消息) | 'reflection'(反思) | 'spontaneous_thought'(自发想法) | 'profile_merge_split'(画像归并拆分) | 'memory_extract'(记忆抽取) | 'session_compress'(长会话压缩)
    ref TEXT                        -- 关联的消息 record_id 或反思版本等（可选）
);
CREATE INDEX IF NOT EXISTS idx_costs_ts_scene ON cost_entries(ts DESC, scene, model);
```

---

## 第5章 机器人核心模块实现（下）—— 组装层、人格模块、预置工具与自建工具 Windows 沙盒（`modules/bot_core/`）

本章规定机器人核心模块其余四个核心部分的实现细节：**组装层（`assembler.py`，对应底座 `4.5`）**、**人格模块（`persona_manager.py`，对应底座 `4.6`）**、**预置原生工具与校验器（`native_tools.py` & `validators.py`，对应工具架构第 4 章）**、**人格自建工具与 Windows Job Object 沙盒（`selfbuilt_tools.py` & `sandbox_win32.py`，对应工具架构第 5 章）**。

---

### 5.1 组装层与 LLM 接入层实现（`assembler.py` & `llm_client.py`，对应底座 4.5）

组装层是机器人核心模块的**总调度中枢**与**所有模型调用的唯一入口**。外部消息、自发想法、定期反思、画像归并/拆分、记忆抽取、长会话压缩全部经过组装层调 `LLMClient` 并记入 `budget_tracker`。

#### 5.1.0 通用 LLM 接入层（`llm_client.py`，OpenAI 兼容协议适配）

`modules/bot_core/llm_client.py` 封装标准 OpenAI Chat Completions 兼容 HTTP 接口（`POST {base_url}/chat/completions`），天然适配 DeepSeek（`https://api.deepseek.com/v1`）、智谱 GLM（`https://open.bigmodel.cn/api/paas/v4`）、硅基流动、OpenAI 或本地 Ollama/vLLM，支持运行时通过配置切换。

```python
class LLMClient:
    """
    通用 OpenAI Chat Completions 兼容客户端。
    配置项（config/system.yaml 的 llm 节点 + 环境变量覆盖）：
      - base_url: str          (默认读 DSH_LLM_BASE_URL 或 config)
      - api_key: str           (默认读 DSH_LLM_API_KEY 或 config)
      - main_model: str        (主模型，用于 external_message / reflection / tool_codegen)
      - light_model: str       (轻量模型，用于 spontaneous_thought / memory_extract / profile_merge_split / session_compress)
      - timeout_sec: float     (默认 60.0)
      - max_retries: int       (默认 2，指数退避重试 429/5xx)
    """
    async def chat(
        self,
        messages: list[dict],
        *,
        scene: str,                          # 必填场景标签，决定路由 main_model 还是 light_model，并传给 budget_tracker
        tools: list[dict] | None = None,     # 标准 OpenAI tools 数组: [{"type": "function", "function": {"name", "description", "parameters"}}]
        temperature: float = 0.7,
        max_tokens: int = 2048,
        ref: str | None = None,
    ) -> dict:
        """
        返回标准化响应字典：
        {
            "content": str,                  # 文本回复（无文本时为空串 ""，绝不返回 None）
            "tool_calls": [                  # 解析后的工具调用列表
                {
                    "id": str,               # call_id
                    "name": str,             # 还原后的标准动作名（将函数名中的 '__' 还原为 '.'，如 'qq_sdk__say' -> 'qq_sdk.say' 或原名 'say'）
                    "arguments": dict,       # json.loads 后的入参字典
                }
            ],
            "model": str,
            "input_tokens": int,
            "output_tokens": int,
        }
        关键兼容与记账规则：
        1. 函数名双向安全映射（Name Sanitization）：
           OpenAI / DeepSeek 接口要求 function.name 仅含 `^[a-zA-Z0-9_-]+$`（禁止包含点号 `.`）。
           因此发往 LLM 前，LLMClient 自动将动作名中的 `.` 替换为 `__`（如 `memory.query` -> `memory__query`、`qq_sdk.say` -> `qq_sdk__say`），
           收到 LLM 返回的 `tool_calls` 后自动将 `__` 还原为 `.` 交给组装层分发。
        2. 助手历史消息格式兼容：
           当向 `messages` 追加带 `tool_calls` 的 `role: "assistant"` 消息时，`content` 字段若为空必须设为 `""`（空字符串），严禁传 `None`（防 DeepSeek / 部分兼容接口报 400 错误），且原样保留 `tool_calls` 数组与对应的 `role: "tool"`（含 `tool_call_id`）回执消息。
        3. 强制计费：
           每次 HTTP 响应返回后，立即从 `usage.prompt_tokens` / `usage.completion_tokens`（缺失时按字符估算兜底）调用 `self.budget_tracker.record(model, input_tokens, output_tokens, scene=scene, ref=ref)` 落库。
        """
```

#### 5.1.1 上下文双区结构与三缓存断点（Strict Prompt Cache Layout）

为最大化命中云端大模型（智谱 GLM / OpenAI 兼容接口）的前缀缓存（Prefix Caching），组装层构造给大模型的上下文严格切分为**前缀稳定区（Breakpoint 1 + Breakpoint 2）**与**后缀变化区（Breakpoint 3）**，顺序严禁打乱：

```python
def build_prompt_messages(
    persona_id: str,
    speaker: str,                 # 当前说话人 "platform:ref"（自发想法时为 "self"）
    scene: str,                   # 当前场景标识，如 "qq:group:987654" 或 "qq:private:123456"
    scene_type: str,              # "private" | "public"
    trigger_payload: dict,        # 当前入站消息 payload 或自发想法 intention
) -> tuple[list[dict], list[dict]]:
    """
    返回 (messages, tools_schema)
    严格遵循三缓存断点布局：
    - Breakpoint 1 (system message #1, 跨轮最稳定):
        1. 人格 4 个设定文件全文 (identity.md, style.md, values.md, interests.md)
        2. 核心记忆 (facts 表中 source == 'core' 的全部条目，常驻不走召回)
        3. 当前情绪状态 (persona_manager.get_emotion_state(persona_id))
    - Breakpoint 2 (tools_schema + system message #2, 同人格同会话内稳定):
        1. 静态工具表 tools_schema:
           - 经 whitelist 过滤后的预置工具 (原生工具 + 内部组件动作)
           - 经 whitelist 过滤后的该人格 active 自建工具
           - list_actions 工具 (固定内置，供大模型按模块名发现外部工具契约)
        2. 运行中外部模块清单 (从中心 hub.list_modules 同步缓存的在线模块名列表，如 ["qq_sdk", "desktop_pet", "data", "file", "emoji", "log"])
        3. 关系与态度 (调 memory.context(speaker) 展开同一人组全量取出)
        4. 活跃长会话标题列表 (若当前无 activated 长会话，注入该参与人 status=='active' 的长会话 {session_id, title, kind, scene_type} 列表；若已有 activated 长会话则此处不注入，与后缀区完整上下文互斥)
    - Breakpoint 3 (user message, 每轮变化的后半段，分段标明来源):
        1. [来源：记忆条目] 调 memory.query 四路召回 + MMR 重排后的 facts（每条带 subject/topic 与 event_time 标注）
        2. [来源：观察背景] 缓冲区累积的近期屏幕观察事件摘要（若有）
        3. [来源：激活长会话上下文] 若存在 status=='activated' 的长会话，注入其 context.summary + context.recent
        4. [来源：客观记录] 调 data.query(type="message") 取当前场景近期消息留痕
        5. [来源：当前消息 / 自发想法] 本轮触发的入站消息段（语音段已预先调 transcribe_audio 转写为文本附上）或轻模式产出的自发想法意图
        6. [系统提示：上下文长度] 剩余上下文 Token 预算百分比提示（如 "当前上下文已用 42%，剩余预算 58%"）
    """
```

规则：

- **工具 Schema 完整性硬约束（严禁裸工具，必须带 `name` + `description` + 参数说明）**：
  - 组装层构造给大模型的每一个工具定义（无论是预置原生工具、内部组件动作、`list_actions`、人格自建工具，还是通过 `list_actions` 动态挂载的外部模块动作），都**必须**转换为完整的 OpenAI Function Calling 格式：
    ```python
    {
        "type": "function",
        "function": {
            "name": "合法函数名（点号转双下划线，如 memory__query 或 say）",
            "description": "清晰说明该工具的作用、适用场景与调用时机（必填，非空字符串）",
            "parameters": {
                "type": "object",
                "properties": {
                    "参数名": {
                        "type": "string | integer | number | boolean | array | object",
                        "description": "该参数的含义与取值说明（必填）"
                    }
                },
                "required": ["必填参数名列表"]
            }
        }
    }
    ```
  - **门禁校验**：组装层在生成 `tools_schema` 以及将 `hub.list_actions` 返回的 `action_spec` 转成工具 Schema 时，必须校验 `name` 与 `description` 非空；若某个模块返回的 `action_spec` 未填 `description` 或参数缺少说明，组装层必须补齐默认中文说明（各模块应在自身 `ACTION_SPECS` 中原生写好清晰的中文 `description` 与每个参数的说明，见第 3、6 章动作契约）。
- **外部工具发现注入机制（`list_actions`）**：
  - 外部模块（`qq_sdk`、`desktop_pet`、`data`、`file`、`emoji`、`log`）的动作**不直接全量塞进初始 `tools_schema`**（防工具过多挤占上下文与破坏缓存）。
  - 初始 `tools_schema` 只放 `list_actions(module: str)` 工具（描述：`"查询指定在线外部模块支持的动作清单与入参契约，调用外部模块动作前先调此工具发现可用动作"`），并在 Breakpoint 2 列出当前在线的模块名与模块职责描述清单。
  - 当大模型在思考循环中调用 `list_actions(module="qq_sdk")` 时，组装层向数据流转中心调用 `hub.list_actions(module="qq_sdk")` 取回该模块动作契约，将其转换为带完整 `name`、`description`、`parameters` 的 Function Schema 动态加入当前轮后续迭代的 `tools_schema` 中，同时把契约摘要回喂给大模型。
- **单向动作（`returns = None`）不回喂**：
  - 大模型调用的外部动作若在契约中声明 `returns = None`（如桌宠嘀咕 `desktop_whisper`），组装层发出 `proto.action` 信包后**不等待回执、不向大模型回喂工具结果**，直接视为已投递完成。
- **对外发送动作收尾与防重复调用机制（根治调完 `say` 后重复调其他工具）**：
  - **终端发送动作集合（`TERMINAL_SEND_ACTIONS`）**：`{"say", "send_media", "send_emoji", "send_file", "desktop_whisper", "qq_sdk.say", "qq_sdk.send_media", "qq_sdk.send_emoji", "qq_sdk.send_file", "desktop_pet.desktop_whisper"}`。
  - **纯发送轮次直接收尾（Terminal Outbound Rule）**：当大模型在某一轮响应的 `tool_calls` 中**只调用了 `TERMINAL_SEND_ACTIONS` 内的发送动作**（支持同轮一次性输出多个发送动作，如连发两句 `say` 或同时调 `say` + `desktop_whisper`），且没有任何查询类/状态修改类工具调用、所有发送动作均执行成功时，说明大模型已完成本轮对外回复表达——组装层记录返回的 `msg_id` 后**直接终止本轮 ReAct 循环，不再把 `say` 的回执塞回大模型触发多余的下一轮调用**。
  - **同轮混合调用与去重拦截**：
    1. 若大模型在同一轮 `tool_calls` 中同时调用了发送动作和查询动作（如边发“稍等我查一下”边调 `web_search`），组装层正常执行全部动作并将结果回喂进入下一轮，但在发送动作的 `role: "tool"` 回喂内容中附加明确提示：`{"status": "ok", "msg_id": "...", "notice": "该消息已成功发送给对端，请勿重复发送相同内容"}`。
    2. **同轮重复调用拦截（对应底座 `5.1` 死循环检测）**：组装层在单次 `handle_inbound_turn` 内维护 `executed_calls: set[tuple[str, str]]`（记录 `(tool_name, canonical_json(args))`）；若大模型在同一轮循环内以完全相同的工具名和参数再次调用（尤其是重复 `say` 同一句话或重复查同一条件），组装层直接拦截不执行，并返回错误提示 `"该工具已以相同参数在本轮执行过，请勿重复调用；若已完成回复请直接结束本轮"`，若连续触发重复则强制结束本轮循环。
- **预算不足时的严格截断顺序（只在后缀区 Breakpoint 3 截断）**：
  - 严禁截断前缀稳定区（Breakpoint 1 & 2）、**当前消息/自发想法**及**激活长会话上下文**。
  - 若总 Token 超出模型上下文窗口上限：
    1. **第一步**：从早到晚截断 `[来源：客观记录]`（保留离当前时间最近的记录）；
    2. **第二步**：若仍超限，按综合权重从低到高截断 `[来源：记忆条目]`；
    3. **第三步**：若仍超限且存在激活长会话，立即触发长会话摘要压缩（将 `summary + recent` 压缩为新 `summary` 并只留最近 3 轮 `recent`）。

#### 5.1.2 组装层主循环与后置异步提取

```python
async def handle_inbound_turn(packet: dict) -> None:
    """
    1. 睡眠状态拦截检查：
       查询 persona_manager.get_sleep_state(persona_id)。
       若处于 'sleep' 状态：
         - 检查是否命中唤醒条件 wake_triggers（如种子主人私聊连发、定时闹钟到点、紧急关键字）。
         - 未命中：将消息记入 persona_manager.pending_msgs 睡眠暂存队列，直接结束本轮（不调大模型）。
         - 命中：切换状态为 'awake'，将 pending_msgs 一并取出并入本轮上下文。
    2. 预处理入站消息段：
       若 segments 中含语音文件段（audio），先调原生工具 transcribe_audio 转成文字标注在段内，并通过 data.query(type="message", message_id=...) 定位 record_id 后调 data.write_back_transcript 写回数据存储模块建索引。
       （注：Assembler 同时统一提供 compress_profile / merge_profiles / split_profiles / generate_tool_code 与反思记忆抽取钩子，统一调用 LLMClient 并记入 budget_tracker，在启动时通过 ProfileManager.bind(...) 与 PersonaManager 注入。）
    3. 组装三断点上下文并进入 ReAct 工具调用循环（最大迭代轮数 max_react_steps = 8）：
       - 维护本轮已执行调用集合 executed_calls = set()
       - 调 LLMClient.chat(...) -> 自动记账 budget_tracker.record(...)
       - 若大模型未返回 tool_calls：直接结束 ReAct 循环。
       - 若大模型返回 tool_calls：
         - 先将 assistant 消息（content=resp["content"] or "", tool_calls=...）追加进 messages
         - 逐个处理 tool_call：
           * 若 (name, canonical_args) 已在 executed_calls 中：跳过实际执行，生成防重复提示回执
           * list_actions -> 调中心 hub.list_actions 并动态挂载带完整 description 的外部工具 Schema
           * 外部工具 -> 封装 proto.action 信包发往目标模块（returns=None 的单向动作不等待，其余 await 回执信包）
           * 预置原生工具 -> 经 validators 校验后直接执行
           * 内部组件动作 (memory / profile / session / persona) -> 校验白名单后进程内直接调用
           * 人格自建工具 (create_tool / exec_code / list_my_tools / retire_tool / 已注册 tool_id) -> 经白名单复核后交由沙盒执行
         - 【发送收尾判定】：若本步所有 tool_calls 均属于 TERMINAL_SEND_ACTIONS 且全部执行成功（无其他待回喂查询工具），直接 break 结束本轮 ReAct 循环，不再发起下一轮 LLM 请求。
         - 否则，将所有 tool 回执消息（role="tool", tool_call_id=..., content=json.dumps(result)）追加到 messages，继续下一轮大模型调用。
    4. 轮后异步处理（asyncio.create_task，不阻塞当前轮结束）：
       - 若处于激活长会话：把本轮消息 record_id 写入 session_messages，更新 context.recent（超 80% 预算时触发摘要压缩）。
       - 对话记忆抽取：调轻量模型从本轮对话抽取新 facts（source='dialog'）、edges、relations（source='self'，拦截'主人'）、attitudes（source='self'），调 memory.write 落盘。
    """
```

---

### 5.2 人格模块实现（`persona_manager.py`，对应底座 4.6）

人格模块管理每个人格的身份设定文件、历史版本、演化日志、日记、实时情绪状态、轻模式自发想法与睡眠状态机。同一人格的设定文件使用进程内异步读写锁（`AsyncRWLock`）保护，支持多会话并发读、反思更新时独占写。

#### 5.2.1 目录结构与数据库表结构

每个人格拥有独立目录 `runtime_data/bot_core/personas/{persona_id}/`：

```text
runtime_data/bot_core/personas/{persona_id}/
├── identity.md             # 身份设定（含 <!-- core -->...<!-- /core --> 永冻保护段）
├── style.md                # 表达风格（口癖、语气、句式）
├── values.md               # 价值观与处事原则
├── interests.md            # 兴趣领域与近期关注话题
├── evolution_log.md        # 演化日志（append-only，记录每次修改时间、文件、原因与前后摘要，不注入提示词）
├── diaries/                # 日记目录（按 YYYY-MM-DD.md 落盘，作为客观事实供反思与抽记忆）
└── persona_state.db        # 存放设定历史快照、睡眠状态机、暂存想法与待处理消息
```

`persona_state.db` 表结构：

```sql
-- 1. 人格设定历史版本快照表（对应底座 4.6.2，每次设定变更产生新版本快照，全量保留供回溯与回滚）
CREATE TABLE IF NOT EXISTS persona_versions (
    version INTEGER PRIMARY KEY AUTOINCREMENT,
    persona_id TEXT NOT NULL,
    based_on INTEGER,               -- 基于哪个旧版本号修改（初始种子为 NULL）
    files_json TEXT NOT NULL,       -- 该版本 4 个设定文件（identity/style/values/interests）完整内容快照 JSON
    reason TEXT NOT NULL,           -- 触发原因：'seed'(初始种子) | 'reflection'(定期反思) | 'manual'(手动修改) | 'rollback'(回滚)
    summary TEXT NOT NULL,          -- 本次变更摘要
    ts REAL NOT NULL
);

-- 2. 轻模式暂存想法表（对应底座 4.6.3，写日记闭环成功后清空）
CREATE TABLE IF NOT EXISTS staged_thoughts (
    thought_id INTEGER PRIMARY KEY AUTOINCREMENT,
    persona_id TEXT NOT NULL,
    content TEXT NOT NULL,          -- 轻模式产出的自发想法内容
    trigger_source TEXT NOT NULL,   -- 'timer'(高频定时) | 'observation'(高优观察事件)
    ts REAL NOT NULL
);

-- 3. 睡眠状态与暂存消息表（对应底座 4.6.5）
CREATE TABLE IF NOT EXISTS sleep_state (
    persona_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'awake',        -- 'awake'(醒着) | 'sleep'(睡眠)
    sleep_window TEXT NOT NULL DEFAULT '{"start":"23:30","end":"07:30"}', -- 可配作息时段 JSON
    sleep_since REAL,
    wake_triggers_json TEXT NOT NULL,            -- 唤醒条件配置 JSON（被@、特定人消息、紧急关键词等）
    pending_msgs_json TEXT NOT NULL DEFAULT '[]' -- 睡眠期间收到的未唤醒消息列表 JSON
);
```

#### 5.2.2 重模式定期反思、三道硬校验与历史版本回滚（对应底座 4.6.2）

定期反思（默认每日凌晨或达到指定对话轮数触发，在 `modules/bot_core/main.py` 挂接每日反思、15~30 分钟自发想法与睡眠时段自动切换三个 `asyncio` 后台定时循环）在独立背景任务中经组装层调主力大模型执行，包含**写日记四步闭环**（`PersonaManager` 默认绑定组装层的反思记忆抽取钩子）、**设定文件修改三道校验**与**历史版本管理**：

1. **写日记四步闭环（原子顺序）**：
   - **Step 1**：汇总当日客观记录、记忆变化与 `staged_thoughts` 暂存想法，生成日记正文写入 `diaries/YYYY-MM-DD.md`。
   - **Step 2**：调组装层从日记正文抽取新的 `facts`（标记 `source = "diary"`）、`edges`、`relations`、`attitudes`，调 `memory.write` 入库。
   - **Step 3**：步骤 1 和 2 全部成功后，清空 `staged_thoughts` 表中已消费的暂存想法。
   - **Step 4**：若任一步失败，保留 `staged_thoughts` 不清，记录错误日志并在下个周期自动重试。
2. **设定文件修改三道硬校验（未通过则静默丢弃修改，不告知大模型防止对抗绕过）**：
   - **校验 ①（`core` 永冻段保护）**：用正则提取修改前后 `identity.md` 中所有 `<!-- core -->([\s\S]*?)<!-- /core -->` 块，逐字比对 SHA-256；若有任何一处 `core` 段被改动或删除，**立即静默拒绝整次修改**（记 `evolution_log.md` 状态为 `rejected`）。
   - **校验 ②（单文件字数上限）**：检查新文件字符数是否超过 `config/personas/{persona_id}.yaml` 设定的上限（默认每文件 2000 字）；超限则静默拒绝（记 `rejected`）。
   - **校验 ③（语义漂移阈值）**：调本地小模型服务计算修改前文件与原始种子设定文件（`version = 1`）、以及修改前后文本的 1024 维语义向量余弦相似度 $\text{CosSim}$；若单次改动相似度低于 `min_step_similarity`（默认 `0.82`）或距初始种子相似度低于 `min_seed_similarity`（默认 `0.70`），判定为过度漂移，静默暂存或拒绝（记 `held` 或 `rejected`，写明卡在哪道校验）。
   - **通过后落盘（`committed`）**：获取写锁 -> 写入新文件 -> 将新版本快照（含 `based_on`）存入 `persona_versions` -> 追加记录（含 `version`、`status="committed"`、修改原因与前后摘要）到 `evolution_log.md` -> 释放写锁。
3. **历史版本回溯与回滚（`rollback_version(persona_id, target_version)`）**：
   - 支持按版本号或时间查询 `persona_versions` 快照及版本间差异。
   - 执行回滚时：获取写锁 -> 先把回滚前的当前设定存为一条快照 -> 将 `target_version` 的 `files_json` 覆盖写回 4 个设定文件 -> 生成新版本号写入 `persona_versions`（`based_on = target_version`，`reason = "rollback"`） -> 追加记录到 `evolution_log.md`。回滚操作不走三道校验。

#### 5.2.3 轻模式自发想法、情绪推送与同一人关联管理（对应底座 4.6.3 ~ 4.6.6）

规则：

- **轻模式自发想法（`4.6.3`）**：
  - **触发源**：① 高频定时器（如每 15~30 分钟，且人格处于 `awake` 状态）；② 收到桌宠推来的高优观察事件（动态协议 `"desktop_pet.1"`）。
  - **两阶段执行**：先调轻量模型快速判断状态，产出 `{emotion_delta, stage_thought, want_to_act}`：
    - 更新内存情绪状态；若情绪发生显著变化（或距上次推送超 1 秒节流窗口），封装动态协议信包 `"bot.1"`（`{persona_id, emotions, ts}`）推给 `desktop_pet`。
    - 若有 `stage_thought`，写入 `staged_thoughts` 表留待写日记消费。
    - 若 `want_to_act == True`（产生主动发言或动作意图），将意图交给组装层走完整上下文组装与主大模型循环，由主大模型调 `say`（发 QQ）或 `desktop_whisper`（桌宠嘀咕）。
- **睡眠状态机（`4.6.5`）**：
  - 按 `sleep_window` 作息时段自动切换 `sleep` / `awake` 状态：到睡眠时段自动进入 `sleep`；在睡眠时段内收到满足 `wake_triggers` 的消息临时醒来处理该消息，处理完若仍在睡眠时段则睡回去；到醒着时段自然醒并一次性处理 `pending_msgs_json` 中全部暂存消息。
- **同一人关联管理（`4.6.6`）**：
  - 当大模型判断两个跨平台账号属同一人（或误判需撤销）并调用人格动作时，人格模块按固定顺序协调：
    - **建立关联（`persona.link_same_person`）**：先调 `data.link_identity(account_a, account_b)` 写数据存储模块 -> 再调记忆组件内部动作 `memory.merge_profile(account_a, account_b)` 归并画像。
    - **撤销关联（`persona.unlink_same_person`）**：先调 `data.unlink_identity(account_a, account_b)` 删关联边 -> 再调 `memory.split_profile(account_a, account_b)` 拆分画像。

---

### 5.3 预置原生工具与运行时校验层（`native_tools.py` & `validators.py`，对应工具架构第 4 章）

原生工具由组装层在进程内直接执行、不走信包，按白名单注入。执行前必须经过 `validators.py` 校验入参。

#### 5.3.1 运行时校验器（`validators.py`，对应工具架构 4.6）

```python
class ToolInputValidator:
    @staticmethod
    def validate_url(url: str, allowed_domains: list[str] | None = None) -> None:
        """
        网络校验（用于 web_search / fetch_url 及 URL 类媒体引用）：
        1. 仅允许 http:// 与 https:// 协议（但本地小模型服务仅限内置客户端调，外部 URL 严禁指向内网）。
        2. 解析 hostname 并通过 socket.getaddrinfo 解析全部 IP（防 DNS 重绑定）：
           拦截 loopback (127.0.0.0/8, ::1)、私网 (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16)、
           链路本地与云元数据地址 (169.254.0.0/16)、多播与保留地址。
        3. 若配置了 allowed_domains 白名单，校验 hostname 匹配。
        校验失败抛出 ToolValidationError("网址属内网或不允许访问") 返回给大模型。
        """

    @staticmethod
    def validate_path(file_path: str, allowed_roots: list[Path]) -> Path:
        """
        路径校验（用于 recognize_image / transcribe_audio 的本地路径入参）：
        1. Path(file_path).resolve(strict=True) 解析真实绝对路径（消除 .. 与 Windows 符号链接/目录联接 Junction 逃逸）。
        2. 校验 resolved_path.is_relative_to(root) 至少命中一个 allowed_roots。
        校验失败抛出 ToolValidationError("文件路径越权") 返回给大模型。
        """
```

#### 5.3.2 四个预置原生工具实现（对应工具架构 4.2 ~ 4.5）

1. **识图（`recognize_image`）**：
   - 入参：`{image_ref: {type: "attachment" | "url" | "path", ref: str}, ask?: str}`。
   - 实现：按 `image_ref.type` 取图（`attachment` 调 `file.read`、`url` 过 `validate_url` 拉取、`path` 过 `validate_path` 读取），对同一 `ref` 缓存解码后的图片字节；调本机 `http://127.0.0.1:18791/v1/vision/recognize`（`Qwen2.5-VL-7B-Instruct` AWQ）。不带 `ask` 返回 `{description, ocr, scene, objects}`；带 `ask` 返回 `{answer}`。
2. **识音（`transcribe_audio`）**：
   - 入参：`{audio_ref: {type: "attachment" | "url" | "path", ref: str}}`。
   - 实现：取音频字节后调本机 `http://127.0.0.1:18791/v1/audio/transcribe`（`SenseVoiceSmall` CUDA），返回 `{text}`。
3. **联网搜索（`web_search`）**：
   - 入参：`{query: str, limit?: int (默认 5)}`。
   - 实现：若 `len(query) > 50`，先调轻量模型提炼为精简搜索关键词；调配置的搜索引擎 API（如 Bing / Tavily / SearXNG），返回 `{results: [{title, snippet, url}]}`。
4. **取网页（`fetch_url`）**：
   - 入参：`{url: str}`。
   - 实现：先过 `ToolInputValidator.validate_url(url)`（每次 HTTP 重定向目标也必须重新过 `validate_url` 防重定向 SSRF）；用 `httpx.AsyncClient(timeout=15.0)` 抓取 HTML，用 `readability-lxml` + `beautifulsoup4` 抽取标题与正文纯文本返回 `{title, content}`。

---

### 5.4 人格自建工具与 Windows Job Object 沙盒（`selfbuilt_tools.py` & `sandbox_win32.py`，对应工具架构第 5 章）

人格自建工具支持人格在运行时通过 `create_tool`（生成持久工具）或 `exec_code`（一次性执行）运行 Python 代码，并通过 `list_my_tools` 查看、`retire_tool` 注销。

#### 5.4.1 数据库表结构与目录隔离（对应工具架构 5.3）

注册表位于 `runtime_data/bot_core/selfbuilt_tools.db`，每个持久工具分配独立工作目录 `runtime_data/bot_core/selfbuilt_workspaces/{persona_id}/{tool_id}/`（`exec_code` 使用临时目录，执行完立即 `shutil.rmtree` 清理）。

```sql
CREATE TABLE IF NOT EXISTS selfbuilt_tools (
    tool_id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL,       -- persona-scoped：仅创建它的人格可见可用
    description TEXT NOT NULL,
    code TEXT NOT NULL,             -- 通过 AST 黑名单审查的 Python 源码
    contract_json TEXT NOT NULL,    -- 工具契约 JSON（params, returns），直接作为大模型工具定义
    config_json TEXT NOT NULL,      -- 资源上限覆盖与网络白名单域名 JSON
    work_dir TEXT NOT NULL,         -- 专属工作目录绝对路径
    created_ts REAL NOT NULL,
    expire_at REAL,                 -- NULL 表示永久有效，到期自动置 retired
    status TEXT NOT NULL DEFAULT 'active' -- 'active' | 'retired'
);
CREATE INDEX IF NOT EXISTS idx_selfbuilt_persona_status ON selfbuilt_tools(persona_id, status);
```

#### 5.4.2 第一道防线：Python AST 静态黑名单审查（`ast_scanner.py`，对应工具架构 5.2）

在 `create_tool` 注册时及 `exec_code` 每次执行前，使用 Python 标准库 `ast.parse(code)` 扫描语法树，命中以下任一规则直接返回拒绝原因给大模型（供其修改代码重试）：

- **禁止导入的模块（`Import` / `ImportFrom`）**：`os`, `sys`, `subprocess`, `shutil`, `socket`, `ctypes`, `winreg`, `multiprocessing`, `threading`, `signal`, `importlib`, `builtins`, `pty`, `pathlib`, ` inspect`, `pickle`, `marshal`。
- **禁止调用的内置函数/属性（`Call` / `Attribute`）**：`eval`, `exec`, `compile`, `__import__`, `getattr`, `setattr`, `delattr`, `globals`, `locals`, `vars`, `breakpoint`, `input`, 以及任何以双下划线 `__` 开头的属性访问（如 `__subclasses__`, `__globals__`, `__builtins__`，防止沙盒逃逸）。

#### 5.4.3 第二道防线：Windows 原生 Job Object + 受限子进程沙盒（`sandbox_win32.py`，对应工具架构 5.1）

Windows 没有 Linux 的 `seccomp`/`rlimit`，必须使用 **Windows Win32 Job Object API（通过主进程 `ctypes.windll.kernel32` 调用）** 实现硬性的 CPU 时间、内存峰值、子进程派生限制与墙钟超时强杀：

```python
# modules/bot_core/sandbox_win32.py 核心执行流程
"""
1. 每次调用按需启动独立 Python 子进程（不搞常驻进程池），工作目录 cwd 设为该工具专属 work_dir：
   - 必须使用 getattr(sys, "_base_executable", sys.executable) 直接启动基础解释器（Windows 下 venv\Scripts\python.exe 是重定向启动桩，会再派生子进程并触发 ActiveProcessLimit = 1 拦截报错 exit 101）。
   - creationflags = CREATE_NO_WINDOW | CREATE_SUSPENDED | CREATE_BREAKAWAY_FROM_JOB
2. 创建匿名 Windows Job Object (CreateJobObjectW) 并调用 SetInformationJobObject 配置 JOBOBJECT_EXTENDED_LIMIT_INFORMATION：
   - BasicLimitInformation.LimitFlags = (
         JOB_OBJECT_LIMIT_ACTIVE_PROCESS      # 限制活跃进程数 = 1（严禁工具再 fork/spawn 子进程）
       | JOB_OBJECT_LIMIT_PROCESS_TIME        # 限制单进程用户态 CPU 时间上限（默认 5 秒 = 5 * 10^7 个 100ns）
       | JOB_OBJECT_LIMIT_PROCESS_MEMORY      # 限制单进程峰值提交内存上限（默认 256 MB）
       | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE   # Job 句柄关闭时内核强制终止进程树
       | JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
     )
   - BasicLimitInformation.ActiveProcessLimit = 1
   - ProcessMemoryLimit = memory_mb * 1024 * 1024
3. 调用 AssignProcessToJobObject(hJob, hProcess) 绑定后，ResumeThread 恢复子进程运行。
4. 子进程入口 wrapper.py 在执行用户函数前安装 Python 审计钩子 sys.addaudithook(_sandbox_audit_hook)：
   - 拦截 "open" 事件：Windows 路径比较前统一 .lower() 归一化大小写；写操作严格仅允许当前 work_dir 目录内，读操作允许 work_dir 与 Python 标准库/安装目录前缀（但严禁读取沙盒引导脚本自身），否则抛 PermissionError。
   - 拦截 "socket.*" 事件：默认禁止一切网络套接字连接；若工具 config_json 配置了 allowed_domains，仅允许连接白名单域名或本机小模型服务 127.0.0.1:18791。
   - 拦截 "os.system" / "subprocess.Popen" 等一切进程创建事件。
5. 主进程通过 asyncio.wait_for(..., timeout=wall_time_sec) 等待 stdout 结果（默认墙钟上限 10 秒）；
   超时或执行完毕立即调用 TerminateJobObject(hJob, 1) + CloseHandle(hJob)，确保无任何残留僵尸进程。
"""
```

#### 5.4.4 四个自建工具管理动作（对应工具架构 5.6 ~ 5.9）

```python
selfbuilt_tool_actions = {
    "create_tool": {
        "params": {"description": "str", "expire_at": "float | None"},
        "returns": {"tool_id": "str", "status": "'registered' | 'rejected'", "reason": "str?"},
    },
    "exec_code": {
        "params": {"code": "str"},
        "returns": {"result": "str"},
    },
    "list_my_tools": {
        "params": {"status": "'active' | 'retired' (默认 'active')"},
        "returns": {"tools": "list[dict]"},
    },
    "retire_tool": {
        "params": {"tool_id": "str"},
        "returns": {"status": "'retired'"},
    },
}
```

---

## 第6章 平台适配 SDK 模块实现 —— QQ 来源 SDK 与桌宠 SDK

平台适配 SDK 均作为底座的**独立外部模块进程**运行，通过本地 WebSocket（`ws://127.0.0.1:18790`）与数据流转中心通信。**严禁**在 SDK 进程内调大模型、写记忆、存消息留痕或碰人格设定文件。

---

### 6.1 QQ 来源 SDK 实现（`modules/qq_sdk/`，`module_id = "qq_sdk"`，对应 `general-personality-bot-qq-sdk-arch.md`）

QQ 来源 SDK 负责对接多个 OneBot v11 实例（Windows 下推荐使用 NapCatQQ 或 Lagrange.OneBot 反向 WebSocket），完成前置过滤、OneBot 事件转 `proto.message` 信包（含群多对多扇出与附件转存）、以及按账号路由执行发消息和社交管理动作。

#### 6.1.1 配置文件结构（`config/qq_sdk.yaml`）

```yaml
# config/qq_sdk.yaml — 对应 QQ SDK 架构第 5 章
reverse_ws_host: "127.0.0.1"
reverse_ws_port: 18792              # OneBot 客户端反向连接端口（按 X-Self-ID 区分多账号实例）

# 5.1 账号绑定：一账号一人格（私聊及好友请求按 self_id 路由）
account_bindings:
  "10001": "persona_alpha"
  "10002": "persona_beta"

# 5.2 群绑定：群 <-> 人格多对多（一条群消息按列表扇出多条 proto.message 信包）
group_bindings:
  "900001": ["persona_alpha", "persona_beta"]
  "900002": ["persona_alpha"]

# 5.3 高危社交动作开关（默认全 false 不注册；开启后才向数据流转中心注册暴露）
social_action_config:
  kick_member: false
  mute_member: false
  mute_all: false
  set_admin: false
  leave_group: false
  at_all: false                     # 控制 say / send_media 是否暴露并允许 at_all=true 参数

# 5.4 前置过滤配置
filter_config:
  system_msg: true                  # 过滤群系统提示、灰字通知
  pure_emoji: false                 # 是否过滤纯表情消息
  self_echo: true                   # 过滤机器人自身账号发出的消息回显

# 3.6 发送节奏控制
pacing_config:
  base_delay_ms: 400                # 多句连续发送的基础间隔
  ms_per_char: 35                   # 模拟打字耗时（每字毫秒数，上限 2500ms）
```

#### 6.1.2 OneBot 多实例连接管理与入站转换流水线（对应 QQ SDK 架构第 2 章）

```python
class QQSDKService:
    """
    1. 多实例连接池：
       维护 self.bot_conns: dict[str, WebSocketServerProtocol] (key = self_id)。
       OneBot 实例连入 reverse_ws_port 时，从 HTTP Header 'X-Self-ID' 读取 QQ 号登记连接，处理心跳与断线清理。
    2. 入站前置过滤 (2.4)：
       - 若 post_type == 'meta_event'：仅更新心跳，直接丢弃。
       - 若 filter_config.self_echo 为真且 sender.user_id 在 account_bindings 的 self_id 集合中：直接丢弃。
       - 若 filter_config.system_msg 为真且属系统通知事件：直接丢弃。
       - 若 filter_config.pure_emoji 为真且 message 段仅含 face：直接丢弃。
    3. 附件转存与消息段映射 (2.2 & 2.5)：
       遍历 OneBot message 数组映射为底座标准 segments：
       - text -> {"type": "text", "content": data["text"]}
       - at   -> {"type": "mention", "target": str(data["qq"])}
       - reply-> {"type": "quote", "message_id": str(data["id"])}
       - image / record(语音) / video / file ->
         先向 file 模块发送 proto.action 调用 file.fetch(source=data["url"] 或 data["file"])，
         拿到返回的 handle 后填入 {"type": "file", "file_type": "image|audio|video|doc", "file_ref": handle}。
         （QQ SDK 严禁自己落盘存文件，也严禁转写语音）。
    4. 请求事件转换 (2.2)：
       - post_type == 'request' 且 request_type == 'friend' ->
         转 scene = 'friend_request'，segments 含验证信息 comment 与 flag (作为 request_id)。
       - post_type == 'request' 且 request_type == 'group' (sub_type in ('add', 'invite')) ->
         转 scene = 'group_request'，segments 含验证信息与 flag (作为 request_id)。
    5. 路由与群扇出 (2.3)：
       - 私聊 / 好友请求：按收到事件的 self_id 查 account_bindings[self_id] 得单个目标 persona_id，发 1 条 proto.message 信包。
       - 群聊 / 加群请求：按 group_id 查 group_bindings[group_id] 得目标人格列表；若该群绑定了多个人格，去重后按每个 persona_id 扇出 1 条独立的 proto.message 信包（receiver.ref = persona_id，raw.self_id 填入该人格对应的 self_id），逐条推给数据流转中心。
    """
```

#### 6.1.3 动作动态注册、节奏队列与执行（对应 QQ SDK 架构第 3、4、6 章）

规则：

- **启动时按配置组装注册动作清单（`6.4`）**：
  - **发消息类（4 个必注册）**：`say`、`send_media`、`send_emoji`、`send_file`。若 `social_action_config.at_all == False`，则 `say` 与 `send_media` 的契约 `params` 中不包含 `at_all` 字段，且执行时若收到 `at_all=True` 直接拒绝返回错误。
  - **低危社交动作（8 个默认必注册）**：`agree_friend_request`、`add_friend`、`agree_group_request`、`delete_msg`、`poke`、`get_group_members`、`get_group_info`、`get_user_info`。
  - **高危社交动作（5 个按开关注册）**：仅将 `social_action_config` 中值为 `true` 的动作（`kick_member`、`mute_member`、`mute_all`、`set_admin`、`leave_group`）加入向数据流转中心发送的 `hub.register` 清单；未开启的不注册（大模型调用 `list_actions(module="qq_sdk")` 时完全看不到）。
- **单渠道顺序发送队列与打字机节奏（`3.6`）**：
  - 针对发消息类动作（`say`、`send_media`、`send_emoji`、`send_file`），SDK 内部按 `(self_id, channel_ref)` 维护独立的 `asyncio.Queue` 串行消费协程。
  - 同一渠道连续收到多条发送动作信包时，严格按入队顺序依次计算延迟 `delay = min(2.5, base_delay_ms / 1000 + len(text) * ms_per_char / 1000)` 后调 OneBot 接口发送，保证多句回复顺序不乱且节奏自然。
- **媒体与文件读取发送（`3.3` ~ `3.5`）**：
  - 执行 `send_media`、`send_emoji(emoji_type="sticker")`、`send_file` 时，若传入的是文件模块 `handle`（或通过 `emoji.get` 拿到的 `file_handle`），QQ SDK 先调 `file.read(handle)` 获取本地缓存路径或字节流，再通过 OneBot `file://` 或 base64 发送给 QQ，SDK 自身不留存副本。

#### 6.1.4 QQ 来源 SDK 动作契约汇总（严格对齐 QQ SDK 架构第 3、4 章）

```python
qq_sdk_actions = {
    # --- 第 3 章：发消息类（默认全暴露） ---
    "say": {
        "params": {"channel_ref": "str", "self_id": "str", "text": "str", "at": "list[str]?", "at_all": "bool? (仅高危开关开启时暴露)"},
        "returns": {"msg_id": "str", "status": "str"},
    },
    "send_media": {
        "params": {"channel_ref": "str", "self_id": "str", "media_type": "'image'|'video'|'audio'", "media_ref": "dict", "at_all": "bool? (仅高危开关开启时暴露)"},
        "returns": {"msg_id": "str", "status": "str"},
    },
    "send_emoji": {
        "params": {"channel_ref": "str", "self_id": "str", "emoji_type": "'face'|'sticker'", "emoji_ref": "str"},
        "returns": {"msg_id": "str", "status": "str"},
    },
    "send_file": {
        "params": {"channel_ref": "str", "self_id": "str", "file_ref": "dict", "file_name": "str"},
        "returns": {"msg_id": "str", "status": "str"},
    },
    # --- 第 4 章：低危社交管理（默认全暴露） ---
    "agree_friend_request": {
        "params": {"self_id": "str", "request_id": "str", "action": "'agree'|'refuse'"},
        "returns": {"status": "str"},
    },
    "add_friend": {
        "params": {"self_id": "str", "user_id": "str", "comment": "str?"},
        "returns": {"status": "str"},
    },
    "agree_group_request": {
        "params": {"self_id": "str", "request_id": "str", "action": "'agree'|'refuse'"},
        "returns": {"status": "str"},
    },
    "delete_msg": {
        "params": {"self_id": "str", "msg_id": "str"},
        "returns": {"status": "str"},
    },
    "poke": {
        "params": {"self_id": "str", "channel_ref": "str", "user_id": "str"},
        "returns": {"status": "str"},
    },
    "get_group_members": {
        "params": {"self_id": "str", "group_id": "str"},
        "returns": {"members": "list[dict]"},
    },
    "get_group_info": {
        "params": {"self_id": "str", "group_id": "str"},
        "returns": {"group_name": "str", "member_count": "int", "owner_id": "str"},
    },
    "get_user_info": {
        "params": {"self_id": "str", "user_id": "str"},
        "returns": {"nickname": "str", "avatar": "str"},
    },
    # --- 第 4 章：高危社交管理（默认不注册，仅 social_action_config 开启项注册） ---
    "kick_member": {
        "params": {"self_id": "str", "group_id": "str", "user_id": "str"},
        "returns": {"status": "str"},
    },
    "mute_member": {
        "params": {"self_id": "str", "group_id": "str", "user_id": "str", "duration": "int"},
        "returns": {"status": "str"},
    },
    "mute_all": {
        "params": {"self_id": "str", "group_id": "str", "enable": "bool"},
        "returns": {"status": "str"},
    },
    "set_admin": {
        "params": {"self_id": "str", "group_id": "str", "user_id": "str", "enable": "bool"},
        "returns": {"status": "str"},
    },
    "leave_group": {
        "params": {"self_id": "str", "group_id": "str"},
        "returns": {"status": "str"},
    },
}
```

---

### 6.2 桌宠 SDK 实现（`modules/desktop_pet/`，`module_id = "desktop_pet"`，对应 `general-personality-bot-desktop-pet-sdk-arch.md`）

桌宠 SDK 基于开源 `dsh-pet` fork 改造，运行在 Windows 桌面会话中，内部包含**桌宠皮（`pet_skin.py`）**与**屏幕观察（`screen_observer.py`）**两个进程内组件，通过 `qasync` 将 PySide6 Qt 事件循环与 `asyncio` WebSocket 信包客户端融合在单进程内。

#### 6.2.1 基于 `dsh-pet` 的改造清单与硬性裁剪（对应桌宠 SDK 架构第 8 章）

1. **必须保留（`8.2`）**：PySide6 透明无边框置顶窗口（`Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.WA_TranslucentBackground`）、帧动画/Live2D 渲染管线、本地立绘/动作/音效资产加载器、鼠标拖拽与右键菜单基础交互。
2. **必须彻底删除（`8.4` & `8.5` 防偏移红线）**：
   - 物理删除 `dsh-pet` 原项目内一切 `openai` / ` requests` 调 LLM 对话的代码文件与提示词模板。
   - 物理删除 `dsh-pet` 原项目内一切本地聊天历史保存、好感度/记忆存储代码。
   - **代码审查门禁**：`modules/desktop_pet/` 目录下严禁出现任何访问 `runtime_data/bot_core/` 或大模型 API 的导入语句。
3. **配置文件（`config/desktop_pet.yaml`）**：
   ```yaml
   channel_ref: "desktop_main"         # 桌宠实例标识
   owner_ref: "master_desktop"         # 桌面主人用户标识
   owner_name: "主人"
   personas_visible:                   # 2.4 一皮挂多人格列表
     - "persona_alpha"
     - "persona_beta"
   skin_assets:                        # 2.3 皮资产按人格映射（声线/表情集/气泡样式，不进人格设定文件）
     persona_alpha: "assets/skins/alpha/"
     persona_beta: "assets/skins/beta/"
   observer_config:
     idle_threshold_sec: 180           # 键鼠无操作判定 idle 阈值
     scene_sample_interval_sec: 30     # 屏幕场景采样间隔
   ```

#### 6.2.2 桌宠皮组件：对话入口、单向嘀咕气泡与情绪驱动（对应桌宠 SDK 架构第 2、4 章）

```python
class DesktopPetSkinWidget(QWidget):
    """
    1. 对话入口与多人格扇出 (2.1 & 2.4)：
       用户点击气泡或按全局快捷键 (Alt+Space) 弹出输入框提交文本 text 时：
       遍历 config.personas_visible 中的每个 persona_id，各自构造一条 proto.message 信包
       (platform="desktop", scene="private", session_id=channel_ref, sender.ref=owner_ref,
        receiver.ref=persona_id, segments=[{"type": "text", "content": text}])，
       逐条发往数据流转中心 (to_module="bot")。
    2. 嘀咕执行 (desktop_whisper，2.2)：
       收到来自 bot 的 proto.action(action="desktop_whisper") 时：
       - 切换到 params["persona_id"] 对应的皮立绘/表情集；
       - 在桌宠头顶渲染半透明、小字号、短停留（默认 4.5 秒淡出）的嘀咕气泡展示 params["text"]；
       - 单向结束：因为 desktop_whisper 契约声明 returns = None，桌宠皮渲染后直接结束，
         不发 proto.action（kind="response"） 回喂信包，不触发大模型下一轮思考。
    3. 机器人主对话回复展示：
       桌宠 SDK 同时支持注册常规桌面回复动作或消费发往 desktop_main 的回复文本，在主对话气泡（不透明、长停留）中展示。
    4. 情绪消费驱动动画 (4.2 & 2.3)：
       收到来自 bot 的动态协议信包 (type="bot.1" 即情绪推送协议) 时：
       读取 payload = {persona_id, emotions, ts}，将对应人格的当前情绪映射为动画状态机动作（如开心->雀跃帧、困倦->打哈欠帧）。
    """
```

对外动作（向数据流转中心注册，严格对齐桌宠 SDK 架构 2.2）：

```python
desktop_pet_actions = {
    "desktop_whisper": {
        "params": {
            "persona_id": "str",        # 嘀咕的人格
            "channel_ref": "str",       # 桌宠标识
            "text": "str",              # 嘀咕内容（如 "（小声）好困"）
            "channel_hint": "str?",     # 可选：气泡样式提示
        },
        "returns": None,                # 单向输出动作，无出参，不回喂大模型
    }
}
```

#### 6.2.3 屏幕观察组件与敏感度双路由（对应桌宠 SDK 架构第 3 章）

屏幕观察器在 Windows 下采集四类观察事件，严格由发布者（`ScreenObserver`）锁定 `sensitivity` 字段：

```python
class ScreenObserver(QObject):
    # 进程内 Qt 信号：仅发射 sensitivity == "public" 的观察事件给 DesktopPetSkinWidget 做低延迟动画反应
    public_observation_signal = Signal(dict)

    """
    四类观察采集与敏感度硬分级 (3.1 & 3.2)：
    1. gaze (注视，sensitivity = "public")：
       检测鼠标光标悬停/靠近桌宠窗口区域或摄像头视线朝向，生成：
       {"origin": "observation", "kind": "gaze", "content": {"looking": True, "direction": "pet"}, "sensitivity": "public", "ts": now}
    2. posture (姿态，sensitivity = "public")：
       通过摄像头轻量姿态检测或活动状态判定用户坐姿/离开，生成 sensitivity="public" 事件。
    3. idle (空闲，sensitivity = "public")：
       调用 Windows Win32 API ctypes.windll.user32.GetLastInputInfo 获取系统键鼠空闲时长，
       超过阈值时生成 {"origin": "observation", "kind": "idle", "content": {"idle_seconds": sec}, "sensitivity": "public", "ts": now}。
    4. screen_scene (屏幕场景，sensitivity = "private" 强制锁定)：
       调用 Win32 GetForegroundWindow + GetWindowTextW + GetWindowThreadProcessId 获取当前前台窗口标题与进程名
       （可选截屏交本地小模型识图概括场景），生成：
       {"origin": "observation", "kind": "screen_scene", "content": {"app": app_name, "title": win_title, "summary": ...}, "sensitivity": "private", "ts": now}。

    双路由分发规则 (3.3 & 7.4)：
    - 若 event["sensitivity"] == "public"：
      ① 触发 self.public_observation_signal.emit(event)，桌宠皮进程内直接订阅做即时反应（如被注视->脸红/歪头，idle->打盹，不走信包，零延迟）；
      ② 同时封装进动态协议信包（type = 动态注册的 "desktop_pet.1"，from_module = "desktop_pet", to_module = "bot"）推给机器人。
    - 若 event["sensitivity"] == "private"：
      严禁触发 public_observation_signal（不给桌宠动画引擎），只封装进动态协议信包推给机器人内部消化（背景注入 + 高优触发轻模式自发想法）。
    """
```

#### 6.2.4 跨进程四条数据流与独立启停（对应桌宠 SDK 架构第 4、6 章）

1. **动态协议注册（对齐底座 `1.3.2`）**：
   - `desktop_pet` 进程启动连上数据流转中心后，除发送 `hub.register` 注册 `desktop_whisper` 动作外，调用 `hub.register_protocol` 注册观察事件动态协议（拿到编号如 `"desktop_pet.1"`）。
   - `bot` 进程启动连上数据流转中心后，调用 `hub.register_protocol` 注册情绪推送动态协议（拿到编号如 `"bot.1"`），在人格情绪显著变化时按最多每秒 1 次的节流频率向 `desktop_pet` 单向推送 `emotion_packet = {persona_id, emotions, ts}`。
2. **独立启停保证（`6.1` & `6.2`）**：
   - `desktop_pet` 进程随时可单独启动或退出。退出时数据流转中心检测到 WebSocket 断开，自动从在线模块表移除 `desktop_pet` 及其 `desktop_whisper` 动作：
     - `bot` 组装层在构造 Breakpoint 2 在线模块清单时不再包含 `desktop_pet`，大模型不再调用 `desktop_whisper`；
     - `bot` 停止向 `desktop_pet` 推送情绪信包；
     - `qq_sdk` 等其他渠道的对话与人格演化完全不受影响。

---

## 第7章 本地小模型服务与 Windows 多进程启动守护

本章规定跑在目标机器（Intel i5-12600KF + NVIDIA RTX 4070 Ti Super 16GB VRAM + 32GB RAM + 4TB SSD，Windows 11）上的**本地小模型推理服务（`services/local_models/`）**与**全系统多进程编排守护脚本（`scripts/launcher.py`）**。

---

### 7.1 本地小模型服务实现（`services/local_models/`，对应工具架构 4.1）

本地小模型服务作为独立 FastAPI + Uvicorn 进程常驻本机 `http://127.0.0.1:18791`，统一托管**语义向量（Embedding）**、**语音识别（ASR）**、**多模态识图（VLM）**三个模型，避免各模块重复加载挤爆显存，同时保证图片、语音与记忆文本无需上传云端。

#### 7.1.1 显存分配预算与模型选型（RTX 4070 Ti Super 16GB VRAM）

| 能力 | 选型模型（HuggingFace / ModelScope） | 精度 / 量化 | 常驻显存占用 | 峰值推理显存 | 消费模块 |
|---|---|---|---|---|---|
| 语义向量 | `BAAI/bge-m3`（输出 1024 维归一化 `float32`） | FP16（`torch.float16`） | ~1.2 GB | ~1.5 GB | `bot`（记忆召回 + 设定漂移校验）、`emoji`（意图检索） |
| 语音转写 | `iic/SenseVoiceSmall`（FunASR） | FP16 CUDA | ~0.8 GB | ~1.1 GB | `bot`（`transcribe_audio` 原生工具） |
| 图像理解 | `Qwen/Qwen2.5-VL-7B-Instruct-AWQ` | 4-bit AWQ（`autoawq` / `vllm`） | ~5.8 GB | ~6.8 GB | `bot`（`recognize_image` 原生工具）、`emoji`（入库打标） |
| **合计** | — | — | **~7.8 GB** | **~9.4 GB** | 预留 **> 6.5 GB** 显存给 Windows 桌面 DWM 与桌宠渲染 |

#### 7.1.2 HTTP 接口规范（`services/local_models/server.py`）

所有接口仅绑定 `127.0.0.1:18791`（严禁监听 `0.0.0.0`），内部使用一把 GPU 推理信号量 `asyncio.Semaphore(2)` 控制并发：

```python
# 1. GET /health
# 返回: {"status": "ok", "models": {"embedding": "bge-m3-v1", "asr": "SenseVoiceSmall", "vlm": "Qwen2.5-VL-7B-AWQ"}, "vram_allocated_mb": 7980}

# 2. POST /v1/embeddings
# 请求: {"texts": list[str], "normalize": True}
# 处理: 调用 FlagEmbedding / sentence_transformers 编码，强制 L2 归一化（确保点积 == 余弦相似度）
# 返回: {"model_version": "bge-m3-v1", "embeddings": list[list[float]]}  # 每条长度固定 1024

# 3. POST /v1/audio/transcribe
# 请求: {"audio_b64": str, "format": "silk|amr|wav|mp3|ogg"}
# 处理: 若为 QQ 常见的 silk / amr 格式，先通过 pilk + ffmpeg 解码重采样为 16kHz 单声道 PCM WAV，再送入 SenseVoiceSmall 推理并清洗情感/事件控制符
# 返回: {"text": str, "language": str}

# 4. POST /v1/vision/recognize
# 请求: {"image_b64": str, "ask": str | None}
# 处理:
#   - 当 ask is None（首次概览模式）：使用固定 JSON Schema 提示词驱动 Qwen2.5-VL 输出 {description, ocr, scene, objects}
#   - 当 ask is not None（追问模式）：将 ask 作为用户问题输入 Qwen2.5-VL，输出自然语言回答 {answer}
# 返回: {"description": ..., "ocr": ..., "scene": ..., "objects": [...]} 或 {"answer": "..."}
```

---

### 7.2 Windows 多进程启动与守护器（`scripts/launcher.py`）

全系统由独立进程组成，通过 `scripts/launcher.py` 按严格拓扑顺序拉起、就绪探测、崩溃自动重启与优雅关停。

#### 7.2.1 进程启动拓扑顺序与就绪门禁

```python
BOOT_SEQUENCE = [
    # Phase 1: 基础通信与本地推理底座
    {"id": "hub",          "cmd": ["python", "-m", "hub.main"],                   "ready_check": "ws://127.0.0.1:18790",          "required": True},
    {"id": "local_models", "cmd": ["python", "-m", "services.local_models.main"], "ready_check": "http://127.0.0.1:18791/health", "required": True},

    # Phase 2: 四个基础外部服务模块（连接 hub 并完成 hub.register）
    {"id": "log",          "cmd": ["python", "-m", "modules.log_store.main"],     "ready_module": "log",                          "required": True},
    {"id": "file",         "cmd": ["python", "-m", "modules.file_store.main"],    "ready_module": "file",                         "required": True},
    {"id": "data",         "cmd": ["python", "-m", "modules.data_store.main"],    "ready_module": "data",                         "required": True},
    {"id": "emoji",        "cmd": ["python", "-m", "modules.emoji_store.main"],   "ready_module": "emoji",                        "required": True},

    # Phase 3: 机器人核心模块（依赖 Phase 1 & 2 全部就绪）
    {"id": "bot",          "cmd": ["python", "-m", "modules.bot_core.main"],      "ready_module": "bot",                          "required": True},

    # Phase 4: 平台适配 SDK（松耦合，可随启动拉起，也可运行时随时单独启停）
    {"id": "qq_sdk",       "cmd": ["python", "-m", "modules.qq_sdk.main"],        "ready_module": "qq_sdk",                       "required": False},
    {"id": "desktop_pet",  "cmd": ["python", "-m", "modules.desktop_pet.main"],   "ready_module": "desktop_pet",                  "required": False},
]
```

规则：

- **首次启动目录与种子自动初始化（Bootstrap）**：
  - 启动时若 `runtime_data/` 或某人格目录 `runtime_data/bot_core/personas/{persona_id}/` 不存在，`launcher.py`（及 `bot` 启动钩子）自动创建目录结构，从 `config/personas/` 复制初始 4 个设定文件（`identity.md`、`style.md`、`values.md`、`interests.md`）并写入 `persona_versions` 的 `version = 1`（`based_on = None`），同时将种子配置中的 `主人` 关系以 `source = "seed"` 写入 `relations` 表。
- **命令行选择性启动**：
  - 支持 `python scripts/launcher.py`（默认拉起全部模块）、`--only <id1,id2>`（仅启动指定模块）、`--without <id1,id2>`（如 `--without qq_sdk` 或 `--without desktop_pet`，跳过指定可选模块）。
  - 项目根目录提供 `requirements.txt`、`start_windows.bat`（自动激活 `.venv` 并调用 `python scripts/launcher.py`）与 `README_RUN.md`。
- **Windows 进程组信号与优雅退出**：
  - 每个子进程启动时传入 `creationflags = subprocess.CREATE_NEW_PROCESS_GROUP`。
  - 当管理员按下 `Ctrl+C` 或执行 `stop` 命令时，`launcher.py` 按**逆序（Phase 4 → Phase 3 → Phase 2 → Phase 1）**向各子进程发送 `signal.CTRL_BREAK_EVENT`，等待最多 5 秒让各 SQLite 连接完成 WAL checkpoint 后退出，超时再 `terminate()`。
- **崩溃自愈**：
  - `launcher.py` 每 2 秒轮询子进程 `poll()` 状态；若某子进程异常退出（非主动关停），记录日志并按指数退避（1s, 2s, 5s, 10s）自动重启该进程；数据流转中心支持模块断线重连后重新 `hub.register` 恢复路由。

---

## 第8章 防偏移实现纪律、分阶段实施顺序与自动化验收测试清单

本章是交给代码实现 AI 的**强制执行契约**。实现 AI 在编写任何代码前必须逐条核对本章红线，严格按 6 个里程碑自底向上开发，每完成一个里程碑必须跑通对应的 `pytest` 验收测试才允许进入下一阶段。

---

### 8.1 严禁偏移的十二条架构铁律（红线检查表）

实现 AI 在生成代码时，**严禁**出现以下任何一种偏移行为：

1. **严禁跨模块直接读写数据库或文件**：
   - `bot` 严禁直接 `sqlite3.connect("runtime_data/data_store/data.db")`；一切客观留痕、用户/群/同一人查询必须发 `proto.action` 信包调 `data` 模块。
   - `qq_sdk` / `desktop_pet` 严禁自己落盘存图片/语音/视频文件，必须调 `file.fetch` / `file.read`。
2. **严禁混淆客观留痕与私有记忆**：
   - 消息留痕与动作留痕只存 `data` 模块（中心自动推副本）；人格的 `facts`、`relations`、`attitudes`、`user_profiles`、白名单、长会话、设定文件、费用记录只存 `bot` 私有目录，绝不走 `data` 模块。
3. **严禁破坏组装层双区结构与三缓存断点顺序**：
   - 必须严格按 `Breakpoint 1（设定 4 文件 + core 记忆 + 情绪）` → `Breakpoint 2（白名单内置工具 + list_actions + 在线模块清单 + 关系与态度 + 活跃长会话标题）` → `Breakpoint 3（召回记忆 + 观察背景 + 激活长会话上下文 + 客观记录 + 当前消息/自发想法 + 剩余预算百分比）` 组装；预算不足时只准在后缀区按“客观记录 → 记忆条目 → 长会话摘要压缩”顺序截断。
4. **严禁将外部模块动作全量硬编码进初始工具表**：
   - 外部工具不走白名单，且初始工具表只注入 `list_actions` 与在线模块名清单，必须由大模型调 `list_actions(module)` 动态发现注入。
5. **严禁把用户画像做成每轮自动预填**：
   - `user_profile` 只能由大模型通过 `profile.query` / `profile.update` 工具自主查改；同一人关联变更时必须调 `memory.merge_profile` / `memory.split_profile` 让大模型整合。
6. **严禁漏掉四路混合召回或物理删除记忆条目**：
   - `memory.query` 必须同时实现“语义向量（`sqlite-vec`）+ BM25（SQLite FTS5）+ 最近记忆 + 记忆边（`fact_edges`）双向联想”四路合并、艾宾浩斯懒计算强化与 MMR 多样性重排（含 `per_subject_cap`）；`facts`、`relations`、`attitudes` 只增不删。
7. **严禁运行时写入或篡改“主人”关系**：
   - `memory.write` 写入 `relations` 时，若 `kind` 为 `主人` 且 `source != "seed"`，必须在代码层硬性拦截丢弃。
8. **严禁违背长会话四态与单向场景隐私规则**：
   - 长会话必须完整实现 `active / activated / inactive / archived` 四态；`private` 场景创建的长会话严禁在 `public` 群聊中激活（除非用户显式确认 `force_cross_scene=True`）；同一参与人同时最多激活 1 个长会话。
9. **严禁绕过人格演化三道硬校验或向大模型暴露校验失败原因**：
   - 重模式修改设定文件前必须校验：① `<!-- core -->...<!-- /core -->` SHA-256 零改动；② 单文件字数上限；③ 距初始种子与上一版本的语义向量相似度阈值。任一不过必须静默丢弃并保留旧版进 `persona_versions`。
10. **严禁对单向动作（`returns = None`）等待回执或回喂大模型**：
    - 如 `desktop_whisper` 声明 `returns = None`，执行端不发 `proto.action（kind="response"）`，调用端不等待、不触发大模型下一轮回喂。
11. **严禁在桌宠 SDK 内调 LLM、写记忆或将 `private` 屏幕场景传给动画引擎**：
    - `screen_scene` 观察事件必须锁定 `sensitivity = "private"`，只推信包给 `bot`，绝不发往进程内 `DesktopPetSkinWidget`。
12. **严禁裸跑自建工具代码**：
    - `create_tool` 与 `exec_code` 必须先过 AST 黑名单扫描，再放入绑定了 Windows Win32 Job Object（限 CPU/内存/活跃进程数=1/关句柄强杀）+ `sys.addaudithook`（限 `work_dir` 与网络域名白名单）的独立子进程中运行。

---

### 8.2 自底向上的六个实施里程碑（Build Order）

实现 AI 必须严格按以下 6 个阶段顺序开发，每完成一个阶段立即运行并通过该阶段的自动化测试：

| 阶段 | 实施范围 | 交付产物与前置条件 |
|---|---|---|
| **M1：公共协议与数据流转中心** | `common/` + `hub/` + `tests/test_m1_hub.py` | 实现信包 Schema 校验、5 个控制接口（`hub.register` / `unregister` / `register_protocol` / `list_modules` / `list_actions`）、4 条内置协议路由、自动向 `data` 推留痕副本、环路检测（`hop_count > 8` 丢弃）。 |
| **M2：本地小模型服务** | `services/local_models/` + `tests/test_m2_local_models.py` | 跑通 `bge-m3`（1024 维向量）、`SenseVoiceSmall`（语音转文字）、`Qwen2.5-VL-7B-AWQ`（概览与追问识图）三个本地 HTTP 接口。 |
| **M3：四个外部基础服务模块** | `modules/log_store/`、`file_store/`、`data_store/`、`emoji_store/` + `tests/test_m3_services.py` | 跑通日志 `tag` 注册制、文件 CAS 去重与读写安全、数据存储（留痕/用户/群/同一人 BFS 连通分量/动态协议建表存取 `define_dataset` & `store`）、表情包库（收录打标/分页列取/向量意图检索）。 |
| **M4：机器人核心私有数据组件** | `modules/bot_core/` 的 `memory_manager.py`、`whitelist.py`、`session_manager.py`、`budget_tracker.py` + `tests/test_m4_bot_data.py` | 跑通记忆四元表、艾宾浩斯懒计算、四路混合召回+MMR、主人关系拦截、画像读写与归并拆分、白名单过滤、长会话四态与单向隐私校验、费用记录。 |
| **M5：组装层、人格演化与 Windows 沙盒** | `modules/bot_core/` 的 `assembler.py`、`persona_manager.py`、`native_tools.py`、`selfbuilt_tools.py`、`sandbox_win32.py` + `tests/test_m5_bot_core.py` | 跑通双区三断点组装与截断、`list_actions` 动态发现、睡眠状态机、写日记四步闭环、设定修改三道硬校验、原生工具 SSRF/路径校验、Windows Job Object 自建工具沙盒。 |
| **M6：QQ SDK、桌宠 SDK 与全链路联调** | `modules/qq_sdk/`、`modules/desktop_pet/`、`scripts/launcher.py` + `tests/test_m6_e2e.py` | 跑通 OneBot 多实例接入、群多对多扇出、高危社交开关、打字节奏队列、桌宠 `dsh-pet` 改造、单向嘀咕气泡、观察事件敏感度双路由、情绪节流推送与 `launcher.py` 启停守护。 |

---

### 8.3 自动化验收测试清单（`tests/` 必过断言）

在交付整套系统前，`pytest tests/ -v` 必须 100% 通过以下核心验收用例：

1. **`test_hub_auto_trace_and_loop_guard`（M1）**：
   - 断言：任意发往 `bot` 的 `proto.message` 与 `proto.action`（排除 `to_module="data"` 自身），`data` 模块均自动收到 `from_module="hub"` 的留痕副本；构造 `hop_count = 8` 的信包发往 `hub`，断言被中心丢弃并记告警日志。
2. **`test_data_same_person_bfs_and_dynamic_dataset`（M3）**：
   - 断言：调 `data.link_identity("qq:111", "desktop:master")` 后，查任一账号的 `data.query_user` 返回相同的 `group_key` 与完整 `linked_accounts`；调 `data.unlink_identity` 后恢复独立。
   - 断言：调 `data.define_dataset(dataset="observation_events", fields=...)` 动态建表后，调 `data.store` 写入数据并调 `data.query(type="dataset", dataset="observation_events")` 精确查出。
3. **`test_log_tag_registration_and_emoji_pagination`（M3）**：
   - 断言：使用未注册的 `tag` 键调 `log.write` 被拒；先注册枚举 `tag` 键后调 `log.write` 与 `log.add_tag` 成功，并能通过 `log.query` 多 `tag` 交集查出。
   - 断言：调 `emoji.add` 自动完成去重、识图打标与向量入库；调 `emoji.list(page=1, page_size=10)` 分页正确；调 `emoji.search(intent="无语吐槽")` 返回余弦相似度最高的前 K 个候选。
4. **`test_memory_four_way_recall_mmr_and_master_guard`（M4）**：
   - 断言：`memory.query` 同时召回语义相近、BM25 关键词命中、最近写入及 `fact_edges` 顺边关联的 `facts`，经 MMR 重排后同一 `subject` 条目数不超过 `per_subject_cap`，且命中条目的 $S$ 与 `access_count` 递增。
   - 断言：调用 `memory.write` 传入 `relations=[{"from_subject": "qq:999", "to_subject": "bot:p1", "kind": "主人", "source": "self"}]` 被硬性拦截，数据库中无此记录。
5. **`test_session_four_states_and_one_way_privacy`（M4）**：
   - 断言：在 `scene_type="private"` 创建的长会话，在 `scene_type="public"` 群聊中调 `session.activate`（未带 `force_cross_scene=True`）被拒绝；反之 `public` 创建的长会话在 `private` 私聊中可正常激活。
6. **`test_assembler_three_breakpoints_and_truncation`（M5）**：
   - 断言：构造的 Prompt 严格包含 Breakpoint 1、Breakpoint 2、Breakpoint 3；未激活长会话时 Breakpoint 2 含活跃长会话标题，激活后 Breakpoint 2 移除标题、Breakpoint 3 注入完整上下文（严格互斥）；当模拟 Token 超限时，按“客观记录 → 记忆条目 → 长会话压缩”顺序截断，当前消息与前缀区毫发无损。
7. **`test_persona_reflection_three_guards_and_diary_loop`（M5）**：
   - 断言：篡改了 `<!-- core -->` 段、超出字数上限、或语义余弦相似度低于阈值的设定修改均被静默拒绝；合法修改前旧内容完整存入 `persona_versions`。
8. **`test_win32_job_object_sandbox_isolation`（M5，Windows 专项）**：
   - 断言：在 `exec_code` 中测试 ① `import subprocess`（被 AST 拦截）、② 死循环 `while True: pass`（被 Job Object CPU/墙钟限制强杀）、③ 分配 512MB 内存 `b'x' * (512 * 1024 * 1024)`（被 `JOB_OBJECT_LIMIT_PROCESS_MEMORY` 拦截抛出 `MemoryError`）、④ `open("../secret.txt", "w")`（被 `sys.addaudithook` 拦截抛出 `PermissionError`），主进程均稳定存活且临时目录被清理。
9. **`test_qq_group_fanout_and_desktop_pet_whisper_and_privacy`（M6）**：
   - 断言：群 `900001` 绑定 `["persona_alpha", "persona_beta"]` 时，1 条入站群消息扇出 2 条独立 `proto.message` 信包；`desktop_whisper` 执行后不产生 `proto.action（kind="response"）` 回喂；`screen_scene`（`sensitivity="private"`）观察事件只发信包给 `bot`、不触发桌宠皮的 `public_observation_signal`。







