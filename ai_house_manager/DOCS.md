# AI House Manager (Quản gia AI) — Tài liệu cấu hình Đa nhà

## 1. Kết nối Home Assistant
- Mặc định Add-on tự động kết nối nội bộ tới Home Assistant Core qua `http://supervisor/core` (REST) và `ws://supervisor/core/websocket` (WebSocket) bằng `SUPERVISOR_TOKEN`. Bạn **không cần** tạo Long-Lived Access Token thủ công.
- Chỉ điền `ha_url_override` / `ha_token_override` khi muốn trỏ sang một máy Home Assistant khác.

## 2. Thiết lập ngôi nhà (1 chạm trên giao diện Web)
Sau khi bật Add-on và mở mục **Quản gia AI** trên thanh sidebar → chọn tab **Thiết lập Nhà**:
- **Với ngôi nhà mới**: bấm **Quét & Tự cấu hình từ HA** — Quản gia sẽ tự động nhận diện thành viên (`person.*`), điều hòa (`climate.*`), cửa (`binary_sensor.*`), camera (`camera.*`), thời tiết (`weather.*`), loa (`media_player.*`), TTS (`tts.*`), robot hút bụi (`vacuum.*`) và cảm biến năng lượng (nếu có).
- **Với ngôi nhà đã có file cấu hình `.json`** (hoặc muốn sao lưu/di chuyển sang máy HA khác): bấm **Nhập cấu hình (.json)** để nạp toàn bộ `house_profile`, `settings`, `policies` và **áp dụng nóng ngay lập tức** không cần khởi động lại Add-on.

## 3. Cấu hình 9Router (AI chính)
- Nếu **9Router** chạy dưới dạng Add-on ngay trên Home Assistant, điền:
  - `ninerouter_base_url`: `http://<IP-HA>:20128/v1` (hoặc hostname nội bộ của 9Router Add-on).
  - `ninerouter_api_key`: API key bạn tạo trên 9Router.
  - `ninerouter_model`: `auto` (tự động xoay vòng đa model `kr / oc / gemini`).
  - `ninerouter_vision_model`: `auto`.

## 4. Cấu hình AI dự phòng (tùy chọn)
- Nếu không dùng Ollama dự phòng, đặt `llm_fallback_provider: none`.
- Nếu có máy PC chạy Ollama trong mạng LAN, đặt `llm_fallback_provider: ollama` và `ollama_base_url: http://<IP-PC>:11434`.

## 5. Chế độ vận hành (`mode`)
- `readonly`: Chỉ đọc trạng thái, phân tích & cảnh báo (không điều khiển thiết bị) — khuyến nghị khi mới thiết lập.
- `stage2_basic`: Cho phép điều khiển đèn, quạt, rèm, robot hút bụi và gửi thông báo.
- `full_auto`: Cho phép tối ưu điều hòa 2 chiều (`23–30°C`), quạt, đèn, rèm, robot, loa TTS và gửi thông báo (vẫn khóa cứng cấm Modbus, khóa cửa, tự động an toàn).

## 6. Mở giao diện trên điện thoại & máy tính
- Bật **Show in sidebar** trên trang thông tin Add-on → mục **Quản gia AI** sẽ xuất hiện trực tiếp trong menu trái của Home Assistant (truy cập qua HA Ingress an toàn mà không cần mở thêm cổng).
