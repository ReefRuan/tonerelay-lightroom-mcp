# ToneRelay Installation and Update Prompt

Read this English version in full; a Chinese version is provided separately.

<!-- install-target:start -->
Install/update target: the latest code on the official public MCP repository's `main` branch when this prompt is executed. Resolve its full commit then and use that one commit throughout this installation.
<!-- install-target:end -->

Install or update ToneRelay for Lightroom Classic in this Agent client. Continue through new-session verification. This authorizes routine downloads, dependencies, component updates, plug-in registration, client integration and necessary normal restarts. Protect unsaved work. Never force quit.

## 1. Inspect and pin

Each execution must query the latest full commit of refs/heads/main at https://github.com/ReefRuan/tonerelay-lightroom-mcp using git ls-remote or the official API. Verify identity and record one 40-character SHA. Do not repeatedly fetch main at different stages and mix components. An explicit user pin takes precedence. Never use cached pages, version numbers, tags or historical examples as the default. Only on failure use https://gitee.com/ReefRuan/tonerelay-lightroom-mcp at that same SHA. If only Gitee was initially reachable, pin its main and disclose that GitHub freshness is unverified. Leave the installation intact if provenance cannot be verified.

Check OS, active client/profile, launcher, manifest, installed commit and health. Respect HOME, DSH_HOME and existing custom roots. Do not search other accounts, scan disks or unpack applications. Consult the appended FAQ by symptom, otherwise open the FAQ from the same documentation snapshot. Use `INSTALL-PROMPT.en.md`, `FAQ.en.md` and INSTALL.en.md from that repository snapshot without reaching Portal again. Do not reread appended documents or recursively execute older prompts.

## 2. Follow one path through completion

- Install if absent. Update older builds even when healthy, including the same version at an older ancestor commit. Confirm ancestry. For a newer, divergent, development or unknown build, report the difference and ask before replacing it.
- Reuse an identical healthy installation or a verified healthy one when explicitly asked for client-only access or no upgrade. Skip prepare and Runtime install. Repair only the failing layer.
- From plugins/tonerelay-lightroom/scripts/ at the pinned commit use tonerelay_bootstrap_macos.py on macOS or tonerelay_bootstrap.py on Windows. Check --help and the relevant platform section of the bundled Skill's references/installation.md. Use a supported Python and install --source-root <verified-source> --version <full-SHA> with version-specific options. For a new macOS installation first run prepare --runtime-root <root> and install with that root, --source-origin and --source-integrity recording verified provenance. Only use --manage-source when supported for a newly created dedicated downloads/source. Keep complete source inside the installation root. Deliver Runtime, MCP, Bridge, Lightroom plug-in and the entire tonerelay-lightroom Skill from one SHA. Stage before switching, preserve rollback and retain photos, Catalogs, presets, data, effective configuration, modes, bindings, other clients and edited Skills. Recover the original launcher if needed. Never replay uncertain writes.
- Register once via the current client's supported surface using the installer's mcp_server. For DSH headless 0.3.0-rc.2 use the tested FAQ patch with the default instruction limit without researching client source. A direct connection is sufficient, a full Plugin card is optional. Verify loaded plug-in path and build. Restart Lightroom normally only if needed. Ask only for indispensable human steps after completing independent work. If process or port access is denied, consult the FAQ without repeated probes or port changes. Follow the Catalog FAQ before read-only verification.

## 3. Verify and respond

Reconnect the client and verify actual discovery and calls to trlr_health and trlr_get_current_selection in a new session of the same profile. Match actual MCP, Bridge and loaded plug-in versions and build to the pinned source. Check Catalog authorization. With no selection use a read-only folder query. Diagnostics include trlr_list_folders, trlr_list_folder_photos and trlr_get_storage_usage. Do not edit photos, Catalog contents or permissions during verification. A standalone handshake, configuration file or download alone cannot prove readiness.

Keep the SHA, paths, component versions and results locally. Only after verifying official freshness and new-session readiness reply simply “ToneRelay is installed at the latest version (actual version). Start a new conversation to use it.” Say “updated” or “already current” as appropriate. Report explicit pins as such. Otherwise report only completed work, exact blocker and minimal next step without claiming readiness.
