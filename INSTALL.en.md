# Install and connect ToneRelay

[中文](INSTALL.md)

Give the current Agent the [install and update prompt](INSTALL-PROMPT.en.md) together with the [FAQ](FAQ.en.md). The Portal copy button combines these two documents. The [source and checksums](INSTALL-CONTEXT.json) identify their public Portal commit.

1. Use the prompt to select an immutable commit from the public MCP repository. Record the source and use the same verified checkout throughout the installation. Check the source, version, and running state of any existing installation first.
2. Follow the [source installation instructions](README.md#source-installation) for your operating system. Preserve photos, catalogs, data, settings, bindings, and locally modified Skills.
3. Follow the [client setup guide](plugins/tonerelay-lightroom/skills/tonerelay-lightroom/references/installation.md#deliver-the-startup-skill-to-each-client) to connect MCP and deliver the complete `tonerelay-lightroom/` Skill directory. Keep the relative paths of the bundled references and scripts alongside `SKILL.md` when importing.
4. [Verify the connection and Skill](plugins/tonerelay-lightroom/skills/tonerelay-lightroom/references/acceptance.md) in a fresh session in the target client. Record the live MCP, Bridge, and Lightroom plugin versions and build, and the active catalog's authorization.
