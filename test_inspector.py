"""Optional integration check with the official Node MCP Inspector CLI."""
import json
import subprocess
from pathlib import Path

import pytest

from test_mcp import live, token

LAUNCHER = Path(".inspector/node_modules/@modelcontextprotocol/inspector/clients/launcher/build/index.js")


@pytest.mark.skipif(not LAUNCHER.exists(), reason="Install Inspector locally as described in README.md")
def test_inspector(live):
    credential = token(live)
    target = str(live.base_url).rstrip("/") + "/mcp"

    def invoke(name=None, **args):
        command = ["node", str(LAUNCHER), "--cli", target, "--transport", "http",
                   "--header", "Authorization: Bearer " + credential, "--format", "json"]
        if name:
            command.extend(["--method", "tools/call", "--tool-name", name,
                            "--tool-args-json", json.dumps(args)])
        else:
            command.extend(["--method", "tools/list"])
        run = subprocess.run(command, capture_output=True, encoding="utf-8", timeout=40)
        if run.returncode:
            pytest.fail(run.stderr.replace(credential, "[redacted]")[:500])
        result = json.loads(run.stdout)
        result = result.get("result", result)
        if not name:
            return result["tools"]
        assert not result.get("isError"), name
        print(name, "OK")
        return result["structuredContent"]

    assert len(invoke()) == 8
    assert invoke("search_restaurants", cuisine="South Indian")["restaurants"]
    assert invoke("get_menu", restaurant_id="R001")["id"] == "R001"
    assert invoke("add_to_cart", dish_id="D0001")["total"] == 343
    assert invoke("view_cart")["total"] == 343
    preview = invoke("preview_order")
    order = invoke("place_order", confirmation_id=preview["confirmation_id"])
    assert invoke("track_order", order_id=order["order_id"])["status"] == "PLACED"
    assert invoke("cancel_order", order_id=order["order_id"])["status"] == "CANCELLED"
