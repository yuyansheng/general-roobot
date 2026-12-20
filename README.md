# 通用人格机器人（general-roobot）

以数据流转中心（hub）为底座的多进程人格机器人：包含 QQ / 桌面渠道 SDK、机器人核心（bot_core）、
记忆与长会话、数据与文件模块、本地小模型服务、语音声学模块以及桌宠 SDK。各模块通过信包协议独立运行，
可以按组件单独启动，也可以由一个启动器统一编排。

> 本文档只描述代码与运行方式。仓库**不包含**任何本地配置、账号、密钥或运行数据；
> `config/`、`.env`、`runtime_data/` 已被 Git 忽略，使用前需要在本机创建。

## 功能概览

- **多进程模块架构**：hub 转发信包，各模块独立注册、心跳、发现动作。
- **人格与记忆**：人格设定文件、记忆抽取、语义 + BM25 召回、画像维护、关系与态度。
- **长会话**：活跃 / 激活 / 不活跃 / 归档四态；激活上下文注入与自动压缩。
- **工具系统**：原生工具、自建工具、运行时动作发现与白名单。
- **工具沙箱**：`exec_code` / `create_tool` 允许导入 `os`、`pathlib`、`shutil` 等标准库，
  但运行时限制读写范围：只能写当前工作目录，只能读工作目录、`file_store` 和已安装库；
  子进程、`ctypes`、注册表和未授权网络被禁止。工具循环默认 24 步，可用
  `bot_core.max_tool_steps` 配置。
- **自建工具产物**：`exec_code` / `create_tool` 可将生成的文件写入 `artifacts/`，
  执行结束后自动登记为 `file` 模块句柄并返回给模型。
- **文件操作**：工作区文本文件读写，`file.write` 的 PDF / Word 文档生成
  （`format: pdf` / `format: docx`），`file.convert` 的 Word 转 PDF，
  以及 `file.format_docx` 的 Word 版式调整。
- **识图**：当前配置使用 DeepSeek 多模态 `deepseek-flash`；也支持切回本地 `qwen2.5vl`。
- **语音**：文字转语音、RVC 翻唱、SVS 清唱；支持把成功翻唱的上传音源自动入库。
- **QQ 渠道**：OneBot 反向 WebSocket，账号绑定、群绑定与消息信包转换。
- **桌宠**：桥接 dsh-pet，支持气泡、语音播放、动画、移动、抛掷、睡眠与右键菜单。
- **主动回复门阀**：群聊未被明确 @ 时按配置概率允许插话；私聊和被 @ 消息不受影响。
- **独立启动器**：`bin/` 下提供各组件独立的 exe 启动程序。

## 目录结构

```text
common/                 公共信包、Hub 客户端、环境变量与日志辅助
hub/                    数据流转中心
modules/
  bot_core/             机器人核心：组装层、记忆、人格、长会话、工具、费用
  qq_sdk/               QQ / OneBot 渠道 SDK
  desktop_pet/          桌宠 SDK 与 dsh-pet 桥接
  data_store/           消息、动作、用户、群组与关系数据
  file_store/           文件与媒体句柄
  emoji_store/          表情包库
  log_store/            日志存储
  voice_store/          语音声学模块
services/
  local_models/         本地小模型服务（embedding / ASR / 可选 vision）
scripts/                启动器与组件启动管理
bin/                    独立 exe 启动器
config/                 本地配置（忽略，不入库）
runtime_data/           运行数据、模型、日志、第三方运行目录（忽略，不入库）
```

## 环境要求

- Windows 10/11 x64
- Python 3.11（建议使用项目根目录 `.venv`）
- Node.js（仅桌宠桥接需要）
- 可选 GPU；本地 BGE-M3 / faster-whisper 可使用 CUDA
- QQ / NapCat（外部程序，如果需要 QQ 渠道）
- Ollama（仅启用本地视觉模型时需要）
- WSL Ubuntu 22.04（仅飞鱼语音服务需要）

## 安装

```powershell
git clone git@github.com:yuyansheng/general-roobot.git
cd general-roobot

py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

`requirements.txt` 中包含测试相关依赖，但仓库当前不包含测试源码。CUDA 版 PyTorch 通常需要按本机
PyTorch 版本单独安装；请根据显卡驱动选择对应的 `torch` 版本。

### 外部组件

以下内容属于本机运行环境或运行数据，不在 Git 仓库中：

- **飞鱼语音服务**：上游为 [astrbot_plugin_feiyu_voice](https://github.com/Esmerubphire/astrbot_plugin_feiyu_voice)，
  WSL 中的语音服务需要单独安装；`start-feiyu.cmd` 负责启动它。其 `NOTICE.md` 未对上游本地
  原创源码、模型和角色素材授予统一许可，使用前请阅读
  [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 中的飞鱼声明。
- **dsh-pet**：桌宠渲染进程，默认从 `runtime_data/third_party/dsh-pet-fork/dsh-pet` 配置中寻找；
  需在本地准备该目录，或通过 `config/desktop_pet.yaml` 指定 `runtime.json` / HTTP 端点。
- **NapCat / QQ**：QQ 账号登录由 NapCat 处理；需把 OneBot 反向 WebSocket 指向 `127.0.0.1:18792`。
- **Ollama**：仅在 `local_models.models.vision.enabled` 为 `true` 时使用；当前推荐配置为关闭本地
  vision，把识图交给 DeepSeek。

## 配置方法与隐私

仓库不提交配置文件。以下路径全部由本机维护：

```text
.env
config/system.yaml
config/personas/<persona_id>.yaml
config/qq_sdk.yaml
config/desktop_pet.yaml
```

`.gitignore` 已忽略这些内容。请特别注意：

- **不要提交** QQ 号、群号、账号绑定、本机用户名路径、模型缓存路径；
- **不要提交** API Key、Token、Cookie 或任何服务地址；
- `runtime_data/` 中包含聊天、日志、附件、数据库和本地模型，绝对不要入库；
- 如果密钥曾经进入 Git 历史，应立即轮换密钥，并清理历史对象后再推送。

### `.env`

在本机创建 `.env`，填入需要的密钥：

```dotenv
DSH_LLM_API_KEY=your-deepseek-api-key
FEIYU_VOICE_API_KEY=your-feiyu-voice-key
```

`DSH_LLM_API_KEY` 同时用于大模型调用和 DeepSeek 识图；`FEIYU_VOICE_API_KEY` 用于本地飞鱼语音服务。
`.env` 由启动器和相关模块读取，未配置时可以按组件继续运行，但对应能力会失败。

可选的桌宠环境变量：

```dotenv
DSH_PET_RUNTIME_FILE=...
DSH_PET_URL=...
DSH_PET_PORT=...
DSH_PET_TOKEN=...
DSH_PET_AUTO_START=1
```

### `config/system.yaml`

这是全局端口、模型、工具和机器人核心配置。常见节点如下（示例，不是完整文件）：

```yaml
hub:
  host: "127.0.0.1"
  port: 18790

local_models:
  host: "127.0.0.1"
  port: 18791
  base_url: "http://127.0.0.1:18791"
  models:
    embedding:
      path: "/path/to/bge-m3"
      device: "cuda"
    asr:
      path: "runtime_data/models/faster-whisper-large-v3-turbo"
      device: "cuda"
    vision:
      enabled: false
      provider: "ollama"
      base_url: "http://127.0.0.1:11434"
      model: "qwen2.5vl:7b"

llm:
  base_url: "https://api.deepseek.com/v1"
  model: "deepseek-chat"
  main_model: "deepseek-chat"
  light_model: "deepseek-chat"
  api_key_env: "DSH_LLM_API_KEY"
  pricing:
    deepseek-chat:
      input: 0.00028
      cache_hit_input: 0.000028
      cache_miss_input: 0.00028
      output: 0.00042

tools:
  vision:
    enabled: true
    provider: "deepseek"
    base_url: "https://api.deepseek.com/v1"
    model: "deepseek-flash"
    api_key_env: "DSH_LLM_API_KEY"
    max_tokens: 1500

bot_core:
  sessions:
    inactive_days: 7
    archive_days: 90
    compress_threshold: 0.8
    compress_keep_recent: 6
  proactive_reply_gate:
    enabled: true
    probability: 0.3
```

识图有两种方式：

- **DeepSeek 识图（当前推荐）**：`tools.vision.provider: deepseek`，模型 `deepseek-flash`；
  同时把 `local_models.models.vision.enabled` 设为 `false`，本地不加载 qwen。
- **本地识图**：`local_models.models.vision.enabled: true`，`tools.vision.provider: local`，
  需要本机 Ollama 提供 `qwen2.5vl:7b`。

切换后重启 `bot` 和 `local_models`。`proactive_reply_gate` 只作用于群聊中未被 @ 的消息；
私聊和被 @ 的群消息仍正常处理。群聊未 @ 时，如果命中人格配置的 `wake_triggers.keywords`
关键词，也会允许本轮回复；关键词只放行回复权限，模型仍然可以选择保持沉默。

### `config/personas/<persona_id>.yaml`

每个人格一份，配置账号、语音、桌面渠道与人格文件目录。当前 `dafeiyu` 的关键配置示例：

```yaml
persona_id: "dafeiyu"
display_name: "大肥鱼"
enabled: true
profile_dir: "runtime_data/bot_core/personas/dafeiyu"

accounts:
  qq: "YOUR_QQ_ACCOUNT"
  desktop: "main"

voice:
  provider: "feiyu_voice"
  base_url: "http://127.0.0.1:9880"
  api_key_env: "FEIYU_VOICE_API_KEY"
  voice_id: "feiyu"
  song_library_dir: "runtime_data/songs"

wake_triggers:
  wake_on_master: true
  wake_on_mention: true
  keywords:
    - "大肥鱼"
```

`api_key_env` 表示密钥从环境变量读取；不要把实际密钥写回 YAML。`song_library_dir` 中的音频可以按
歌名用于 `voice.synthesize(mode="cover", song_name=...)`。使用 `source_audio_ref` 成功翻唱后，
原音频会按附件名自动复制到曲库。

### `config/qq_sdk.yaml`

配置 QQ 账号绑定、群绑定和消息过滤策略：

```yaml
reverse_ws_host: "127.0.0.1"
reverse_ws_port: 18792

account_bindings:
  "YOUR_QQ_ACCOUNT": "dafeiyu"

group_bindings:
  "YOUR_GROUP_ID": ["dafeiyu"]

filter_config:
  system_msg: true
  pure_emoji: false
  self_echo: true
```

上面的 QQ 号、群号只是占位符。真实绑定配置只应存在于本机。

### `config/desktop_pet.yaml`

配置桌宠实例、dsh-pet 路径、桥接端口和自动拉起开关：

```yaml
channel_ref: "main"
dsh_pet_dir: "runtime_data/third_party/dsh-pet-fork/dsh-pet"
bridge_callback_port: 18795
auto_start: true
node_executable: "C:\\path\\to\\node.exe"
```

`auto_start` 只在找不到 dsh-pet 运行时端点时才由本模块拉起子进程；不会终止用户手动启动的 dsh-pet。

## 启动方式

根目录的 `.cmd` 是组件入口。推荐先启动核心，再启动需要的渠道：

```powershell
start-core.cmd       # local_models + hub
start-launcher.cmd   # hub + bot_core + 内部模块
start-bot.cmd        # 单独启动 bot_core
start-qq.cmd         # QQ / NapCat
start-qq-sdk.cmd     # QQ SDK 适配器
start-pet.cmd        # 桌宠模块
start-feiyu.cmd      # WSL 飞鱼语音服务
start-voice-module.cmd
start-all.cmd        # 一键启动全部组件
```

`bin/` 中提供了对应的独立 exe 启动器，例如：

```text
bin\dafeiyu-all.exe
bin\dafeiyu-core.exe
bin\dafeiyu-bot.exe
bin\dafeiyu-qq.exe
bin\dafeiyu-pet.exe
bin\dafeiyu-voice.exe
bin\dafeiyu-status.exe
bin\dafeiyu-logs.exe
```

这些 exe 是独立启动程序，不是把 Python、模型和外部程序打进单个可执行文件的完整离线包；
它们仍依赖本机目录、`.venv`、外部组件和本机配置。

### 状态与日志

```powershell
status.cmd
logs.cmd
```

常用端口：

| 组件 | 端口 |
|---|---:|
| Ollama | 11434 |
| hub | 18790 |
| local_models | 18791 |
| QQ 反向 WebSocket | 18792 |
| 桌宠聊天回调代理 | 18795 |
| dsh-pet | 3080 |
| 飞鱼语音服务 | 9880 |

日志主要在 `runtime_data/run/`、`runtime_data/log_store/`、`runtime_data/desktop_pet/` 和下
`runtime_data/third_party/napcat/logs/`。

## 当前能力说明

- **意图识别与工具**：模型通过工具循环调用本地工具或外部 MODULE 动作；`list_actions` 可发现
  外部动作。
- **主动回复门阀**：仅对群聊中未被 @ 的消息生效；概率可配；门阀关闭时仍处理消息和记忆，但不
  提供发送动作。
- **长会话压缩**：激活长会话上下文超过预算阈值时使用 `session_compress` 轻模式生成新摘要，并
  保留最近若干条详细上下文。
- **翻唱**：`voice.synthesize(mode="cover")` 使用 `song_name` 从本地曲库取源，或使用
  `source_audio_ref` 取用户附件；只有用户明确要求翻唱时才应使用 cover。
- **语音播放**：桌宠的 `desktop_say` 支持 `audio_ref`，播放由桌面宠物本地音频播放器完成；
  支持带独占动画锁的气泡同步。
- **识图**：DeepSeek `deepseek-flash` 或本地 `qwen2.5vl` 可通过配置切换。

## 开源协议与角色素材署名

### dsh-pet（代码，MIT License）

- 上游仓库：<https://github.com/PC2005-cloud/dsh-pet>
- 版权：`Copyright (c) 2026 PC2005-cloud`
- 本项目在 [third_party/dsh-pet-fork](runtime_data/third_party/dsh-pet-fork/dsh-pet) 保留本地 fork，
  在 [modules/desktop_pet](modules/desktop_pet) 提供 Python 桥接与动作适配。
- MIT 许可全文见 [modules/desktop_pet/LICENSE.dsh-pet](modules/desktop_pet/LICENSE.dsh-pet) 与
  [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

### 飞鱼语音服务（astrbot_plugin_feiyu_voice，外部组件）

- 上游仓库：<https://github.com/Esmerubphire/astrbot_plugin_feiyu_voice>
- 插件元数据作者/仓库：`kaiyuey03`，<https://github.com/kaiyuey03/astrbot_plugin_feiyu_voice>
- 本项目仅通过 `modules/voice_store/` 调用其本机 HTTP 服务；飞鱼服务源码、模型、依赖和训练音频
  不随本仓库分发，运行目录位于本地 `runtime_data/third_party/astrbot_plugin_feiyu_voice/`。
- 上游 `NOTICE.md` 明确说明：未对上游本地原创源码、模型、角色身份和录音衍生素材授予统一开源
  或商业许可；再分发前须确认上游条款与发布者授权。本项目不会将其改写为其他许可证。
- 原始声音素材来自 B 站 UP 主
  [**星落落_oi**](https://space.bilibili.com/30584746/)，训练素材已取得原 UP 主授权。
- 上游声明与组件许可副本：
  [NOTICE](modules/voice_store/third_party/feiyu/NOTICE.md)、
  [COPYRIGHT](modules/voice_store/third_party/feiyu/COPYRIGHT.md)、
  [Applio MIT](modules/voice_store/third_party/feiyu/LICENSE-Applio-MIT.txt)、
  [CosyVoice Apache-2.0](modules/voice_store/third_party/feiyu/LICENSE-CosyVoice-APACHE-2.0.txt)、
  [SoulX-Singer Apache-2.0](modules/voice_store/third_party/feiyu/LICENSE-SoulX-Singer-APACHE-2.0.txt)。

### 大肥鱼形象与动画/表情包素材（CC BY-NC-SA 4.0）

- 原型「溟月」：B 站 **@上善无形** <https://space.bilibili.com/4456176>
- DeepSeek 版「大肥鱼」设计：B 站 **@ZipZipPipe** <https://space.bilibili.com/4168597>
- 大肥鱼角色形象及 `assets/webm/` 动画、`assets/memes/` 表情包等素材遵循
  [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/deed.zh-hans)
  （署名 · 非商业性使用 · 相同方式共享）。
- **严禁用于任何形式的商业化收费行为**；衍生素材须以相同协议共享。
- 完整声明与第三方许可见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
