# Báo cáo Day 24 · Track 3 · Bùi Đăng Quang · 2A202603640

Fork: https://github.com/bquang016/K5-L3A-Track3-Day24-BuiDangQuang-2A202603640-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `acc62c2` (`Du doan thi nghiem`, commit trước lần chạy `fault=0` đầu tiên trong `results/runs.csv`).

Với `workflow.py` hiện tại, một lần chạy 100 case thực hiện `343` lời gọi MCP logic (`requests`). `ResilientGateway` cấu hình `RetryPolicy(max_attempts=3)` (tối đa 2 lần retry sau lần gọi đầu tiên) cho lỗi transient `503 service unavailable`.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | `0` | `0` | Server không tiêm lỗi 503; mọi lời gọi đều thành công ở lần thử đầu tiên nên không kích hoạt retry hay fallback. |
| `fault=0.05` | `15–22` (kỳ vọng ~18) | `0` (tối đa `1`) | Xác suất cần retry 1 lần là `0,05`, cần retry lần 2 là `0,05^2 = 0,0025` → kỳ vọng tổng retry ≈ `343 × 0,0525 ≈ 18`. Xác suất thất bại cả 3 lần cho một lời gọi là `0,05^3 = 0,000125`, nhân 343 lời gọi chỉ kỳ vọng `0,043` lỗi không cứu được nên gần như chắc chắn `0` case fallback. |
| `fault=0.2` | `70–95` (kỳ vọng ~82) | `2–4` (kỳ vọng ~3) | Kỳ vọng retry trên mỗi lời gọi là `0,2 + 0,2^2 = 0,24` → trên 343 lời gọi kỳ vọng ~82 retry (có thể thấp hơn một chút nếu một số case gặp fallback ở tool đầu và bỏ qua các tool sau). Xác suất thất bại cả 3 lần liên tiếp là `0,2^3 = 0,008` → trên 343 lời gọi kỳ vọng `343 × 0,008 ≈ 2,74` lời gọi thất bại, tương ứng khoảng 2–4 case rơi về fallback `insufficient_evidence`. |

**Đối chiếu sau khi chạy:**

- Ở điều kiện `fault=0`: đo được `retries = 0` và `fallback_cases = 0`, khớp hoàn toàn dự đoán (`0` và `0`).
- Ở điều kiện `fault=0.05`: đo được `retries = 21` (nằm trong khoảng dự đoán `15–22`, cao hơn kỳ vọng lý thuyết `18` đúng `3` retry do phương sai ngẫu nhiên của phân phối nhị thức) và `fallback_cases = 0`, khớp dự đoán.
- Ở điều kiện `fault=0.2`: đo được `retries = 74` (nằm trong khoảng dự đoán `70–95`, thấp hơn kỳ vọng `82` là `8` retry) và `fallback_cases = 2` (nằm trong khoảng dự đoán `2–4`). Nguyên nhân số `requests` thực tế giảm từ `343` (ở `fault=0`) xuống `339` (ở `fault=0.2`, giảm `4` lời gọi logic) là vì 2 case `L3A_MOCK_035` và `L3A_MOCK_075` gặp `GatewayError` sớm (lần lượt ở `get_refunds` và `get_order`) nên dừng ngay mà không gọi các tool phía sau (`get_payments`/`get_policy`/`get_shipment`), đồng thời kéo số `retries` thực tế xuống dưới giá trị kỳ vọng `82`.

## 1. Thí nghiệm độ bền

Số liệu lấy trực tiếp từ `results/runs.csv` (cùng bản code `workflow_sha = 4cc7d3e476f5`, 100 case/lần chạy):

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `4cc7d3e476f5` | `343` | `343` | `0` | `0` | `0` |
| `fault=0.05` | `4cc7d3e476f5` | `343` | `364` | `21` | `0` | `0` |
| `fault=0.2` | `4cc7d3e476f5` | `339` | `413` | `74` | `2` | `2` |
| `final` (`fault=0`) | `4cc7d3e476f5` | `343` | `343` | `0` | `0` | `0` |

Giải thích bằng số (nêu rõ metric và điều kiện):

- **Retry che được lỗi tới mức `fault` nào?** Ở điều kiện `fault=0.05`, `ResilientGateway` (`max_attempts=3`) che được 100% lỗi tiêm: toàn bộ `21` lần lỗi tạm thời đều thành công sau retry, nên `failures = 0` và `fallback_cases = 0` (tương đương điều kiện `fault=0`). Khi tăng lên điều kiện `fault=0.2`, xác suất 3 lần liên tiếp đều gặp 503 tăng từ `0,05^3 = 0,0125%` lên `0,2^3 = 0,8%` (gấp 64 lần), nên dù retry đã cứu được đa số lỗi (`retries = 74`), vẫn bắt đầu xuất hiện `failures = 2` và `fallback_cases = 2` trên 100 case.
- **Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu?** Mỗi lần `ResilientGateway` thử lại sau lỗi `503` vẫn là một yêu cầu HTTP mới gửi lên MCP server (không tăng `requests` logic nhưng tăng `server_calls` thêm 1), vì vậy luôn có đẳng thức `server_calls = requests + retries` khi `cache_hits = 0`. Cụ thể: ở `fault=0`, `server_calls = 343` bằng đúng `requests = 343` (chênh `0`); ở `fault=0.05`, `server_calls = 364` lớn hơn `requests = 343` đúng `21` cuộc gọi (`+6,12%`, bằng `retries = 21`); ở `fault=0.2`, `server_calls = 413` lớn hơn `requests = 339` đúng `74` cuộc gọi (`+21,83%`, bằng `retries = 74`).
- **Case nào bị fallback ở `fault=0.2`, và ảnh hưởng gì tới kết luận?** Hai case bị fallback ở điều kiện `fault=0.2` là `L3A_MOCK_035` (lỗi `get_refunds [transient] after 3 attempt(s)`) và `L3A_MOCK_075` (lỗi `get_order [transient] after 3 attempt(s)`). Khi hết 3 lần thử, `cli.py` gọi `fallback.py` ghi kết luận `primary_issue = "insufficient_evidence"`, `case_status = "needs_investigation"`, `confidence = 0.2`, `recommended_refund_brl = 0`, `evidence_refs = []` và `decision_code = "FALLBACK_TOOL_TRANSIENT"`. Điều này giữ cho 98 case còn lại không bị dừng, nhưng 2 case fallback bị mất kết luận nghiệp vụ thật và thiếu evidence bắt buộc (nên lần chạy nộp bài bắt buộc phải chạy lại `final` ở `fault=0` để `fallback_cases = 0`).

## 2. Naive so với resilient (`day24 simulate`)

Kết quả chạy lệnh `day24 simulate` (môi trường giả lập offline, không cần mạng):

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -             
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -             
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -             
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

**Phân tích kịch bản tiêu biểu:**

- Trong kịch bản `server_503_twice`, bản **naive** bị `CRASH` ngay ở lần gọi đầu tiên (`calls = 1`) khi gặp `503 service unavailable`. Ở bản **resilient**, hàm `classify()` trong `src/student_agent/resilience.py` nhận diện marker `"503"` / `"unavailable"` là `ErrorKind.TRANSIENT`, từ đó `_call_with_retry()` thực hiện exponential backoff + jitter theo `RetryPolicy(max_attempts=3)` với `retry = 2` và hoàn tất case `OK` (`calls = 4`).
- Trong kịch bản `duplicate_calls`, bản **naive** gửi tới `5` lần gọi trùng lên server, còn bản **resilient** giảm xuống còn `2` lần gọi thực tế (`dedup = 3`, giảm `60%` số lời gọi server) nhờ `idempotency_key(case_id, tool_name, arguments)` kết hợp cache kết quả `self._results` và gộp lời gọi song song `self._inflight` trong `ResilientGateway.call()`.

## 3. Phân tích 3 case

Dữ liệu trích từ lần chạy nộp bài `final` (`fault=0`, `fallback_cases = 0`).

### 3.1 Một case `insufficient_evidence`: `L3A_MOCK_007`

- **Lời khách nói:** `"I paid for order 17730abfa8d9d28e57620c6e99043790 and never heard back. What happened?"`
- **Luồng agent và tool:** `coordinator` giao `LOOKUP_ORDER` cho `order-agent` → gọi `get_order(order_id="17730abfa8d9d28e57620c6e99043790")` → nhận evidence `ev_MOCK_oDSUSf2EhDvSI7KwRN-6JTos4gw3hkvq` với `data.found = false`. `order-agent` bàn giao `ORDER_NOT_FOUND` và dừng sớm (không gọi thêm `get_payments`, `get_shipment` hay `get_policy` để tránh sinh nhiễu domain).
- **Kết luận và confidence:** `primary_issue = "insufficient_evidence"`, `case_status = "needs_investigation"`, `confidence = 0.25`, `recommended_refund_brl = 0.0`, `responsible_parties = [{"party_type": "unknown", "party_id": null}]`, `resolution_actions = ["ESCALATE_TO_MANUAL_REVIEW"]`, trích dẫn chính `ev_MOCK_oDSUSf2EhDvSI7KwRN-6JTos4gw3hkvq` làm bằng chứng của sự vắng mặt. Khác với `unsupported_claim` (có bằng chứng mâu thuẫn lời khách), ở đây đơn không tồn tại trong hệ thống nên không thể bác bỏ hay xác nhận lời khách.

### 3.2 Một case có `data_conflicts`: `L3A_MOCK_021`

- **Lời khách nói:** `"Order be8e82214fcaada34c6b645f54e20737 arrived 22 days late. I want compensation."`
- **Luồng agent và tool:**
  1. `order-agent` gọi `get_order` → `ev_MOCK_a4QAuayhzayXuSNnRSvPm4YnKHzU_C3S` (`order_delivered_customer_date = "2018-01-08 17:35:24"`, `order_estimated_delivery_date = "2017-12-18 00:00:00"`).
  2. `shipment-agent` gọi `get_shipment` → `ev_MOCK_BD4vGRc00BaIcBJUh8K0-il9rxThUAlP` (`shipment_id = "shp_e7b02ba14ca27a5b"`, `carrier_id = "carrier_loggi"`, `delivered_at = "2018-01-09 19:35:24"`).
  3. Do `order.order_delivered_customer_date` (`2018-01-08`) lệch `shipment.delivered_at` (`2018-01-09`), `policy-agent` gọi `get_policy(topic="data_sources")` → `ev_MOCK_JEqoMFSrKCjl60laKgIOaQdON1RzFIQp` (xác nhận `shipment` là nguồn chuẩn), ghi `data_conflicts` cho trường `delivered_at` với `selected_source = "shipment"`, `resolution_code = "CARRIER_TRACKING_AUTHORITATIVE"`.
  4. `policy-agent` gọi `get_policy(topic="late_delivery")` → `ev_MOCK_GVJCWt8Z2nI2FL128cQZG38QKjno9Sx6`; do `2018-01-09 > 2017-12-18` (trễ theo ngày lịch), `order-agent` gọi `get_order_items` → `ev_MOCK_eeDrGruZq61kd6i5zvakwMAIgCUq42W2` (`freight_value = 14.1` BRL, seller bàn giao đúng hạn `shipping_limit_date`).
- **Kết luận và confidence:** `primary_issue = "late_delivery_logistics"`, `case_status = "action_required"`, `confidence = 0.92` (hạ nhẹ `0.03` so với mức `0.95` của case không xung đột nguồn), `responsible_parties = [{"party_type": "logistics_provider", "party_id": "carrier_loggi"}]`, hoàn phí vận chuyển `recommended_refund_brl = 14.1` BRL (`entity_id = "be8e82214fcaada34c6b645f54e20737"`).

### 3.3 Một case dễ sai / biên nghiệp vụ: `L3A_MOCK_020`

- **Lời khách nói:** `"My package for order 556a854645a80f5c86ec936469f6903a came way after the promised date. Not acceptable."`
- **Luồng agent và tool:** `order-agent` gọi `get_order` (`ev_MOCK_pyjFthyftRTQ-AJojef0SV1C9lgQNoEb`), `shipment-agent` gọi `get_shipment` (`ev_MOCK_ApBKoD5Ci9Z3Hzzai9QlN5bsbCxhZ2aR`, `handed_to_carrier_at = "2018-04-03 21:32:21"`, `delivered_at = "2018-04-18 20:57:27"`, `estimated_delivery_date = "2018-04-13 00:00:00"`), `policy-agent` gọi `get_policy(topic="late_delivery")` (`ev_MOCK_NRaZYKay5FQPD8v1iJ9SXv59H821Vy2x`), và `order-agent` gọi `get_order_items` (`ev_MOCK_YYxHNlYwrXceN1y4QpVtnwUZO7mkSSx2`, `shipping_limit_date = "2018-04-03 02:47:45"`, `freight_value = 13.7` BRL, `seller_id = "70a12e78e608ac31179aea7f8422044b"`).
- **Vì sao dễ làm sai và cách xử lý:** `handed_to_carrier_at` (`2018-04-03 21:32:21`) và `shipping_limit_date` (`2018-04-03 02:47:45`) rơi vào **cùng một ngày lịch `2018-04-03`**, chỉ chênh lệch theo giờ (`21:32:21 > 02:47:45`, trễ ~18 giờ 45 phút). Nếu dùng nhầm quy tắc so sánh ngày lịch (vốn chỉ áp dụng cho `delivered_at` vs `estimated_delivery_date`) thì sẽ phân loại nhầm sang `late_delivery_logistics` và quy trách nhiệm sai cho `carrier_jadlog`. Trong `workflow.py`, hàm `_parse_date()` được tách riêng khỏi `_parse_datetime()` để bắt buộc so sánh cả ngày và giờ cho mốc bàn giao, chốt đúng `primary_issue = "late_delivery_seller"`, `responsible_parties = [{"party_type": "seller", "party_id": "70a12e78e608ac31179aea7f8422044b"}]`, hoàn `13.7` BRL, `confidence = 0.95`.

## 4. Giới hạn

Bài tập này là **mô phỏng**. Mỗi thành phần mô phỏng tạo ra một giới hạn cụ thể khi diễn giải kết luận:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist (2016–2018), có tình huống được tiêm thêm (refund, trừ tiền trùng, thu thừa, xung đột nguồn) | Các tỷ lệ phân bổ 11 loại vấn đề (9–10 case/nhóm) và mẫu xung đột nguồn không phản ánh phân phối thực tế của một sàn thương mại điện tử đang vận hành; quy tắc phân nhánh trong `workflow.py` có thể thiếu các trường hợp hiếm ngoài tập đã tiêm (như hoàn tiền một phần nhiều đợt hoặc huỷ từng item). |
| Lời khiếu nại sinh tự động từ mẫu câu tiếng Anh | Bộ phân loại từ khoá `_classify_complaint_rules()` đạt độ chính xác cao trên các mẫu câu sạch và đơn ngữ, nhưng sẽ giảm mạnh độ chính xác nếu gặp tin nhắn khách hàng thật (đa ngôn ngữ, sai chính tả, mỉa mai hoặc gộp nhiều khiếu nại trong một tin nhắn). |
| Gateway chạy local (`day24 mock-server`), lỗi tiêm ngẫu nhiên độc lập theo `--fault-rate` | Lỗi 503 độc lập theo từng request giúp retry đơn giản (`max_attempts=3`) che được 100% lỗi ở `fault=0.05` (`0` fallback) và ~98% case ở `fault=0.2` (`2` fallback), nhưng ngoài thực tế lỗi mạng/dịch vụ thường xảy ra theo cụm tương quan (correlated outage), khi đó retry ngắn có thể gây bão request nếu không kết hợp circuit breaker ở tầng MCP. |
| Chấm bằng scorer tự động so với đáp án chuẩn của bộ case | Điểm số phản ánh mức độ khớp với quy ước mã hành động, trọng số và schema cố định của bài lab, chưa đo được trải nghiệm khách hàng thật, chi phí vận hành hỗ trợ hay các trường hợp cần ngoại lệ thương mại của nhân viên chăm sóc khách hàng. |

## 5. Ghi nhận hỗ trợ

- **Công cụ AI đã dùng:** Antigravity (trợ lý lập trình AI) hỗ trợ cài đặt môi trường `.venv`, cấu hình `.env`, xây dựng khung multi-agent trong `src/student_agent/workflow.py`, chạy thí nghiệm độ bền, soạn thảo tài liệu `ARCHITECTURE.md`, báo cáo cá nhân và triển khai bài tập nâng cao trong `advanced/`. Toàn bộ code, số đo từ `results/runs.csv`, `outputs/` và `traces/` đã được kiểm chứng trực tiếp trên máy cá nhân.
- **Tài liệu đã đọc:** Toàn bộ tài liệu trong repo (`README.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`, `ARCHITECTURE.md`, `CHECKPOINTS.md`, `RUBRIC.md`, `RULES.md`, `SUBMISSION.md`, `docs/advanced/01-mcp-apps.md`, `docs/advanced/02-ag-ui.md`) và các schema trong `contracts/`.
- **Trao đổi cá nhân:** Bài cá nhân, tự thực hiện và không sao chép dữ liệu hay kết quả từ người khác.

## 6. Bonus (nếu làm)

Đã triển khai cả 2 bài tập nâng cao trong thư mục `advanced/` (chi tiết hướng dẫn chạy xem `advanced/README.md`):

- **Bonus 1 — MCP Apps (`advanced/mcp_apps/server.py`, `advanced/mcp_apps/review.html`):**
  - MCP server `case-review` dùng `mcp.server.apps.Apps`, chỉ đọc `outputs/` và `traces/trace.jsonl`, không gọi Evidence Gateway và không sửa `outputs/`.
  - Tool `review_case(case_id)` gắn `_meta.ui.resourceUri = "ui://case-review/review.html"` (MIME `text/html;profile=mcp-app`), trả đồng thời text tóm tắt và `structuredContent` gồm `assessment`, `financial_resolution`, `responsible_parties`, `data_conflicts`, `timeline` và liên kết `evidence_refs` ↔ `tool_result_consumed` (phát hiện ref không liên kết).
  - Tool `flag_case(case_id, reason_code)` khai báo `visibility=["app"]`, kiểm tra `CASE_ID_PATTERN` (chặn path traversal như `../secrets`) và `^[A-Z][A-Z0-9_]{2,79}$`, ghi idempotent vào `review/flags.jsonl`.
  - UI HTML tự chứa (không CDN), chỉ nhận `event.source === window.parent`, render bằng `textContent` (không dùng `innerHTML`).
- **Bonus 2 — AG-UI (`advanced/ag_ui/app.py`, `advanced/ag_ui/index.html`):**
  - Bọc `solve_case` bằng `ObservingGateway` và `ObservingTrace` mà không sửa `solve_case`, ghi trace demo riêng tại `traces/agui-trace.jsonl`.
  - Stream SSE chuẩn `ag-ui-protocol`: `RUN_STARTED`, `STATE_SNAPSHOT`, `TOOL_CALL_START/ARGS/END/RESULT` (chỉ gửi tóm tắt `{evidence_ref, domain, found}`), `STEP_STARTED/FINISHED`, `STATE_DELTA` (JSON Patch), `TEXT_MESSAGE_START/CONTENT/END`, kết thúc bằng `RUN_FINISHED` hoặc `RUN_ERROR`.
  - Giao diện 2 khung (timeline + chat hỏi đáp bám sát output theo `threadId`), tự parse SSE bằng `fetch` (`ReadableStream`).
- **Kiểm thử tự động:** `pytest advanced/tests -q` PASS (`3 passed`: `test_mcp_apps_case_review_end_to_end`, `test_agui_event_order_state_deltas_and_followup`, `test_agui_solver_exception_ends_with_run_error`).
- **Ảnh chụp demo giao diện:**

  **MCP Apps (`case-review` host trên `http://127.0.0.1:8013`, duyệt 3 case & đánh dấu 1 case vào `review/flags.jsonl`):**

  ![MCP Apps Case Review Demo](assets/mcp-apps-demo.png)

  **AG-UI (`http://127.0.0.1:8012` kết nối `mock-server --fault-rate 0.05`, timeline điều tra trực tiếp + chat hỏi đáp bám sát output):**

  ![AG-UI Live Investigation Demo](assets/ag-ui-demo.png)

