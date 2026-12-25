# AI House Manager — Home Assistant Add-on (Quản gia AI 24/7 Đa nhà)

Repository Add-on chính thức cho **Home Assistant OS / Supervised**, giúp chạy **Quản gia AI 24/7** ngay trên máy Home Assistant (hỗ trợ **Đa nhà / Multi-Home**, tích hợp sẵn **HA Ingress** trên thanh sidebar & app điện thoại).

## Tính năng nổi bật
- **Kiến trúc Đa nhà (Multi-Home 100% động)**:
  - Tab **Thiết lập Nhà** ngay trên giao diện web: **1 chạm "Quét & Tự cấu hình từ HA"** cho bất kỳ ngôi nhà mới nào, hoặc **Xuất / Nhập file `.json`** với cơ chế **hot-reload** áp dụng ngay không cần khởi động lại.
  - Hỗ trợ 3 vùng khí hậu (`Miền Trung`, `Miền Bắc`, `Miền Nam`) để AI tối ưu nhiệt độ điều hòa & tốc độ quạt phù hợp thời tiết.
  - Tự động bỏ qua mượt mà các tính năng không có phần cứng tương ứng (không bắt buộc phải có điện mặt trời, robot hút bụi hay camera).
- **14 tiện ích Quản gia tự động 24/7** (bật/tắt độc lập, lưu bền trong SQLite):
  1. **Nhắc tủ lạnh (>2 phút) & cửa ngoài khi mưa / 22:30**: phân 3 cấp độ mưa (`nhẹ` / `vừa` / `to & gió mạnh`), tách riêng danh sách cửa có mái che (chỉ nhắc khi mưa to/gió mạnh), lọc nhiễu 150s, nhắc 1 lần/đợt mưa qua tin nhắn + loa TTS.
  2. **Tổng kết sản lượng điện mặt trời & pin đầu tối (17:15)** (nếu nhà có hệ thống PV/pin lưu trữ).
  3. **Bản tin Quản gia buổi tối (21:30)**: pin lưu trữ, khóa cửa chính, các cửa ngoài, thiết bị đang bật, thành viên ở nhà & phòng đang có khách.
  4. **Cảnh báo pin lưu trữ**: pin đầy `100%` (chống lặp), pin yếu `≤20%`, pin sắp cạn `≤15%` (+ loa), không đủ dùng tối `<60%` lúc 17h → nhắc 19h & cảnh báo tụt nhanh `<45%`.
  5. **Kiểm tra từng phòng vắng chủ (>15 phút tự tắt điện)** + **Checkbox "Có khách" riêng cho từng phòng ngủ** (lưu bền SQLite, bảo vệ phòng có khách khỏi tự tắt theo phòng, chế độ đi vắng và tắt điều hòa sáng).
  6. **Chế độ Cả nhà đi vắng (sau 15 phút)**: tự tắt thiết bị trong nhà quên tắt (tôn trọng phòng Có khách & giữ nguyên đèn an ninh ngoại thất).
  7. **Rèm che nắng trong nhà theo khung giờ** (`08:00 / 12:00 / 16:00 / 18:00`, hỗ trợ né máy chiếu & né mở khi phòng có khách).
  8. **Tắt điều hòa buổi sáng (06:00)** (bỏ qua phòng đang tích Có khách).
  9. **Lịch sáng & thời tiết**: đọc thời tiết sáng (chỉ khi có người ở nhà), nhắc ngày lễ, nhắc lịch cá nhân (loa nếu ở nhà / tin nhắn nếu vắng), dự báo chuyển mưa giãn cách 3 giờ.
  10. **Lịch Robot hút bụi thông minh**: nhắc trước 5p, tự khởi động, báo xong & tự về dock nếu đứng chờ.
  11. **Thông báo thiết bị công suất lớn** (máy bơm, bình nước nóng...) khi bật kèm hạn tự tắt an toàn.
  12. **Sổ Bảo trì định kỳ** (lõi lọc nước, bảo dưỡng/cân bằng pin xe điện...) đọc trực tiếp từ `input_button.*` / `input_datetime.*` kèm nút bấm ghi nhận ngay trên giao diện.
  13. **Gợi ý tận dụng dư điện mặt trời** (09h–15h, tối đa 1 lần/ngày).
  14. **Phát nhắc giọng nói loa thông minh (TTS)** theo khung giờ hoạt động, tự kiểm tra có người ở nhà.
- **4 AI Manager chuyên biệt** (Home / Energy / Security Vision / Environment) với **PolicyEngine & ActionGateway** khóa cứng an toàn (cấm tuyệt đối Modbus, khóa cửa, tự động an toàn) và tôn trọng chỉnh tay điều hòa/quạt của người dùng.
- **Xoay vòng đa model trên 9Router** (chạy chung ngay trên Home Assistant) kèm tùy chọn tự chuyển dự phòng khi hết quota.

## Hướng dẫn cài đặt trên Home Assistant
1. Mở Home Assistant → **Settings (Cài đặt)** → **Add-ons** → **Add-on Store**.
2. Bấm dấu **⋮** (góc trên bên phải) → **Repositories (Kho lưu trữ)**.
3. Dán đường dẫn sau rồi bấm **Add (Thêm)**:
   ```text
   https://github.com/nhok3296/ai-house-manager-ha
   ```
4. Tìm **AI House Manager (Quản gia AI)** → bấm **Install (Cài đặt)**.
5. Vào tab **Configuration (Cấu hình)**:
   - Chọn chế độ (`readonly` cho lần đầu hoặc `full_auto` khi đã sẵn sàng).
   - Điền `ninerouter_base_url` (ví dụ `http://<IP-HA>:20128/v1`) và `ninerouter_api_key`.
   - Không cần nhập `ha_token_override` (Add-on tự kết nối HA Core nội bộ bằng `SUPERVISOR_TOKEN`).
6. Bật **Start on boot**, **Watchdog**, **Show in sidebar** → bấm **Start**.
7. Mở mục **Quản gia AI** trên thanh sidebar → vào tab **Thiết lập Nhà**:
   - Bấm **Quét & Tự cấu hình từ HA** (cho nhà mới) hoặc **Nhập cấu hình (.json)** (để nạp cấu hình có sẵn).

## Lưu trữ bền vững & Sao lưu
- Database SQLite lưu tại `/data/house_manager.db` và cấu hình nhà lưu tại `/data/config/` (`house_profile.yaml`, `settings.yaml`, `policies.yaml`) — tự động đi kèm **Home Assistant Backup** và không bị ghi đè khi cập nhật Add-on.
