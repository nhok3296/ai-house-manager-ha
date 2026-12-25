# Changelog

## 2.0.2 — Sửa toàn bộ lỗi vận hành Add-on, Camera Vision, Rèm, Vắng nhà & Đa nhà
- **Lưu bền chế độ (`mode`), model AI và công tắc Zalo qua restart Add-on**:
  - Lưu runtime overrides vào SQLite (`/data/house_manager.db`) kèm kiểm tra baseline của `options.json` (đổi trên Web giữ nguyên sau restart, còn khi bạn đổi trực tiếp trong trang Cấu hình Add-on thì cấu hình mới tự động được ưu tiên).
  - Sửa lỗi bấm **Lưu & Áp dụng** model AI trên Web tự động ép bật fallback sang `ollama` ngay cả khi Add-on đang tắt fallback (`none`).
  - Bổ sung tùy chọn `ollama_vision_model` trong `config.yaml` / `entrypoint.py` và hỗ trợ AI Vision fallback cho mọi provider (`9router` / `openai` / `ollama`), lấy địa điểm nhà động thay vì ghi cứng Đà Nẵng.
- **Sửa lỗi Camera Vision & An ninh**:
  - Hiển thị đúng tên tiếng Việt cấu hình trong `camera_map.*.label` khi gửi cảnh báo Zalo thay vì hiện key kỹ thuật (`truoc_cong`).
  - Kiểm tra điều kiện bỏ qua vỉa hè ban ngày (`daytime_quiet`) **trước** khi chụp ảnh `camera.snapshot`, tránh ghi đĩa và giữ lock không cần thiết.
- **Sửa lỗi Rèm, Vắng nhà, Lịch lễ & Hot-reload**:
  - `ActionGateway` chấp nhận trạng thái chuyển tiếp `opening` / `closing` cho rèm motor, tránh báo giả chưa xác nhận trạng thái.
  - Chế độ **Vắng nhà** và **Vắng từng phòng** tự động chia lô tắt toàn bộ thiết bị (không bị bỏ sót sau thiết bị thứ 5) và bỏ qua `climate.turn_off` khi đang ở chế độ `stage2_basic`.
  - `_check_smart_curtain` đọc đúng giờ mặc định từ `settings.yaml` và xử lý đủ tất cả rèm cùng khung giờ.
  - Sửa lệch múi giờ UTC và lỗi báo nhầm sự kiện hôm nay thành "ngày mai" ở lịch ngày lễ.
  - Sửa `reload_house_config()` không ghi đè ngược công tắc tiện ích vừa nhập từ JSON/YAML và hot-reload đủ pool model 9Router, cấu hình thông báo và `battery_soc` cho `EventEngine` / `PolicyEngine`.
  - Chống lỗi `ValueError` khi cảm biến quạt/điều hòa trả giá trị không phải số (tránh ngắt WebSocket HA).
- **Sửa lỗi Dashboard & Auto-Discovery Đa nhà**:
  - Sửa hiển thị `today_pv` / `today_load` kiểm tra đúng đơn vị `kWh` vs `Wh` (không chia cứng cho 1000).
  - Sửa `Quét & Tự cấu hình từ HA` loại trừ pin điện thoại / cảm biến cửa khỏi `battery_soc` năng lượng mặt trời.
  - Ẩn nút bấm bảo trì đối với `input_datetime.*` (`can_press: false`), tự hiển thị `person.*` khi chưa khai báo `members`, và nhận diện cảm biến cửa đa ngôn ngữ (`door`/`window`/`contact`/`cua_`).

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
