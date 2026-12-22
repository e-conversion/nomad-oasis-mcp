"""Offline pytest checks for the NOMAD MCP server — no NOMAD network needed.

Starts the ASGI app in-process on a free port, performs a real MCP handshake
(streamable HTTP) and checks the advertised tool surface and schemas. Read-only
calls that hit NOMAD live are covered by tests/smoke.py (needs network).

    pytest -q tests/test_offline.py
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import socket
import sys
import threading
import time

import httpx

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("MCP_JWT_SECRET", "pytest-secret-not-a-deployment")
# The surface test below connects without a token; the production defaults
# (require_token=True, anonymous=False) are checked in their own test.
os.environ.setdefault("NOMAD_MCP_ALLOW_ANONYMOUS", "1")
os.environ.setdefault("NOMAD_MCP_REQUIRE_TOKEN", "0")

from mcp import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

EXPECTED_TOOLS = {
    "search_entries", "get_entry", "get_entry_archive", "list_uploads", "get_upload",
    "list_upload_entries", "list_raw_files", "get_raw_file", "list_datasets", "get_dataset",
    "get_schema", "search_quantities", "get_info", "get_me", "get_structure", "list_groups",
}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


_BASE: str | None = None


def _start_app() -> str:
    global _BASE
    if _BASE is not None:
        return _BASE
    import uvicorn

    from nomad_mcp.app import app

    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    threading.Thread(target=uvicorn.Server(config).run, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(60):
        try:
            if httpx.get(f"{base}/health", timeout=2).status_code == 200:
                _BASE = base
                return base
        except Exception:  # noqa: BLE001
            time.sleep(0.25)
    raise RuntimeError("nomad-mcp server did not come up")


def test_token_roundtrip_and_tamper() -> None:
    from nomad_mcp.jwt_token import decode_token, encode_token

    token = encode_token(
        "https://example.invalid/api/v1", "pat-123", profile="r", enabled_tools=["get_info"]
    )
    payload = decode_token(token)
    assert payload is not None and payload["k"] == "pat-123"
    assert payload["u"].endswith("/api/v1")
    assert payload["t"] == ["get_info"]
    tampered = token[:-1] + ("0" if token[-1] != "0" else "1")
    assert decode_token(tampered) is None


def test_tool_surface_and_schemas() -> None:
    base = _start_app()
    health = httpx.get(f"{base}/health", timeout=10)
    assert health.status_code == 200 and health.json()["status"] == "ok"
    page = httpx.get(f"{base}/register", timeout=10)
    assert page.status_code == 200 and "NOMAD" in page.text

    async def run() -> dict:
        async with streamable_http_client(f"{base}/mcp") as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listing = await session.list_tools()
                return {t.name: t for t in listing.tools}

    tools = asyncio.run(run())
    assert set(tools) == EXPECTED_TOOLS
    for name, tool in tools.items():
        assert tool.annotations is not None and tool.annotations.read_only_hint is True, name
        assert (tool.title or "").strip(), name

    def enum_of(tool_name: str, field: str) -> list:
        schema = tools[tool_name].input_schema
        return (schema.get("properties", {}).get(field) or {}).get("enum")

    assert enum_of("search_entries", "owner") == ["visible", "public", "user", "all"]
    assert enum_of("list_uploads", "is_published") == ["", "true", "false"]
    assert enum_of("search_quantities", "aggregatable") == ["", "true", "false"]
    assert enum_of("get_structure", "format") == ["cif", "xyz", "pdb"]
    page_size = tools["search_entries"].input_schema["properties"]["page_size"]
    assert page_size.get("maximum") == 100 and page_size.get("minimum") == 1


def test_secure_defaults_require_a_token(monkeypatch) -> None:
    """A fresh deployment refuses token-less callers unless it opts out."""
    from dataclasses import replace

    from nomad_mcp.config import Settings

    for var in ("NOMAD_MCP_ALLOW_ANONYMOUS", "NOMAD_MCP_REQUIRE_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    defaults = Settings()
    assert defaults.require_token is True
    assert defaults.anonymous is False

    from nomad_mcp import app as app_module

    monkeypatch.setattr(app_module, "settings",
                        replace(app_module.settings, require_token=True, anonymous=False))
    base = _start_app()
    r = httpx.post(f"{base}/mcp",
                   json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                   headers={"Accept": "application/json, text/event-stream"},
                   timeout=10)
    assert r.status_code == 401
