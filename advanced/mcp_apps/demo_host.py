"""Lightweight local MCP Apps host for demoing `case-review` in any browser.

Connects in-process to `build_case_review_server(root)` via `mcp.Client`, serves the
`ui://case-review/review.html` resource inside a sandboxed iframe, and bridges the
MCP Apps JSON-RPC `postMessage` protocol (`ui/initialize`, `ui/notifications/tool-result`,
`tools/call`, `ui/notifications/size-changed`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mcp import Client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from .server import UI_RESOURCE_URI, build_case_review_server

HOST_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>MCP Apps Host · case-review</title>
  <style>
    :root { --bg: #020617; --panel: #0f172a; --border: #1e293b; --text: #e2e8f0; --muted: #94a3b8; --accent: #38bdf8; }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: system-ui, sans-serif; background: var(--bg); color: var(--text); display: grid; grid-template-columns: 280px 1fr; min-height: 100vh; }
    aside { background: var(--panel); border-right: 1px solid var(--border); padding: 14px; display: flex; flex-direction: column; gap: 12px; }
    main { padding: 16px; display: flex; flex-direction: column; gap: 12px; }
    h1 { margin: 0; font-size: 16px; color: var(--accent); }
    h2 { margin: 0; font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); }
    .quick { display: flex; flex-wrap: wrap; gap: 6px; }
    button, select { background: #1e293b; color: var(--text); border: 1px solid #334155; border-radius: 6px; padding: 6px 10px; font-size: 13px; cursor: pointer; }
    button.primary { background: var(--accent); color: #020617; font-weight: 600; border: none; }
    iframe { width: 100%; min-height: 620px; border: 1px solid var(--border); border-radius: 10px; background: #0f172a; }
    ul { list-style: none; padding: 0; margin: 0; font-size: 12px; }
    li { padding: 6px 0; border-bottom: 1px solid var(--border); }
    .muted { color: var(--muted); font-size: 12px; }
  </style>
</head>
<body>
  <aside>
    <h1>MCP Apps Host</h1>
    <div class="muted">Server: <code>case-review</code><br/>Resource: <code>ui://case-review/review.html</code></div>
    <h2>Quick Review (3 Cases)</h2>
    <div class="quick">
      <button class="primary" onclick="loadCase('L3A_MOCK_001')">L3A_MOCK_001</button>
      <button class="primary" onclick="loadCase('L3A_MOCK_007')">L3A_MOCK_007</button>
      <button class="primary" onclick="loadCase('L3A_MOCK_021')">L3A_MOCK_021</button>
    </div>
    <h2>All Cases</h2>
    <div style="display:flex;gap:6px;">
      <select id="caseSelect" style="flex:1;"></select>
      <button onclick="loadCase(document.getElementById('caseSelect').value)">Open</button>
    </div>
    <h2>Flagged Cases (review/flags.jsonl)</h2>
    <ul id="flaggedList"><li class="muted">Loading...</li></ul>
  </aside>
  <main>
    <div id="hostStatus" class="muted">Initializing MCP App iframe...</div>
    <iframe id="appFrame" sandbox="allow-scripts"></iframe>
  </main>
  <script>
    const frame = document.getElementById("appFrame");
    let uiReady = false;
    let pendingCase = "L3A_MOCK_021";

    async function refreshFlagged() {
      const resp = await fetch("/api/flagged");
      const items = await resp.json();
      const ul = document.getElementById("flaggedList");
      ul.textContent = "";
      if (!items.length) {
        const li = document.createElement("li");
        li.className = "muted";
        li.textContent = "Chưa có case nào bị flag.";
        ul.appendChild(li);
        return;
      }
      for (const item of items) {
        const li = document.createElement("li");
        li.textContent = item.case_id + " · " + item.reason_code;
        ul.appendChild(li);
      }
    }

    async function loadCase(caseId) {
      if (!caseId) return;
      document.getElementById("hostStatus").textContent = "Calling MCP tool review_case(" + caseId + ")...";
      const resp = await fetch("/api/review?case_id=" + encodeURIComponent(caseId));
      const data = await resp.json();
      if (data.error) {
        document.getElementById("hostStatus").textContent = "Error: " + data.error;
        return;
      }
      frame.contentWindow.postMessage({
        jsonrpc: "2.0",
        method: "ui/notifications/tool-input",
        params: { arguments: { case_id: caseId } },
      }, "*");
      frame.contentWindow.postMessage({
        jsonrpc: "2.0",
        method: "ui/notifications/tool-result",
        params: data,
      }, "*");
      document.getElementById("hostStatus").textContent = "Rendered " + caseId + " via MCP Apps postMessage.";
    }

    window.addEventListener("message", async (event) => {
      if (event.source !== frame.contentWindow) return;
      const msg = event.data;
      if (!msg || msg.jsonrpc !== "2.0") return;

      if (msg.method === "ui/initialize") {
        frame.contentWindow.postMessage({
          jsonrpc: "2.0",
          id: msg.id,
          result: { protocolVersion: "2026-01-26", hostInfo: { name: "day24-demo-host", version: "0.1.0" }, hostCapabilities: {} },
        }, "*");
      } else if (msg.method === "ui/notifications/initialized") {
        uiReady = true;
        if (pendingCase) {
          const cid = pendingCase;
          pendingCase = null;
          loadCase(cid);
        }
      } else if (msg.method === "ui/notifications/size-changed" && msg.params && msg.params.height) {
        frame.style.height = Math.max(540, msg.params.height + 24) + "px";
      } else if (msg.method === "tools/call" && msg.params) {
        const resp = await fetch("/api/tool-call", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(msg.params),
        });
        const body = await resp.json();
        frame.contentWindow.postMessage({
          jsonrpc: "2.0",
          id: msg.id,
          ...(body.error ? { error: { code: -32000, message: body.error } } : { result: body }),
        }, "*");
        refreshFlagged();
      }
    });

    async function boot() {
      const [casesResp, htmlResp] = await Promise.all([fetch("/api/cases"), fetch("/api/ui-resource")]);
      const cases = await casesResp.json();
      const sel = document.getElementById("caseSelect");
      for (const cid of cases) {
        const opt = document.createElement("option");
        opt.value = cid;
        opt.textContent = cid;
        sel.appendChild(opt);
      }
      const resData = await htmlResp.json();
      frame.srcdoc = resData.html;
      refreshFlagged();
    }
    boot();
  </script>
</body>
</html>
"""


def build_demo_host_app(root: Path) -> Starlette:
    server = build_case_review_server(root)

    async def index(_request: Request) -> HTMLResponse:
        return HTMLResponse(HOST_HTML)

    async def ui_resource(_request: Request) -> JSONResponse:
        async with Client(server) as client:
            res = await client.read_resource(UI_RESOURCE_URI)
            content = res.contents[0]
            return JSONResponse({"uri": UI_RESOURCE_URI, "mimeType": content.mime_type, "html": content.text})

    async def api_cases(_request: Request) -> JSONResponse:
        async with Client(server) as client:
            res = await client.call_tool("list_cases", {})
            data = res.structured_content.get("result") if res.structured_content else json.loads(res.content[0].text)
            return JSONResponse(data)

    async def api_flagged(_request: Request) -> JSONResponse:
        async with Client(server) as client:
            res = await client.call_tool("list_flagged", {})
            data = res.structured_content.get("result") if res.structured_content else json.loads(res.content[0].text)
            return JSONResponse(data)

    async def api_review(request: Request) -> JSONResponse:
        case_id = request.query_params.get("case_id", "")
        async with Client(server) as client:
            res = await client.call_tool("review_case", {"case_id": case_id})
            if res.is_error:
                msg = res.content[0].text if res.content else "review_case failed"
                return JSONResponse({"error": msg}, status_code=400)
            return JSONResponse(
                {
                    "content": [{"type": "text", "text": c.text} for c in res.content if hasattr(c, "text")],
                    "structuredContent": res.structured_content,
                }
            )

    async def api_tool_call(request: Request) -> JSONResponse:
        payload: dict[str, Any] = await request.json()
        name = str(payload.get("name") or "")
        arguments = payload.get("arguments") or {}
        async with Client(server) as client:
            res = await client.call_tool(name, arguments)
            if res.is_error:
                msg = res.content[0].text if res.content else f"{name} failed"
                return JSONResponse({"error": msg}, status_code=400)
            return JSONResponse(
                {
                    "content": [{"type": "text", "text": c.text} for c in res.content if hasattr(c, "text")],
                    "structuredContent": res.structured_content,
                }
            )

    return Starlette(
        routes=[
            Route("/", index, methods=["GET"]),
            Route("/api/ui-resource", ui_resource, methods=["GET"]),
            Route("/api/cases", api_cases, methods=["GET"]),
            Route("/api/flagged", api_flagged, methods=["GET"]),
            Route("/api/review", api_review, methods=["GET"]),
            Route("/api/tool-call", api_tool_call, methods=["POST"]),
        ]
    )


if __name__ == "__main__":
    import argparse
    import uvicorn

    ap = argparse.ArgumentParser(description="Run local MCP Apps demo host for case-review")
    ap.add_argument("--root", default=".")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8013)
    args = ap.parse_args()
    uvicorn.run(build_demo_host_app(Path(args.root)), host=args.host, port=args.port)
