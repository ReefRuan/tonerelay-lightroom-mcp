# 安装与连接 ToneRelay

[English](INSTALL.en.md)

将[安装与更新提示词](INSTALL-PROMPT.md)和 [FAQ](FAQ.md) 一起发给当前 Agent。Portal 的复制按钮会将这两份内容合并。[来源与文件校验值](INSTALL-CONTEXT.json)记录了它们对应的公开 Portal 提交。

1. 按提示词选定公开 MCP 仓库的完整提交，记录来源，整次安装使用同一份已核验源码。已有安装时先检查实际来源、版本和连接状态。
2. 按[源码安装说明](README.md#source-installation)使用当前系统支持的入口。保留已有照片、Catalog、数据、配置、绑定和用户改过的 Skill。
3. 按[客户端安装指南](plugins/tonerelay-lightroom/skills/tonerelay-lightroom/references/installation.md#deliver-the-startup-skill-to-each-client)接入 MCP 并交付完整的 `tonerelay-lightroom/` Skill 目录。导入时保留 `SKILL.md`、随包提供的引用文件和脚本的相对路径。
4. 在目标客户端的新会话[核验连接和 Skill](plugins/tonerelay-lightroom/skills/tonerelay-lightroom/references/acceptance.md)。记录实际运行的 MCP、Bridge、Lightroom 插件版本和 build，以及现有 Catalog 的授权状态。
