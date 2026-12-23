# ToneRelay FAQ

## How do I connect DeepSeek Harness (DSH) without exploring application internals?

Identify the active profile and DSH_HOME. Check only relevant entries in cordis.yml, cordis.patch.yml and dsh <profile> --dump-config, filtering credentials and large schemas. Do not extract app.asar, scan other accounts or overwrite the profile. If an MCP manager is active, update a single server through it.

DSH headless 0.3.0-rc.2 bundles the client. Without a manager, merge this YAML item into the top-level list in $DSH_HOME/profiles/headless/cordis.patch.yml. Update an existing server in place. Replace command, args and env with the actual mcp_server values.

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

Verify one merged entry with --dump-config. Keep the complete Skill at $DSH_HOME/skills/tonerelay-lightroom and preserve local changes. Call mcp__tonerelay-lightroom__trlr_health in a fresh session without repeating the installation request.

## Why does a standalone handshake succeed but DSH has no tools?

Check startup diagnostics. DSH 0.3.0-rc.2 defaults to 32768 bytes. Keep the default. Only if a legacy build reports server instructions exceed maxInstructionBytes, add maxInstructionBytes: 131072 to the verified ToneRelay service config alone. Check discovery and a tool call in a fresh session. If lrops=true but ok=false, check the plug-in and Catalog before declaring success.

## How do I handle Cannot record a stable MCP process identity on macOS?

Check whether /bin/ps reports Operation not permitted in the same launcher environment. If restricted, reconnect in a host environment that permits self-inspection. Do not change signatures, disable checks or reinstall. Otherwise check the interpreter and startup log.

## What if Windows denies writes to the system drive?

Trust the actual installer response. Versions supporting fallback can use a per-user location under %LOCALAPPDATA% when the system-drive ToneRelay folder is unwritable. For upgrades find the active launcher and manifest and keep the working root. Use command, args and env from the response without splitting paths containing spaces.

## Why is my new macOS installation talking to an older Bridge?

A previous session may have restarted its service. Check listening PID, interpreter, installation root and loaded plug-in build. Manage only an identified idle process through its owning installation. Do not take over another installation's port or Catalog. Check the Modules link and loaded build, then restart Lightroom normally once if needed.

## What if dependency installation goes quiet on macOS or Windows?

Check process, log timestamps and download growth before retrying. Never launch a second installer during an active download. After exit check status, last error and active version. On Windows verify launcher quoting, argument arrays and the current user's plug-in folder. On macOS check the actual Python version against installer requirements.

## Can the same version number need an update?

Yes. Upgrade an older ancestor to the resolved official commit. Reuse an identical healthy commit. Historical FAQ builds, screenshots and local manifests do not determine the target. Do not overwrite a development build or unverifiable history.

## How should I describe the result I want?

Use everyday language, such as “Keep the warm colors and make the person's skin tone look natural.” Look at the result first, then decide the next step.

## Does the tool automatically decide which photo is best?

ToneRelay provides image measurements and comparisons. You and the Agent still decide which image is better.

## Do I have to copy my Catalog before using it?

No Catalog copy is required. Editing uses Lightroom virtual copies, so the original photo is not overwritten.

New installations default to full. Preserve the existing mode. Safe restricts access to a Sandbox. Backups are optional.

## What if the Agent cannot find Lightroom's installation location?

Prefer a live connection, system registration or standard locations. Ask the user to open Lightroom Classic and the intended Catalog only when automatic launch or Catalog choice is unavailable. Do not scan disks.

## How do I continue if the Catalog is not bound or authorized?

Reuse existing authorization. If current_catalog_action is available and the local active Catalog, mode and authorization match, follow that action and verify the result before read-only acceptance. Ask only for required legacy confirmation, unclear targets or mode conflicts. Never bind during a read-only check.

## How do I check versions and upgrade?

Ask the Agent to “Check the ToneRelay version” and report the actual MCP version, Lightroom plug-in version, and build. Verify the pinned installation-source version through the installation-status entry point supported by that version. Different component versions must not be conflated; mark information as unknown if it cannot be obtained from the running components.

An upgrade uses the verified newer version and updates ToneRelay entry points while preserving personal data and the currently valid configuration. A fresh installation does not merge old scattered configuration.

## How does 0.8.1.0 handle repeated edits and previews?

This example applies only to that version. Check the installed build against the pinned commit.

Ordinary editing creates a working virtual copy once, then continues on that UUID. If the UUID is forgotten, recover it using TRLR names together with master linkage, the current Catalog and operation records; a name or the highest version alone is insufficient. Copy names are identifiers only and do not imply edit permission. Protection is explicit Catalog state for that UUID, set or cleared with `trlr_set_copy_protection`; explicitly protected copies reject Develop and native-mask writes, while read-only viewing remains available. Create another copy only for an explicitly requested independent candidate.

Conversational viewing and final results still display normally: the Agent should use `display=true`. Internal iteration, batch inspection and scoring return native MCP images without extra image-delivery copies by default. A saved operation result can be delivered later without editing or rendering again. Existing Lightroom renders, Bridge outputs and history artifacts can still use disk; this release does not implement end-to-end memory transport.

Update Runtime, MCP and the Lightroom plug-in together. The 0.8.1.0 plug-in build is `concurrent-recovery-0.8.1.0-r2` and must advertise `copy_protection_v1` and `explicit_copy_protection_v1`; an older plug-in without the required capabilities cannot perform in-place writes. Source regression tests do not establish real image-display acceptance in every client.

## Already installed? How do I update to the latest code?

Copy the same installation/update prompt from the website to your Agent. Each execution queries the latest full commit on the official public MCP main branch, then freezes it for that installation. Future main updates require no version-number edits or new prompt copy. An older healthy installation is updated; an identical healthy resolved commit is only verified and connected. An explicit version/commit request takes precedence. Later or divergent commits, development builds, and unverified installations are reported before replacement, without silent downgrades.

The update preserves personal data, effective configuration, Catalog bindings and mode, and other client entries. The Agent records the target and actual running versions locally, verifies the loaded Lightroom plug-in build, and retains a rollback entry. Only an explicit “client connection only” or “no upgrade” request skips the update. Copying the prompt or downloading files alone does not prove the update is complete.

## What if the plug-in is in full mode but the Runtime expects safe?

The access mode and saved binding are inconsistent. If the current Catalog identity is the target you have confirmed, and you explicitly choose to retain `full`, the Agent can save the actual mode with the Catalog confirmation tool and recheck authorization, without making you switch back and forth in Plug-in Manager. If that authorization does not exist, make an explicit choice first; if the Catalog identity changes, confirm the target again. A connected bridge alone is not permission to continue reading or writing photos.

## Does a Catalog backup include original photos?

No. Catalog backups preserve Catalog records; original photos need separate backups. The Agent can help use Lightroom's built-in Catalog backup. Before a manual copy, quit Lightroom normally and retain both `.lrcat` and any existing `.lrcat-data`. See [Adobe's Catalog backup instructions](https://helpx.adobe.com/cn/lightroom-classic/desktop/manage-catalogs-and-files/back-catalog.html).

## Can I set star ratings, flags, and color labels through conversation?

If the connected version provides marking tools, you can batch-set ratings, flags, and color labels, and undo by operation. By default, photos that already have any marking are skipped; you can also choose to fill only empty fields. Existing markings are protected. Before use, ask the Agent to verify that the relevant tools have actually been discovered in the current session. A development implementation does not mean a public pinned release artifact is ready. A “Rejected” flag is a selection judgment, not deletion of the photo.

## Can I install it directly now?

Yes, from a pinned version of the public source. The [primary GitHub MCP repository](https://github.com/ReefRuan/tonerelay-lightroom-mcp) is public, and the [Gitee MCP fallback](https://gitee.com/ReefRuan/tonerelay-lightroom-mcp) provides an official alternative source. Verify the repository identity, access, and full commit; for a tag, also verify the full commit it resolves to. Then read that version's INSTALL.en.md. This is a source preview, not a claim that stable installers exist or all platforms have passed acceptance checks; real-client verification is still required after setup. If provenance or integrity cannot be verified, stop the installation-download branch and report it; documentation reading or verification and reuse of a healthy local installation can continue, without falling back to an internal repository. Using local development source still requires your explicit path and authorization. If you are only adding another Agent client, a healthy installation with a verifiable source can be reused without downloading the complete source again.

## I already use ToneRelay in one Agent client. Do I need to reinstall for another?

For an explicit client-connection-only request, usually not; to update as well, use the website installation/update prompt. First verify the existing installation's source and version, and the health of the Runtime, Bridge, Lightroom plug-in, and Catalog authorization. Having only a client Plugin installed does not prove the shared components are ready. Once reuse is verified, the new client only needs its own official connection method to the same local MCP. If it supports Skills, also install the startup Skill from the same-version source, then check the connection read-only in a new session. Do not download, upgrade, or register another Lightroom plug-in just to add a client. Only repair a particular shared layer if it is actually broken or incompatible, and explain the effect on other clients.

## No Codex Plugin card: does that mean MCP is missing?

Not necessarily. A direct MCP connection with the startup Skill works without a complete client Plugin. Check `tonerelay-lightroom` under Settings → MCP servers, or type `/mcp` to see connections. Restart MCP there after updating, then ask the Agent to verify the actual tools, health, and selection readback. Check a Plugin card only when installing a complete Plugin; avoid duplicate MCP registrations merely to show a card. See the [Codex MCP documentation](https://learn.chatgpt.com/docs/extend/mcp).

## Does the WorkBuddy skill have to go through "upload skill"?

Not necessarily. WorkBuddy discovers skills directly in the user-level skills directory: copy the same-version `tonerelay-lightroom/` skill directory there as a whole, to `~/.workbuddy/skills/tonerelay-lightroom/` in the user's home directory (on Windows, `%USERPROFILE%\.workbuddy\skills\tonerelay-lightroom\`), keeping `SKILL.md`, `references/` and `agents/`. After that, `tonerelay-lightroom` should appear in the skill list of a new session and be invocable. This path was verified on WorkBuddy 5.7.6 for Windows: placing the directory there made the skill discoverable immediately, with no ZIP packaging or the "Experts, Skills and Connectors, Skills, Add skill, Upload skill" flow required. The official upload entry still works and suits cases where direct file access is inconvenient. Both paths deliver only the skill; they do not install the Runtime, the Lightroom plug-in, or the MCP connection.

Notes: use a verified source that matches the current version; preserve locally modified skills instead of overwriting them silently; do not place the whole Runtime, a source checkout, or the Codex plugin there; readiness is proven by the client's actual skill discovery, not by files on disk alone; the WorkBuddy MCP entry still has to be written to `~/.workbuddy/mcp.json` separately and enabled/trusted in the connector panel, so verify the skill and MCP separately; on other platforms or versions, verify against the actual discovery result.

## Do Windows and macOS have the same uninstall capabilities?

The new installation manifest, process-identity verification, and resumable uninstall are currently implemented only in the macOS development version and have not completed real-machine Windows acceptance. On Windows, use the entry points supported by the relevant version. Older whole-directory uninstalls delete the `data` inside that directory; to retain personal data, back it up first and then remove software item by item.

## Where are ToneRelay's installation and runtime data stored?

New installations require ToneRelay-owned files to be concentrated under one dedicated root: `~/Library/Application Support/ToneRelay` on macOS, or the installation root supported by the pinned version on Windows. Source copies, Runtime, dependencies, plug-in copies, runtime data, logs, caches, temporary files, and backups all belong there. MCP, Bridge, and their subprocesses must also continue using data, cache, and temporary directories within that root.

Host entries such as client configuration, Lightroom registration, and preferences remain in their original locations and are recorded. Photos, the main Catalog, user presets, and shared interpreters retain their original ownership. Existing deployments may still use external data. Default directories and prompt requirements do not prove actual locations; installation must read them back and verify them, without automatic migration.

## Is configuration stored in just one file?

The new macOS installation design uses `config.json` under the root to centralize paths, connections, Catalog binding, image dimensions, folder access, and execution switches; it does not migrate old scattered configuration. `install-manifest.json` stores file ownership and external registrations, while task data, logs, and the previous configuration backup have their own directories. Lightroom-managed permissions and host client configuration remain in host locations. The development source's `paths` command can show actual directories without reading photos or submitting plug-in jobs; first verify that the pinned version supports it.

## Why is setting the installation directory not enough?

Dependencies, caches, and temporary files also write to disk, and specifying only the software location does not constrain them. pip, Python, and MCP instances newly started by clients may use different default directories or may not inherit the installation terminal's environment. The installation prompt requires configuring and verifying data, cache, and temporary paths for installation, repair, and subsequent MCP/Bridge runs. The macOS development source now has a unified config.json and a launcher that sets the environment again on every launch, and permits installation sources in the root's downloads directory. A new pinned release and real-client acceptance must still be verified separately; source changes alone do not prove that an installation passed. If the version cannot meet these requirements, report that it is not ready rather than switching to a development repository.

## Can I download the templates in the gallery?

Yes. Open a gallery detail view to download the package or copy its link. Each of the six official style packs has a ZIP download containing `style.md`, a cover, reference images, and per-image license records. Public files are in [the Portal style-pack directory](https://github.com/ReefRuan/tonerelay-portal/tree/main/style-packs/packages). Downloading a style pack does not mean the Runtime is installed or supports automatic installation by pack ID; check the current version's installation instructions before using it.

The gallery detail view for [E01 Adaptive Skin-Tone Fidelity](https://reefruan.github.io/tonerelay-portal/?lang=en&preset=skin-tone-adaptive-fidelity#gallery) lets you read the prompt and source index directly and download the complete candidate effect package, including two physical color-chart photographs with verified licenses. These photos are not standard color values; paired Lightroom results are still pending verification. The detail view for [E02 Luminous Mist Portrait](https://reefruan.github.io/tonerelay-portal/?lang=en&preset=luminous-mist-portrait#gallery) provides a text-link-only candidate package: its six tutorial reference photos appear only as links to their original sites and are not hosted in the ZIP or on the website. Neither effect package is automatically installed by style-pack ID.

## How can I download when GitHub is slow or inaccessible from China?

Installation source and documentation/style packs have two separate official source pairs:

- Complete MCP installation source and its bundled installation prompt and FAQ: [GitHub primary](https://github.com/ReefRuan/tonerelay-lightroom-mcp) / [Gitee source fallback](https://gitee.com/ReefRuan/tonerelay-lightroom-mcp). At a pinned commit containing the documents, read `INSTALL-PROMPT.en.md`, `FAQ.en.md`, and `INSTALL.en.md` in the root completely; installation does not require reaching Portal again. When GitHub is unreachable, obtain complete source at the same pinned full commit from Gitee. Older tags or lagging mirrors may lack the added documents: report this rather than moving old tags or mixing components. Portal cannot replace the MCP source repository.
- Maintenance source for public installation documents, the website, and style resources: [GitHub Portal](https://github.com/ReefRuan/tonerelay-portal) / [Gitee Portal fallback](https://gitee.com/ReefRuan/tonerelay-portal). If an older MCP version lacks the documents, obtain the [English installation prompt on Gitee](https://gitee.com/ReefRuan/tonerelay-portal/blob/main/docs/install-prompt.en.md) separately and record its full commit, while following the target source version's actual capabilities. ZIP fallbacks for the six official style packs are under https://gitee.com/ReefRuan/tonerelay-portal/raw/main/style-packs/downloads/ ; gallery details also provide China-access fallback URLs. Check mirror versions and file availability for E01 and E02 rather than assuming they have synchronized.

Resolve the latest full official main commit on each execution. Mirrors may lag; mirror-only resolution must disclose that primary-source freshness remains unverified. Verify the official owner, public access, pinned full commit, and file integrity; do not mix components from different commits. If only the mirror is reachable initially, report the selected mirror, full commit, and verification evidence. Restoring live GitHub access is not required to use an official fallback. Without sufficient evidence, stop the installation-download branch and report it; documentation reading or verification and reuse of a healthy local installation can still continue.

A source fallback does not automatically solve pip dependency downloads. If PIP_INDEX_URL is needed, use only a verified trusted HTTPS index, scope it to this process or the dedicated environment, and record it; do not silently change global settings or disclose credentials. Keep TLS verification enabled. Do not bypass failures with --trusted-host, disabled certificate checks, or packages of unknown origin.

## Why does installation still need human authorization?

When login, a system password, or a step requiring your own confirmation is encountered, the Agent explains what you need to do and then resumes from the checkpoint. Other ordinary installation steps that have already been authorized can continue without interruption.

## How are installation and uninstallation verified?

During installation, check components layer by layer, then verify tool discovery and the read-only connection in a new client session.

During uninstallation, check actual client connections, processes, Lightroom registration, and files against the manifest; do not submit any more plug-in probe jobs. Reconnect or create a new session only if client refresh cannot be confirmed. Mark any unobservable layer as pending verification.

## Will it reinstall after uninstallation?

Not if you only requested uninstallation. If you explicitly request a clean reinstall, complete uninstallation, uninstall-baseline verification, installation, and new-session verification within the same task.

## Windows: why is there no response after installing the Lightroom plug-in?

First check that the local Bridge is running: `%SystemDrive%\ToneRelay\bin\tonerelay.cmd bridge status` should show `listening`. The plug-in works by polling the local Bridge and does not respond when Bridge is absent. Start Bridge in a normal terminal. The installer does not register automatic startup at boot, so Bridge must be started again after restarting the computer.

## Windows: does a plug-in-check timeout mean installation failed?

Not necessarily. This is a short-timeout probe, and the plug-in may not have started polling immediately after Lightroom reopens. Quit normally and reopen Lightroom before checking again; do not try to solve this by repeatedly reinstalling. Investigate it as a connection problem only if multiple consecutive checks time out.

## Windows: do I need to add the plug-in manually in Plug-in Manager?

The installer writes an entry under `%APPDATA%\Adobe\Lightroom\Modules`, and Lightroom loads it automatically at startup, so manual addition is usually unnecessary. “Remove” being disabled in Plug-in Manager for an automatically discovered entry is normal. Do not rename or relocate it merely to make it look “more like a proper installation.”

## Windows: why does it ask for repair or plug-in registration after installation?

First check whether Bridge is listening. A stopped Bridge can also make the plug-in appear unloaded; start Bridge before deciding whether repair is necessary.

## Windows: why won't Lightroom quit?

If a dialog such as Plug-in Manager is open, a quit request will not take effect. Close the dialog first, then quit normally. Do not force-terminate Lightroom while it is writing the Catalog.

## Windows: what should I do if fast thumbnails fail?

First distinguish whether the tool failed to obtain the image or the chat failed to display it. In the latter case, check the client's image-delivery reference and actual conversation-body rendering; a thumbnail in a tool card does not prove it was displayed in the conversation body. Record the version, tool result, and error for the maintainer to investigate; do not repeatedly reinstall on that basis.

## Windows: which MCP configuration should the client use?

Use the `mcp_server` entry printed by the installer. A `.mcp.json` written for macOS cannot be copied unchanged to Windows; doing so will cause the connection to fail.

## After installation, why does the Agent say this conversation has no ToneRelay tools and cannot continue verification or Catalog binding?

Start a new conversation in the same Agent client, then continue using ToneRelay. If installation and client setup are complete and the connector is enabled and trusted, the old installation conversation may not have loaded the newly added MCP tools. An Agent saying it has no ToneRelay tools and cannot continue connection verification or Catalog binding does not, in this situation, mean installation failed. Do not reinstall for that reason.

In the new conversation, send: “Use ToneRelay to check the connection and continue the post-installation verification.” If tools are still missing in the new conversation, or actual calls still fail, check the connector state and investigate the specific error.
