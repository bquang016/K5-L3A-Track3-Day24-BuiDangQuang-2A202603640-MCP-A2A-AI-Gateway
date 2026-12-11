# Architecture Record · Day 24 · Track 3

Tài liệu mô tả kiến trúc hệ multi-agent điều tra khiếu nại thương mại điện tử trong `src/student_agent/workflow.py` cùng các lớp hạ tầng `resilience.py`, `llm_gateway.py`, `fallback.py`, `trace.py`.

## 1. System overview

Mỗi case trong `inputs/<case_id>.json` đi qua vòng đời có giám sát bởi CLI (`day24 run`), điều phối bởi `Coordinator`, thu thập bằng chứng có phạm vi riêng bởi 5 specialist agent thông qua `ResilientGateway` (MCP), kiểm chéo bởi `Verifier` (không gọi MCP), sau đó xác thực schema trước khi ghi ra `outputs/<case_id>.json` và `traces/trace.jsonl`.

```mermaid
flowchart TB
    IN[/"inputs/<case_id>.json"/] --> CLI["day24 run (case_received)"]
    CLI --> COORD["Coordinator<br/>triage khiếu nại, điều phối, ghép nháp"]
    COORD -. "triage (tuỳ chọn LLM / rule fallback)" .-> LLM["LLMGateway<br/>timeout · circuit breaker · rule fallback"]
    COORD -- "task_assigned" --> ORD["order-agent"]
    COORD -- "task_assigned" --> PAY["payment-agent"]
    COORD -- "task_assigned" --> SHIP["shipment-agent"]
    COORD -- "task_assigned" --> REF["refund-agent"]
    COORD -- "task_assigned" --> POL["policy-agent"]

    ORD & PAY & SHIP & REF & POL -- "gateway.call()" --> RG["ResilientGateway<br/>idempotency · retry · timeout"]
    RG -- "MCP / Streamable HTTP" --> SRV["MCP Evidence Gateway (day24 mock-server)"]
    RG -- "hết retry (GatewayError)" --> FB["fallback.py → insufficient_evidence"]

    ORD & PAY & SHIP & REF & POL -- "tool_result_consumed + handoff" --> COORD
    COORD -- "output nháp + consumed_refs" --> VER["Verifier (không gọi MCP)<br/>kiểm invariant · hạ cấp nếu lỗi"]
    VER -- "verification_completed" --> OUT[/"outputs/<case_id>.json + traces/trace.jsonl"/]
```

## 2. Agent ownership

Nguyên tắc phân quyền tối thiểu (**least privilege**): mỗi specialist agent chỉ được gọi đúng nhóm tool thuộc miền nghiệp vụ của mình; `Coordinator` và `Verifier` không gọi MCP tool trực tiếp.

| Actor | Input | Trách nhiệm | Tool MCP được phép | Output / handoff |
| --- | --- | --- | --- | --- |
| `coordinator` | `case` JSON (`case_id`, `referenced_order_ids`, `customer_message`) | Phân loại sơ bộ lời khiếu nại qua `LLMGateway` (kèm rule fallback), giao việc tuần tự theo trạng thái đơn (`task_assigned`), tổng hợp kết quả nháp | Không gọi MCP tool | `task_assigned` tới specialist; chuyển output nháp + `consumed_refs` cho `verifier` |
| `order-agent` | `case_id`, `order_id` | Tra cứu trạng thái đơn (`found`, `order_status`, `customer_id`, mốc giao hàng); tra cứu danh sách item (`price`, `freight_value`, `shipping_limit_date`, `seller_id`) khi cần tính tổng tiền hoặc SLA | `get_order`, `get_order_items` | `ORDER_NOT_FOUND`, `ORDER_FOUND_<STATUS>`, `ITEMS_CHECKED`, `ORDER_TOTAL_COMPUTED`, `ITEMS_SLA_AND_FREIGHT_COMPUTED` |
| `payment-agent` | `case_id`, `order_id` | Kiểm tra các lần capture (`status == "captured"`), phát hiện trùng lặp theo cặp `(authorization_id, payment_value)` và tổng số tiền đã thu | `get_payments` | `CAPTURED_PAYMENTS_CONFIRMED`, `DUPLICATE_CAPTURE_DETECTED`, `NO_DUPLICATE_AUTH_NEED_ITEMS` |
| `shipment-agent` | `case_id`, `order_id` | Kiểm tra vận đơn (`shipment_id`, `carrier_id`, `handed_to_carrier_at`, `delivered_at`, `estimated_delivery_date`), phát hiện sai lệch `delivered_at` so với bảng đơn hàng | `get_shipment` | `SHIPMENT_NOT_FOUND`, `SHIPMENT_FOUND` |
| `refund-agent` | `case_id`, `order_id` | Kiểm tra yêu cầu hoàn tiền hiện có (`refund_id`, `status`: `pending` / `failed`, `amount`, `expected_by`) cho đơn đã huỷ | `get_refunds` | `REFUND_FAILED_FOUND`, `REFUND_PENDING_WITHIN_SLA`, `NO_REFUND_FOUND` |
| `policy-agent` | `case_id`, `topic` | Truy vấn luật nghiệp vụ chuẩn (`refund`, `refund_sla`, `payments`, `late_delivery`, `data_sources`) để làm căn cứ tính tiền hoàn, bên chịu trách nhiệm và phân giải xung đột nguồn | `get_policy` | `policy_decided` + `POLICY_<TOPIC>_APPLIED` |
| `verifier` | Output nháp, danh sách `consumed_refs` của case | Kiểm tra độc lập toàn bộ invariant về schema, tài chính, entity, provenance và confidence; hạ cấp về `needs_investigation` nếu vi phạm | Không gọi MCP tool | `verification_completed` (`PASS` hoặc `DOWNGRADED_<REASON>`) |

## 3. Giao tiếp giữa các agent

- **Correlation theo `case_id`**: Mọi hoạt động trong một case dùng chung một thực thể `_CaseContext(case_id, gateway, trace)` tạo mới cho từng case. Không có trạng thái chia sẻ giữa các case; sau khi kết thúc case, CLI gọi `gateway.forget_case(case_id)`.
- **Message envelope nội bộ**: Coordinator giao việc bằng lệnh gọi tường minh kèm `decision_code` (ví dụ `LOOKUP_ORDER`, `CHECK_REFUNDS`, `CHECK_PAYMENTS`, `CHECK_SHIPMENT`, `FETCH_POLICY_PAYMENTS`) và ghi nhận `task_assigned`. Specialist trả dữ liệu có cấu trúc kèm `evidence_ref`, ghi `tool_result_consumed` rồi bàn giao về Coordinator qua `handoff`.
- **Điều kiện handoff và chống vòng lặp**: Luồng điều phối là đồ thị có hướng không chu trình (DAG) có chiều sâu cố định theo nhánh:
  1. `order-agent` (`get_order`) → nếu `found=false` thì dừng ngay (`insufficient_evidence`).
  2. Nếu `order_status == "canceled"`: `refund-agent` → nếu đã có refund (`failed`/`pending`) thì `policy-agent("refund_sla")`; nếu chưa có refund thì `payment-agent` → `policy-agent("refund")`.
  3. Nếu `order_status == "unavailable"`: `order-agent` (`get_order_items`) → `payment-agent` → `policy-agent("refund")`.
  4. Nếu `order_status == "delivered"` và khiếu nại nhóm thanh toán: `payment-agent` → (nếu không trùng `authorization_id` thì `order-agent` lấy items) → `policy-agent("payments")`.
  5. Nếu `order_status == "delivered"` và khiếu nại nhóm giao hàng: `shipment-agent` → (nếu xung đột `delivered_at` thì `policy-agent("data_sources")`) → `policy-agent("late_delivery")` → (nếu giao trễ theo ngày lịch thì `order-agent` lấy items để so `handed_to_carrier_at` với `shipping_limit_date` tính cả giờ).
  Do mỗi nhánh gọi tối đa 5 lời gọi MCP tuần tự và không có cạnh quay lui, hệ thống không thể rơi vào vòng lặp vô hạn.
- **Timeout**: Mỗi lời gọi MCP bị chặn bởi `RetryPolicy.call_timeout = 60s`; lời gọi LLM (nếu bật) bị chặn bởi `LLM_TIMEOUT_SECONDS` (mặc định 30–120s).
- **Trace quan sát được**: Chỉ ghi sự kiện cấu trúc (`event_type`, `actor`, `target`, `decision_code`, `tool_name`, `evidence_refs`, `attributes` vô hại). Không ghi prompt, lời khiếu nại thô hay chain-of-thought.

## 4. Evidence lifecycle

1. **Thu thập và kiểm tra contract**: Mọi phản hồi từ MCP server đều đi qua `mcp_gateway.py` và được kiểm tra theo `contracts/schemas/mcp-evidence-response-v1.schema.json` (bắt buộc có `schema_version`, `evidence_ref`, `result_hash`, `domain`, `data`).
2. **Lưu vết per-case**: `_CaseContext.call_tool()` ghi nhận `evidence_ref` vào `ctx.consumed_refs` và lập tức phát sự kiện `tool_result_consumed` gắn đúng `actor`, `tool_name` và `evidence_refs=[ref]`.
3. **Liên kết vào kết luận**: Chỉ các `evidence_ref` thực sự được dùng trong nhánh suy luận mới được đưa vào `output["evidence_refs"]` (tối đa 30 ref, loại trùng, giữ nguyên thứ tự). Khi `data.found == false`, chính `evidence_ref` đó được trích dẫn làm bằng chứng của sự vắng mặt cho kết luận `insufficient_evidence`.
4. **Cách ly giữa các case**: `idempotency_key(case_id, tool, args)` luôn băm kèm `case_id` và `gateway.forget_case(case_id)` xoá sạch cache khi xong case, ngăn chặn tuyệt đối việc dùng chéo evidence giữa hai case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event / code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 (`503 service unavailable`) | Có: tối đa 3 lần (`max_attempts=3`), exponential backoff (`base_delay=0.5s`, `max_delay=8s`) + jitter ±25%, `call_timeout=60s` (`resilience.py`) | Hết lần retry thì raise `GatewayError(transient)`, CLI ghi output `insufficient_evidence` / `needs_investigation`, `confidence=0.2`, hoàn `0 BRL` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Entity `not_found` (HTTP 404 / lỗi `not found`) | Không: lưu cache âm theo idempotency key để không gọi lại server | Agent dùng `try_call` hạ cấp kết luận hoặc CLI fallback; trường hợp server trả evidence `data.found=false` thì agent kết luận `insufficient_evidence` và trích dẫn chính ref đó | `verification_completed`, `FALLBACK_TOOL_NOT_FOUND` hoặc `PASS` (khi có evidence `found=false`) |
| Response sai evidence contract | Không | Raise `GatewayError(invalid_response)`, CLI fallback `insufficient_evidence`, không sử dụng payload hỏng | `verification_completed`, `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng / 401 | Failover sang provider kế tiếp, bảo vệ bằng `CircuitBreaker(threshold=3, cooldown=30s)` (`llm_gateway.py`) | Bắt buộc rơi về bộ phân loại từ khoá xác định `_classify_complaint_rules()` (không cache kết quả fallback) | Không trace prompt/output LLM |
| Source conflict (`order.order_delivered_customer_date` ≠ `shipment.delivered_at`) | Không (dữ liệu hợp lệ nhưng lệch nguồn) | `policy-agent` gọi `get_policy(topic="data_sources")`, chọn `shipment` làm nguồn chuẩn, ghi bản ghi vào `data_conflicts` (`resolution_code="CARRIER_TRACKING_AUTHORITATIVE"`), hạ nhẹ `confidence` từ `0.95` xuống `0.92` | `policy_decided` (`RESOLVE_DELIVERY_DATE_CONFLICT`), `handoff` (`POLICY_DATA_SOURCES_APPLIED`) |
| Invalid specialist result (vi phạm invariant ở Verifier) | Không | `verifier` không sửa số liệu cho đẹp mà hạ cấp kết luận về `case_status="needs_investigation"`, `confidence=0.25`, `recommended_refund_brl=0.0`, `refund_lines=[]`, `resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"]`, chỉ giữ các `evidence_ref` đã được trace | `verification_completed`, `DOWNGRADED_<ISSUE_CODE>` |

Kiểm thử offline: `day24 simulate` và `pytest -q` (chi tiết xem `docs/resilience.md`). Mọi retry đều có cận trên và idempotent; hệ thống không bao giờ biến dữ liệu thiếu thành dữ liệu phỏng đoán.

## 6. Verification invariants

Trước khi finalize, `verifier` (`_verify_and_finalize` trong `src/student_agent/workflow.py`) kiểm tra 7 nhóm bất biến:

1. **Evidence ownership & trace linkage**: `output["evidence_refs"]` không rỗng (khi có kết luận từ MCP) và mọi `evidence_ref` phải nằm trong tập `ctx.consumed_refs` đã được ghi ở `tool_result_consumed` của đúng case này.
2. **Money totals**: `abs(recommended_refund_brl - sum(line["amount_brl"] for line in refund_lines)) <= 0.01` (làm tròn 2 chữ số thập phân, đơn vị `BRL`).
3. **Status / refund / action consistency**:
   - `case_status == "no_action"` bắt buộc `recommended_refund_brl == 0` và `refund_lines == []`.
   - `case_status == "action_required"` bắt buộc có ít nhất một phần tử trong `resolution_actions`.
4. **Insufficient evidence invariant**: Khi `primary_issue == "insufficient_evidence"`, bắt buộc `confidence <= 0.35`, `recommended_refund_brl == 0`, `refund_lines == []`.
5. **Seller responsibility consistency**: Khi `primary_issue == "late_delivery_seller"`, mọi `party_id` có `party_type == "seller"` trong `responsible_parties` phải thuộc `affected_entities.seller_ids`.
6. **Confidence bounds**: `0.0 <= confidence <= 1.0`.
7. **Schema & case scope**: Ngay sau khi `solve_case` trả về, CLI xác thực toàn bộ output bằng `contracts/schemas/l3a-output-v2.schema.json` và kiểm tra `output["case_id"] == case_id`.

## 7. Reproducibility

- **Môi trường & phụ thuộc**: Python 3.13.2 (yêu cầu ≥ 3.11) chạy trong `.venv` độc lập; phiên bản thư viện được ghim theo khoảng tương thích trong `pyproject.toml` (`mcp>=2,<3`, `httpx2>=2,<3`, `jsonschema[format]>=4.25,<5`, `python-dotenv>=1.1,<2`, `pytest>=8.4,<9`, `ruff>=0.12,<1`, `anthropic>=2.18,<3`, `ag-ui-protocol>=1,<2`, `uvicorn>=0.30`).
- **Cấu hình thực thi**: Chạy tuần tự từng case trên CPU (concurrency = 1 theo vòng lặp `day24 run`), `LLM_PROVIDER=` (chạy bộ phân loại quy tắc xác định thông qua `LLMGateway` fallback để đảm bảo tái lập 100%, không phụ thuộc độ ngẫu nhiên của LLM; có thể bật Anthropic Haiku bất kỳ lúc nào qua `.env` mà không đổi code). Không lưu bất kỳ API key hay token nào trong repo.
- **Tài nguyên & thời gian**: Chạy trên CPU, RAM < 300 MB; 100 case ở `fault=0` hoàn thành trong ~5–10 giây; ở `fault=0.2` hoàn thành trong ~60–100 giây do backoff.
- **Lệnh tái lập toàn bộ**:
  ```powershell
  .\.venv\Scripts\pytest.exe -q
  .\.venv\Scripts\day24.exe validate-inputs
  .\.venv\Scripts\day24.exe simulate
  .\.venv\Scripts\day24.exe mock-server          # terminal 1 (không --fault-rate cho lần chạy nộp bài)
  .\.venv\Scripts\day24.exe run --note "final"   # terminal 2
  .\.venv\Scripts\day24.exe validate
  .\.venv\Scripts\day24.exe package
  .\.venv\Scripts\day24.exe verify --mssv 2A202603640
  ```
