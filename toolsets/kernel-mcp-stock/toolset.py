"""Stock Kernel MCP server built from source with all default toolsets enabled.

Unlike `kernel-mcp-local`, this leaves `KERNEL_MCP_ENABLED_TOOLSETS` empty so the
server advertises its full stock tool surface (including `manage_browsers`,
`manage_browser_pools`, and `manage_proxies`) and its stock server instructions,
with no tool allowlist or assigned-browser restriction.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import tomlkit

from harness.definitions import ROOT
from harness.sources import fetch_source
from harness.tasks import append_instruction, read_config, write_config

REPOSITORY = "https://github.com/kernel/kernel-mcp-server"
LOCAL_IMAGE = ROOT / "toolsets" / "kernel-mcp-local" / "image"

INSTRUCTION = """
## Kernel MCP

Wait for the `kernel` MCP server to finish initializing if it is still starting (in Claude Code, call `WaitForMcpServers` if it is pending).
"""


def apply(task_dirs: list[Path], ref: str | None = None) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "source"
        sha = _fetch_source(ref or "main", source)
        for task_dir in task_dirs:
            _apply(task_dir, source, sha)


def _fetch_source(ref: str, dest: Path) -> str:
    return fetch_source(REPOSITORY, ref, dest)


def _apply(task_dir: Path, source: Path, sha: str) -> None:
    context = task_dir / "environment" / "kernel-mcp-local"
    shutil.copytree(LOCAL_IMAGE / "bin", context / "bin")
    shutil.copytree(source, context / "source")
    dockerfile = task_dir / "environment" / "Dockerfile"
    dockerfile.write_text(
        dockerfile.read_text().rstrip()
        + "\n\n"
        + (LOCAL_IMAGE / "layer.Dockerfile").read_text()
        + "\nENV KERNEL_MCP_ENABLED_TOOLSETS=\n"
    )

    config = read_config(task_dir)
    server = tomlkit.table()
    server.update(
        {"name": "kernel", "transport": "stdio", "command": "/usr/local/bin/kernel-mcp", "args": []}
    )
    servers = config["environment"].setdefault("mcp_servers", tomlkit.aot())
    servers.append(server)
    config.setdefault("metadata", tomlkit.table())["kernel_mcp_server_sha"] = sha
    write_config(task_dir, config)

    append_instruction(task_dir, INSTRUCTION)
