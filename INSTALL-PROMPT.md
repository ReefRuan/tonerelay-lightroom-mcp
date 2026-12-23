# ToneRelay 安装与更新提示词

<!-- install-target:start -->
安装／更新目标：执行本提示词时，官方公开 MCP 仓库 `main` 分支的最新代码。执行时查询并记录完整 commit，整次安装统一使用该提交。
<!-- install-target:end -->

请直接在当前 Agent 客户端完成 ToneRelay for Lightroom Classic 的首次安装或升级，直到验证新会话可用。已授权常规下载、依赖安装、更新组件、注册插件、接入当前客户端和必要的正常重启。不要停在计划、路径确认或配置写入阶段。保护未保存工作，不强退应用。

## 1. 只读检查并确定本次版本

默认每次执行本提示词都重新查询 https://github.com/ReefRuan/tonerelay-lightroom-mcp 的 refs/heads/main，使用 git ls-remote 或官方 API 核对仓库和完整 40 位 SHA。以解析时为准，记录一次，不得在不同阶段重新取 main 而混装组件。明确指定版本或提交时按指定。不要用网页缓存、版本号、标签或说明中的历史示例替代。主源正常时无需查镜像。下载失败可用 https://gitee.com/ReefRuan/tonerelay-lightroom-mcp 的相同 SHA。自始只能访问镜像时可固定镜像 main，但说明未核验 GitHub 最新状态。来源无法验证则保留原安装。

检查当前系统、客户端及活动 profile、已有启动入口、安装清单、实际提交和健康状态。遵循当前 HOME、DSH_HOME 和已有自定义根，勿跨用户搜索、遍历磁盘或解包应用。附带 FAQ 仅供按症状查阅，否则读取同一文档快照的 FAQ。仓库根目录的 `INSTALL-PROMPT.md`、`FAQ.md` 与 INSTALL.md 可离线配合使用，不要求再连通 Portal。不要重复读取已附文档或递归执行旧提示词。

## 2. 选择一条路径，连续完成

- 未安装则首装。已有较旧版本即使健康也要更新，同版本号但提交落后也要升级。先核验源和目标的关系。开发版、较新、分叉或来源不明时不静默降级，说明差异并请求选择。
- 相同提交且健康，或用户明确只接入、不升级且原安装健康时，不执行 `prepare` 或 Runtime `install`，仅补齐客户端并验收。异常时只修复故障层。
- 在固定提交的 plugins/tonerelay-lightroom/scripts/ 下，macOS 用 tonerelay_bootstrap_macos.py，Windows 用 tonerelay_bootstrap.py。先看对应 --help 和同版本 Skill 的 references/installation.md 中本平台小节。用受支持的 Python 执行 install --source-root <已核验源码目录> --version <完整SHA>，按该版本补足参数。macOS 新安装先 prepare --runtime-root <根>，安装时显式指定相同根、--source-origin 和 --source-integrity，后两者记录已核验的来源及提交。仅在当前平台支持时对新建的专用 downloads/source 使用 --manage-source。无需重新执行 README 提示词。完整源码放入专用安装根，核验 SHA 后从同一份源码交付 Runtime、MCP、Bridge、Lightroom 插件和完整 tonerelay-lightroom Skill。使用该版本安装器的实际输出与稳定启动入口。升级先保留可回退版本和配置，准备好目标后再切换。保留照片、Catalog、预设、数据、有效配置、模式、绑定、其他客户端条目和用户改过的 Skill。失败时保留进度，必要时恢复原入口，不重放结果未知的写入。
- 只接入当前客户端一次，使用安装器的 mcp_server 和该客户端支持的配置方式。DSH headless 0.3.0-rc.2 直接用下方已验证的补丁模板（优先保留默认说明上限），无需再研究客户端源码。不要求必须出现完整 Plugin 卡片。核对插件实际加载位置及 build。已有有效响应就继续，必要时正常重开 Lightroom Classic。遇到密码、本人授权或无法安全重启才请求最小操作，先完成其余步骤。明确遇到进程查询或端口权限限制时按 FAQ 处理，不反复试探或切换端口。

若本机已有授权，先依照下方 Catalog 问答完成必要的连接准备。

## 3. 验收和答复

重连当前客户端，通过同一 profile 的新会话实际发现并调用 trlr_health 和 trlr_get_current_selection，核对 MCP、Bridge、插件实际版本和 build 对应固定提交，核对使用中的 Catalog 与授权。未选片可用只读目录查询确认。需要排错可检查 trlr_list_folders、trlr_list_folder_photos、trlr_get_storage_usage。只读验收不修改照片或图库，不擅自改权限。独立握手、写完配置、下载成功都不足以宣布可用。

把 SHA、路径、各组件版本和验证结果留在本地记录。已核验官方最新且新会话通过时，只回复「ToneRelay 已安装到最新版本（实际版本号），新建对话即可使用。」升级用「已更新到」，无需更新用「已是」。指定版本按实际版本报告。若未通过，只说明已完成项、具体阻塞和最小下一步，不宣称已可用。
