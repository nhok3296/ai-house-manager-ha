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
  10. **Bản tin Dự báo Thời tiết chuyên sâu, Ngày lễ & Lịch sáng**: đọc bản tin thời tiết buổi sáng (nhiệt độ trong ngày, độ ẩm, hướng & cấp gió Beaufort/gió giật, chất lượng không khí AQI/PM2.5, chỉ số UV, mưa và lời khuyên chăm sóc cây cối/phơi đồ/ra ngoài), nhắc ngày lễ, nhắc lịch cá nhân và cảnh báo chuyển mưa giãn cách 3 giờ.
  11. **Lịch Robot hút bụi thông minh**: nhắc trước 5p, tự khởi động, báo xong & tự về dock nếu đứng chờ.
  12. **Thông báo thiết bị công suất lớn** (máy bơm, bình nước nóng...) khi bật kèm hạn tự tắt an toàn.
  13. **Sổ Bảo trì định kỳ** & **Tiện ích tự thêm (`custom_utilities`)** ngay trên Web UI (hẹn giờ điều khiển, nhắc lịch, theo dõi cảm biến, sổ bảo trì).
  14. **Gợi ý tận dụng dư điện mặt trời** (09h–15h, tối đa 1 lần/ngày).
  15. **Phát nhắc giọng nói loa thông minh (TTS) + Đọc gương tin Zalo + Giờ ngủ trưa yên tĩnh (`nap_quiet_tts` 12:00–14:00)**: hạn chế loa trong giờ ngủ trưa, vẫn gửi đầy đủ qua Zalo.
- **Trợ lý Chat Quản gia 2 chiều & Lịch sử minh bạch**: hiển thị rõ từng thiết bị/lệnh điều khiển và cột **Nguồn AI (`AI Chính` / `AI Dự phòng` / `Quy tắc` / `Thủ công`)** trên cả bảng Quyết định & Nhật ký Thực thi.
- **Kiến trúc Quản gia AI Thế hệ mới (`v3.0.0`–`v3.4.0`)**:
  - **Lọc & Xóa bớt Entity tiết kiệm Token AI (`EntityFilter` + `/entities/filter`)**: hỗ trợ 1 chạm **Chỉ giữ entity nhà đang dùng (`profile_only`)**, tự loại domain rác & cảm biến `diagnostic/config`, lọc theo domain/wildcard hoặc xóa trực tiếp từng `entity_id` ngay trên Web UI — chặn luôn sự kiện nhiễu ngay tại cửa `EventEngine` và cắt giảm mạnh token gửi AI.
  - **Nhận thức tất định (`HomeStateModel` + `GET /home-state`)**: đếm chính xác thiết bị theo phạm vi quản lý (loại group/diagnostic), tách biệt thành viên ở nhà với hiện diện cấp phòng (hỗ trợ sẵn ESP32/BLE room tracking), chuẩn hóa năng lượng + trung bình công suất xả + kiểm tra hợp lệ dữ liệu điện trước khi lập kế hoạch (không quét/spam cảnh báo thiết bị offline/unknown/stale).
  - **Bộ nhớ bền vững 5 tầng (`MemoryEngine` + SQLite FTS5 có fallback `LIKE`) & Phân loại tri thức (Epistemic)**:
    1. **Short-term / Working**: ngữ cảnh phiên & tác vụ đa bước (`ConversationTaskTracker` lưu SQLite qua restart).
    2. **Conversation**: lịch sử hội thoại Chat bền vững (`GET/DELETE /ai/chat/history`).
    3. **Episodic (`fact`)**: sự kiện thực tế đã xảy ra (`episodic_memories`).
    4. **Semantic (`mixed_fact_and_inference`)**: tri thức & thói quen (`user_edited_habit` được bảo vệ, không tự nâng quyền dữ liệu legacy `NULL`).
    5. **Procedural (`fact_and_governed_lesson`)**: playbook & bài học đã xác minh (`reusable_lessons`), tách bạch rõ **Fact** (dữ liệu đo/sự kiện), **Inference** (suy luận/xu hướng thời gian & nhân quả), và **Prediction** (dự báo `PredictiveEngine` kèm `insufficient_data` khi thiếu dữ liệu).
  - **Chế độ mặc định `READONLY` & Phân quyền an toàn**:
    - Add-on cài mới mặc định khởi chạy ở chế độ **`readonly`** (`mode: "readonly"` trong `config.yaml` và `config/settings.yaml`, chỉ quan sát — chưa tự điều khiển cho đến khi chủ nhà bật `stage2_basic` hoặc `full_auto`; bản đã cài trước đó vẫn giữ nguyên chế độ cũ).
    - **Cổng & Cửa cuốn (`cover`)**: chỉ tự chạy khi `device_class` là `curtain`/`blind`/`shade`/`awning` hoặc nằm trong `approved_entities.curtains`; mọi `cover` còn lại (cổng, cửa cuốn, hoặc không có `device_class`) đều yêu cầu duyệt (`SENSITIVE_CONFIRM`).
    - **Được tự động thực thi** (qua `PolicyEngine` → `SingleAutonomyGate` → `ActionGateway` kèm xác minh trạng thái): Đèn (`light`), Quạt (`fan`), Rèm (`cover`), Điều hòa trong giới hạn `23–30°C` (`climate`), Hút bụi (`vacuum`), Thông báo/TTS (`notify`, `zalo_bot`, `tts`), và quản lý nhiệm vụ gia đình (`FamilyIntelligenceEngine`).
    - **Miền bị khóa tuyệt đối (`safety_invariants`)**: Cấm vĩnh viễn `modbus`, `lock`, `alarm_control_panel`, `automation`, `number`, `*inverter*`, `*soc*`, `*camera*`, `*frigate*`, `lock.*`; giữ `memory_lifecycle.enabled = false` và `owner_ha_user_ids = []` cho tới khi chủ nhà cấu hình xác thực; không có Device Monitoring.
  - **Suy luận đa bước, Công cụ & Đa mô hình**: `HARestClient.get_history()`, `ToolRegistry` (6 tool chỉ đọc chuẩn schema), `ModelRouter` 3 tầng (`fast`/`reasoning`/`vision` + thống kê token/chi phí), `ReasoningEngine` (ReAct ≤ 3 bước + fallback cục bộ khi LLM offline).
  - **Tự chủ 3 cấp (`Quan sát / OBSERVE` • `Đề xuất / SUGGEST` • `Tự động / AUTO`) & Hàng đợi duyệt (`ApprovalQueue`)**: ma trận đầy đủ `3 chế độ × 4 cấp rủi ro × 4 nguồn lệnh` do code server gắn cứng, TTL hết hạn (30p/60p) và bắt buộc kiểm tra lại `Kill Switch` + `PolicyEngine` trên trạng thái live khi duyệt.
  - **Lập kế hoạch (`PlanningEngine`), Chủ động (`ProactiveEngine`) & Học hỏi (`LearningEngine`)**: kế hoạch tối ưu điện nhiều bước có rollback theo `plan_id`, phát hiện các bất thường sinh hoạt & an toàn điện/an ninh 0-LLM (lỗi inverter, pin xả nhanh, điều hòa phòng trống, điều hòa kém mát, cửa chưa khóa đêm) kèm báo thẳng Zalo khi LLM chết, và học thói quen đa ngày (`≥ 3 lần` qua `≥ 2 ngày` lịch, chống nhớ nhầm từ 1 lần nhất thời).
- **Lớp An toàn & Bảo mật đa tầng (`v2.6.2`–`v3.0.0`)**:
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
   - Mặc định Add-on chạy chế độ **`full_auto`** (có thể chuyển về `readonly` hoặc `stage2_basic` nếu cần).
   - Chọn `llm_provider` (`9router`, `ai_proxy_router`, hoặc `ollama`), điền `ninerouter_base_url` (mặc định `http://homeassistant.local:20128/v1`) và `ninerouter_api_key` (hoặc API Key/URL của provider tương ứng; có thể bật thêm `llm_fallback_provider`).
   - Không cần nhập `ha_token_override` (Add-on tự kết nối HA Core nội bộ bằng `SUPERVISOR_TOKEN`).
   - Mặc định truy cập qua **HA Ingress** (không mở cổng `8765`). Nếu chủ động mở cổng `8765/tcp` trong LAN, bắt buộc điền `api_secret_token` (endpoint `/health` nội bộ trên `127.0.0.1` vẫn hoạt động cho Docker `HEALTHCHECK`, còn các API chẩn đoán/log từ xa vẫn yêu cầu xác thực).
6. Bật **Start on boot**, **Watchdog**, **Show in sidebar** → bấm **Start**.
7. Mở mục **Quản gia AI** trên thanh sidebar → vào tab **Thiết lập Nhà**:
   - Bấm **Quét & Tự cấu hình từ HA** (cho nhà mới) hoặc **Nhập cấu hình (.json)** (để nạp cấu hình có sẵn).

## Lưu trữ bền vững & Sao lưu
- Database SQLite lưu tại `/data/house_manager.db` và cấu hình nhà lưu tại `/data/config/` (`house_profile.yaml`, `settings.yaml`, `policies.yaml`) — tự động đi kèm **Home Assistant Backup** và không bị ghi đè khi cập nhật Add-on.

## Giao tiếp hai chiều & Giọng nói (v4.3+)
- **Duyệt trên điện thoại (`mobile_app_notification_action`)**: Thông báo đề xuất chờ duyệt gửi kèm nút **Duyệt / Từ chối** có ID và mã băm SHA-256. Chỉ chấp nhận hành động từ `context.user_id` nằm trong `owner_ha_user_ids`.
- **Nhắn Zalo hai chiều (`zalo_bot_message` / `zalo_bot_message_received`)**:
  - Khai báo `zalo_allowed_chat_ids` trong cấu hình Add-on để cho phép chat với quản gia (để trống = từ chối tất cả).
  - Khai báo `zalo_owner_chat_ids` để cho phép duyệt/từ chối đề xuất qua tin nhắn Zalo (`duyệt apr_...`, `từ chối apr_...`).
- **Ra lệnh bằng giọng nói qua Assist**:
  - File automation mẫu đặt tại [`ai_house_manager/docs/assist_voice_automation.yaml`](ai_house_manager/docs/assist_voice_automation.yaml) (dùng sentence trigger `quản gia {yeu_cau}` → `ai_house_manager_command` → chờ `ai_house_manager_reply` theo `request_id`).
  - Lệnh giọng nói được xử lý ở chế độ ẩn danh (`chat_ai_extracted`), không có quyền tự duyệt; mọi hành động nhạy cảm đều vào hàng đợi duyệt.
  - **Lưu ý pipeline tiếng Việt**: Chưa kiểm chứng thực tế trên pipeline STT/TTS tiếng Việt thật (như Whisper / Google Cloud / FPT / Viettel STT + TTS) trong môi trường dev; cần kiểm tra trực tiếp trên Home Assistant Assist của gia đình sau khi cài automation mẫu.
