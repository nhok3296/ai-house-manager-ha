# Phase 2.7D — Controlled Activation Runbook (Memory Lifecycle)

> **Trạng thái mặc định:** `memory_lifecycle.enabled: false` và `provenance.owner_ha_user_ids: []`.  
> Chỉ bật khi có phê duyệt trực tiếp của chủ dự án và đã hoàn tất toàn bộ bước Preflight + Backup dưới đây.

---

## 1. Điều kiện kích hoạt & Preflight bắt buộc
1. Dừng dịch vụ `ai_house_manager` trước khi sửa cấu hình và sao lưu DB (hoặc dùng quy trình **Xác minh Chủ nhà** từ Governance Dashboard / API khi đã bật cấu hình).
2. Điền danh sách HA User ID thực tế của chủ nhà vào `config/settings.yaml` (hoặc xác minh qua `POST /memory/owner-verification/verify` bởi Human Admin từ entity `person.*` của Home Assistant):
   ```yaml
   provenance:
     owner_ha_user_ids:
       - "<actual_ha_owner_user_id>"
   ```
3. Kiểm tra `GET /memory/lifecycle/status` (hoặc `GET /health`):
   - `preflight.status == "ready"`
   - `preflight.owner_mapping_configured == true`
   - `runtime.auto_paused == false`
   - `sqlite_integrity.ok == true`

## 2. Backup bắt buộc trước khi kích hoạt
1. Sao lưu file SQLite Live DB (`data/house_manager.db`) sang thư mục backup an toàn ngoài thư mục chạy.
2. Ghi lại SHA-256 của bản backup và Live DB trước khi bật `memory_lifecycle.enabled: true`.

## 3. Quy trình Rollback khẩn cấp
1. Đặt lại `memory_lifecycle.enabled: false` trong `config/settings.yaml`.
2. Khởi động lại `ai_house_manager` và xác nhận `GET /memory/lifecycle/status` trả `runtime.enabled == false` và `preflight.status == "disabled"`.
3. Nếu cần khôi phục dữ liệu DB, dừng dịch vụ, khôi phục từ bản backup trước kích hoạt và đối chiếu lại SHA-256.

## 4. Giám sát 48–72 giờ sau kích hoạt
Theo dõi định kỳ qua `GET /memory/lifecycle/status`, `GET /memory/lifecycle/runs`, `GET /memory/lifecycle/months` và Dashboard `#view-memory_lifecycle`:
- `runtime.last_tick_status`: kỳ vọng `success` sau khi qua `startup_delay_sec` (60s).
- `runtime.ingest_queue.dropped_count`: kỳ vọng `0` (không tràn hàng đợi `maxsize=128`).
- `runtime.consecutive_failures` & `runtime.auto_paused`: kỳ vọng `0` và `false`.
- `db_history.open_conflicts` & `habit_drift_events` (`pending_owner_review`): chủ nhà duyệt thủ công qua Governance Dashboard.

## 5. Tiêu chí tự động dừng, Phục hồi có kiểm soát & Dừng khẩn cấp
- **Tự động dừng bền vững (Persisted Circuit Breaker):** `MemoryLifecycleManager` tự chuyển `auto_paused = true` và ghi `lifecycle_auto_paused` vào `memory_consolidation_runs` nếu `tick()` gặp `partial_failed` hoặc `failed` **3 lần liên tiếp**. Trạng thái `auto_paused` **được giữ nguyên qua restart** để ngăn vòng lặp lỗi.
- **Khôi phục có kiểm soát (Controlled Resume):** Sau khi đã xử lý nguyên nhân gốc rễ, chỉ `Human Admin` (`_require_human_admin()`) mới được gọi `POST /memory/lifecycle/resume` để ghi `lifecycle_resumed` và mở lại lịch chạy.
- **Dừng thủ công ngay lập tức** nếu phát hiện: `sqlite_integrity.ok == false`, `auto_paused == true`, lỗi `SQLITE_CORRUPT`, hoặc tăng đột biến `dropped_count`.
