# 通用人格机器人 — 桌宠SDK架构

本文档专讲桌宠SDK的接入与执行。底座总架构见 `general-personality-bot-arch.md`，工具体系见 `general-personality-bot-tools-arch.md`。

## 第1章 总览

桌宠SDK是桌面渠道接入底座的来源SDK——桌宠皮承载动画渲染、对话入口与桌面身体动作执行，屏幕观察采集桌面观察事件，统一通过信包跟机器人通信。是底座的外部模块（平台适配SDK，见底座2.8），独立进程运行（见底座2.7）。

### 1.1 进程结构

桌宠SDK对外作为单个外部模块（`module_id = "desktop_pet"`）注册到底座，内部采用「Python 桥接与观察进程 + `dsh-pet` Electron 渲染进程」的本机主从结构：

- **桥接与屏幕观察主进程（Python）**：连接数据流转中心收发信包；内含**屏幕观察组件**（采集注视/姿态/空闲/屏幕场景）；通过本机回环 HTTP 控制面（`/dsh-pet-7340/*`）驱动并监听 `dsh-pet` 渲染进程。
- **桌宠皮渲染子进程（`dsh-pet` Node.js + Electron）**：由桥接主进程拉起并托管生命周期，负责透明置顶无边框窗口、100+ 段 VP9-Alpha `.webm` 透明视频动画渲染、桌面多屏物理碰撞（走动/弹簧/抛掷）、头顶气泡、聊天抽屉面板与吃白饭（Token）交互。

两个组件在本机内协同——屏幕观察采集到的 `public` 事件由桥接层直接调本机控制面驱动桌宠皮做即时动画反应（如被注视→转身/表情，空闲→打哈欠），不走信包，低延迟。

### 1.2 职责边界

桌宠皮做：

- **对话与菜单互动入口**：用户在桌宠聊天面板或快捷键输入框发送文字/图片，或点击桌宠自定义右键菜单项，由桥接层拦截/长轮询捕获并转成标准消息信包推给机器人。
- **说话与气泡展示**：执行机器人发来的说话（`desktop_say`）、嘀咕（`desktop_whisper`）与清气泡（`desktop_clear_bubble`）动作信包，渲染头顶气泡、配图及播放机器人合成的语音。
- **身体动作、物理运动与环境感知**：执行机器人发来的动画点播（`desktop_play_anim`，支持等待播放回执与演出独占锁）、桌面移动（`desktop_move`）、物理抛掷（`desktop_throw`）、睡眠唤醒（`desktop_set_sleep`）、姿态查询（`desktop_get_pose`）、按需环境天气查询（`desktop_sense_environment`）及自定义右键菜单注册管理（`desktop_register_menu` / `desktop_unregister_menu`）动作信包。
- **状态与情绪联动**：接收机器人推送的情绪信包、工作状态与 Token 消耗（吃白饭），驱动待机姿态、忙碌动画与吃白饭特效。

屏幕观察做：

- **发观察事件**：采集注视/姿态/空闲/屏幕场景四类观察，按敏感度分级后转动态协议信包推给机器人。

桌宠SDK不做的：

- **不做对话生成/思考**：禁用 `dsh-pet` 自带的 LLM 调用与定时碎碎念生成（归机器人组装层、大模型与轻模式）。
- **不存对话记忆與业务数据**：禁用 `dsh-pet` 自带的 `memory.json`、待办与笔记存储（归机器人记忆模块、长会话与数据存储模块）。
- **不内置独立语音合成/识别**：禁用 `dsh-pet` 自带的 TTS/ASR 服务，语音统一由机器人内部原生工具（`synthesize_speech` 合音、`transcribe_audio` 识音，见工具架构 4.3/4.4）提供，桌宠只负责播放音频文件。
- **不碰人格设定文件**：归机器人私有自管。
- **不做白名单**：桌宠动作是外部工具，不走白名单（见底座4.2）。

### 1.3 部署形态

独立进程组，通过信包网络跟数据流转中心通信（见底座2.7）。桌宠SDK向数据流转中心注册模块名 `desktop_pet` 并声明全量桌宠动作契约；对话消息与观察事件走信包推给机器人；桌宠动作与情绪状态走信包从机器人发来。

### 1.4 跟底座关系

- 桌宠SDK是外部模块（平台适配SDK，见底座2.8），独立进程走信包（见底座2.7）。
- 桌宠全部动作是外部工具，不走白名单（见底座4.2），由机器人组装层运行时发现并注入（见工具架构1.1）。
- 桌宠对话走完整组装加大模型循环，跟qq消息同入口同循环（不特殊路径，见底座4.5）。

## 第2章 桌宠皮与对外动作

桌宠皮负责对话与右键菜单入口、气泡表达、身体动作、桌面物理交互与按需环境感知，对外通过信包向机器人暴露 11 个标准动作。

### 2.1 对话与右键菜单互动入口

用户在桌宠聊天面板或快捷键输入框提交文字（可附带粘贴/拖拽的图片）时拦截 `POST /dsh-pet-7340/chat` 请求，或用户点击桌宠自定义右键菜单项时经 `GET /dsh-pet-7340/menu/events` 捕获事件，均严格按底座内置消息协议（见底座 2.2.1）转成消息信包推给机器人。

```python
desktop_inbound_message_payload = {
    platform: "desktop",       # 来源平台：desktop
    scene: "private",          # 场景：桌面对话固定为 private
    session_id: "桌宠标识",     # 平台原始会话标识：桌宠实例标识（channel_ref，对应 dsh-pet 的 petId）
    message_id: "消息唯一标识", # 生成的 UUID
    sender: {
        platform: "desktop",
        ref: "用户标识",        # 桌面端主人用户标识
        name: "主人显示名",
        kind: "user",
    },
    receiver: {
        platform: "bot",
        ref: "persona_id",     # 目标人格（多人格时每人格扇出一条）
        name: "人格名称",
        kind: "persona",
    },
    segments: [
        {type: "text", content: "今天吃大白饭了吗"},
        # 若用户附带图片，经文件模块落盘或保存本地路径后追加 image 段：
        # {type: "image", file_id: "..."}
    ],
    raw: {
        channel_ref: "桌宠标识"
    },
}
# 封装进信包外壳（type = "proto.message", from_module = "desktop_pet", to_module = "bot"），一条信包一条消息
```

规则：

- **协议严格对齐底座**：信包外壳与消息负载结构严格对齐底座 `2.2.1` 内置消息协议，支持纯文本与图文混合输入。
- **接管原生聊天路由**：拦截 `dsh-pet` 的 `/dsh-pet-7340/chat` 接口，不读写 `dsh-pet` 本地 `memory.json`，不调 `dsh-pet` 内置 LLM。
- **走完整循环**：桌宠对话走完整组装加大模型循环，跟qq消息同入口同循环（见底座4.5），不特殊路径。
- **多人格扇出**：一个皮挂多个人格时，用户输入扇出多条信包，每个可见人格一条（见2.6）。
- **不存留痕**：转完推给数据流转中心即结束，留痕归数据存储模块。

### 2.2 说话与嘀咕动作（desktop_say / desktop_whisper / desktop_clear_bubble）

机器人通过动作信包控制桌宠在桌面弹出对话气泡、小声嘀咕或收起气泡，底层映射 `dsh-pet` 的 `/dsh-pet-7340/broadcast` 与 `/dsh-pet-7340/bubble/clear` 接口。

#### 2.2.1 主对话说话（desktop_say）

在桌宠头顶弹出主说话气泡並同步回显到桌宠聊天面板，支持配表情包、联动说话动画及播放合成语音。

**入参**：
```python
{
  persona_id: "dafeiyu",          # 说话的人格标识
  channel_ref: "main",            # 目标桌宠实例标识（对应 dsh-pet 的 petId）
  text: "本鱼今天吃了三大碗白饭！", # 说话文本内容
  image: "开心",                   # 可选：桌宠表情包池内的配图名称，或通过表情包库拿到的图片路径/URL
  audio_ref: {                    # 可选：由机器人合音工具 synthesize_speech 生成的语音文件引用
    type: "path",
    ref: "runtime_data/tts/dafeiyu_01.wav"
  },
  duration_ms: 10000,             # 可选：气泡停留毫秒数（默认 10000）
  anim: True                      # 可选：是否联动播放说话动画（默认 True）
}
```

**出参**：
```python
None  # 单向输出动作，无出参（returns = None，不回喂结果给大模型，见底座 2.2.2）
```

**规则**：
- **气泡加面板双显**：调用 `/dsh-pet-7340/broadcast` 在桌宠头顶弹出气泡，同时将该句回复写入桌宠前端聊天面板流，让主人在气泡和聊天窗都能看到。
- **语音播放联动**：若传入 `audio_ref`，由桌宠桥接层在本机播放该语音文件，与气泡和说话动画同步。
- **单向输出**：声明 `returns = None`，执行完不回喂大模型。

**对外动作**：
- 动作名：desktop_say
- 描述（`description`）：在桌面宠物头顶弹出正式说话气泡并同步显示到桌宠聊天面板，可附带表情包图片或语音音频引用（单向输出不回喂）
- 入参：persona_id、channel_ref、text、image（可选）、audio_ref（可选）、duration_ms（可选）、anim（可选）
- 出参：无（单向不回喂）

#### 2.2.2 小声嘀咕（desktop_whisper）

在桌宠头顶渲染短停留的小声嘀咕气泡，用于自言自语、跨渠道吐槽（如看 QQ 群消息后在桌面小声嘀咕）或观察屏幕后的轻度反应。

**入参**：
```python
{
  persona_id: "dafeiyu",          # 嘀咕的人格标识
  channel_ref: "main",            # 目标桌宠实例标识
  text: "群里那帮人又在熬夜了……",  # 嘀咕文本内容
  image: "偷看",                   # 可选：配图名称或图片 URL
  audio_ref: {...},               # 可选：小声嘀咕的语音引用
  channel_hint: "whisper"         # 可选：气泡样式提示
}
```

**出参**：
```python
None  # 单向输出动作，无出参（returns = None）
```

**规则**：
- **短停留轻表现**：默认短停留（如 4500ms）、默认不打断当前大动作（`anim = False`），区别于正式对话回复 `desktop_say`。
- **单向输出**：声明 `returns = None`，不发回喂信包，不触发大模型下一轮思考。

**对外动作**：
- 动作名：desktop_whisper
- 描述（`description`）：在桌面宠物头顶弹出短停留的小声嘀咕气泡，适合自言自语、跨渠道小声吐槽或观察反应（单向输出不回喂）
- 入参：persona_id、channel_ref、text、image（可选）、audio_ref（可选）、channel_hint（可选）
- 出参：无（单向不回喂）

#### 2.2.3 收起气泡（desktop_clear_bubble）

主动收起桌宠头顶当前正在显示的说话或嘀咕气泡，底层调用 `POST /dsh-pet-7340/bubble/clear`。

**入参**：
```python
{
  channel_ref: "main"             # 目标桌宠实例标识
}
```

**出参**：
```python
None  # 单向输出动作，无出参（returns = None）
```

**对外动作**：
- 动作名：desktop_clear_bubble
- 描述（`description`）：立即收起并清除桌面宠物头顶当前显示的说话气泡（单向输出不回喂）
- 入参：channel_ref
- 出参：无（单向不回喂）

### 2.3 身体动作、桌面物理与按需环境感知（desktop_play_anim / desktop_move / desktop_throw / desktop_set_sleep / desktop_get_pose / desktop_sense_environment）

把 `dsh-pet` 的 100+ 段透明视频动画点播（含播放完成回执与独占锁）、屏幕坐标走动、物理抛掷、睡眠状态控制、姿态实况查询与按需环境天气查询封装为标准动作，让人格直接控制自己的桌面身体并按需感知桌面环境。

#### 2.3.1 点播动作动画（desktop_play_anim）

点播桌宠动画池内的指定动作动画并可改变朝向，支持可选等待播放完成回执与演出独占锁，底层调用 `POST /dsh-pet-7340/anim`、`GET /dsh-pet-7340/playback/{playbackId}` 与 `POST /dsh-pet-7340/lock`。

**入参**：
```python
{
  channel_ref: "main",            # 目标桌宠实例标识
  name: "吃白饭",                  # 动画池内的动作名称（如 开心 / 生气 / 委屈 / 吃白饭 / 擦玻璃 / 招手 / 打哈欠 等）
  facing: "left",                 # 可选：朝向（"left" 或 "right"，不传保持当前朝向）
  wait: False,                    # 可选：是否等待动画真正播放完毕（默认 False 立即返回；True 则挂起等待播完或被打断）
  exclusive: False                # 可选：是否加演出独占锁（默认 False；True 则播放期间加锁防止被其他自动状态插队打断）
}
```

**出参**：
```python
{
  playback_id: "pb_001",          # 本次点播的播放标识
  status: "started"               # wait=False 时返回 "started"；wait=True 时返回实际结束状态（"ended" 正常播完 / "cancelled" 被拖拽或新动作打断）
}
```

**规则**：
- **池内校验**：动作名 `name` 必须属于桌宠当前配置的动画池（可通过预填状态或配置获知可用动作清单）；若正在睡眠中点播动作，先自动唤醒再播放。
- **可选等待回执（`wait`）**：`wait = False`（默认）时发起点播立即返回 `status = "started"`；当大模型需要编排连贯演出（如“先播完一段 3 秒的撒娇动作，播完后再开口说话”）时传 `wait = True`，桥接层内部调用 `GET /dsh-pet-7340/playback/{playbackId}?wait=ended,cancelled` 阻塞等待动画结束，将实际结果 `"ended"` 或 `"cancelled"` 回喂大模型。
- **可选演出独占锁（`exclusive`）**：当 `exclusive = True` 时，桥接层在点播前调用 `POST /dsh-pet-7340/lock` 获取该桌宠的独占锁（传入 `owner = "bot_choreography"`），并在动画播放结束（或异常退出）后自动调用 `POST /dsh-pet-7340/lock/release` 释放锁，确保连续动作编排期间不被其他自动状态打断。

**对外动作**：
- 动作名：desktop_play_anim
- 描述（`description`）：让桌面宠物表演一段指定名称的身体动作动画（如开心、生气、吃白饭、擦玻璃、招手等），可指定左右朝向、是否等待播完（wait）及是否加独占锁防打断（exclusive）
- 入参：channel_ref、name、facing（可选）、wait（可选）、exclusive（可选）
- 出参：playback_id、status

#### 2.3.2 桌面移动（desktop_move）

控制桌宠在屏幕工作区内移动到指定归一化坐标，底层调用 `POST /dsh-pet-7340/position`。

**入参**：
```python
{
  channel_ref: "main",            # 目标桌宠实例标识
  x: 0.8,                         # 目标水平归一化坐标（0.0=最左 ~ 1.0=最右）
  y: 0.9,                         # 目标垂直归一化坐标（0.0=最上 ~ 1.0=最下）
  mode: "line",                   # 可选：移动模式（"line"=匀速走过去 / "spring"=弹簧跃迁 / "instant"=瞬移，默认 "line"）
  duration_ms: 1500               # 可选：仅 mode="line" 时生效的移动耗时（毫秒，范围 100~10000）
}
```

**出参**：
```python
None  # 单向输出动作，无出参（returns = None）
```

**对外动作**：
- 动作名：desktop_move
- 描述（`description`）：控制桌面宠物在屏幕上走动、弹跳或瞬移到指定的归一化坐标位置 (x, y 范围 0~1)（单向输出不回喂）
- 入参：channel_ref、x、y、mode（可选）、duration_ms（可选）
- 出参：无（单向不回喂）

#### 2.3.3 桌面物理抛掷（desktop_throw）

将桌宠按指定角度和力度弹射出去，触发桌面重力、屏幕边缘反弹与落地碰撞物理效果，底层调用 `POST /dsh-pet-7340/throw`。

**入参**：
```python
{
  channel_ref: "main",            # 目标桌宠实例标识
  angle: -60,                     # 发射角度（-180 ~ 180 度：0=向右，-90=向上，90=向下，±180=向左）
  power: 12                       # 发射力度（1 ~ 20）
}
```

**出参**：
```python
None  # 单向输出动作，无出参（returns = None）
```

**对外动作**：
- 动作名：desktop_throw
- 描述（`description`）：将桌面宠物按指定角度和力度发射抛掷出去，触发桌面重力抛物线与屏幕边缘反弹效果（单向输出不回喂）
- 入参：channel_ref、angle、power
- 出参：无（单向不回喂）

#### 2.3.4 睡眠与唤醒控制（desktop_set_sleep）

控制桌宠趴下睡觉（播放入睡过渡并进入酣睡循环，屏蔽普通打扰）或睡醒起床，底层调用 `POST /dsh-pet-7340/sleep` 与 `/dsh-pet-7340/wake`。

**入参**：
```python
{
  channel_ref: "main",            # 目标桌宠实例标识
  sleeping: True                  # True=入睡，False=唤醒起床
}
```

**出参**：
```python
None  # 单向输出动作，无出参（returns = None）
```

**规则**：
- **作息联动**：既可由大模型主动调用（如大肥鱼困了主动趴下睡觉），也可由机器人演化层在人格进入作息睡眠时段（如 `01:00~08:00`）或苏醒时自动触发。

**对外动作**：
- 动作名：desktop_set_sleep
- 描述（`description`）：控制桌面宠物进入趴下酣睡状态或从睡眠中唤醒起床（单向输出不回喂）
- 入参：channel_ref、sleeping
- 出参：无（单向不回喂）

#### 2.3.5 查询桌面姿态实况（desktop_get_pose）

读取桌宠当前在桌面上的实时坐标、朝向、动画状态与所在显示器信息，底层调用 `GET /dsh-pet-7340/pose`。

**入参**：
```python
{
  channel_ref: "main"             # 目标桌宠实例标识
}
```

**出参**：
```python
{
  x: 0.85,                        # 当前水平归一化坐标（0~1）
  y: 0.92,                        # 当前垂直归一化坐标（0~1）
  facing: "left",                 # 当前朝向（"left" 或 "right"）
  state: "idle",                  # 当前动画状态（如 "idle" / "walk" / "drag" / "throw" / "action:吃白饭"）
  sleeping: False,                # 是否正在睡觉
  monitor: {                      # 当前所在显示器信息
    index: 0,
    label: "Built-in Display",
    primary: True
  }
}
```

**规则**：
- **双向回喂**：返回桌宠当前在屏幕的实时坐标、朝向、正在播放的动画状态与显示器信息，供大模型获知自己当前在屏幕的什么位置、在干什么。

**对外动作**：
- 动作名：desktop_get_pose
- 描述（`description`）：查询桌面宠物当前在屏幕上的实时归一化坐标 (x, y)、朝向、正在播放的动画状态、睡眠状态与显示器信息
- 入参：channel_ref
- 出参：x、y、facing、state、sleeping、monitor

#### 2.3.6 按需查询环境与天气（desktop_sense_environment）

按需查询当前桌面所在的城市与实时天气（气温、体感、湿度、风速、天气现象），并可选择是否在桌宠头顶弹出原生天气卡片气泡，底层调用 `POST /dsh-pet-7340/environment`。

**入参**：
```python
{
  channel_ref: "main",            # 目标桌宠实例标识
  show_bubble: False,             # 可选：是否同时在桌宠头顶弹出天气卡片气泡（默认 False 静默查询；True 弹出天气卡片）
  fresh: False                    # 可选：是否跳过缓存强制刷新最新天气（默认 False 优先读缓存；True 强制请求实时数据）
}
```

**出参**：
```python
{
  region: "浙江省",                # 省/州（查不到时可为空）
  city: "杭州市",                  # 城市名称
  weather: {                      # 实时天气快照
    condition: "小雨",             # 天气现象描述
    temp_c: 18,                   # 当前气温（°C）
    feels_like_c: 16,             # 体感温度（°C）
    humidity: 82,                 # 相对湿度（%）
    wind_speed_kmh: 12            # 风速（km/h）
  }
}
```

**规则**：
- **纯按需主动调用（平时零刷新、零上下文占用）**：不启用后台定时轮询，也不在每轮对话的系统提示词中常驻塞入天气信息；仅在大模型判断需要知道当前城市或实时天气（如用户询问“今天要不要带伞/冷不冷”，或早晚问候需要结合天气）时按需调用一次。
- **静默查询与气泡展示分离**：
  - `show_bubble = False`（默认）：桥接层调用 `POST /dsh-pet-7340/environment`（不带 `pet` 参数），仅在后台静默获取城市与天气数据回喂大模型，不在桌宠头顶弹任何气泡、不打断桌宠当前动作。
  - `show_bubble = True`：桥接层调用 `POST /dsh-pet-7340/environment?pet=<channel_ref>`，在返回天气数据的同时点亮桌宠头顶专属的原生天气卡片气泡（含天气图标、温度、风速排版）。

**对外动作**：
- 动作名：desktop_sense_environment
- 描述（`description`）：按需查询桌面端当前所在城市与实时天气（气温、体感、湿度、风速），可选是否在桌宠头顶弹出天气卡片气泡（平时不占用上下文，仅在需要了解天气时调用）
- 入参：channel_ref、show_bubble（可选）、fresh（可选）
- 出参：region、city、weather

### 2.4 独立右键菜单注册表与自定义互动（DesktopMenuRegistry）

提供不依赖桌宠渲染进程是否启动的持久化自定义右键菜单注册表（`DesktopMenuRegistry`），支持主动管理接口与被动点击事件推送，底层对接 `POST / DELETE /dsh-pet-7340/menu/item` 与 `GET /dsh-pet-7340/menu/events`。

```python
# 持久化于 runtime_data/desktop_menu_registry.json（与 dsh-pet 进程生命周期解耦）
menu_registry_entry = {
    item_id: "feed_fishball",       # 菜单项唯一标识
    persona_id: "dafeiyu",          # 归属人格标识
    channel_ref: "main",            # 绑定的桌宠实例标识
    label: "🍢 投喂鱼丸",            # 右键菜单展示文案
    order: 10,                      # 菜单排序权重（越小越靠前）
    event_prompt: "[桌面互动] 主人通过右键菜单给你投喂了一颗鱼丸！" # 用户点击该项时转成的消息内容
}
```

#### 2.4.1 运作与同步机制（解耦桌宠启动顺序）

规则：

- **本地注册表持久化（不依赖桌宠在线）**：所有自定义右键菜单项保存在桥接层本地 `runtime_data/desktop_menu_registry.json` 中。无论 `dsh-pet` 渲染进程当前是否已启动，配置文件预置、其他模块注册或大模型调用注册动作都直接写入本地注册表并立即成功返回。
- **主动推与上线自动对齐（Reconcile）**：
  - 当 `dsh-pet` 在线时，注册表新增或删除条目会立即主动调用 `POST /dsh-pet-7340/menu/item` 或 `DELETE /dsh-pet-7340/menu/item` 实时更新右键菜单。
  - 当 `dsh-pet` 晚于注册动作启动、崩溃重启或重载配置时，桥接层探活检测到 `dsh-pet` 上线后，自动读取 `desktop_menu_registry.json` 全量批量推送（Reconcile）到 `/dsh-pet-7340/menu/item`，确保注册的菜单项永不丢失。
- **被动点击事件监听转消息信包**：桥接层后台协程长轮询 `GET /dsh-pet-7340/menu/events?after={seq}&wait=25000`；当用户在桌面右键点击某个自定义菜单项时，桥接层根据返回的 `id` 查本地注册表取出对应的 `event_prompt` 与 `persona_id`，封装为一条标准 `proto.message` 信包（见 2.1）推给机器人，触发完整思考与互动反应。

#### 2.4.2 注册右键菜单项（desktop_register_menu）

向自定义右键菜单注册表新增或更新一个互动菜单项。

**入参**：
```python
{
  persona_id: "dafeiyu",          # 归属人格标识（组装层自动注入）
  channel_ref: "main",            # 目标桌宠实例标识
  item_id: "poke_belly",          # 菜单项唯一标识（英文/下划线）
  label: "👉 戳戳大肥鱼肚皮",      # 右键菜单显示的文字
  event_prompt: "[桌面互动] 主人点了右键菜单，伸手戳了戳你的圆肚皮！", # 点击后发给大模型的事件提示
  order: 20                       # 可选：排序权重（默认 50）
}
```

**出参**：
```python
{
  item_id: "poke_belly",
  status: "registered"            # 写入本地注册表成功（若桌宠在线已同步生效，离线则待上线自动同步）
}
```

**对外动作**：
- 动作名：desktop_register_menu
- 描述（`description`）：在桌面宠物的右键菜单中注册一个自定义互动选项（持久化写入注册表，不依赖桌宠当前是否启动；用户点击该菜单项时会触发对应事件通知我）
- 入参：persona_id、channel_ref、item_id、label、event_prompt、order（可选）
- 出参：item_id、status

#### 2.4.3 注销右键菜单项（desktop_unregister_menu）

从自定义右键菜单注册表中移除指定菜单项。

**入参**：
```python
{
  persona_id: "dafeiyu",          # 归属人格标识
  channel_ref: "main",            # 目标桌宠实例标识
  item_id: "poke_belly"           # 要移除的菜单项标识
}
```

**出参**：
```python
{
  item_id: "poke_belly",
  status: "unregistered"
}
```

**对外动作**：
- 动作名：desktop_unregister_menu
- 描述（`description`）：从桌面宠物的右键菜单注册表中移除指定的自定义互动选项
- 入参：persona_id、channel_ref、item_id
- 出参：item_id、status

### 2.5 自动动画渲染与吃白饭联动

除大模型显式调用上述 11 个动作外，桌宠皮根据机器人的情绪、运行状态与 Token 消耗自动更新表现：

- **情绪驱动（见4.2）**：机器人推情绪动态协议信包给桌宠，桥接层根据情绪状态更新桌宠的待机表情/姿态动画。
- **思考与执行工作状态联动**：当机器人在处理桌面对话思考或调用工具时，桥接层自动调用 `POST /dsh-pet-7340/work-status` 切换 `thinking`（思考动画）、`executing`（干活动画）与 `done`（完成动画）。
- **吃白饭（Token 消耗）联动**：当机器人完成一轮大模型调用产生产生 Token 消耗时，可通知桌宠触发“吃白饭”特效与计数器更新，贴合大肥鱼“把 Token 当大白饭吃”的人设。
- **即时观察反应**：桌宠桥接层订阅进程内 `public` 屏幕观察事件，做低延迟即时动画反应——如被注视→转身/害羞表情、长时间空闲→打哈欠。
- **皮肤配置归属人格、资产文件归属桌宠**：桌宠皮肤绑定写在人格工程配置文件（`config/personas/{persona_id}.yaml` 的 `desktop_skin` 字段，指定 `skin_id`、窗口实例 `channel_ref` 与默认缩放 `scale`，见底座 4.6.1），不写进喂给大模型的 4 个 `.md` 提示词设定文件；而具体的 `.webm` 透明视频池与表情包图片等重型素材文件存放在桌宠渲染侧资产目录（对应 `dsh-pet` 的 `main-animation` 或 `pet/<skin_id>-animation` 角色包机制），桌宠按人格配置的 `skin_id` 加载渲染对应皮肤。

### 2.6 多人格切换

一个桌皮可挂多个人格。

```python
personas_visible = ["dafeiyu", "p2"]  # 这个皮挂的人格列表
```

规则：

- **一皮多人格**：一个桌皮挂多个人格列表，用户对话时扇出多条信包（每人格一条，见2.1）。
- **切换表现**：多人格时，按发言人格切换对应的皮实例/表情集与机器人合音声线，让用户感知到不同人格。
- **独立回复**：同qq群多人格，多个人格各自独立回复（见底座多对多）。

### 2.7 AI 动画制作后期管线（离线/扩展资产工具链）

`dsh-pet-main` 仓库内置了完整的「AI 绿幕视频 → 透明 `.webm` 桌宠动画」纯 Python 自动化制作管线（位于 `prompts/` 与 `scripts/` 目录），供为角色批量扩充新动作或制作全新角色包（pet pack）使用：

1. **提示词配方生成源视频（Step 0）**：以角色标准参考立绘（`assets/main-character.png`，可通过 `GET /dsh-pet-7340/character?root=main` 获取）为首帧，按 `prompts/桌面宠物 10 秒动作提示词.md`（或 `prompts/睡觉动作提示词.md` 三段接力规范：16:9 画幅、纯绿幕 `#00FF00`、头顶 ~20% 脚底 ~85%、首尾帧一致回归站立）用图生视频模型生成 10 秒 `.mp4` 放入 `video/`。
2. **四步自动化 Python 转码管线（Step 1 ~ Step 4）**：
   - `python scripts/watermark_step01.py`：水印遮罩自动填充 → `step01/`
   - `python scripts/chroma_step02.py`：HSV 色相自动绿幕抠像转 Alpha 透明通道（或 `pr_import_step02.py` 导入手工精抠 `.mov`）→ `step02/`
   - `python scripts/normalize_step03.py`：自动检测人物边界并归一化至 `2160×1215` 统一地面线与站立居中（防止切换动作时人物位置跳变）→ `step03/`
   - `python scripts/encode_thumbs.py`：调用 `ffmpeg` 转码为 `640×360` 的 `VP9-alpha .webm` 透明视频 → 拷入 `dsh-pet/assets/webm/`（macOS WebKit 可选跑 `encode_hevc_alpha.sh` 生成 `.mov`），调用 `POST /dsh-pet-7340/reload` 即可热加载进桌宠动作池。

## 第3章 屏幕观察

屏幕观察是桌宠SDK进程内的组件，观察用户和屏幕，发观察事件走信包推给机器人。不产对话消息，只发事件。

### 3.1 观察内容

屏幕观察发几类观察事件：

```python
observation_event = {
    origin: "observation",     # 来源：观察
    kind: "gaze",              # 观察类型：gaze/posture/idle/screen_scene
    content: {...},            # 观察内容
    sensitivity: "public",     # 敏感度：public/private
    ts: ...,                   # 时间
}
```

观察类型：

- **注视（gaze）**：用户是否在看桌宠/屏幕，注视方向。
- **姿态（posture）**：用户姿态（坐着/离开等）。
- **空闲（idle）**：用户空闲多久。
- **屏幕场景（screen_scene）**：屏幕内容场景（在做什么）。

### 3.2 敏感度分级

观察事件分敏感度，归屏幕观察定，订阅者不能改。

规则：

- **public**：注视/姿态/空闲——不涉内容隐私，桌宠动画引擎（进程内）和机器人都可收。
- **private**：屏幕场景——屏幕内容隐私，只走信包给机器人（进上下文供大模型理解情境），不给桌宠动画引擎、不外泄。
- **发布者定**：敏感度由屏幕观察（发布者）规定，订阅者不能改。

### 3.3 观察事件走信包推机器人

屏幕观察把观察事件转成动态协议信包推给机器人。

规则：

- **走动态协议信包**：观察事件不是对话消息，不占用 `proto.message`；桌宠SDK按底座 `1.3.2` 注册动态协议编号（如 `desktop_pet.1`），将 `observation_event` 作为信包负载推给机器人（见底座 1.3.2 / 2.7）。
- **一条事件一条信包**：一条观察事件一条信包。
- **不产对话**：观察事件不走对话处理闸门；机器人收到后在内部消化（见3.4）。
- **进程内皮消费**：public观察事件，桌宠皮进程内订阅做即时动画反应（不走信包，见2.3）；同时走信包推机器人。

### 3.4 两条消化路径（归机器人）

观察事件到机器人后，机器人内部两条消化路径——都归机器人，桌宠SDK只管推观察事件信包。

规则：

- **背景注入**：观察事件在机器人内部累积缓冲，组装上下文时预填进上下文（量小，大模型被动看到用户在做什么）。
- **触发主动**：高优先级观察（如"用户在哭"）在机器人演化层触发轻模式判断，产意图后主动发言（可能嘀咕到桌宠或发消息到qq）。
- **不走对话闸门**：观察事件不是对话触发，不占对话处理入口；只有触发主动发言时才走主动发言循环。
- **桌宠SDK不参与消化**：两条消化路径都在机器人内部，桌宠SDK只推观察事件信包。

## 第4章 跨进程数据流

桌宠SDK和机器人之间四条数据流，都走信包（见底座2.7）。

### 4.1 四条数据流

| 方向 | 数据流 | 谁发谁收 | 见 |
|---|---|---|---|
| 桌宠→机器人 | 对话消息 | 桌宠皮发，机器人收 | 2.1 |
| 机器人→桌宠 | 桌宠动作（说话/嘀咕/动画/移动/抛掷/睡眠/查姿态） | 机器人发，桌宠桥接与皮收执行 | 2.2/2.3 |
| 桌宠→机器人 | 观察事件 | 屏幕观察发，机器人收 | 3.3 |
| 机器人→桌宠 | 情绪与运行状态 | 机器人发，桌宠皮收驱动动画与吃白饭 | 4.2 |

前三条已在各章讲，本章定第四条——情绪与状态传递。

### 4.2 情绪与状态传递

机器人把人格的情绪状态、思考执行状态与 Token 消耗通过动态协议信包推给桌宠，桌宠皮据状态驱动动画与吃白饭表现。

```python
emotion_packet = {
    persona_id: "dafeiyu", # 人格
    emotions: {...},       # 情绪状态（从机器人内部状态取）
    work_status: "idle",   # 可选：当前工作状态（idle/thinking/executing/waiting/done/error）
    tokens_fed: 0,         # 可选：本轮消耗的 Token 增量（触发桌宠吃白饭特效与计数）
    ts: ...,
}
```

规则：

- **情绪来源**：情绪是机器人演化层产出的内部状态（见底座4.6人格演化），桌宠SDK不自己算情绪。
- **走动态协议推信包**：机器人按底座 `1.3.2` 注册状态推送动态协议编号（如 `bot.1`），把情绪与工作状态装入信包推给桌宠，事件驱动——状态变化时推。
- **节流**：情绪可能频繁变化，推信包要节流——显著变化才推，或定期推（如最多每秒一次），防信包风暴。
- **一人格一信包**：一个皮挂多个人格时，每个人格的状态各推一条信包。
- **桌宠消费**：桌宠桥接层收到信包后，调本机 `/dsh-pet-7340/anim`、`/dsh-pet-7340/work-status` 更新对应人格的表情/姿态与忙碌状态（见2.4）。
- **不回传**：状态信包是单向推送，桌宠不回喂结果给机器人。

## 第5章 桌宠承载人格

桌宠承载人格通过五个机制——人格在机器人内部（记忆/演化/身份），桌宠只承载表现（皮/动画/入口）。

### 5.1 五个承载点

| # | 承载点 | 机制 | 见 |
|---|---|---|---|
| ① | 情绪与动作表现 | 机器人推情绪信包+调身体动作→桌宠表情姿态与物理运动 | 2.3/4.2 |
| ② | 被注视感知 | 屏幕观察发注视事件→皮即时反应+推机器人 | 3.1/2.4 |
| ③ | 对话与表达 | 面板输入转信包推机器人，机器人调 `desktop_say`/`desktop_whisper` 说话 | 2.1/2.2 |
| ④ | 多人格并存 | 一个皮挂多人格，扇出多信包 | 2.5 |
| ⑤ | 皮可演化 | 换皮资产不影响人格 | 2.4 |

### 5.2 各点规则

规则：

- **① 情绪驱动动画**：不单独引入情感系统，直接复用机器人演化层产出的情绪（见底座4.6），机器人推情绪信包给桌宠，桌宠消费同一份情绪驱动表情姿态。无第二套情感模型。
- **② 被注视双消费**：注视事件→桌宠皮进程内订阅做即时反应（public，低延迟）+走信包推机器人注入上下文（人格"知道"被注视）。
- **③ 对话同入口**：桌宠对话走完整组装加大模型循环，跟qq消息同入口同循环（见2.1），不特殊路径。
- **④ 多人格独立**：一个皮挂多个人格，对话扇出多信包各独立回复（见2.5），同qq群多人格机制。
- **⑤ 皮肤配置随人格、重资产在桌宠**：每个角色人格在 `config/personas/{persona_id}.yaml` 的 `desktop_skin`（及 `voice`）中统一声明自己绑定的桌宠皮肤 `skin_id` 与专属音色模型（不污染 4 个 `.md` 提示词设定文件）；桌宠SDK按人格配置的 `skin_id` 加载对应的 `.webm` 动画池与角色包资产，换皮肤只需改人格配置文件中的 `skin_id`。

## 第6章 独立启停

桌宠SDK独立启停，不跟人格绑定——人格可在无桌宠时纯qq跑，桌宠可在无对话时纯动画加观察跑。

### 6.1 独立启停

规则：

- **启动**：桌宠SDK注册到底座作为外部模块（`module_id = "desktop_pet"`，见底座2.7/2.8），注册全部 11 个桌宠动作（`desktop_say`、`desktop_whisper`、`desktop_clear_bubble`、`desktop_play_anim`、`desktop_move`、`desktop_throw`、`desktop_set_sleep`、`desktop_get_pose`、`desktop_sense_environment`、`desktop_register_menu`、`desktop_unregister_menu`）；机器人运行时发现并注入给大模型。同时从本地 `desktop_menu_registry.json` 将已注册的自定义右键菜单项同步（Reconcile）至 `dsh-pet`。
- **关闭**：桌宠SDK注销，全部桌宠动作从注册清单移除；大模型不再看到桌宠动作（但本地 `desktop_menu_registry.json` 持久保留，下次启动自动恢复）。
- **不跟人格绑定**：人格可在无桌宠时纯qq跑；桌宠可在无对话时纯动画加观察跑（情绪驱动加注视反应不依赖对话）。两者通过信包松耦合。

### 6.2 启停影响

规则：

- **只影响桌面渠道与桌宠动作**：桌宠关了，11 个桌宠动作不可用（大模型看不到），人格其他能力（qq对话、内部合音/识音等）不受影响。
- **观察停**：桌宠关了，屏幕观察也关，不再推观察事件给机器人。
- **情绪停推**：桌宠关了，机器人不再推情绪信包给桌宠。

## 第7章 总体设计

### 7.1 组件

桌宠SDK内部几个组件，均由桌宠SDK进程组统一管理：

- **桥接主进程（Python）**：连接数据流转中心收发信包，托管 `dsh-pet` 子进程生命周期，维护持久化右键菜单注册表 `DesktopMenuRegistry`，将 11 个标准动作映射为本机 `/dsh-pet-7340/*` HTTP 控制调用，长轮询 `/dsh-pet-7340/menu/events` 捕获菜单点击转信包，并负责播放 `audio_ref` 合成语音。
- **桌宠皮渲染子进程（`dsh-pet` Electron）**：透明窗口、100+ 段 `.webm` 动作动画渲染、多屏物理引擎、气泡与聊天面板 UI（见第2章）。
- **屏幕观察组件（Python 进程内）**：观察事件采集、敏感度分级（见第3章）。
- **进程内协调**：屏幕观察采集的 `public` 事件直接经桥接层调本机接口驱动桌宠皮做即时动画反应（不走信包）。

### 7.2 对话消息、右键菜单互动与主说话流程

```mermaid
flowchart TB
    A[聊天面板输入文字/图片 或 点击自定义右键菜单项] --> B[拦截 /chat 或长轮询捕获 /menu/events]
    B --> C[桥接层转 proto.message 信包]
    C --> D{多人格?}
    D -->|是| E[扇出多条信包]
    D -->|否| F[一条信包]
    E --> G[逐条推机器人]
    F --> G
    G --> H[机器人走完整组装+大模型循环]
    H --> I[大模型可选调 synthesize_speech 合音]
    I --> J[大模型调 desktop_say / desktop_play_anim]
    J --> K[桌宠皮弹气泡+面板回显+播语音+做动作]
```

规则：

- 用户在聊天面板提交文本/图片（`/chat`）或点击自定义右键菜单项（`/menu/events` 查 `DesktopMenuRegistry` 转 `event_prompt`），桥接层统一转 `proto.message` 信包（见2.1、2.4）。
- 多人格扇出多条信包，每人格一条（见2.6）；单人格一条。
- 信包逐条推给机器人，走完整组装加大模型循环（见底座4.5）。
- 大模型回复桌面时调用 `desktop_say`（可先调机器人内部 `synthesize_speech` 拿到 `audio_ref` 一并传入），桌宠皮弹出气泡、回显聊天面板并同步播放语音。

### 7.3 身体动作、环境感知与菜单注册流程

```mermaid
flowchart TB
    A[机器人发桌宠动作信包] --> B[桌宠桥接层收]
    B --> C{动作类型}
    C -->|desktop_whisper/say/clear/move/throw/sleep| D[调 /dsh-pet-7340/* 执行<br/>单向结束 不回喂大模型]
    C -->|desktop_play_anim| E[调 /anim 可选 /lock 独占锁<br/>wait=True 时轮询 /playback/{id} 回喂结束状态]
    C -->|desktop_get_pose / desktop_sense_environment| F[调 /pose 或 /environment<br/>双向回喂实时姿态或城市天气数据]
    C -->|desktop_register_menu / unregister_menu| G[写本地 desktop_menu_registry.json<br/>若 dsh-pet 在线立即同步 /menu/item]
```

规则：

- 6 个纯触发动作（`desktop_say`、`desktop_whisper`、`desktop_clear_bubble`、`desktop_move`、`desktop_throw`、`desktop_set_sleep`）为单向输出（`returns = None`），执行完不回喂大模型。
- `desktop_play_anim` 支持 `wait`（调 `/playback/{id}?wait=ended,cancelled` 等待播完）与 `exclusive`（调 `/lock` 加演出独占锁），回喂 `{playback_id, status}`。
- `desktop_get_pose` 与 `desktop_sense_environment` 为双向查询动作，分别回喂桌宠实时姿态与按需查询的城市天气数据。
- `desktop_register_menu` 与 `desktop_unregister_menu` 直接读写本地持久化注册表 `desktop_menu_registry.json`（不依赖 `dsh-pet` 是否已启动），并在 `dsh-pet` 在线或重连上线时自动同步至 `/dsh-pet-7340/menu/item`。

### 7.4 观察事件流程

```mermaid
flowchart TB
    A[屏幕观察采集] --> B{敏感度}
    B -->|public 注视/姿态/空闲| C[进程内皮消费 做即时动画]
    C --> D[走信包推机器人]
    B -->|private 屏幕场景| E[走信包推机器人]
    D --> F[机器人内部消化 背景注入+触发主动]
    E --> F
```

规则：

- 屏幕观察采集事件，按敏感度分级（见3.2）。
- public（注视/姿态/空闲）：进程内驱动桌宠皮做即时动画+走动态协议信包推机器人。
- private（屏幕场景）：只走动态协议信包推机器人，不给皮。
- 机器人收到后内部两条消化路径（背景注入+触发主动，见3.4）。

### 7.5 注册到底座

桌宠SDK注册到底座作为外部模块（见底座2.7/2.8）。

规则：

- **注册为外部模块**：桌宠SDK独立进程，注册 `module_id = "desktop_pet"` 到底座，通过信包跟数据流转中心通信。
- **注册全量动作**：注册时声明暴露的 11 个外部动作（`desktop_say`、`desktop_whisper`、`desktop_clear_bubble`、`desktop_play_anim`、`desktop_move`、`desktop_throw`、`desktop_set_sleep`、`desktop_get_pose`、`desktop_sense_environment`、`desktop_register_menu`、`desktop_unregister_menu`）及各自的 `description` 与入参出参契约。
- **运行时发现**：机器人运行时从注册清单发现桌宠动作，注入给大模型（见工具架构1.1）。
- **事件订阅**：桌宠SDK把对话消息与菜单点击互动（`proto.message`）、观察事件（`desktop_pet.1`）走信包推给机器人；机器人把桌宠动作（`proto.action`）、情绪与状态（`bot.1`）走信包推给桌宠。

## 第8章 实现方案与开源协议合规

桌宠皮基于 `/Users/mi/Downloads/dsh-pet-main`（TypeScript + Node.js + Electron + Cordis 桌宠项目，上游仓库：`https://github.com/PC2005-cloud/dsh-pet`）接入，采用「Python 桥接主进程 + `dsh-pet` Electron 渲染子进程」架构实现。

### 8.1 接入结构与端口发现

`dsh-pet` 启动后在本机回环地址监听 `/dsh-pet-7340/*` HTTP 控制面，并将实际监听端口、Bearer Token 与 PID 写入运行时文件 `runtime.json`：

- **自动拉起与发现**：Python 桥接进程启动时拉起 `dsh-pet` Electron 进程（或连接已运行的实例），读取 `runtime.json` 获取 `port` 与 `token`，通过 `Authorization: Bearer <token>` 调用 `http://127.0.0.1:<port>/dsh-pet-7340/*`。
- **动作映射对照**：
  - `desktop_say` / `desktop_whisper` → `POST /dsh-pet-7340/broadcast`（传入 `text`、`image`、`durationMs`、`anim`、`petId`）
  - `desktop_clear_bubble` → `POST /dsh-pet-7340/bubble/clear`
  - `desktop_play_anim` → `POST /dsh-pet-7340/anim`（传入 `name`、`facing`、`petId`）+ 可选 `POST /dsh-pet-7340/lock`（`exclusive=True` 时加锁，完后 `/lock/release`）+ 可选 `GET /dsh-pet-7340/playback/{playbackId}?wait=ended,cancelled`（`wait=True` 时等待播完）
  - `desktop_move` → `POST /dsh-pet-7340/position`（传入 `x`、`y`、`mode`、`duration`、`petId`）
  - `desktop_throw` → `POST /dsh-pet-7340/throw`（传入 `angle`、`power`、`petId`）
  - `desktop_set_sleep` → `POST /dsh-pet-7340/sleep`（`sleeping=True`）或 `POST /dsh-pet-7340/wake`（`sleeping=False`）
  - `desktop_get_pose` → `GET /dsh-pet-7340/pose?pet=<channel_ref>`
  - `desktop_sense_environment` → `POST /dsh-pet-7340/environment`（`show_bubble=True` 时带 `?pet=<channel_ref>`，`fresh=True` 时带 `fresh=1`）
  - `desktop_register_menu` / `desktop_unregister_menu` → 持久化写入 `runtime_data/desktop_menu_registry.json`，并同步调用 `POST / DELETE /dsh-pet-7340/menu/item`；后台协程长轮询 `GET /dsh-pet-7340/menu/events?after={seq}&wait=25000`
  - 工作状态联动 → `POST /dsh-pet-7340/work-status`（传入 `status`）
  - 吃白饭/余额联动 → `POST /dsh-pet-7340/balance` 与 Token 消耗档位动画触发

### 8.2 保留（原样复用 `dsh-pet` 能力）

规则：

- **视频动画与物理引擎**：完整保留 `dsh-pet` 的 100+ 段 VP9-Alpha `.webm` 透明视频渲染、跨显示器边缘碰撞、弹簧与重力抛掷物理效果。
- **资产管线**：保留 `dsh-pet` 的 `assets/videos` 动作池与 `assets/memes` 表情包池加载管线。
- **窗口与面板交互**：保留透明置顶无边框窗口、鼠标穿透、拖拽抛掷、头顶气泡、聊天抽屉面板与吃白饭 UI。

### 8.3 新增与改造

规则：

- **接管聊天入口（替换内置 `DefaultChatMemoryProvider`）**：在 `dsh-pet` 的 `src/host/plugin/chat-memory.ts` 中注入桥接 Provider，拦截用户在聊天面板发送的文字与图片（`POST /dsh-pet-7340/chat`），通过本地回调转发给 Python 桥接器封装为 `proto.message` 信包推给机器人；机器人回复时经 `desktop_say` 推回面板与头顶气泡。
- **音频播放联动**：`desktop_say` / `desktop_whisper` 传入机器人内部 `synthesize_speech` 生成的 `audio_ref` 时，由桥接层触发本机音频播放，与桌宠气泡和说话动画同步。
- **屏幕观察与注视检测**：在 Python 桥接进程内运行屏幕观察组件（注视/姿态/空闲/屏幕场景），`public` 事件直接调 `/dsh-pet-7340/anim` 做低延迟反应，同时封装 `desktop_pet.1` 动态协议信包推给机器人。
- **情绪与吃白饭消费**：桥接层接收机器人 `bot.1` 状态信包，映射为 `/dsh-pet-7340/anim`、`/dsh-pet-7340/work-status` 与吃白饭 Token 计数更新。

### 8.4 移除与禁用

规则：

- **禁用自带 LLM 与定时碎碎念**：强制关闭 `dsh-pet` 的 `whisperEnabled` 定时 LLM 碎碎念与 `DefaultChatMemoryProvider.generate` 的 OpenAI 兼容接口直连——所有思考、主动发言与对话统一归机器人组装层与演化层。
- **禁用独立记忆与业务存储**：禁用 `dsh-pet` 本地的 `memory.json` 读写，且不向大模型暴露 `dsh-pet` 的 `/todos`、`/notes` 接口——记忆、长会话与文件统一归机器人对应模块。
- **禁用内置独立语音服务**：强制关闭 `dsh-pet` 的 `voiceEnabled`（`src/voice/` 内置 TTS/ASR），语音统一由机器人内部原生工具 `synthesize_speech` / `transcribe_audio` 提供。

### 8.5 硬约束

规则：

- **不准调LLM**：桌宠SDK不准调LLM，所有对话/思考归机器人组装层加大模型。
- **不准写记忆**：桌宠SDK不准写记忆，归机器人记忆模块。
- **不准碰人格提示词设定与记忆私钥**：桌宠SDK不准读写人格的 4 个 `.md` 提示词设定文件与记忆私钥；仅读取人格工程配置（`config/personas/{persona_id}.yaml`）中的 `desktop_skin` 皮肤绑定字段（或由机器人同步的 `skin_id`）加载对应角色包视频资产（见2.5）。

### 8.6 开源协议与角色形象合规声明

`dsh-pet-main` 采用「代码 MIT 许可 + 角色形象与动画素材 CC BY-NC-SA 4.0 许可」的双层授权结构，接入与分发时必须严格遵守以下四条合规规则：

1. **源码 MIT 许可保留**：在项目根目录 `THIRD_PARTY_NOTICES.md` 与 `modules/desktop_pet/LICENSE.dsh-pet` 中完整保留 `dsh-pet` 原 `MIT License` 全文及版权声明（`Copyright (c) 2026 PC2005-cloud`）。
2. **衍生二创公开渠道署名**：按 `dsh-pet` 二创约定，在项目 `README.md`、架构文档及关于页显式标注上游仓库地址：`https://github.com/PC2005-cloud/dsh-pet`。
3. **角色形象出处署名（CC BY）**：在 `README.md` 与 `config/personas/dafeiyu.yaml` 头部注释中注明大肥鱼形象出处——原型「溟月」出自 B 站 [@上善无形](https://space.bilibili.com/4456176)，DeepSeek 版（女仆鲸鱼娘「大肥鱼」）设计出自 B 站 [@ZipZipPipe](https://space.bilibili.com/4168597)。
4. **非商业使用与资产解耦（CC BY-NC-SA 4.0）**：大肥鱼形象及 `assets/webm/`、`assets/memes/` 动画与表情包素材遵循 [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/deed.zh-hans)（署名 · 非商业 · 相同方式共享），**严禁用于任何形式的商业化收费行为**，衍生素材须以相同协议共享。机器人底座代码与具体角色资产通过 `config/personas/{persona_id}.yaml` 与 `pet pack` 机制完全解耦，更换其他自有版权角色时只需替换角色包资产目录。
