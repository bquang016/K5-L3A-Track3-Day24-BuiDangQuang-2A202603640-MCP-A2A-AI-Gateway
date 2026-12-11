# Báo cáo Day 24 · Track 3 · Bùi Đăng Quang · 2A202603640

Fork: https://github.com/bquang016/K5-L3A-Track3-Day24-BuiDangQuang-2A202603640-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: <điền mã commit sau khi commit>

Với `workflow.py` hiện tại, một lần chạy 100 case thực hiện khoảng `N ≈ 343` lời gọi MCP logic (`requests`). `ResilientGateway` cấu hình `RetryPolicy(max_attempts=3)` (tối đa 2 lần retry sau lần gọi đầu tiên) cho lỗi transient `503 service unavailable`.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | `0` | `0` | Server không tiêm lỗi 503; mọi lời gọi đều thành công ở lần thử đầu tiên nên không kích hoạt retry hay fallback. |
| `fault=0.05` | `15–22` (kỳ vọng ~18) | `0` (tối đa `1`) | Xác suất cần retry 1 lần là `0,05`, cần retry lần 2 là `0,05^2 = 0,0025` → kỳ vọng tổng retry ≈ `343 × 0,0525 ≈ 18`. Xác suất thất bại cả 3 lần cho một lời gọi là `0,05^3 = 0,000125`, nhân 343 lời gọi chỉ kỳ vọng `0,043` lỗi không cứu được nên gần như chắc chắn 0 case fallback. |
| `fault=0.2` | `70–95` (kỳ vọng ~82) | `2–4` (kỳ vọng ~3) | Kỳ vọng retry trên mỗi lời gọi là `0,2 + 0,2^2 = 0,24` → trên 343 lời gọi kỳ vọng ~82 retry (có thể thấp hơn một chút nếu một số case gặp fallback ở tool đầu và bỏ qua các tool sau). Xác suất thất bại cả 3 lần liên tiếp là `0,2^3 = 0,008` → trên 343 lời gọi kỳ vọng `343 × 0,008 ≈ 2,74` lời gọi thất bại, tương ứng khoảng 2–4 case rơi về fallback `insufficient_evidence`. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

<điền đối chiếu>

## 1. Thí nghiệm độ bền

<điền sau khi chạy thí nghiệm>

## 2. Naive so với resilient (`day24 simulate`)

<điền bảng kết quả `day24 simulate`>

## 3. Phân tích 3 case

### 3.1 Một case `insufficient_evidence`

<điền case_id và phân tích>

### 3.2 Một case có `data_conflicts`

<điền case_id và phân tích>

### 3.3 Một case bạn làm sai hoặc không chắc

<điền case_id, vì sao sai hoặc không chắc, sẽ sửa thế nào>

## 4. Giới hạn

<điền>

## 5. Ghi nhận hỗ trợ

<điền>

## 6. Bonus (nếu làm)

<điền>
