# AI House Manager — Home Assistant Add-on (Quản gia AI 24/7 Đa nhà)

Repository Add-on chính thức cho **Home Assistant OS / Supervised**, giúp chạy **Quản gia AI 24/7** ngay trên máy Home Assistant (hỗ trợ **Đa nhà / Multi-Home**, tích hợp sẵn **HA Ingress** trên thanh sidebar & app điện thoại).

## Tính năng nổi bật
- **Kiến trúc Đa nhà (Multi-Home 100% động)**:
  - Tab **Thiết lập Nhà** ngay trên giao diện web: **1 chạm "Quét & Tự cấu hình từ HA"** cho bất kỳ ngôi nhà mới nào, hoặc **Xuất / Nhập file `.json`** với cơ chế **hot-reload** áp dụng ngay không cần khởi động lại.
  - Hỗ trợ 3 vùng khí hậu (`Miền Trung`, `Miền Bắc`, `Miền Nam`) để AI tối ưu nhiệt độ điều hòa & tốc độ quạt phù hợp thời tiết.
  - Tự động bỏ qua mượt mà các tính năng không có phần cứng tương ứng (không bắt buộc phải có điện mặt trời, robot hút bụi hay camera).
- **Hệ thống Tiện ích Quản gia tự động 24/7 + Tự thêm tiện ích theo từng nhà** (bật/tắt độc lập, chạy vòng lặp tách riêng khỏi Watchdog chống chạy chồng, lưu bền trong SQLite):
  1. **Nhắc tủ lạnh (>2 phút) & cửa ngoài khi mưa / 22:30**: phân 3 cấp độ mưa (`nhẹ` / `vừa` / `to & gió mạnh`), tách riêng danh sách cửa có mái che (chỉ nhắc khi mưa to/gió mạnh), lọc nhiễu 150s, nhắc 1 lần/đợt mưa qua tin nhắn + loa TTS.
  2. **Tổng kết sản lượng điện mặt trời & pin đầu tối (17:15)** (nếu nhà có hệ thống PV/pin lưu trữ).
  3. **Bản tin Quản gia buổi tối (21:30)**: pin lưu trữ, khóa cửa chính, các cửa ngoài, thiết bị đang bật, thành viên ở nhà & phòng đang có khách.
  4. **Cảnh báo pin lưu trữ**: pin đầy `100%` (chống lặp), pin yếu `≤20%`, pin sắp cạn `≤15%` (+ loa), không đủ dùng tối `<60%` lúc 17h → nhắc 19h & cảnh báo tụt nhanh `<45%`.
  5. **Kiểm tra từng phòng vắng chủ (>15 phút tự tắt điện)** + **Checkbox "Có khách" riêng cho từng phòng ngủ** (lưu bền SQLite, bảo vệ phòng có khách khỏi tự tắt theo phòng, chế độ đi vắng và tắt điều hòa sáng).
  6. **Chế độ Cả nhà đi vắng (sau 15 phút)**: tự tắt hàng loạt thiết bị quên tắt theo nhịp `execute_plan_paced()` (tôn trọng phòng Có khách & giữ nguyên đèn an ninh ngoại thất).
  7. **Tự tắt đèn & quạt khu vực trống bằng Camera (`camera_occupancy_auto_off`)**: xác minh AI Vision 2 lớp (chỉ chụp ảnh khi đèn/quạt đang bật và cảm biến báo trống đủ thời gian chờ) cho Phòng khách, Sân xe hoặc bất kỳ khu vực tùy chỉnh nào.
  8. **Rèm che nắng trong nhà theo khung giờ** (`08:00 / 12:00 / 16:00 / 18:00`, hỗ trợ né máy chiếu & né mở khi phòng có khách).
  9. **Tắt điều hòa buổi sáng (06:00)** (bỏ qua phòng đang tích Có khách).
  10. **Lịch sáng & thời tiết**: đọc thời tiết sáng (chỉ khi có người ở nhà), nhắc ngày lễ, nhắc lịch cá nhân (loa nếu ở nhà / tin nhắn nếu vắng), dự báo chuyển mưa giãn cách 3 giờ.
  11. **Lịch Robot hút bụi thông minh**: nhắc trước 5p, tự khởi động, báo xong & tự về dock nếu đứng chờ.
  12. **Thông báo thiết bị công suất lớn** (máy bơm, bình nước nóng...) khi bật kèm hạn tự tắt an toàn.
  13. **Sổ Bảo trì định kỳ** & **Tiện ích tự thêm (`custom_utilities`)** ngay trên Web UI (hẹn giờ điều khiển, nhắc lịch, theo dõi cảm biến, sổ bảo trì).
  14. **Gợi ý tận dụng dư điện mặt trời** (09h–15h, tối đa 1 lần/ngày).
  15. **Phát nhắc giọng nói loa thông minh (TTS) + Đọc gương tin Zalo + Giờ ngủ trưa yên tĩnh (`nap_quiet_tts` 12:00–14:00)**: hạn chế loa trong giờ ngủ trưa, vẫn gửi đầy đủ qua Zalo.
- **Trợ lý Chat Quản gia 2 chiều & Lịch sử minh bạch**: hiển thị rõ từng thiết bị/lệnh điều khiển và cột **Nguồn AI (`AI Chính` / `AI Dự phòng` / `Quy tắc` / `Thủ công`)** trên cả bảng Quyết định & Nhật ký Thực thi.
- **Lớp An toàn & Bảo mật đa tầng (`v2.6.2`–`v2.6.3`)**:
  - **Khóa bất biến `IMMUTABLE_SAFETY_INVARIANTS` trong Python**: cấm tuyệt đối `modbus`, `lock`, `automation`, `*inverter*`, `*soc*` (loại `socket` để không chặn oan ổ cắm thông minh), `*camera*` — không thể bị xóa qua file cấu hình hay API.
  - **Kill Switch khẩn cấp bền qua restart**: nút đỏ ngay trên Topbar Web UI & `GET/POST /safety/kill-switch`, đóng băng 100% lệnh điều khiển ở cả `PolicyEngine` lẫn `HARestClient.call_service` (vẫn giữ cảnh báo Zalo/TTS).
  - **Xác thực API Fail-Closed (`proxy_headers=False`)**: chỉ cho phép không cần token từ loopback (`127.0.0.1`, `::1`) và HA Supervisor Ingress (`172.30.32.2`); truy cập trực tiếp từ LAN phải cấu hình `api_secret_token` (`Bearer` token), chưa cấu hình sẽ từ chối ngay (`403 Forbidden`).
  - **Rate Limit tách 4 nhóm độc lập (`ai` / `security` / `user` / `preset_rule`) & giữ suất nguyên tử**: vòng lặp AI không thể tranh suất của đèn răn đe an ninh, lệnh người dùng hay quy tắc tắt điện cài sẵn; Per-Entity Lock chống xung đột lệnh đồng thời.
- **Đa nhà cung cấp AI linh hoạt**: hỗ trợ **AI Proxy Router**, **9Router** (xoay vòng đa model) và **Ollama cục bộ**, cấu hình sống ngay trên Web UI kèm dự phòng tự động khi hết quota.

## Hướng dẫn cài đặt trên Home Assistant
1. Mở Home Assistant → **Settings (Cài đặt)** → **Add-ons** → **Add-on Store**.
2. Bấm dấu **⋮** (góc trên bên phải) → **Repositories (Kho lưu trữ)**.
3. Dán đường dẫn sau rồi bấm **Add (Thêm)**:
   ```text
   https://github.com/nhok3296/ai-house-manager-ha
   ```
4. Tìm **AI House Manager (Quản gia AI)** → bấm **Install (Cài đặt)**.
5. Vào tab **Configuration (Cấu hình)**:
   - Chọn chế độ (`readonly` cho lần đầu, `stage2_basic`, hoặc `full_auto` khi đã sẵn sàng).
   - Chọn `llm_provider` (`ai_proxy_router`, `9router`, hoặc `ollama`) và điền URL / API Key tương ứng (có thể chọn thêm `llm_fallback_provider`).
   - Không cần nhập `ha_token_override` (Add-on tự kết nối HA Core nội bộ bằng `SUPERVISOR_TOKEN`).
   - Mặc định truy cập qua **HA Ingress** (không mở cổng `8765`). Nếu chủ động mở cổng `8765/tcp` trong LAN, bắt buộc điền `api_secret_token`.
6. Bật **Start on boot**, **Watchdog**, **Show in sidebar** → bấm **Start**.
7. Mở mục **Quản gia AI** trên thanh sidebar → vào tab **Thiết lập Nhà**:
   - Bấm **Quét & Tự cấu hình từ HA** (cho nhà mới) hoặc **Nhập cấu hình (.json)** (để nạp cấu hình có sẵn).

## Lưu trữ bền vững & Sao lưu
- Database SQLite lưu tại `/data/house_manager.db` và cấu hình nhà lưu tại `/data/config/` (`house_profile.yaml`, `settings.yaml`, `policies.yaml`) — tự động đi kèm **Home Assistant Backup** và không bị ghi đè khi cập nhật Add-on.
