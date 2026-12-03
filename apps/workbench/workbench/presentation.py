"""Persistent presentation budgets for images returned by the Runtime.

These settings deliberately do not describe Lightroom develop settings or a
final export.  They bound two different costs: image bytes sent to an MCP
client, and the Lightroom render size used for *new* editing contexts.
"""

from __future__ import annotations

from pathlib import Path

from .state import StoreError
from lr_ops.configuration import ConfigError, for_workbench


SCHEMA_VERSION = 1


class PresentationSettings:
    """Small JSON-backed settings store, scoped to one Runtime data root."""

    def __init__(self, root: Path):
        self.config = for_workbench(root)
        self.path = self.config.path

    def get(self) -> dict:
        try:
            raw = self.config.read()["presentation"]
        except ConfigError as exc:
            raise StoreError(str(exc)) from exc
        return {"schema_version": SCHEMA_VERSION, **raw}

    def update(self, *, codex_preview_max_edge=None, edit_render_max_edge=None) -> dict:
        if codex_preview_max_edge is None and edit_render_max_edge is None:
            raise StoreError("set_presentation_config requires at least one setting")
        changes = {}
        if codex_preview_max_edge is not None:
            changes["codex_preview_max_edge"] = codex_preview_max_edge
        if edit_render_max_edge is not None:
            changes["edit_render_max_edge"] = edit_render_max_edge
        try:
            value = self.config.update("presentation", lambda current: current.update(changes))
            return {"schema_version": SCHEMA_VERSION, **value["presentation"]}
        except ConfigError as exc:
            raise StoreError(str(exc)) from exc
