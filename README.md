# 通用人格机器人（general-roobot）

以数据流转中心（hub）为底座的多进程人格机器人：包含 QQ / 桌面渠道 SDK、机器人核心（bot_core）、
数据与文件模块、本地小模型服务以及桌宠 SDK。桌宠模块通过本机回环 HTTP 桥接
[dsh-pet](https://github.com/PC2005-cloud/dsh-pet) 渲染进程，承载标准 11 个桌宠动作与独立右键菜单。

## 桌宠模块（`modules/desktop_pet/`）

- 主实现：[pet_module.py](modules/desktop_pet/pet_module.py)（`module_id = "desktop_pet"`）；
  [main.py](modules/desktop_pet/main.py) 仅作为兼容入口。
- 对外 11 个标准动作：
  `desktop_say`、`desktop_whisper`、`desktop_clear_bubble`、`desktop_play_anim`、`desktop_move`、
  `desktop_throw`、`desktop_set_sleep`、`desktop_get_pose`、`desktop_sense_environment`、
  `desktop_register_menu`、`desktop_unregister_menu`。
- 独立右键菜单注册表：[desktop_menu_registry.py](modules/desktop_pet/desktop_menu_registry.py)，
  持久化到 `runtime_data/desktop_menu_registry.json`，离线可写，dsh-pet 上线/重连时自动对账同步。
- dsh-pet 桥接：[dshpet_bridge.py](modules/desktop_pet/dshpet_bridge.py)，运行时从 dsh-pet 的
  `runtime.json`（含独立模式 `standalone-runtime.json`）发现 port/token，找不到时回退
  `DSH_PET_RUNTIME_FILE` / `DSH_PET_URL` / `DSH_PET_PORT` / `DSH_PET_TOKEN` 或
  `config/desktop_pet.yaml` 中的 `dsh_pet_url` / `dsh_pet_token`，不硬编码端口与 token。
- dsh-pet API 与实现文档的字段差异（菜单 owner/labels、`duration`、`ttl`、`wait+timeout` 等）
  由桥接层兼容适配，并记录到 `runtime_data/desktop_pet_compat.json`。
- 子进程托管：`config/desktop_pet.yaml` 的 `auto_start`（默认配置为 `true`，也可用
  `DSH_PET_AUTO_START=1`）在 runtime.json 不存在/连接失败时拉起
  `node lib/standalone.js`（cwd 为 `dsh_pet_dir`，注入 `DSH_PET_CHAT_PROXY` 等环境，
  子进程输出写入 `runtime_data/desktop_pet/dsh_pet_child.log`）；退出时先请求
  `POST /shutdown` 优雅关闭自己拉起的子进程，超时才 terminate/kill，**不会触碰用户手动启动的 dsh-pet**。
- 启动编排：`scripts/launcher.py` 直接启动 `modules.desktop_pet.pet_module`；
  `modules.desktop_pet.main` 仅保留兼容转发。

## 开源协议与角色素材署名

### dsh-pet（代码，MIT License）

- 上游仓库：<https://github.com/PC2005-cloud/dsh-pet>
- 版权：`Copyright (c) 2026 PC2005-cloud`
- 本项目在 [third_party/dsh-pet-fork](runtime_data/third_party/dsh-pet-fork/dsh-pet) 保留本地 fork，
  在 [modules/desktop_pet](modules/desktop_pet) 提供 Python 桥接与动作适配。
- MIT 许可全文见 [modules/desktop_pet/LICENSE.dsh-pet](modules/desktop_pet/LICENSE.dsh-pet) 与
  [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

### 大肥鱼形象与动画/表情包素材（CC BY-NC-SA 4.0）

- 原型「溟月」：B 站 **@上善无形** <https://space.bilibili.com/4456176>
- DeepSeek 版「大肥鱼」设计：B 站 **@ZipZipPipe** <https://space.bilibili.com/4168597>
- 大肥鱼角色形象及 `assets/webm/` 动画、`assets/memes/` 表情包等素材遵循
  [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/deed.zh-hans)
  （署名 · 非商业性使用 · 相同方式共享）。
- **严禁用于任何形式的商业化收费行为**；衍生素材须以相同协议共享。
- 完整声明与第三方许可见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
