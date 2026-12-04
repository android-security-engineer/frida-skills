"""Recon/capture helpers for the Frida MCP server.

Kept out of ``server.py`` so the agent JS snippets can live as plain files
(``assets/agents/*.js``) with placeholders, instead of triple-quoted Python
strings inside tool definitions. ``server.py`` imports these and binds them to
``mcp.tool``.
"""

from __future__ import annotations

import json
import os
from typing import Any, Optional

ASSETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "agents")


def _agent(name: str) -> str:
    with open(os.path.join(ASSETS, name), encoding="utf-8") as fh:
        return fh.read()


def java_locate_agent(query: str, max_classes: int = 10, max_methods: int = 40) -> str:
    source = _agent("java-locate.js")
    return (
        source.replace("__QUERY_JSON__", json.dumps(query))
        .replace("__MAX_CLASSES__", str(max_classes))
        .replace("__MAX_METHODS__", str(max_methods))
    )


def native_locate_agent(query: str, module: Optional[str]) -> str:
    source = _agent("native-locate.js")
    return source.replace("__QUERY__", json.dumps(query)).replace(
        "__MODULE__", json.dumps(module)
    )


def extract_kind(messages: list[dict], kind: str, field: Optional[str] = None) -> Any:
    """Last payload of the given ``kind`` among a run's messages."""
    result = None
    for message in messages:
        payload = message.get("payload")
        if isinstance(payload, dict) and payload.get("kind") == kind:
            result = payload
    if result is not None and field is not None:
        result = result.get(field)
    return result


def frontmost(device: Any) -> str:
    try:
        app = device.get_frontmost_application()
    except Exception:  # noqa: BLE001
        app = None
    if app is None:
        raise ValueError("no frontmost application; pass target=<app id>")
    return app.identifier
