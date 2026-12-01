"""Offline help and the once-per-data-root support invitation."""

PROJECT_URL = "https://github.com/ReefRuan/tonerelay-lightroom-mcp"
PORTAL_URL = "https://reefruan.github.io/tonerelay-portal/"
CONTACT_URL = f"{PORTAL_URL}contact.html"
EMAIL = "leningruan1@gmail.com"
QQ = "1843727310"
STAR_MESSAGE = f"觉得好用，欢迎给 [ToneRelay MCP]({PROJECT_URL}) 点个 Star。"


def help_content():
    return (
        "## ToneRelay 帮助\n\n"
        "- 「看看 Lightroom 当前选中的照片」\n"
        "- 「按这个 Skill 修我分配的虚拟副本」\n"
        "- 「把这张成片导出为全尺寸 JPEG」\n\n"
        "有自己的修图 Skill 时，提供 `SKILL.md` 路径或正文、必要参考和目标副本。"
        "由选定的 Skill 决定观察、调整和收尾。\n\n"
        f"风格画廊与使用指南见 [ToneRelay Portal]({PORTAL_URL})。\n\n"
        f"联系作者 Reef Ruan · QQ {QQ} · [{EMAIL}](mailto:{EMAIL}) · [联系页]({CONTACT_URL})\n\n"
        f"{STAR_MESSAGE}"
    )


def first_result_note(root):
    """Reserve the automatic invitation only after a displayable result exists."""
    try:
        with (root / "support-invitation-v1").open("x", encoding="utf-8") as marker:
            marker.write("shown\n")
    except OSError:
        # Help and image delivery still work if local state cannot be written.
        return None
    return STAR_MESSAGE
