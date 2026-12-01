---
name: tonerelay-lightroom
description: 在用户要用 Lightroom Classic（LR）看图、导入照片、读取当前显影参数、选片打星或旗标色标、修图调色、命名编辑上下文或比较版本，或查询、安装、修复、卸载 ToneRelay 时使用；也适用于 ToneRelay 工具未出现或连接失败。普通图片生成及其它软件修图不使用。
---

# ToneRelay Lightroom

这是发现与启动入口。修图遵循当前 MCP 的 Runtime Operator 指令和实际工具 schema。

- **工具可用**：通过客户端的工具发现入口找到 ToneRelay，直接按 Runtime 指令完成看图、导入、标记、修图、Episode 标签与版本对比或配置查询；导入确认流程见 Runtime Operator 的“导入”节，局部字段以工具 schema 为准；普通使用不加载安装资料。
- **工具缺席**：先核对当前客户端的插件及 MCP 是否启用、是否需要官方刷新或重连。已知维护入口时可执行一次有界 `status`，报告首个阻塞及下一步；区分客户端接入、Bridge、Lightroom 和 Catalog 授权。独立握手不等于当前会话已连接；普通修图不翻源码或临时编写 stdio 客户端。工具缺席**禁止按“未安装”静默略过**：在已验证安装源码里运行 `python tools/check_client_mcp.py <客户端清单...>`（支持 Kimi `kimi.plugin.json` 与 Codex `config.toml`），把首个 FAIL 作为阻塞 loudly 报告给用户——清单里的 launcher 路径写死过期是最常见原因。
- **安装、升级、换机或修复**：按需读 [installation.md](references/installation.md)。每个客户端分别交付并验证 MCP 与本 skill，保留已完成步骤。
- **卸载**：读 [uninstallation.md](references/uninstallation.md)，依据安装清单和离线检查处理。
- **明确要求验收**：再读 [acceptance.md](references/acceptance.md)；普通安装不包含照片写入试验或清空重装。

普通查询直接回复结果，不改配置、技能或记忆。发现说明与实际接口冲突时报告差异；未知写入不重放。

## 可选模式 · 场景分组批量修图（Scene Batch）

### 何时提示与开启

默认使用普通修图。用户要求批量调色时，先按 MCP 规则固定本轮照片范围，按去重后的待修照片计数。范围达到 100 张（含）且目标适合按光线场景分组、同步锚点风格时，明确告诉用户：

> 这批有 {张数} 张照片（100+）。可选开启「场景分组批量修图（Scene Batch）」：先修每组锚点，再批量同步、导出和复核。默认按普通模式修图。

只有用户明确选用 Scene Batch、明确要求按场景用锚点批量同步，或接受这项建议时，本轮才开启。明确选用时也可以用于小批量，无需再次确认。仅启动 Lightroom、浏览、筛选、打星或审查已有成片时，按原任务意图处理。即使提到了 100 张，也不主动扩大照片范围或取得额外写入授权。

### 启动条件

- 通过 `trlr_health` 核对实际 Catalog 与授权。目标以明确的 Catalog、文件夹 ID、原片及工作副本 UUID 为准。源文件必须在本机可读，并与本轮 Catalog 清单对应。照片分布在多个目录、文件名 stem 有冲突或光线不适合统一时，先按可核对的目录拆分，无法可靠映射的项目走普通修图。
- 使用该客户端已接入的同一套 ToneRelay Runtime。由已有维护入口的 `status` 查得安装根与活动版本。用该版本的受管 Python（macOS `.venv/bin/python`，Windows `.venv/Scripts/python.exe`）运行同一版本 `source/plugins/tonerelay-lightroom/scripts/scene_batch/cli.py`。以解析后的活动版本目录为准。连接 Lightroom 的命令显式传入与当前 MCP 接入一致的 `--config`，确认其指向同一 Target、Catalog 和访问模式。使用 Runtime 已锁定的 NumPy 和 Pillow。解释器、脚本、配置或本机执行能力不可用时，走下方普通模式回退。
- 保存本轮计划、状态和结果。锚点与每张批量目标均使用已确认、未保护且归属原片的独立工作虚拟副本。优先沿用本轮已明确绑定的副本。新建副本按普通 MCP 流程执行。多个 Agent 分配互不重叠的 UUID 和独立状态文件，Lightroom 仍在 Bridge 内串行处理命令。

### 执行步骤

以下 `<PY> <CLI>` 分别指上一步核实的解释器和脚本，路径有空格时加引号。PowerShell 用 `& $PY $CLI`。额外参数可在相应子命令用 `--help` 查看。

1. **分场景。** 运行 `<PY> <CLI> segment --input <源照片目录> --stems <范围内逗号分隔的stem> --output <工作目录>/seg`。检查 `scene_overview.jpg`、`color_barcode.jpg` 和 `scenes.json` 的分组与锚点。可用 `--prefer-stems` 优先选择已挑中的照片，用 `--resegment` 读取保存的特征重分组。慢速磁盘可用 `--workers 1`。
2. **修锚点。** 用每组一个工作虚拟副本看图、调色、复看，确认同组照片适合共享配方。用普通 MCP 写入锚点的显影调整。确需对未调过白平衡的 `As Shot` RAW 一次设置色温与色调时，用 `apply-anchor --vc-uuid <目标UUID> --request-id <本次UUID> --state <独立锚点状态.json> --settings-file <参数.json> --render <锚点预览.jpg> --config <配置.json>`，成对提供 `Temperature` 和 `Tint` 并检查实际回读和预览。
3. **建计划。** 用 `read-anchors --scenes <scenes.json> --anchor S01=<锚点UUID> --output <recipes.json> --config <配置.json>` 读取各组配方，重复 `--anchor` 覆盖全部场景。用 `plan --scenes <scenes.json> --recipes <recipes.json> --folder-id <目录ID> --flag <本轮旗标筛选>`，添加与本轮范围一致的 `--stems`，为每张目标重复传入 `--target-vc STEM=<工作副本UUID>`，并传 `--output <plan.json> --config <配置.json>`。范围包含所有旗标时显式用 `--flag all`，按需要开启 `--auto-exposure`、`--auto-nr`。核对计划范围、原片对应关系和跳过原因。
4. **试跑，再同步和导出。** 用 `sync --plan <plan.json> --state <sync_state.json> --output-dir <本轮导出目录> --config <配置.json> --dry-run` 核对待写和待导出数量，确认后去掉 `--dry-run`。等待执行反馈，使用持久状态跟踪进度。仅补导出用 `--export-only`，有文件体积目标时才加 `--max-file-kb`。保留既有成片和原请求的状态。
5. **复核与返修。** 用 `audit --input <本轮导出目录> --scenes <scenes.json> --grid --output <审查目录>`。检查分页拼图与异常图，对需要调整的照片重新看参数和画面。可以通过 `plan --overrides <overrides.json>` 加按 stem 映射的参数覆写。裁剪可填 `crop` 的 `angle`、`zoom`、`center_x`、`center_y`、`aspect`，或用正向画面的归一化 `box`。重新计划时沿用已核对的目标 UUID，`sync --stems` 只处理待返修的照片。

### 出错时自动回到普通修图

准备、分组、锚点、计划、同步、导出或复核发生失败时，本轮自动退出 Scene Batch，简短说明原因和已完成进度。同步返回失败、冲突、待处理或未核实导出项时，按部分完成处理。仅被审计指标标记的照片仍应正常复核。无需再次询问是否切换。授权和目标仍有效时，从当前确定的状态用普通 MCP 的看图、读取参数、原位精修和导出继续同一任务。

- 保留原计划、状态、请求 ID、Bridge job ID 和已有 JPEG。批处理可能部分写入。以逐图回读确认哪些已经完成，只补剩余工作。参数已确认而仅缺导出时查原导出作业或补导出。
- 对仍可能在执行或结果未知的旧写入，先查原作业或持久状态，并回读对应虚拟副本。沿用原请求核对，避免换 ID 重放或用 `--force-reapply` 作为回退手段。结果仍不明确时标记受影响照片，先继续确定不重叠的照片。对已结束的作业，下一次修改基于新观察和新决定。
- Catalog 身份或授权异常时，沿用普通 MCP 的恢复和授权规则。恢复后继续普通修图。用户主动要求停止时，保留进度并停止。再次开启 Scene Batch 以用户的明确选择为准。
