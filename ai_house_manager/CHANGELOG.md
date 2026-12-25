# Changelog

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
