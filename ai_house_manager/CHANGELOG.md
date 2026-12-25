# Changelog

## 2.0.1 — Giao diện Mobile chuyên dụng & Xử lý timeout gọi dịch vụ HA
- **Giao diện Mobile chuẩn App (HA Companion App Ingress / điện thoại)**:
  - Chuyển thanh điều hướng sang **Bottom Navigation Bar** cố định dưới đáy màn hình (`safe-area-inset-bottom`, `100dvh`), mở rộng vùng nội dung 100% chiều rộng trên màn hình `≤768px`.
  - Topbar gọn 2 hàng cho điện thoại (tiêu đề + chấm trạng thái + đồng hồ; thanh chọn chế độ + nút đồng bộ/Zalo gọn).
  - Chuyển toàn bộ lưới phòng ngủ Có khách, Sổ bảo trì, Form Thiết lập Nhà và thẻ KPI sang bố cục 1 cột thoáng mắt trên điện thoại; bảng Audit vuốt ngang mượt không bị bóp cột.
- **Sửa lỗi `Failed HA call_service` bị trống chi tiết & chống timeout giả**:
  - Tăng timeout riêng cho `call_service` lên `25s` và tự retry 1 lần khi gặp lỗi socket keep-alive (`RemoteProtocolError` / `ConnectError`) qua Supervisor proxy.
  - Luôn ghi rõ tên ngoại lệ (`ReadTimeout`, `HTTPStatusError`, ...) trong log thay vì để trống sau dấu `:`.
  - Khi gặp `ReadTimeout` trên lệnh điều khiển chậm (quạt/IR/Tuya), tự động kiểm tra trạng thái thực tế của thiết bị trước khi kết luận lỗi.

## 2.0.0 — Kiến trúc Đa nhà (Multi-Home)
- **Hỗ trợ mọi ngôi nhà Home Assistant (Multi-Home 100% động)**:
  - Loại bỏ toàn bộ entity ID và tên riêng cứng khỏi mã nguồn; toàn bộ thành viên, phòng ngủ, cửa ngoài/cửa có mái che, điện mặt trời/pin lưu trữ, rèm che nắng, robot hút bụi, lịch nhắc cá nhân, thiết bị công suất lớn, sổ bảo trì, camera AI Vision và loa TTS đều đọc động từ `/data/config/house_profile.yaml` và `/data/config/settings.yaml`.
  - Hỗ trợ 3 vùng khí hậu Việt Nam (`tropical_central`, `temperate_north`, `tropical_south`) cho AI tối ưu điều hòa & quạt.
  - Tự động bỏ qua mượt mà các tiện ích không có thiết bị tương ứng (ví dụ nhà không lắp điện mặt trời, robot hút bụi hay camera sẽ không báo lỗi).
- **Tab "Thiết lập Nhà" ngay trên giao diện Web (HA Ingress)**:
  - Nút **Quét & Tự cấu hình từ HA** (`POST /setup/auto-generate`) giúp nhà mới thiết lập nhanh chỉ trong 1 chạm.
  - Nút **Xuất cấu hình (.json)** & **Nhập cấu hình (.json)** (`GET/POST /setup/config`) có **hot-reload ngay lập tức** không cần khởi động lại Add-on.
  - Form nhanh chỉnh tên nhà, vùng khí hậu, dịch vụ thông báo, thời tiết, loa TTS kèm trình sửa JSON đầy đủ.
- **Lưu bền toàn bộ công tắc tiện ích & trạng thái phòng Có khách** trong SQLite (`/data/house_manager.db`), giữ nguyên sau mỗi lần khởi động lại hoặc cập nhật Add-on.
- **Trọn bộ 14 tiện ích Quản gia 24/7 + 4 AI Manager** với PolicyEngine khóa cứng an toàn và bảng Audit Policy hiển thị chuẩn cột.
