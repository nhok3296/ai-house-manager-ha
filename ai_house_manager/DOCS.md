# AI House Manager (Quản gia AI) — Tài liệu cấu hình Đa nhà

## 1. Kết nối Home Assistant
- Mặc định Add-on tự động kết nối nội bộ tới Home Assistant Core qua `http://supervisor/core` (REST) và `ws://supervisor/core/websocket` (WebSocket) bằng `SUPERVISOR_TOKEN`. Bạn **không cần** tạo Long-Lived Access Token thủ công.
- Chỉ điền `ha_url_override` / `ha_token_override` khi muốn trỏ sang một máy Home Assistant khác.

## 2. Thiết lập ngôi nhà (1 chạm trên giao diện Web)
Sau khi bật Add-on và mở mục **Quản gia AI** trên thanh sidebar → chọn tab **Thiết lập Nhà**:
- **Với ngôi nhà mới**: bấm **Quét & Tự cấu hình từ HA** — Quản gia sẽ tự động nhận diện thành viên (`person.*`), điều hòa (`climate.*`), cửa (`binary_sensor.*`), camera (`camera.*`), thời tiết (`weather.*`), loa (`media_player.*`), TTS (`tts.*`), robot hút bụi (`vacuum.*`) và cảm biến năng lượng (nếu có).
- **Với ngôi nhà đã có file cấu hình `.json`** (hoặc muốn sao lưu/di chuyển sang máy HA khác): bấm **Nhập cấu hình (.json)** để nạp toàn bộ `house_profile`, `settings`, `policies` và **áp dụng nóng ngay lập tức** không cần khởi động lại Add-on.
- **Lọc & Xóa bớt Entity không cần thiết (Tiết kiệm Token AI)**: ngay đầu tab **Thiết lập Nhà** (hoặc bấm nút **Lọc bớt** trên thẻ KPI `entities` ở trang Tổng quan), bạn có thể bấm **1 chạm "Chỉ giữ entity nhà đang dùng"** (`profile_only`), bật **tự bỏ domain rác & chẩn đoán**, bỏ nguyên nhóm domain, thêm mẫu wildcard (`*_linkquality`, `*_rssi`, ...) hoặc xóa/khôi phục từng `entity_id` — giúp giảm từ hàng nghìn entity xuống vài chục entity thật sự cần thiết để tiết kiệm token và giảm tải WebSocket/CPU.

## 3. Cấu hình Nguồn AI (`9Router`, `AI Proxy Router`, `Ollama`)
- **AI Proxy Router** (từ repo `https://github.com/trankhanhduy2929-beep/my_hass_addon_public`):
  - Chọn `llm_provider: ai_proxy_router` (hoặc đặt làm nguồn dự phòng `llm_fallback_provider: ai_proxy_router`).
  - `ai_proxy_base_url`: `http://homeassistant.local:1236/v1` (hoặc hostname nội bộ / IP LAN của Add-on AI Proxy Router trên cổng `1236`).
  - `ai_proxy_api_key`: Proxy Key tạo trong AI Proxy Router (`sk-proxy-...`).
  - `ai_proxy_model`: `auto-ai` (hỗ trợ các alias `auto-ai`, `auto-fast`, `auto-smart`, `auto-cheap`, `auto-free` hoặc model cụ thể).
  - `ai_proxy_vision_model`: `auto-vision` (tự định tuyến model đọc ảnh camera).
- **9Router**:
  - `ninerouter_base_url`: `http://homeassistant.local:20128/v1` (hoặc hostname nội bộ của 9Router Add-on).
  - `ninerouter_api_key`: API key bạn tạo trên 9Router.
  - `ninerouter_model`: `auto` (tự động xoay vòng đa model `kr / oc / gemini`).
  - `ninerouter_vision_model`: `auto`.

## 4. Cấu hình AI dự phòng (tùy chọn)
- Có thể chọn `llm_fallback_provider` là `none`, `ollama`, `9router`, hoặc `ai_proxy_router` (ví dụ chính dùng `ai_proxy_router` và dự phòng `ollama`, hoặc ngược lại).
- Nếu có máy PC chạy Ollama trong mạng LAN, đặt `ollama_base_url: http://<IP-PC>:11434`.

## 5. Tự thêm Tiện ích cho từng ngôi nhà
- Mở tab **Tiện ích Quản gia** → bấm **`+ Thêm tiện ích mới`** để tự tạo không giới hạn:
  - **Hẹn giờ điều khiển thiết bị** (chọn trực tiếp entity từ HA, lệnh, giờ, ngày trong tuần, điều kiện ở nhà/vắng nhà).
  - **Nhắc lịch / Uống thuốc / Việc gia đình** (gửi Zalo và/hoặc đọc loa Google Home bằng giọng AI tự nhiên).
  - **Theo dõi cảm biến / Trạng thái thiết bị** (báo khi vừa bật, cửa mở lâu, vượt ngưỡng số, kèm hành động tự động tùy chọn).
  - **Sổ bảo trì định kỳ** (lưu bền trong SQLite, không cần tạo `input_button` trên HA trước).
- Các tiện ích nâng cao dựng sẵn tự động lọc theo thiết bị thực có của nhà bạn và cho phép bấm **Sửa giờ** trực tiếp trên giao diện, gồm cả **Giờ ngủ trưa yên tĩnh (`nap_quiet_tts`, mặc định `12:00–14:00`, tắt loa chỉ gửi Zalo)** và **Tự tắt đèn & quạt khu vực trống bằng Camera (`camera_occupancy_auto_off`, xác minh AI Vision 2 lớp)**.

## 6. Chế độ tự chủ (`OBSERVE` / `SUGGEST` / `AUTO`), Hàng đợi duyệt & An toàn khẩn cấp
- **Quan sát (`readonly` / `OBSERVE`)**: Chỉ đọc trạng thái, phân tích & cảnh báo (không điều khiển thiết bị) — khuyến nghị khi mới thiết lập.
- **Đề xuất (`stage2_basic` / `SUGGEST`)**: Quy tắc cài sẵn an toàn (đèn răn đe an ninh đêm, tắt điện phòng/nhà đi vắng, rèm/robot theo lịch) & thao tác nút bấm UI chạy ngay; mọi đề xuất do AI tự sinh hoặc lệnh AI trích xuất trong Chat đều vào **Hàng đợi chờ duyệt (`ApprovalQueue`)** có TTL hết hạn.
- **Tự động (`full_auto` / `AUTO`)**: Tự động thực thi lệnh an toàn/tiện nghi, vẫn bắt buộc hỏi duyệt với hành động nhạy cảm (`SENSITIVE_CONFIRM`) và khóa cứng bất biến `IMMUTABLE_SAFETY_INVARIANTS` (cấm Modbus, khóa cửa, tự động an toàn, inverter/SOC).
- **Duyệt đề xuất an toàn**: khi bấm **Duyệt** trên thẻ **Đề xuất chờ duyệt** ở Web UI (hoặc `POST /approvals/{id}/approve`), hệ thống luôn kiểm tra lại **TTL**, **Kill Switch** và **PolicyEngine** trên trạng thái thực tế ngay lúc đó trước khi chạy.
- **Dừng khẩn cấp (Kill Switch)**: bấm nút đỏ **Kill Switch** trên thanh Topbar Web UI (hoặc gọi `POST /safety/kill-switch`) để đóng băng ngay lập tức 100% lệnh điều khiển ở cả `PolicyEngine` và `HARestClient.call_service` (vẫn giữ thông báo Zalo/TTS). Trạng thái Kill Switch được **lưu bền trong SQLite** và tự phục hồi ngay khi Add-on khởi động lại.
- **Hạn mức tốc độ tách nhóm**: hệ thống tách riêng 4 nhóm hạn mức (`ai` gồm cả `security_manager` LLM, `security` chỉ dành cho đèn răn đe tất định, `user`, `preset_rule`) và giữ suất nguyên tử ngay lúc kiểm tra.

## 7. Mở giao diện trên điện thoại & Bảo mật mạng (`api_secret_token`)
- Bật **Show in sidebar** trên trang thông tin Add-on → mục **Quản gia AI** sẽ xuất hiện trực tiếp trong menu trái của Home Assistant (truy cập qua HA Ingress an toàn mà không cần mở cổng `8765`).
- Nếu bạn chủ động mở cổng `8765/tcp` để gọi API trực tiếp từ mạng LAN:
  - Add-on áp dụng chế độ **Fail-Closed** (`proxy_headers=False`, chỉ tin IP socket cục bộ `127.0.0.1`, `::1` và HA Ingress `172.30.32.2`).
  - Mọi truy cập từ IP ngoài nếu **chưa đặt `api_secret_token`** sẽ bị từ chối `403 Forbidden`; khi đã đặt `api_secret_token`, bắt buộc gửi kèm header `Authorization: Bearer <api_secret_token>`.
