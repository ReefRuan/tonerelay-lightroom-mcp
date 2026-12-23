# ToneRelay · Lightroom Classic 对话修图

[中文](README.md) · [English](README.en.md)

**说出想要的效果，在 Lightroom 里看结果，接着改。**

按参考图调色、精修人物和光影，也能为一组照片选片打标。编辑留在 Lightroom Classic，原片保留。

**[⭐ 给 ToneRelay 点个 Star](https://github.com/ReefRuan/tonerelay-lightroom-mcp) · [看真实修图](https://reefruan.github.io/tonerelay-portal/#experience) · [一键安装](#一键安装)**

[![真实 Lightroom 对话修图：左侧是 Lightroom，右侧并排展示山景原图与调色结果](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/portal-experience.jpg)](https://reefruan.github.io/tonerelay-portal/#experience)

## 0.9.0.0 更新

- **画笔蒙版。** 让 Agent 沿发束和肩线补光。笔触保留在 Lightroom 虚拟副本上，随时可以微调。黑白预览用于估计范围，实际效果看 Lightroom 渲染。
- **对比不同版本。** 一次可对比最多 9 张已保存的预览。正文显示效果取决于客户端。
- **切换修图工具。** 把调好的 TIFF 送到 Photoshop 或 PhotoCraft。也可以把 RAW 和独立的 XMP 交给 PhotoCraft。
- **按任务查找工具。** 默认从 5 个 MCP 入口按需查询选片、调色或蒙版等操作，客户端也能请求完整工具列表。

Scene Batch 的原始贡献来自 [@lele183 的 PR #2](https://github.com/ReefRuan/tonerelay-lightroom-mcp/pull/2)。

## 看过一版，再接着修

> “感觉暗部太黑了，再调整一下。”

先讨论照片想达到的效果，或发一张喜欢的参考图。Agent 给出一版后，可以继续调整阴影、高光、冷暖和层次。下面是同一次对话中，根据反馈继续精修的实际过程。

[![Adobe Lightroom Classic 与 ToneRelay MCP 的对话精修：参考图、第一版结果与提亮暗部后的第二版](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/dialogue-workflow.png)](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/dialogue-workflow.png)

左侧是 Lightroom 实际画面，右侧是参考图、两轮对话与修改结果。点击图片可看大图。

## 从一张照片，到一整组照片

[![ToneRelay MCP 工具一览：修图参数与回读、批量操作与导出、图片测量与对比](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/mcp-tools-list.zh.jpg)](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/mcp-tools-list.zh.jpg)

| 你想做的事 | 可以这样说 |
| --- | --- |
| 查看当前照片与同目录图片 | “看看我当前选中的照片，再给我看同目录的 10 张预览。” |
| 按参考图调整颜色与影调 | “参考这张图的冷暖和层次，先给当前照片试一版。” |
| 细调人物与背景 | “背景保留现在的感觉，把人物曝光和暗部再修一下。” |
| 选片与整理 | “看看这组照片，先提出星级和旗标建议，我确认后再写回。” |
| 探索风格与效果 | “比较不同风格参考，讨论哪一种适合这张照片。” |

### 后台批量选片，按你的标准打标

ToneRelay 提供后台批量浏览、比较和打标工具。如何选片，由你定标准；Agent 可以直接使用 Lightroom Classic 的星级、旗标和颜色标签记录结果。

[![Lightroom 批量选片与照片整理：目录网格、双图比较以及 Agent 星级和旗标写回记录](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/batch-workflow.png)](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/batch-workflow.png)

### 人物曝光与整体光影一起调整

> “蒙版恢复人物曝光和整体曝光。”

全局影调与主体局部调整可以配合进行。看过实际图片后继续修正亮度、边缘与画面关系。

[![Lightroom 主体蒙版与全局曝光配合：人物提亮、原图和修改后照片的实际对比](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/subject-mask.png)](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/subject-mask.png)

### 把参考方向用到多张照片

同一组照片的光线和主体各不相同。Agent 可以结合参考图逐张判断，再把调整结果带回 Lightroom 继续查看。

[![Lightroom 参考图仿色工作流：多张参考图、按照片光线选择方向并回读调色结果](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/reference-color.png)](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/reference-color.png)

以上展示图取自 Portal，裁边与圆角仅用于页面排版；其中的 Lightroom 与 Agent 对话来自作者此前的实际工作流，并非本轮重新执行修图。没有重绘照片、修改对话或虚构结果，也不作为速度或 Token 对照测试。[查看实际素材来源](https://github.com/ReefRuan/tonerelay-portal/blob/main/public/experience/SOURCES.md)。具体效果取决于照片、参考目标和所用模型。

<a name="source-installation"></a>

## 把当前照片送到 PhotoCraft 或 Photoshop

在 Lightroom Classic 里选好要继续修的那一版，把下面任一条提问发给能操作本机编辑器的 Agent。需要安装对应的桌面应用。

### 推入 PhotoCraft，接着调曲线

> 把当前虚拟副本按原尺寸送到 PhotoCraft。用 16 位 TIFF 保留这版调色和裁切，打开并核对尺寸后交给我。

TIFF 保留渲染后的画面。如果想从原片重新调白平衡，可以换一种方式。

> 在 PhotoCraft 打开这版对应的 RAW，把 Lightroom 调整另存为独立 XMP。检查参数是否载入，别覆盖已有的 XMP。

必要时在 PhotoCraft 中手动载入设置。两个软件对同一份显影参数的呈现可能不同。

### 推入 Photoshop，精修穿过彩窗的光

> 把当前选片以原尺寸 16 位 TIFF 在 Photoshop 里打开。保留窗上的颜色和高光，先别替我修，我要自己加一层光。

如果已经开始画光，下一次可以说“切回刚才带图层的 Photoshop 工程，保留未保存的修改，不要重新导出”。Agent 需要能核对本机文档。仅完成导出时，请先查看文件位置。

### 回顾 Lightroom 里的版本

> 把这张图已保存的修前、首调和末调并排放到回复里，标明 A、B、C。找不到的版本请告诉我。

支持比较 1–9 张已保存的预览。外部工程里的改动需要另行保存并导入，才会出现在 Lightroom 里。

## 一键安装

复制下面整段发给当前 Agent。两个链接是同一项目的官方主源和备用；Agent 会先检查已有安装，再读取仓库内的完整说明。“一键”指复制入口，系统确认和 Catalog 授权仍需本人完成。

<!-- install-short-prompt:start -->
```text
请在当前 Agent 客户端安装或更新 ToneRelay for Lightroom Classic。
目标：执行时官方公开 MCP 仓库 main 分支的最新代码。先查询并记录一次完整的 40 位 commit，整次安装统一使用该提交，期间 main 前进也不混装；我明确指定版本或 commit 时按我的指定。
官方主源及备用：
https://github.com/ReefRuan/tonerelay-lightroom-mcp
https://gitee.com/ReefRuan/tonerelay-lightroom-mcp

先只读检查：未安装则安装；已有较旧版本即使健康也更新到目标；版本与 commit 均相同且健康时只核验并接入，不重复安装。较新版本、开发版或来源不明时先报告差异，不静默降级。只有我明确要求“只接入客户端”或“不升级”时才跳过更新。
核验公开仓库身份，通过官方 API 或 Git 解析 main，完整阅读所得提交根目录的 INSTALL-PROMPT.md、FAQ.md 和 INSTALL.md。源码附带旧提示词的提交号不能替换本次解析结果。本次已授权普通安装／更新步骤。将完整源码放入 ToneRelay 专用安装根目录，组件统一到该提交。已解析 GitHub main 时，备用源须提供同一提交；最初仅 Gitee 可达时解析其 main，并说明尚未核验 GitHub 的最新状态。
保留照片、Catalog、数据、有效配置、访问模式、绑定、其他客户端条目和用户修改过的 Skill。完成必要授权及真实客户端的只读验收，报告实际运行版本与未验证项；不重放结果未知的写入。
```
<!-- install-short-prompt:end -->

完整上下文均在本仓：[安装提示词](INSTALL-PROMPT.md) · [FAQ](FAQ.md) · [平台安装说明](INSTALL.md)。提示词与 FAQ 从 Portal 的公开文档同步，[来源与文件校验值](INSTALL-CONTEXT.json)随源码保存；下载后可在本地读取，不依赖 Portal 在线。GitHub 不可达时可使用上述官方 Gitee 镜像，核对固定提交与文档是否齐全，不把滞后镜像称为最新版。

安装并验收完成后，打开 Lightroom Classic 与目标 Catalog、选中照片，在对话中说：

> 开始 Lightroom 修图。

## 关于照片与编辑

常规显影流程通过独立虚拟副本保留原片，可以查看已有版本并继续调整。星级、旗标和颜色标签会按已确认的任务写回 Catalog。RAW sidecar 等直接文件操作需要明确授权并指定目标。执行情况以 Lightroom 实际回读和返回的图像为准。

ToneRelay 是独立项目，非 Adobe 官方产品，与 Adobe 无隶属或背书关系。该集成面向 **Lightroom Classic**，不等于支持云版 Lightroom 或 Photoshop。

## 许可证

Copyright (C) 2026 Reef Ruan。

本仓库当前版本中作者原创的代码、运行 Prompt、Skill 与说明采用 [GNU AGPL-3.0-only](LICENSE)，与 Portal 一致。第三方依赖继续适用各自的许可证；Adobe 软件、产品及商标不由本项目授权。照片、参考图及截图素材不纳入代码的 AGPL 授权，按其[来源与原许可](https://github.com/ReefRuan/tonerelay-portal/blob/main/public/experience/SOURCES.md)处理。历史提交保留当时附带的许可证，不改写 Git 历史。

## 联系方式

作者：[Reef](https://github.com/ReefRuan)

QQ：1843727310 · 邮箱：[leningruan1@gmail.com](mailto:leningruan1@gmail.com)
