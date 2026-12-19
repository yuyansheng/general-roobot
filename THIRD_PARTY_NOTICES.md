# 第三方软件与素材声明（THIRD_PARTY_NOTICES）

本项目在桌宠模块中接入并改造了开源项目 **dsh-pet**，并使用了大肥鱼角色形象与动画/表情包素材。
两类内容分别适用不同的许可协议，详见下文。

---

## 1. dsh-pet（代码，MIT License）

- **上游仓库**：<https://github.com/PC2005-cloud/dsh-pet>
- **版权声明**：`Copyright (c) 2026 PC2005-cloud`
- **许可证**：MIT License
- **本项目集成位置**：
  - `runtime_data/third_party/dsh-pet-fork/dsh-pet/`（本地 fork，含 `lib/standalone.js` 等构建产物）
  - `modules/desktop_pet/`（Python 桥接、11 个标准动作、`DesktopMenuRegistry`、菜单/事件同步）
- **许可全文副本**：`modules/desktop_pet/LICENSE.dsh-pet`

```text
MIT License

Copyright (c) 2026 PC2005-cloud

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

说明：本地 fork 在上游基础上移除了自带 LLM、独立对话记忆与独立语音服务，对话入口经
`DSH_PET_CHAT_PROXY` 转发给本项目 Python 桥接进程；本项目在 `modules/desktop_pet/` 中新增
11 个标准动作桥接、独立右键菜单注册表与事件推送等能力。再分发时请完整保留上述 MIT 版权与
许可声明，并在公开渠道标注上游仓库地址 <https://github.com/PC2005-cloud/dsh-pet>。

---

## 2. 大肥鱼角色形象与动画/表情包素材（CC BY-NC-SA 4.0）

- **原型「溟月」**：出自 B 站 [@上善无形](https://space.bilibili.com/4456176)
- **DeepSeek 版「大肥鱼」（女仆鲸鱼娘）设计**：出自 B 站 [@ZipZipPipe](https://space.bilibili.com/4168597)
- **素材范围**：大肥鱼角色形象，以及 dsh-pet 的 `assets/webm/` 动画、`assets/memes/` 表情包等
  动画与表情包素材（含仓库内 `modules/desktop_pet/assets/` 下的相关角色资产）。
- **许可证**：[CC BY-NC-SA 4.0（署名-非商业性使用-相同方式共享 4.0 国际）](https://creativecommons.org/licenses/by-nc-sa/4.0/deed.zh-hans)

**使用限制**：

1. 必须保留上述作者署名与素材出处；
2. **严禁用于任何形式的商业化收费行为**（包括但不限于付费分发、付费壁纸/表情包售卖、商业广告代言等）；
3. 修改、改编或基于上述素材的衍生素材，必须以 **CC BY-NC-SA 4.0** 相同协议共享。

机器人底座代码与具体角色资产通过人格配置 `desktop_skin` / `skin_id` 及 `pet pack` 机制解耦；
若替换为其他自有版权角色，请替换对应角色包资产并遵守该角色自身许可。

---

## 3. 飞鱼语音服务（astrbot_plugin_feiyu_voice）

- **项目**：飞鱼声音 / `astrbot_plugin_feiyu_voice`
- **源码仓库**：<https://github.com/Esmerubphire/astrbot_plugin_feiyu_voice>
- **插件元数据作者与仓库**：`kaiyuey03`，<https://github.com/kaiyuey03/astrbot_plugin_feiyu_voice>
- **本项目集成位置**：`modules/voice_store/` 通过本机 HTTP 服务调用飞鱼语音；飞鱼服务源码、
  模型、运行依赖和原始音频不随本仓库分发，实际运行目录位于本地被忽略的
  `runtime_data/third_party/astrbot_plugin_feiyu_voice/`。
- **许可说明**：上游 `NOTICE.md` 明确说明，上游未对本地原创源码、模型、角色身份、源录音或
  本地素材授予统一的 open-source / commercial-use 许可；使用和再分发时须遵守上游
  `NOTICE.md`、`COPYRIGHT.md` 及发布者授权，不应将其改写或宣称为 MIT 等统一许可证。
- **声音素材署名**：飞鱼声库的原始音频素材来自 B 站 UP 主
  [**星落落_oi**](https://space.bilibili.com/30584746/)；训练素材均已取得原 UP 主授权，
  用于本项目声库训练。完整说明见上游 `COPYRIGHT.md`。
- **上游第三方组件许可**：
  - Applio / RVC 代码：MIT License，`Copyright (c) 2026 AI Hispano`；
    本地副本：`modules/voice_store/third_party/feiyu/LICENSE-Applio-MIT.txt`。
  - CosyVoice：Apache License 2.0；上游模型
    `FunAudioLLM/Fun-CosyVoice3-0.5B-2512`，代码
    <https://github.com/FunAudioLLM/CosyVoice>；本地副本：
    `modules/voice_store/third_party/feiyu/LICENSE-CosyVoice-APACHE-2.0.txt`。
  - SoulX-Singer：Apache License 2.0；本地副本：
    `modules/voice_store/third_party/feiyu/LICENSE-SoulX-Singer-APACHE-2.0.txt`。
  - MSST / audio-separator 及其他运行依赖继续遵循各自上游许可。
- **本地声明的副本**：
  - `modules/voice_store/third_party/feiyu/NOTICE.md`
  - `modules/voice_store/third_party/feiyu/COPYRIGHT.md`
  - `modules/voice_store/third_party/feiyu/NOTICE-FeiyuVoice-CosyVoice3.md`
  - `modules/voice_store/third_party/feiyu/NOTICE-FeiyuVoice-RVC.md`
  - `modules/voice_store/third_party/feiyu/COPYRIGHT-FeiyuVoice-CosyVoice3.md`
  - `modules/voice_store/third_party/feiyu/COPYRIGHT-FeiyuVoice-RVC.md`

本仓库只包含对本机语音服务的适配代码，不包含飞鱼模型、训练音频、凭据或本地配置。若要在其他
环境中使用飞鱼服务，请从上游获取并遵守其分发条款。
