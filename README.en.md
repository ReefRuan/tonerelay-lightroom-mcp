# ToneRelay · Conversational editing for Lightroom Classic

[中文](README.md) · [English](README.en.md)

**Describe the look you want, see the result in Lightroom, and keep refining.**

Match color to a reference, fine-tune people and light, or cull and rate a whole shoot. Edits stay in Lightroom Classic and your originals are preserved.

**[⭐ Give ToneRelay a Star](https://github.com/ReefRuan/tonerelay-lightroom-mcp) · [See real edits](https://reefruan.github.io/tonerelay-portal/?lang=en#experience) · [Install](#one-click-installation)**

[![Real Lightroom editing with ToneRelay: the Lightroom view on the left and the original mountain photo beside the graded result on the right](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/portal-experience.jpg)](https://reefruan.github.io/tonerelay-portal/?lang=en#experience)

## What's new in 0.9.0.0

- **Paint local light.** Ask your agent to trace a soft brush path on a virtual copy. Adjust the strokes in Lightroom and check a fresh render. Mask sketches approximate coverage.
- **Review edits in chat.** Compare up to nine saved previews. Inline display depends on your client.
- **Continue in another editor.** Send a rendered TIFF to Photoshop or PhotoCraft. For a fresh RAW workflow, keep a separate XMP alongside the source copy.
- **Discover tools by task.** Five initial MCP tools expose workflows for browsing, culling and editing. Clients can still request the complete tool list.

Scene Batch was originally contributed by [@lele183 in PR #2](https://github.com/ReefRuan/tonerelay-lightroom-mcp/pull/2).

## See a first version, then keep refining

> “The shadows feel too dark. Adjust them a little more.”

Discuss the look you want, or share a reference image. After the agent produces a first version, continue refining shadows, highlights, warmth, and depth. The following example shows a real workflow with further refinement based on feedback in the same conversation.

[![Conversational refinement in Adobe Lightroom Classic with ToneRelay MCP: reference image, first result, and a second version with brighter shadows](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/dialogue-workflow.png)](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/dialogue-workflow.png)

The left shows Lightroom itself; the right shows the reference, two rounds of conversation, and their results. Click to enlarge.

## From one photo to a whole set

[![ToneRelay MCP tool directory: Develop settings and readback, batch operations and export, image measurement and comparison](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/mcp-tools-list.en.jpg)](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/mcp-tools-list.en.jpg)

| What you want to do | What you can say |
| --- | --- |
| View the selected photo and nearby images | “Show my currently selected photo, then show 10 previews from the same folder.” |
| Match color and tone to a reference | “Use this reference's color temperature and tonal depth to try a first version on the current photo.” |
| Refine a person and the background | “Keep the background's current feel, and refine the subject's exposure and shadows.” |
| Cull and organize photos | “Review this set and suggest ratings and flags first. Write them back only after I confirm.” |
| Explore styles and effects | “Compare different style references and discuss which one suits this photo.” |

### Cull in the background, mark photos your way

ToneRelay provides tools for browsing, comparing, and marking photos in batches while Lightroom runs in the background. You choose the culling criteria; the agent can use Lightroom Classic's native ratings, flags, and color labels to record the results.

[![Lightroom batch culling and organization: folder grid, two-photo comparison, and the agent's rating and flag writeback records](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/batch-workflow.png)](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/batch-workflow.png)

### Balance subject exposure with overall lighting

> “Use a mask to restore the subject's exposure, and adjust the overall exposure too.”

Combine global tone changes with local subject adjustments. Review the actual image, then refine brightness, edges, and the balance of the scene.

[![Lightroom subject masking and global exposure: a real comparison of the original photo and the edited image with a brighter subject](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/subject-mask.png)](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/subject-mask.png)

### Apply a reference direction across several photos

Lighting and subjects vary from one photo to another. The agent can assess each image against the references, then bring the adjustments back into Lightroom for review.

[![Reference-based Lightroom color workflow: multiple references, choosing a direction for each photo's lighting, and reading back the color-grading result](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/reference-color.png)](https://raw.githubusercontent.com/ReefRuan/tonerelay-lightroom-mcp/c0670d9d221e3178c58f6da1e5408fb434abb1e8/assets/readme/reference-color.png)

These presentation images come from Portal; trimming and rounded corners are for page layout only. The Lightroom and agent conversations within them come from the author's earlier real workflows; photo editing was not rerun for the capture. No photos were redrawn, conversations altered, or results fabricated. They are not speed or token-use benchmarks. [View the original material sources](https://github.com/ReefRuan/tonerelay-portal/blob/main/public/experience/SOURCES.md). Results depend on the photo, reference target, and model used. Screenshots retain their original interface and conversation language.

<a name="source-installation"></a>

## Continue in PhotoCraft or Photoshop

Choose a version in Lightroom Classic. Send one of these requests to an agent with access to the desktop editor you have installed.

### Send to PhotoCraft for a curves adjustment

> Open the current virtual copy in PhotoCraft as a full-size 16-bit TIFF. Keep the grade and crop, check the image dimensions, then leave it for me to edit.

The TIFF contains the rendered image. To revisit white balance from the original capture, try this instead.

> Open the original RAW in PhotoCraft. Save this copy’s Lightroom edits to a separate XMP. Check whether the settings loaded and preserve any existing sidecar.

Use Load Settings in PhotoCraft if needed. The two RAW engines may interpret the same settings differently.

### Open in Photoshop to refine the light through stained glass

> Open the Lightroom selection in Photoshop as a full-size 16-bit TIFF. Keep the window colors and highlights. I’ll paint the light on a new layer myself.

To resume later, ask “Switch back to my layered Photoshop document. Preserve unsaved work and skip exporting another copy.” The agent needs to be able to identify that document. If only the export succeeds, check the file location.

### Compare Lightroom versions

> Show the saved original, first edit and latest edit side by side in your reply. Label them A, B and C. Tell me if any are missing.

Compare 1–9 saved previews. Changes in external projects must be saved and imported separately to appear in Lightroom.

## One-click installation

Copy this prompt into the current Agent. The two URLs are the official primary and fallback for the same project. The Agent checks existing installations first, then reads the complete instructions in this repository. “One-click” refers to copying; system confirmations and Catalog authorization still require the user.

<!-- install-short-prompt:start -->
```text
Please install or update ToneRelay for Lightroom Classic in the current Agent client.
Target: the latest code on the official public MCP main branch at execution time. Resolve and record its full 40-character commit once, then keep this installation on that commit even if main advances. A version/commit I explicitly request takes precedence.
Official primary source and fallback:
https://github.com/ReefRuan/tonerelay-lightroom-mcp
https://gitee.com/ReefRuan/tonerelay-lightroom-mcp

Check the existing installation read-only first: install if absent; update an older installation to the target even if healthy; verify and reconnect an identical healthy version and commit without reinstalling. Do not silently downgrade a newer, development, or unverified build; report the difference. Only skip updating if I explicitly request client connection only or no upgrade.
Verify public repository identity, resolve main through the official API or Git, and read INSTALL-PROMPT.en.md, FAQ.en.md, and INSTALL.en.md at the resolved commit completely. The resolved commit overrides older targets in bundled prompts. This request authorizes ordinary installation/update steps. Obtain complete source under the dedicated ToneRelay installation root and keep all components on that commit. After resolving GitHub main, a mirror must provide the same commit; if only Gitee is reachable initially, resolve its main and report that GitHub's latest state could not be verified.
Preserve photos, Catalogs, data, effective configuration, access mode, bindings, other client entries, and locally modified Skills. Complete required authorization and real-client read-only acceptance; report running versions and anything unverified. Never replay a write with an unknown outcome.
```
<!-- install-short-prompt:end -->

The complete context is in this repository: [installation prompt](INSTALL-PROMPT.en.md) · [FAQ](FAQ.en.md) · [platform installation guide](INSTALL.en.md). The prompt and FAQ are synchronized from Portal's public documents; their [source and file hashes](INSTALL-CONTEXT.json) are stored with the source. Once downloaded, they can be read locally without reaching Portal. If GitHub is unavailable, use the official Gitee mirror above, verify the pinned commit and document availability, and do not call a lagging mirror the latest version.

After installation and acceptance checks, open Lightroom Classic and the target Catalog, select a photo, and say:

> Start editing in Lightroom.

## Photos and edits

Normal Develop workflows preserve the original photo through separate virtual copies. You can review existing versions and continue refining them. Ratings, flags, and color labels are written to the Catalog for the confirmed task. Direct file operations, such as RAW sidecar changes, require explicit authorization and specified targets. Use Lightroom's actual readback and returned images as evidence of execution.

ToneRelay is an independent project, not an official Adobe product, and is not affiliated with or endorsed by Adobe. This integration targets **Lightroom Classic**; it does not imply support for cloud-based Lightroom or Photoshop.

## License

Copyright (C) 2026 Reef Ruan.

The author's original code, runtime prompts, Skills, and documentation in the current version of this repository are licensed under [GNU AGPL-3.0-only](LICENSE), matching Portal. Third-party dependencies retain their respective licenses; this project does not license Adobe software, products, or trademarks. Photos, reference images, and screenshot materials are not covered by the code's AGPL grant; their [sources and original licenses](https://github.com/ReefRuan/tonerelay-portal/blob/main/public/experience/SOURCES.md) apply. Historical commits retain the licenses distributed with them; Git history has not been rewritten.

## Contact

Author: [Reef](https://github.com/ReefRuan)

QQ: 1843727310 · Email: [leningruan1@gmail.com](mailto:leningruan1@gmail.com)
