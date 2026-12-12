# Bonus Tasks · Day 24 · Track 3

Thư mục này chứa cả 2 bài tập nâng cao (bonus):

1. **Bonus 1 — MCP Apps (`advanced/mcp_apps/`)**: MCP server `case-review` đọc `outputs/` và `traces/trace.jsonl`, cung cấp UI HTML tự chứa `ui://case-review/review.html` (`text/html;profile=mcp-app`), kiểm tra liên kết `evidence_ref` ↔ `tool_result_consumed`, và tool `flag_case` (`visibility=["app"]`, idempotent, ghi vào `review/flags.jsonl`).
2. **Bonus 2 — AG-UI (`advanced/ag_ui/`)**: Web app 2 khung (timeline điều tra + chat hỏi đáp dựa trên output đã có), bọc `solve_case` bằng `ObservingGateway` và `ObservingTrace` mà không sửa `solve_case`, stream SSE chuẩn `ag-ui-protocol` và ghi trace demo riêng tại `traces/agui-trace.jsonl`.

## Cài đặt & chạy test

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev,advanced]"
.\.venv\Scripts\pytest.exe advanced/tests -q
```

## Chạy demo

- **MCP Apps (`case-review`)**:
  ```powershell
  # Chạy MCP server (stdio hoặc streamable-http cho ext-apps basic-host)
  .\.venv\Scripts\python.exe -m advanced.mcp_apps.server --root . --transport stdio
  # Hoặc mở demo host trực tiếp trên trình duyệt (iframe sandbox + JSON-RPC postMessage):
  .\.venv\Scripts\python.exe -m advanced.mcp_apps.demo_host --root . --port 8013
  # Mở http://127.0.0.1:8013
  ```
- **AG-UI web app** (cần `day24 mock-server` chạy ở terminal khác):
  ```powershell
  .\.venv\Scripts\python.exe -m advanced.ag_ui.app --root . --port 8012
  # Mở http://127.0.0.1:8012
  ```
