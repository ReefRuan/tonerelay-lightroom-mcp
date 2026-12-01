# ToneRelay for Lightroom

ToneRelay connects an MCP client to Lightroom Classic through a local Python Runtime and a Lua plugin. Photo edits use virtual copies and require a confirmed Catalog. The MCP process uses stdio; the Lightroom bridge is a separate lr-ops process.

## Source installation

To install or update with an Agent, use the [Chinese installation prompt](INSTALL-PROMPT.md)
and [FAQ](FAQ.md), or the [English installation prompt](INSTALL-PROMPT.en.md)
and [FAQ](FAQ.en.md). The Portal copies both documents for the selected language.
See the [Chinese installation guide](INSTALL.md) or [English installation guide](INSTALL.en.md)
for client setup.

Obtain a verified, immutable version from the canonical `ReefRuan/tonerelay-lightroom-mcp` repository. Check repository identity, visibility and artifact integrity before installing. This tree does not establish that a public release or verified installation artifact is available.

Before downloading or checking out source, choose one dedicated root for all
ToneRelay-owned installation and running files. Fresh macOS installations use
`~/Library/Application Support/ToneRelay`; Windows uses the fixed version's
supported dedicated root. Downloads, installed source, launchers, Runtime,
private interpreter/venv and dependencies, plugin copies, state and artifacts,
queues/staging, logs, caches, temporary files, backups and installation records
must stay under that root. Existing development repositories are installation
inputs only when explicitly authorized; they are never installation roots or
uninstall targets.

The macOS installer stores settings in `<installation-root>/config.json`.
Its `paths`, `targets`, `presentation`, `folders`, `execution` and `bridge`
sections share one schema and revision. Paths are relative to that file's parent
and must stay in dedicated, non-overlapping directories inside the root.
Fresh installations do not read or migrate old configuration files.

Each macOS launcher reads that file before starting the service, setting the
data root, `PIP_CACHE_DIR`, `PYTHONPYCACHEPREFIX`, `XDG_CACHE_HOME` and
`TMPDIR`/`TEMP`/`TMP`, with its working directory under `run`. Installation
subprocesses use the same environment. Parent/client path overrides do not
replace the managed values. Check actual dependency writes during acceptance.
This does not redirect settings globally or take ownership of shared Python.

The macOS entry supports `prepare` to create the configuration and directories,
and `paths` to display effective paths without contacting Lightroom. Verified
source downloaded inside the root must be under the configured `downloads`
directory. Installed versions cannot be used as installation input.
`install-manifest.json` records ownership and completed stages, separately from
configuration and editing state. After configuring a client, use
`record-client --client <name> --client-config <actual-file>` to record its host
entry. Lightroom Modules registration is recorded by the plugin command.

Keep host-required client configuration, Lightroom registration and preferences
in their host locations. Photos, Catalogs, presets, user-selected final exports
and shared interpreters retain their own ownership. These commands describe
the macOS source implementation; verify the chosen release supports them.
The original Windows entry has not acquired this configuration/launcher setup.

Use standard CPython 3.11–3.14. The wheel lock covers macOS on Apple silicon
and Intel, and Windows x64. Run the relevant command from the verified source
tree:

```sh
python3 plugins/tonerelay-lightroom/scripts/tonerelay_bootstrap_macos.py install \
  --source-root "/path/to/verified-source" --version "fixed-version-label"
```

```powershell
python plugins/tonerelay-lightroom/scripts/tonerelay_bootstrap.py install `
  --source-root "C:\path\to\verified-source" --version "fixed-version-label"
```

The first command uses the dedicated macOS entry and rejects other hosts. The
PowerShell command uses the original Windows entry maintained by its owner;
Windows implementation is unchanged here. Read `runtime_root`, `data_root`, `control`, `launcher`, `lightroom_plugin`, `mcp_server` and `verification` in the JSON result. Use the returned paths; quote paths containing spaces. macOS defaults to `~/Library/Application Support/ToneRelay`; Windows defaults to `%SystemDrive%\ToneRelay`. If that Windows root is unwritable, the diagnostic supplies a per-user path to pass with `--runtime-root`. Windows uses `.venv\Scripts\python.exe` and CMD launchers; macOS uses `.venv/bin/python` and shell launchers. Windows host, Lightroom and client acceptance must be recorded separately; POSIX layout on Linux does not establish full support.

## macOS component commands

The macOS `control` drives four components. The following source hash, process
identity, Modules ownership and strict handshake checks belong to that entry.
Windows does not gain them from using the same component names. Each accepts `install`, `uninstall`, `start`, `stop` and `status`; an inapplicable action explains the applicable command.

| Component | Useful actions | Process owner |
|---|---|---|
| `runtime` | `install`, `uninstall --version <label>` or `--version all`, `status` | Version directories |
| `bridge` | `start`, `stop`, `status` | Operator/bootstrap script |
| `lightroom-plugin` | `install`, `uninstall`, `status` | Lightroom |
| `mcp` | `start` for a temporary protocol check, `status` | Target client for the real session |

For example, use `"<control>" bridge start` in the macOS shell. Installation also attempts to start the local Bridge. A reachable port alone does not verify it: inspect `lr_ops_build_matches_active` or `matches_active_source` for the source hash check. A mismatched or unknown build requires investigating outstanding jobs and stopping the Bridge through its owner before repair. Non-loopback targets are managed on their host. Bridge stop checks recorded OS process identity and Runtime ownership; it refuses a legacy integer PID or changed identity.

Run `lightroom-plugin install` to create the user Modules link through `active`. The installer refuses to replace another install's entry or an ordinary directory. Save work and quit/reopen Lightroom normally when it is safe to do so. A Modules link is registration evidence; the live probe's expected and loaded builds establish actual loading. A probe timeout leaves loading unknown and does not justify adding duplicate plugins or rebinding a Catalog.

Merge the printed `mcp_server` into the target client's official configuration, preserving other servers. The checked-in Codex MCP entry uses a macOS shell. Run `mcp start` to check initialize and tools/list in the installed environment. This diagnostic process exits after the check. The target client starts and holds its own MCP process.

During authorized installation, read health and complete the initial active Catalog binding under the Runtime Operator rules, then read back authorization and report its name. New installations default to full; preserve an existing safe choice and do not silently override a binding conflict. List Catalogs when choosing another target. Then open a real new target-client session and verify tool discovery, configuration, health and current selection readback, keeping that acceptance read-only. Installation is complete only when the client exposes the tools, the loaded plugin matches, and health reports `lrops: true` and `catalog_policy.authorized: true`. Bootstrap `ready`, a successful download, a written configuration or an independent handshake does not establish this client acceptance. If login, approval, unknown jobs or a required restart blocks completion, retain completed steps and report the exact next action.

After installation, offer help backing up the Catalog as an optional follow-up.
Use Lightroom backup or an authorized copy after normal quit, including .lrcat-data
when present. Catalog backups do not include original photos and are retained user data.

In that real new session, also inspect the MCP/Bridge startup paths, effective
data/cache/temp locations and files created during acceptance. Compare them with
the installation record, including every external host entry and shared
component. Mark unobserved paths unverified; default paths or environment text
alone do not prove that all owned files are contained within the root.

## macOS data and removal

The macOS configuration defaults to `data`, `cache`, `tmp`, `logs`, `backups`,
`downloads` and `run` under the installation root. Upgrades reuse config.json.
A missing managed configuration or invalid value stops startup. Section updates
are serialized across processes, validated and saved atomically, with the prior
good file in `backups/config-last-good.json`. Changing paths requires stopping
MCP and Bridge; editing a path does not move existing files. The `paths` command
shows effective locations without printing credentials.

On macOS, use the offline installation ledger to plan and apply full removal: remove client integrations, stop owned MCP/Bridge processes, normally quit Lightroom when required, remove its owned Modules link, then remove exact recorded software files. Recovery remains available under backups/uninstaller. `runtime uninstall --version all` only removes recorded Runtime files after processes stop; it preserves config.json, data, backups and the installation manifest and does not verify host integration removal. Changed or unrecorded files are retained for review. There is no implicit data purge.

Inventory downloads, caches, temporary files and external host entries as well
as installed versions. Remove only files whose installation ownership is
verified; `source-root` is not deletion authority for a development repository.
Report retained data, backups and any unresolved leftovers. Removing the whole
root is not a shortcut when it contains data or backups that must be preserved.

## Windows original entry

Windows retains its original root/data, integer PID and full-root uninstall
behavior. It has no new unified configuration launcher or Mac process identity/source
hash checks. Back up existing data and confirm the actual client environment
before upgrading. Do not run `runtime uninstall --version all` as a data-preserving
reset: it removes the root and its data. Process stops must be handled by the
original operator after checking identity and outstanding jobs.

The original Windows status and independent handshake do not prove the live build
or target client is ready. Verify the actual Lightroom build and a real new
client session, and record unknown results. Script failures and native Windows
validation remain with its Windows maintainer; do not modify that script to
apply the Mac recovery steps. No native Windows acceptance is claimed here.

## Dependency download help

Dependencies are installed in the version's venv from `apps/workbench/requirements.txt`. The lock pins wheel versions and their SHA-256 hashes. Inspect the pip failure and check the Python version, architecture and network access to the configured package index. If your organization supplies a trusted mirror, set `PIP_INDEX_URL` for the installation process and retry from the same verified source. The same locked wheel hashes apply to mirrors. Keep index credentials out of reports and source files.

The Mac `repair` rewrites launchers and attempts Bridge startup; it does not recreate missing dependencies or the interpreter. For an incomplete environment, install a fresh immutable label from the verified source, then verify the live Bridge, Lightroom build and new client session again.

## Safety

`full` and `safe` are Lightroom plugin access modes. `safe` additionally requires its registered Sandbox; neither bypasses Catalog identity checks. Confirmation records the plugin's current mode and identity, without changing plugin settings. Fast previews are unverified; controlled renders and readback provide execution evidence. Unknown Lightroom writes are investigated before any retry.
