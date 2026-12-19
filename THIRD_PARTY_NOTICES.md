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
