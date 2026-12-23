# ToneRelay 常见问题

## DSH 为什么一直查配置，怎么直接接入？

DeepSeek Harness 先确定当前 profile 和 DSH_HOME。只看当前 profile 的 cordis.yml、cordis.patch.yml 及 dsh <profile> --dump-config 中相关条目，过滤凭据和大段 schema。不要解包 app.asar、扫描其他用户目录或改写整个配置。已有 MCP 管理器就通过它增改一条，避免重复注册。

DSH headless 0.3.0-rc.2 已内置客户端。没有管理器时，直接将下面的 YAML 项合入 $DSH_HOME/profiles/headless/cordis.patch.yml 顶层列表。已有同名服务则更新原项。用安装器 mcp_server 中的 command、args 和 env 替换示例的三个值。

```yaml
- insert:
    - id: mcp-tonerelay
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: tonerelay-lightroom
        transport: stdio
        toolLoading: eager
        failOnStartupError: true
        startupTimeoutMs: 30000
        command: '<command>'
        args: []
        env: {}
```

用 --dump-config 核对合并后只有一项。完整 Skill 位于 $DSH_HOME/skills/tonerelay-lightroom，保留用户修改。新会话调用 mcp__tonerelay-lightroom__trlr_health，别再次发送安装请求。

## DSH 能独立握手却没有工具怎么办？

检查启动诊断。DSH 0.3.0-rc.2 默认限制为 32768 字节，超过时可显示 server instructions exceed maxInstructionBytes。优先使用默认值。仅在确认出现该报错且正在使用旧版长说明时，给已核验的 ToneRelay 服务 config 单独加一行 maxInstructionBytes: 131072，不改全局。新会话验证工具发现和调用。工具调用返回 lrops=true 但 ok=false 时，继续检查插件和图库，不能宣布验收通过。

## macOS 提示 Cannot record a stable MCP process identity 怎么办？

先在启动 MCP 的同一环境检查 /bin/ps 是否返回 Operation not permitted。若受限，请在允许查询自身进程的宿主环境重新连接。不要修改签名、禁用安全检查或重复安装。若 ps 正常，再核对解释器和启动日志。

## Windows 在系统盘没有写权限怎么办？

以当前安装器回执为准。支持回退的版本在系统盘 ToneRelay 路径不可写时可用 %LOCALAPPDATA% 下的用户目录。升级先查当前启动器和清单，沿用原有效路径，不为排错另建一套。客户端使用回执中的 command、args 和 env，不要将含空格路径拆成多段。

## macOS 新安装为什么连到了旧 Bridge？

端口有响应仍可能是旧会话重启了服务。核对监听进程 PID、解释器、安装根和实际插件 build。只通过所属安装的控制入口处理已确认归属且无未完成任务的进程。端口被其他安装占用时不抢占，也不连接其他图库。检查 Modules 中的链接和 Lightroom 实际加载的版本，必要时正常重开一次。

## macOS 或 Windows 安装依赖很久没输出怎么办？

先看原进程、日志时间和下载文件大小是否仍在变化。慢速 pip 下载期间不要启动第二个安装器。若已退出，核对退出码、最后一条错误和活动版本再续装。Windows 单独检查启动器路径中的空格、参数数组和当前用户的 Lightroom 插件目录。macOS 检查实际使用的 Python 与安装器要求，避免误用系统 Python。

## 版本号相同，还需要更新吗？

以执行时解析的官方提交为准。相同版本号可以对应多次修复。旧提交是目标祖先时继续更新，已相同且健康时只验收。不要把旧版 FAQ 的 build、截图或已有安装清单当作目标。无法确认谱系或本机是开发版时不要覆盖。

## 如何描述目标？

可以使用日常语言，如“保留暖色，让人物肤色自然”。先查看结果，再决定下一步。

## 工具会自动决定哪张最好吗？

ToneRelay 提供图像测量与对比；哪张更好，还是由你和 Agent 判断。

## 默认需要复制 Catalog 才能使用吗？

不需要复制 Catalog。修图使用 Lightroom 虚拟副本，原片不会被覆盖。

新安装默认使用 `full`，核对并绑定你确认的当前 Catalog 后即可使用。`safe` 是可选的 Sandbox 限制，不是只读模式。已有安装保留你选择的模式，备份按需进行。

## Agent 找不到 Lightroom 安装位置怎么办？

优先使用当前连接、系统登记或标准路径正常打开。只有无法自动打开或需要你选库时才请你打开 Lightroom Classic 和目标 Catalog。不要遍历磁盘。探针超时不等于应用未打开。

## 提示 Catalog 未绑定或未授权，怎么继续？

沿用已有授权。若当前版本返回 current_catalog_action，且本机当前库、权限模式和授权范围匹配，在只读验收前按该动作完成绑定并回读，无需重复口令。旧版明确要求确认、目标不明或模式冲突时只确认所需信息。明确要求只读验收时不会写入绑定。

## 怎么查看版本和升级？

可以问 Agent“查看 ToneRelay 版本”，请它报告实际 MCP 版本、Lightroom 插件版本和 build；固定安装来源版本由该版本支持的安装状态入口核对。各组件版本不同，不能混用；没有取得运行信息时标为未知。

升级时使用已核对的新版并更新 ToneRelay 入口，保留个人数据和当前有效配置；全新安装不合并旧分散配置。

## 历史版本示例（仅适用于 0.8.1.0）怎样处理多轮修图和预览？

普通修图首次创建工作虚拟副本，后续调整接着同一 UUID。忘记 UUID 时，结合 TRLR 名称、原片关联、当前 Catalog 与操作记录找回，不只按名称或最大版本号选择。副本名称只用于辨识，不推断编辑权限。显式保护来自 Catalog 中该 UUID 的状态，可用 `trlr_set_copy_protection` 设置或解除；受显式保护的副本拒绝显影与原生蒙版写入，查看仍可使用。只有明确要独立方案时才另建副本。

普通对话看图与最终结果照常展示，Agent 应使用 `display=true`。内部迭代、批量看片和打分默认只返回原生 MCP 图片内容，不额外写 image-delivery 展示副本；需要时可以从已保存的操作结果补交展示，不再修改或渲染照片。既有 Lightroom 渲染、Bridge 与历史工件仍可能落盘，这次没有实现端到端纯内存。

更新须同步 Runtime、MCP 与 Lightroom 插件。0.8.1.0 插件 build 是 `concurrent-recovery-0.8.1.0-r2`，需声明 `copy_protection_v1` 与 `explicit_copy_protection_v1`；旧插件缺少所需能力时会拒绝原地写入。源码回归测试不等于每个客户端已通过真实图片展示验收。

## 已经安装，怎么更新到最新代码？

复制网页上同一份“安装与更新提示词”发给 Agent。每次执行都会查询官方公开 MCP 仓库 main 的最新完整 commit，再锁定该提交完成整次安装；以后 main 更新，无需修改或重新复制提示词中的版本号。旧安装即使健康也更新；已是本次解析的相同 commit 且健康时只核验并接入。明确指定版本或 commit 时按你的指定。较晚或分叉提交、开发版及来源不明的安装先报告差异，不静默降级。

更新保留个人数据、有效配置、Catalog 绑定与模式，以及其他客户端条目。Agent 会在本地记录目标与实际运行版本，核对 Lightroom 加载的插件 build，并保留回退入口。只有你明确要求“只接入客户端”或“不升级”时才跳过更新。复制提示词或下载完成本身不代表更新已经生效。

## 插件是 full，Runtime 却期望 safe，怎么办？

这是访问模式与保存的绑定不一致。若当前 Catalog 身份就是你已确认的目标，且你明确选择保留 `full`，Agent 可通过 Catalog 确认工具保存实际模式并重新检查授权，无需来回切 Plugin Manager。没有相应授权时先明确选择；Catalog 身份改变时须重新确认目标。不能仅因桥已连接就继续读写照片。

## Catalog 备份会备份原照片吗？

不会。Catalog 备份保存目录记录，原照片需要单独备份。可以让 Agent 协助使用 Lightroom 自带的目录备份；手工复制前先正常退出 Lightroom，同时保留 `.lrcat` 和存在的 `.lrcat-data`。见 [Adobe 目录备份说明](https://helpx.adobe.com/cn/lightroom-classic/desktop/manage-catalogs-and-files/back-catalog.html)。

## 可以通过对话给照片打星、旗标和颜色标签吗？

如果当前连接的版本提供标记工具，可以批量设置星级、旗标和颜色标签，并按操作撤销。默认跳过已有任何标记的照片，也可选择只填写空字段；已有标记受到保护。使用前请 Agent 核对当前会话是否实际发现相关工具；开发实现不代表公开固定发行物已经就绪。“排除”旗标表示筛选意见，不等于删除照片。

## 现在能直接安装吗？

可以按公开源码的固定版本安装。[GitHub MCP 主仓库](https://github.com/ReefRuan/tonerelay-lightroom-mcp)已经公开，[Gitee MCP 备用仓库](https://gitee.com/ReefRuan/tonerelay-lightroom-mcp)提供官方源码备用；先核验仓库身份、访问权限和完整 commit，使用标签时也核验它指向的完整 commit，再阅读该版本的 INSTALL.md。当前是源码预览，不代表已有稳定安装包或完成全平台验收；安装后仍需真实客户端验证。没有可核验来源或完整性依据时，停止安装下载分支并报告，仍可阅读文档或核验复用健康本机安装，不退回内部仓。本机开发源码仍需要你明确指定并授权。若只为新 Agent 客户端接入，可以复用来源可核验、组件健康的已有安装，不必重新下载整套源码。

## 已在一个 Agent 客户端使用 ToneRelay，换客户端还要重装吗？

明确只接入客户端时通常不用；同时要更新则使用网页安装与更新提示词。先核对已有安装的来源、版本，以及 Runtime、Bridge、Lightroom 插件和 Catalog 授权是否健康；只装了某个客户端的 Plugin，不能直接证明共享组件都已就绪。确认可复用后，新客户端只需按自己的官方方式接入同一套本机 MCP；如果支持 Skill，也从同版本来源安装启动 Skill，并在新会话做只读连接检查。不要为了增加客户端重新下载、升级或注册一份 Lightroom 插件；某个共享组件确实损坏或不兼容时，才针对该层修复并说明对其他客户端的影响。

## Codex 插件页没有卡片，是没有装上 MCP 吗？

不一定。独立 MCP 加启动 Skill 可以正常使用，不必安装完整客户端 Plugin。在 Codex 的“设置 → MCP 服务器”查看 `tonerelay-lightroom`，也可输入 `/mcp` 查看连接；更新后在此重启 MCP，再让 Agent 只读验证实际工具、health 和当前选片。只有注册完整 Plugin 时才检查它的卡片，避免为了显示卡片重复安装同一个 MCP。[Codex MCP 说明](https://learn.chatgpt.com/docs/extend/mcp)。

## WorkBuddy 的技能必须走“上传技能”吗？

不一定。WorkBuddy 会直接发现用户级技能目录：把与当前安装同一固定版本的 `tonerelay-lightroom/` 技能目录整体复制进去即可，位置是用户主目录下的 `~/.workbuddy/skills/tonerelay-lightroom/`（Windows 上即 `%USERPROFILE%\.workbuddy\skills\tonerelay-lightroom\`），保留其中的 `SKILL.md`、`references/` 和 `agents/`。放入后在新会话的技能列表里应能看到 `tonerelay-lightroom` 并可调用。该路径在 Windows 版 WorkBuddy（5.7.6）实测可直接发现，无需先打包 ZIP 或走“专家·技能·连接器 → 技能 → 添加技能 → 上传技能”；官方上传入口仍然可用，适合不便直接操作文件目录的情况。两条路都只交付技能，不安装 Runtime、Lightroom 插件或 MCP 连接。

注意：使用与当前版本一致的已核验来源；保留本地已修改的技能，不静默覆盖；不要放入整个 Runtime、源码检出或 Codex 插件；技能是否就绪以客户端技能列表实际发现为准，仅磁盘上有文件不证明已加载；WorkBuddy 的 MCP 条目仍需单独写入 `~/.workbuddy/mcp.json` 并在连接器面板启用/信任，技能与 MCP 分别验证；其他平台或版本请按实际发现结果核对。

## Windows 和 macOS 的卸载能力一样吗？

新增的安装清单、进程身份核对和断点卸载目前仅在 macOS 开发版实现，尚未完成 Windows 实机验收。Windows 请使用对应版本支持的入口；旧版整目录卸载会删除其中的 `data`，保留个人数据时应先备份，再逐项移除软件。

## ToneRelay 安装和运行的数据放在哪里？

新安装要求 ToneRelay 自有文件集中在一个专用根目录：macOS 为 `~/Library/Application Support/ToneRelay`，Windows 以固定版本支持的安装根为准。源码副本、Runtime、依赖、插件副本、运行数据、日志、缓存、临时文件和备份都在其中；MCP、Bridge 及其子进程也须持续使用根内的数据与缓存/临时目录。

客户端配置、Lightroom 注册与偏好设置等宿主条目留在原位置并登记。照片、主 Catalog、用户预设和共享解释器保留原归属。已有部署可能沿用外部数据；默认目录与提示词要求不能证明当前实际位置，安装须读回核对，不自动迁移。

## 配置是不是只有一个文件？

macOS 新安装设计使用根目录下的 `config.json`，集中保存目录、连接、Catalog 绑定、图片尺寸、目录访问与执行开关；不迁移旧分散配置。`install-manifest.json` 保存文件归属和外部登记，任务数据、日志和上一份配置备份各有目录。Lightroom 管理的权限和宿主客户端配置仍留在宿主位置。开发源码的 `paths` 命令可查看实际目录，不读取照片或提交插件作业；使用时先核对固定版本是否支持。

## 为什么只设置安装目录还不够？

依赖、缓存和临时文件也会写到磁盘，光指定软件位置并不能约束它们。pip、Python 和客户端新启动的 MCP 可能使用不同的默认目录，或没有继承安装终端的环境。安装提示词要求同时配置并验证安装、修复和后续 MCP/Bridge 的数据、缓存与临时路径。macOS 开发源码已加入统一 config.json 和每次启动重新设置环境的 launcher，允许使用根内 downloads 作为安装源。新固定发行版本和真实客户端验收仍须单独核对，不能仅凭源码修改宣布已安装通过。版本无法满足时应报告未就绪，不改用开发仓库。

## 画廊中的模板可以下载吗？

可以。打开画廊详情，下载这个包或复制链接。六个正式风格包各有 ZIP 下载链接，包内包含 `style.md`、封面、参考图和逐图许可记录；公开文件位于 [Portal 的风格包目录](https://github.com/ReefRuan/tonerelay-portal/tree/main/style-packs/packages)。下载风格包不等于 Runtime 已安装或支持按编号自动安装，使用前仍应核对当前版本的安装说明。

[E01 自适应肤色保护](https://reefruan.github.io/tonerelay-portal/?preset=skin-tone-adaptive-fidelity#gallery) 的画廊详情可直接阅读提示词与来源索引并下载完整候选效果包，包含两张已核对许可的实体色卡照片；照片不是标准色值，Lightroom 成对效果仍待验证。[E02 朦胧发光人像](https://reefruan.github.io/tonerelay-portal/?preset=luminous-mist-portrait#gallery) 的详情提供文字链接版候选包，六张教程参考照片只以原站链接出现，不在 ZIP 或网页中托管。两个效果包均不按风格包编号自动安装。

## 国内网络访问 GitHub 慢、打不开时怎么下载？

安装源码和文档／风格包有两组不同的官方双源：

- MCP 完整安装源码及随仓库提供的安装提示词、FAQ：[GitHub 主源](https://github.com/ReefRuan/tonerelay-lightroom-mcp)／[Gitee 源码备用](https://gitee.com/ReefRuan/tonerelay-lightroom-mcp)。取得包含安装文档的固定提交后，完整阅读根目录的 `INSTALL-PROMPT.md`、`FAQ.md` 与 `INSTALL.md`，不必再访问 Portal 才能安装。GitHub 不可达时可从 Gitee 获取同一固定完整 commit 的源码；旧标签或滞后镜像可能没有新增文档，应如实报告，不移动旧标签或混装组件。Portal 仓库不能代替 MCP 源码。
- 公开安装文档的维护源、网页与风格资源：[GitHub Portal](https://github.com/ReefRuan/tonerelay-portal)／[Gitee Portal 备用](https://gitee.com/ReefRuan/tonerelay-portal)。旧 MCP 版本未附带文档时，可另外读取 [Gitee 安装提示词](https://gitee.com/ReefRuan/tonerelay-portal/blob/main/docs/install-prompt.md)，记录文档的固定提交，仍按目标源码版本的能力执行。六个正式风格包的 ZIP 备用目录是 https://gitee.com/ReefRuan/tonerelay-portal/raw/main/style-packs/downloads/ ，画廊详情也提供国内备用地址；E01、E02 先核对镜像版本和文件是否存在，不能假定已经同步。

每次执行先解析官方 main 的最新完整提交；镜像可能滞后，仅解析备用源时须说明主源最新状态未核验。先核验官方所有者、公开访问、固定完整 commit 和文件完整性，不混装不同 commit 的组件。最初仅镜像可达时，报告选用的镜像、固定 commit 与核验依据，不必先恢复 GitHub 才能使用官方备用；没有足够依据则停止安装下载分支并报告，仍可阅读文档或核验复用健康本机安装。

源码备用不会自动解决 pip 依赖下载。需要 PIP_INDEX_URL 时仅使用核验过的可信 HTTPS 索引，限本次进程或专用环境并记录，不静默改全局配置或泄露凭据；保留 TLS 校验，不用 --trusted-host、关闭证书校验或不明包绕过失败。

## 安装为什么还需要真人授权？

遇到登录、系统密码或必须由你确认的步骤，Agent 会说明要你做什么，然后从断点继续。其他已授权的普通安装步骤可连续完成。

## 怎样验证安装和卸载？

安装时逐层核对组件，再在新的客户端会话检查工具发现和只读连接。

卸载时按清单核对客户端实际接入、进程、Lightroom 注册及文件；不要再提交插件探测作业。只有无法确认客户端刷新时才重连或创建新会话，不能观察的层标记待验证。

## 卸载后会重装吗？

只要求卸载时不重装。明确要求干净重装后，在同一任务完成卸载、卸载基线核对、安装和新会话验证。

## Windows：装完 Lightroom 插件却没反应？

先检查本机 Bridge 是否运行：`%SystemDrive%\ToneRelay\bin\tonerelay.cmd bridge status` 应显示 `listening`。插件靠轮询本机 Bridge 工作，Bridge 不在时它不会响应。Bridge 需要在普通终端里启动，安装器不注册开机自启，重启电脑后也要再启动一次。

## Windows：插件检查超时，是不是没装好？

不一定。那是短超时探测，刚重开 Lightroom 时插件可能还没进入轮询。正常退出并重开 Lightroom 后再看，不要靠反复重装解决；连续多次都超时才按连接问题排查。

## Windows：需要手动把插件加进 Plug-in Manager 吗？

安装器会在 `%APPDATA%\Adobe\Lightroom\Modules` 写入条目，Lightroom 启动时自动加载，一般不需要手动添加。这类自动发现的条目在 Plug-in Manager 里“移去”是灰的，属正常；不要为了“更像正式安装”去给它改名或换位置。

## Windows：安装后提示需要修复或要求注册插件？

先检查 Bridge 是否在监听。Bridge 没运行也可能显示插件未加载；先启动，再判断是否需要修复。

## Windows：退出不了 Lightroom？

有对话框（例如 Plug-in Manager）开着时，关闭请求不会生效。先关掉对话框再正常退出；不要强制结束正在写 Catalog 的 Lightroom。

## Windows：快速缩略图报错怎么办？

先确认是工具没拿到图片，还是聊天里没显示图片。后者要检查客户端图片交付引用与实际正文渲染；工具卡片里有缩略图不代表正文显示成功。记录版本、工具结果和错误交给维护者定位，不要据此反复重装。

## Windows：客户端应该用哪份 MCP 配置？

用安装器打印的 `mcp_server` 条目。为 macOS 写的 `.mcp.json` 不能照搬到 Windows，否则连接一定失败。

## 安装完成后，Agent 提示当前会话没有 ToneRelay 工具，无法继续验证或绑定怎么办？

先在同一个 Agent 客户端新建一个会话，再继续使用 ToneRelay。安装和客户端接入已完成、连接器已启用并信任时，安装用的旧对话可能尚未加载新添加的 MCP 工具。此时 Agent 提示“没有 ToneRelay 工具”，无法继续连接验证或 Catalog 绑定，不代表安装失败，不需要因此重复安装。

在新对话中发送：“使用 ToneRelay 检查连接，并继续完成安装后的验证。”如果新会话仍找不到工具，或实际调用仍然报错，再检查连接器状态并按具体错误排查。
