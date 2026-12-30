# Changelog

## 4.2.7 — Hiển thị đầy đủ giá trị ở badge Behavioral Evidence
- **UI (`index.html`)**: Bổ sung fallback `it.value` (kèm `it.period`) trong `itemBadge()` để mục **3. Behavioral evidence — chưa xác nhận** hiển thị rõ trạng thái và khung giờ thay vì bị trống giá trị.

## 4.2.6 — Ghi nhận hành vi Template Fan khi bấm công tắc vật lý qua Automation đồng bộ
- **Behavioral Ingest (`supervisor.py`)**: Theo dõi chuỗi `context.id -> parent_id` ngắn hạn (15 giây) bắt nguồn từ thao tác tay/vật lý (`user_manual_confirmed`, `parent_id=None`) để ghi nhận đúng trạng thái/tốc độ của `template fan` (`fan.*`) được đồng bộ qua automation, trong khi vẫn chặn các automation hẹn giờ/cảm biến không có nguồn gốc tay.

## 4.2.5 — Gỡ bỏ Biểu đồ Công suất Thời gian thực khỏi Dashboard
- **UI (`index.html`)**: Gỡ card `Biểu đồ Công suất Thời gian thực` (và logic vẽ SVG `renderChart()`) cho giao diện gọn hơn, mở rộng card `Phân tích nhanh theo Bộ phận` toàn chiều ngang.

## 4.2.4 — Fix lưu bền Owner Verification & triệt để lỗi `connection_already_has_foreign_transaction`
- **Owner Verification (`index.html`)**: Gửi `persist: true` khi bấm **Xác minh** hoặc **Gỡ quyền** để lưu vĩnh viễn `owner_ha_user_ids` vào `/data/config/settings.yaml` qua restart.
- **SQLite Transaction (`approval_queue.py`, `cognitive_storage.py`)**: Sửa lỗi `recover_interrupted()`, `expire_stale()` và `mark_stale_lessons()` chỉ gọi `commit()` khi `count > 0`, vốn là nguyên nhân để lại transaction ngầm ngay lúc khởi động (`10:16:00`) khiến `MemoryLifecycleManager` báo `connection_already_has_foreign_transaction` sau 1 phút.

## 4.2.3 — Fix lỗi `connection_already_has_foreign_transaction` ở Vòng đời Trí nhớ
- **SQLite Transaction (`memory_engine.py`, `cognitive_storage.py`)**:
  - Sửa lỗi `prune_old_records()` và `finalize_execution_attempt()` chỉ gọi `commit()` khi `deleted > 0` / `updated`, khiến SQLite giữ transaction ngầm (`in_transaction = True`) và làm `MemoryLifecycleManager.tick()` báo `connection_already_has_foreign_transaction` ở bước `rollup` và `seal_scan`.
  - Chuẩn hóa `Path(self._db_path)` trong `enforce_cognitive_retention()` để tránh lỗi `AttributeError` khi `_db_path` là `str`.

## 4.2.2 — Fix Race Condition Nút Bật Trí Nhớ & Ingress Admin Auth
- **UI (`index.html`)**: Đồng bộ hiển thị `#btn-ml-toggle` ngay trong `_mgApplyCapabilitiesUI()` để tránh race condition khi `loadMemoryLifecycleStatus()` chạy xong trước `loadGovernanceCapabilities()`.
- **Auth (`cognitive_routes.py`)**: Nhận quyền `owner` cho HA Supervisor Ingress (`172.30.32.2` + `X-Ingress-Path`) bất kể `/data/config/settings.yaml` cũ có `trust_ingress_user_header` hay không và có kèm `X-Remote-User-Id` hay không.

## 4.2.1 — Nhận quyền Admin qua HA Supervisor Ingress (`X-Ingress-Path`)
- **HA Supervisor Ingress Admin (`cognitive_routes.py`)**:
  - Hỗ trợ nhận diện phiên HA Admin khi truy cập qua HA Supervisor Ingress (`172.30.32.2` kèm header `X-Ingress-Path`) ngay cả khi Supervisor không gửi kèm `X-Remote-User-Id` và `/data/config/settings.yaml` chưa có `trust_ingress_user_header`.

## 4.2.0 — Memory Lifecycle Toggle UI/API & HA Ingress Admin Bootstrap
- **Nút Bật/Tắt Vòng đời Trí nhớ (`index.html`, `routes.py`)**:
  - Thêm API `POST /memory/lifecycle/toggle` (chỉ `Human Admin`) và nút **Bật trí nhớ / Tắt trí nhớ** ngay trên giao diện Giám sát Vòng đời Trí nhớ, lưu bền vững `memory_lifecycle.enabled` vào `settings.yaml`.
- **Tự nhận HA Admin qua Ingress làm Chủ nhà khởi tạo (`cognitive_routes.py`, `settings.yaml`)**:
  - Bật `provenance.trust_ingress_user_header: true`, hỗ trợ cả `X-Hass-User-ID` và `X-Remote-User-Id` từ HA Supervisor Ingress.
  - Khi `owner_ha_user_ids` còn trống, tài khoản HA Admin truy cập qua Ingress được cấp quyền `owner` để sử dụng nút **Xác minh** và **Bật trí nhớ** ngay từ đầu.
- **UI Phân trang (`index.html`)**:
  - Hiển thị phân trang client-side cho các bảng Quyết định, Lệnh điều khiển, và Nhật ký (10 dòng/trang).

## 4.1.0 — LLM Quota/503/Cooldown/Failover & Emergency Kill Switch Fail-Safe
- **LLM Quota, Cooldown, Failover & Degraded State (`ai_brain.py`, `supervisor.py`)**:
  - Phân tích cả response body của `HTTP 503` để nhận diện lỗi quota bị upstream bọc trong 503 (tách biệt với 503 upstream tạm thời), `402`/`429` quota cooldown, và dừng xoay vòng model ngay khi gặp `401`/`403` auth error.
  - Bổ sung cooldown theo từng provider (`_provider_cooldowns`), ngăn retry liên tục provider hết quota/lỗi, phục hồi tự động sau cooldown, và phân tách rõ trạng thái `READY` / `DEGRADED` / `UNAVAILABLE` (`ai_llm_state`).
  - Tự động hóa không phụ thuộc LLM (`ProactiveEngine`, an toàn điện/an ninh) tiếp tục hoạt động bình thường khi LLM ở trạng thái `DEGRADED`/`UNAVAILABLE`.
- **Emergency Kill Switch Persistence & Fail-Safe (`supervisor.py`, `policy_engine.py`)**:
  - Khôi phục trạng thái Kill Switch từ SQLite (`runtime_overrides`) kèm theo dõi `verified` và `source` (`sqlite_persisted`, `default_fresh_db`, `fail_closed_*`).
  - Kích hoạt cơ chế **fail-closed** (tự động đóng băng điều khiển thiết bị) nếu đọc persistence lỗi, dữ liệu hỏng, hoặc không xác minh được trạng thái sau restart.

## 4.0.0 — Cognitive Architecture (Phase 2–6), Full Auto Production & Structured JSONL Logging
- **Chế độ vận hành mặc định `full_auto`** (`config.yaml`, `config/settings.yaml`, `entrypoint.py`, `config.py`): Tự động thực thi các hành động gia đình an toàn trong allowlist qua `PolicyEngine` → `SingleAutonomyGate` → `ActionGateway` với xác minh trạng thái sau thực thi; giữ nguyên khóa cứng miền nguy hiểm (`modbus`, `lock`, `automation`, `number`, inverter/SOC/camera/Frigate) và Kill Switch.
- **6-Layer Epistemic Memory & Self-Evaluation**: Phân tách rõ `fact` / `inference` / `prediction` (`GET /memory/6-layers`), bảo vệ `user_edited_habit` & `confirmed` lessons, không nâng quyền legacy `NULL`, và `SelfEvaluator` 0-LLM phân biệt `success`, `unverified`, `blocked_safe`, `failed`, `interrupted_unknown`.
- **Predictive, Planning & Proactive Intelligence**: 8 loại dự báo kèm `insufficient_data` & calibration lưu bền vững; kế hoạch đa tầm `short_term`/`medium_term`/`long_term` có `owner_id` và `recalculate_plan()`; `ProactiveEngine` chống trùng lặp & ức chế đề xuất bị từ chối.
- **Family Intelligence & Multi-Step Conversation**: Cô lập quyền `shared_family` vs `personal` theo `AuthPrincipal`, hỗ trợ giao việc, nhắc hẹn, lặp lại (`daily`/`weekly`/`monthly`), lịch sử hoàn thành, và `ConversationTaskTracker` lưu SQLite phục hồi sau restart.
- **Self-Observability & Structured JSONL Audit Logging**: Dashboard `Self-Observability` số liệu thật (`GET /observability/metrics`), `StructuredAuditLogger` ghi JSONL xoay vòng (`house_manager_events.jsonl` + fallback), `X-Correlation-ID`, tra cứu `GET /logs/correlation/{correlation_id}` & `GET /diagnostics/bundle`, `HEALTHCHECK` Add-on `/health`.

## 3.5.0 — Nâng cấp Bản tin Dự báo Thời tiết chuyên sâu (Chất lượng không khí AQI/PM2.5, Gió cấp Beaufort, UV & Khuyến nghị cây cối)
- **Bản tin Dự báo Thời tiết sáng đầy đủ như phát thanh viên khí tượng** (`ButlerUtilitiesEngine.build_morning_weather_briefing()`):
  - **Nhiệt độ & Thời tiết**: nhiệt độ hiện tại, biên độ thấp/cao trong ngày (hỗ trợ cả NCHMF `today_temperature`/`tonight_temperature` lẫn chuẩn HA `forecast`), độ ẩm, trạng thái tiếng Việt tự dịch đầy đủ mọi mã thời tiết chuẩn HA, khả năng mưa và lượng mưa thực tế.
  - **Thông tin Gió chuyên sâu**: tự quy đổi `m/s` / `mph` / `kn` sang `km/h`, xác định 8 hướng gió tiếng Việt từ góc `wind_bearing` (`Bắc`, `Đông Bắc`, `Đông Nam`...), phân **cấp gió Beaufort (cấp 0–9)**, báo **gió giật (`wind_gust_speed`)** và hỗ trợ cả `wind_text` từ NCHMF.
  - **Chất lượng không khí (AQI & bụi mịn PM2.5) + Chỉ số UV**: đọc từ cảm biến cấu hình (`aqi_sensor`, `pm25_sensor`, `uv_sensor`, `wind_speed_sensor`, `wind_gust_sensor` trong `house.weather_and_rain`, tự động được bảo vệ bởi `EntityFilter`) hoặc **tự động phát hiện** cảm biến AQI/PM2.5 ngoài trời có sẵn trong Home Assistant; phân mức chuẩn (`Tốt` / `Trung bình` / `Kém` / `Xấu` / `Rất xấu` / `Nguy hại`).
  - **Khuyến nghị thực tế cho cây cối, đồ phơi & đi lại**: tự sinh lời khuyên sát điều kiện thực tế (gió mạnh cấp 5–6+ nhắc chằng chống/kê gọn chậu cây ban công sân thượng, mưa to nhắc kiểm tra thoát nước & che cây sợ úng, nắng nóng/UV cao nhắc tưới sáng sớm & che nắng, hanh khô nhắc tưới giữ ẩm, AQI kém/xấu nhắc đeo khẩu trang & bật máy lọc không khí).
- **Web UI, API & AI Context**:
  - Bổ sung API `POST /utilities/weather-briefing/send` (`send_zalo`, `speak_tts`), nút **Xem dự báo thời tiết** & **Đọc thời tiết** ngay trên tab **Tiện ích Quản gia**, cùng các ô chọn cảm biến AQI / PM2.5 / UV / Gió trong tab **Thiết lập Nhà** (tự nhận diện khi bấm Quét tự cấu hình).
  - Nới trần độ dài TTS thông minh trong `ButlerVoiceEngine` để AI biến tấu bản tin thời tiết đầy đủ mượt mà không bị cắt bỏ, và bổ sung dữ liệu gió + AQI + UV vào ngữ cảnh `ContextEngine` cho trợ lý Chat AI.

## 3.4.0 — Chức năng Lọc & Xóa bớt Entity không cần thiết (Tiết kiệm Token AI & giảm nhiễu WebSocket)
- **Bộ lọc Entity đa lớp (`house_manager/engines/entity_filter.py`) gắn trực tiếp vào `ContextEngine` & `EventEngine`**:
  - **Chế độ 1 chạm "Chỉ giữ entity nhà đang dùng" (`profile_only`)**: tự động quét và chỉ giữ lại đúng các `entity_id` đang phục vụ phòng, điều hòa, quạt, đèn, rèm, cửa, năng lượng, thời tiết, camera AI Vision, loa TTS và tiện ích tự thêm — cắt giảm trực tiếp từ ~1.000+ entity xuống vài chục entity thật sự cần thiết để tiết kiệm tối đa token AI.
  - **Chế độ "Bỏ tự động domain rác & chẩn đoán" (`smart_clean`)**: tự động loại `update`, `button`, `number`, `select`, `scene`, `script`, `device_tracker`, `remote`, `event`, `zone`, `sun`... cùng các cảm biến `entity_category: diagnostic/config` trong khi tự động bảo vệ các entity đang dùng trong cấu hình.
  - **Xóa/khôi phục trực tiếp từng `entity_id`, từng nhóm `domain`, hoặc theo mẫu wildcard** (vd: `*_linkquality`, `*_rssi`, `*_update*`, `*classification*`).
  - **Cắt nhiễu ngay tại cửa `EventEngine`**: mọi sự kiện WebSocket `state_changed` từ entity đã loại trừ bị bỏ qua ngay lập tức (`stats.filtered_out`), không làm bẩn cache ngữ cảnh và không đánh thức LLM ngoài ý muốn.
  - **Bảo toàn đầy đủ tính năng Khám phá (`/setup/discover`) & Phục hồi tức thì**: giữ danh mục thô gọn nhẹ trong RAM (không bao giờ gửi lên LLM), lưu bền cấu hình `entity_filter` vào `settings.yaml` + SQLite và tự đồng bộ lại khi thêm tiện ích tự thêm mới.
- **API & Giao diện Web UI trực quan**:
  - Bổ sung `GET /entities/filter`, `POST /entities/filter`, `POST /entities/filter/bulk` và thống kê `total_ha_entity_count` / `entity_filter_stats` trong `/health`.
  - Bổ sung thẻ **Lọc & Xóa bớt Entity không cần thiết (Tiết kiệm Token AI)** trong tab **Thiết lập Nhà** (tìm kiếm, lọc domain/trạng thái, 3 nút cấu hình nhanh 1 chạm kèm xem trước số lượng giảm, xóa/khôi phục hàng loạt và từng dòng) cùng nút tắt **Lọc bớt / `-X%`** ngay trên thẻ KPI `entities` ở trang Tổng quan.

## 3.3.0 — Gỡ bỏ hoàn toàn chức năng Giám sát Trạng thái Thiết bị (Device Status Monitoring)
- **Xóa triệt để toàn bộ hệ thống Giám sát Trạng thái Thiết bị / Entity** (kể cả phần theo dõi offline/stale có sẵn từ `v3.0.0` lẫn toàn bộ cơ chế giám sát/sự cố/Zigbee-only của `v3.1.0`–`v3.2.0`):
  - **Xóa các module chuyên trách**: `incident_manager.py`, `notification_gateway.py` cùng toàn bộ test giám sát cũ.
  - **`HomeStateModel` & `ContextEngine`**: loại bỏ hoàn toàn `device_health`, `offline_entities`, `unknown_entities`, `stale_entities`, `zigbee_offline_entities`, `_offline_first_seen`, `_ever_valid_entities`, `_entity_metadata`, `_live_last_reported`, `_telemetry_check`, `select_telemetry_entities_for_template()`, `record_telemetry_refresh()`, `clear_live_last_reported()`. Giữ nguyên 100% nhận thức nhà (đếm thiết bị chính xác, hiện diện cấp phòng, trạng thái thiết bị cho Chat/AI, năng lượng, lịch sử SOC/công suất pin và kiểm tra độ mới cục bộ trước khi tối ưu tải mà không phát cảnh báo thiết bị).
  - **`Supervisor` & `HARestClient`**: xóa hoàn toàn `_refresh_monitoring_metadata()`, `refresh_telemetry_last_reported()`, `get_monitoring_overview()`, vòng polling `telemetry_lr_interval` trong `_watchdog_loop()`, `fetch_last_reported()`, `fetch_entity_monitoring_metadata()`.
  - **`ProactiveEngine`, `EventEngine`, `ToolRegistry`, `ReasoningEngine`, `AIBrain` & `ZaloNotifier`**: xóa `proactive_critical_offline`, `proactive_telemetry_stale`, `get_device_health` tool, nhánh `is_critical_infra` cho `unavailable`, và giữ rào chắn vĩnh viễn ngăn không cho bất kỳ luồng AI/Proactive nào gửi cảnh báo Zalo vì `unknown`/`unavailable`/`offline`/`stale`.
  - **API, Web UI, Cấu hình & SQLite**: xóa toàn bộ 7 endpoint `/monitoring/*`, xóa toàn bộ bảng/tùy chọn giám sát khỏi Web UI (`monitoring_mode`, `zigbee_only`), xóa khối `monitoring:` khỏi `settings.yaml`, và tự động `DROP TABLE IF EXISTS monitoring_incidents; DROP TABLE IF EXISTS monitoring_notification_log; DELETE FROM house_profile WHERE key = 'monitoring_config';` khi khởi động `MemoryEngine`.
- **Bảo toàn 100% toàn bộ năng lực Quản gia AI, An ninh & An toàn Điện**:
  - Frigate Security Events, AI Vision camera, cảnh báo xâm nhập, đèn răn đe, khóa cửa ban đêm.
  - Cảnh báo lỗi inverter (`proactive_inverter_fault`), mất điện lưới/cắt tải off-grid, pin xả nhanh (`proactive_battery_rapid_drain`), tải cao (`proactive_high_load`), pin yếu/đầy.
  - Toàn bộ Chat & Voice, Bộ nhớ 5 tầng (`MemoryEngine`), `ReasoningEngine`, `PlanningEngine`, `LearningEngine`, `ToolRegistry` (6 công cụ đọc/chẩn đoán), `ModelRouter`, `ApprovalQueue`, `ActionGateway` (gồm báo kết quả thực thi Zalo), và `ButlerUtilitiesEngine` (tủ lạnh, mưa, rèm, robot, phòng trống, giờ ngủ trưa).

## 3.2.0 — Dọn sạch giao diện Giám sát & Chuyển sang Tắt mặc định / Chỉ Zigbee
- **Gỡ bỏ hoàn toàn 5 bảng "Giám sát Thiết bị & Sự cố Đang mở"** cồng kềnh khỏi tab **Lịch sử** (không còn 50 dòng Info/Excluded/Rules làm rối mắt, và ngừng gọi `/monitoring/overview` mỗi 5 giây trong `pollAll()` giúp giao diện mượt và nhẹ hơn).
- **Mặc định TẮT giám sát thiết bị (`monitoring_mode: "off"`, tự động migrate schema v3 & đóng âm thầm toàn bộ sự cố cũ)**:
  - Không còn quét/báo lỗi các cảm biến phụ, nút bấm, Android TV (`media_player`, `remote`), `unknown`, `stale`...
  - Các tiện ích thông minh sinh hoạt (tủ lạnh, mưa, khóa cửa đêm, điều hòa phòng trống, pin xả nhanh, AI Vision camera, rèm, robot, chat AI) vẫn hoạt động đầy đủ 100%.
- **Thêm 1 tùy chọn duy nhất, gọn nhẹ trong tab Cài đặt**: **Tắt hẳn (Mặc định)** hoặc **Chỉ kiểm tra tính khả dụng Zigbee (`zigbee_only`)** — khi bật chỉ kiểm tra đúng thiết bị Zigbee ngoại tuyến (theo cột *Tính khả dụng* `*_availability` hoặc thiết bị ZHA/Z2M thật sự ngoại tuyến, gộp theo từng thiết bị vật lý, bỏ qua hoàn toàn Android TV, nút bấm, cảm biến phụ & `unknown`).

## 3.1.2 — Hotfix Web UI (Sửa lỗi ReferenceError `escHtml` làm thanh trạng thái kẹt "Đang kết nối lại...")
- **Sửa triệt để lỗi runtime JavaScript `ReferenceError: escHtml is not defined`** trong `gui/web/index.html` ở `renderMonitoringOverview()`, `renderExcludedEntities()` và `renderPendingApprovals()` (thay bằng hàm `esc()` chuẩn của trang và giữ alias `escHtml = esc`).
- **Cô lập lỗi hiển thị từng bảng phụ trong `pollAll()`** (`renderUtilities`, `renderPendingApprovals`, `renderMonitoringOverview`) để lỗi ở bảng phụ không bao giờ làm kẹt trạng thái kết nối của toàn dashboard.
- Đồng bộ chuẩn CSS badge (`badge-red`, `badge-amber`, `badge-green`) cho khu vực giám sát và bổ sung bài kiểm thử chạy thật `pollAll()` bằng Node.js trên payload thật từ FastAPI để ngăn tái diễn vĩnh viễn.

## 3.1.1 — Hotfix P0 (NotificationGateway duy nhất, Khóa Atomic, Loại trừ Mặc định quản trị trên UI & Build Provenance)
- **Single `NotificationGateway` duy nhất cho toàn bộ cảnh báo monitoring** (`house_manager/engines/notification_gateway.py`):
  - Xóa hoàn toàn đường fallback bypass Zalo khỏi `ProactiveEngine`; khóa chặn tầng cuối ngay trong `ZaloNotifier.send()` (từ chối mọi scenario monitoring nếu không đi qua `IncidentManager -> NotificationGateway`).
  - Khóa chặn bổ sung ngăn LLM managers phát bypass thông báo về `unknown`/`unavailable`/`stale` trực tiếp sang Zalo.
  - Rào chắn phòng vệ tầng cuối chặn `unknown`, `never_had_data`, `diagnostic`, `config`, `disabled`, `nonexistent`, `informational` và `load_dependent`/`event_driven` stale không bao giờ lọt ra Zalo.
  - Ghi log cấu trúc đầy đủ (`entity_id`, `incident_id`, `classification`, `severity`, `sensor_profile`, `source_module`, `reason`, `version`, `commit_sha`) và lưu bảng SQLite `monitoring_notification_log`.
- **Siết chặt phân loại & Quy tắc loại trừ mặc định quản trị được trên UI** (0 hardcode entity nhà cụ thể):
  - Xóa lỗi so khớp chuỗi rộng `camera_server` từng đẩy Frigate `Person Last Camera` và `Object Classification` thành `critical`.
  - Siết `domain_severity` mặc định (`config_schema_version: 2`, tự động migrate cho nhà nâng cấp từ `v3.0`/`v3.1.0`): chỉ camera an ninh, khóa/báo động, cửa an ninh, inverter/pin cốt lõi là `critical`; sensor thiết yếu của automation là `warning`; toàn bộ sensor phụ không trọng yếu mặc định `informational` (chỉ dashboard, 0 Zalo).
  - Thêm bộ `excluded_patterns` mặc định (glob theo `entity_id`/`friendly_name`, quản trị trực tiếp trên Web UI & `/monitoring/exclusions`): tự động loại khỏi Zalo các nhóm `*last_camera*`, `*object_classification*`, `*_battery*`, `*_voltage*` ngoài inverter, `*_power`/`*_current` phụ thuộc tải.
- **Chống spam tuyệt đối & Truy xuất phiên bản chạy thực tế**:
  - Thêm khóa nguyên tử `asyncio.Lock` ở cả `ProactiveEngine.scan_and_act()` và `IncidentManager.reconcile()`, chỉ mục `UNIQUE` SQLite trên `fingerprint WHERE status = 'open'`, kế thừa fingerprint khi metadata nạp xong, và kiểm tra cooldown bền vững 6 giờ chống dao động (anti-flap).
  - Bổ sung `house_manager/version.py` (`version`, `commit_sha`, `pid`, `db_path`) hiển thị tại startup log, `/health`, `/gui/meta`, `/monitoring/overview` và giao diện Web UI.

## 3.1.0 — Refactor Monitoring & Alert Management (Chống spam `unknown` & `stale`, Vòng đời Sự cố bền SQLite, Gộp theo Integration & Phục hồi)
- **Phân loại trạng thái thiết bị chính xác (`HomeStateModel`) — triệt tiêu gốc rễ spam `unknown` & `stale`**:
  - Tách biệt rõ ràng: `healthy`, `unknown`, `never_had_data`, `unavailable`, `integration_disconnected`, `stale_telemetry`, `disabled`, `nonexistent`.
  - **Không còn coi `unknown` là mất kết nối**: cảm biến `unknown` hoặc `never_had_data` trên integration còn khỏe được phân loại **Informational** (chỉ ghi nhận giao diện, tuyệt đối không bắn cảnh báo Zalo).
  - Loại trừ tự động entity bị `disabled`, `diagnostic`/`config`, domain `stateless` kèm danh sách lý do minh bạch.
- **Phân loại hồ sơ Telemetry theo đặc thù cảm biến (bỏ ngưỡng 15 phút cào bằng)**:
  - `periodic_telemetry` (mặc định `15` phút): chỉ áp cho telemetry định kỳ cốt lõi (inverter PV/tải/pin/lưới được cấu hình).
  - `environment` (mặc định `120` phút): nhiệt độ, độ ẩm, chất lượng không khí, thời tiết.
  - `load_dependent` (mặc định không báo stale): cảm biến điện của thiết bị phụ thuộc tải (bình nước nóng, ổ cắm, máy giặt… đứng ở `0 W` khi tắt).
  - `event_driven` (không báo stale): cửa, khóa, công tắc, cảm biến tích lũy `total_increasing`, `last_event`, `fault`…
  - Kiểm tra đồng thời `last_reported`, `last_updated` và `last_changed` (dùng mốc mới nhất) — không bao giờ kết luận mất kết nối chỉ vì giá trị đứng yên.
- **Quản lý Vòng đời Sự cố bền SQLite (`IncidentManager` — bảng `monitoring_incidents` tự migrate an toàn)**:
  - **Chỉ gửi cảnh báo khi chuyển trạng thái**, chống spam lặp trên nhiều chu kỳ quét và **bền qua restart Home Assistant / Add-on** (không tạo lại hàng loạt sự cố cũ sau khi khởi động lại).
  - **Cooldown & Escalation mặc định 6 giờ** (`21600s`): chỉ nhắc lại khi sự cố kéo dài vượt ngưỡng escalation (tối đa 3 lần) hoặc tăng mức độ nghiêm trọng (`warning → critical`).
  - **Gộp cảnh báo thông minh**: nhiều entity cùng integration/khu vực đồng loạt `unavailable` hoặc `stale` được gộp thành **1 sự cố duy nhất** (`integration_disconnected`) và **1 tin nhắn Zalo duy nhất**.
  - **Theo dõi phục hồi**: khi thiết bị hoạt động trở lại, tự động đóng sự cố, lưu thời điểm bắt đầu/phục hồi/tổng thời gian lỗi và gửi **duy nhất 1 thông báo phục hồi**.
- **Giao diện Quản trị & API `/monitoring/*`**:
  - Bổ sung `GET /monitoring/overview`, `POST/DELETE /monitoring/entity`, `POST /monitoring/config`, `POST /monitoring/scan`.
  - Bổ sung trên tab **Lịch sử & Giám sát** của Web UI: bảng **Sự cố đang mở** (mức độ, trạng thái xác minh, thời lượng, nút tắt giám sát nhanh), **Cấu hình theo Entity & Domain** (tắt giám sát, đổi ngưỡng stale, đổi mức độ, đổi hồ sơ), **Lịch sử phục hồi** và bảng **Entity bị loại khỏi giám sát & Lý do**.

## 3.0.1 — Hardening Toàn diện (ApprovalQueue Atomic Lock, GitHub Actions CI, Bảo mật & An toàn Nhà thật, Vận hành 24/7)
- **Khóa nguyên tử & Phục hồi sau Restart cho `ApprovalQueue` (P1)**:
  - Chuyển đổi trạng thái `pending → processing` bằng câu lệnh SQLite nguyên tử `UPDATE ... WHERE id=? AND status='pending' AND expires_at>=?` kèm kiểm tra `rowcount == 1`, đảm bảo kể cả 12+ yêu cầu `Approve` gửi song song thì chỉ có **duy nhất 1 yêu cầu** được thực thi lệnh xuống Home Assistant.
  - Chống tranh chấp đồng thời `Approve` vs `Reject` bằng cập nhật điều kiện nguyên tử.
  - Bổ sung cột `started_at` (tự migrate an toàn) và cơ chế phục hồi `recover_interrupted()` khi Add-on khởi động lại: mọi đề xuất còn kẹt ở trạng thái `processing` được chuyển sang `failed` kèm lưu ý kiểm tra thiết bị thủ công (**tuyệt đối không tự chạy lại lệnh có thể đã gửi tới HA**).
  - Phân tách đầy đủ 7 trạng thái `pending` / `processing` / `approved` / `failed` / `blocked` / `expired` / `rejected` và luôn kiểm tra lại Kill Switch / chế độ `OBSERVE` sau khi giữ khóa.
- **Đóng kín toàn bộ lỗ hổng Bảo mật, Ma trận Tự chủ & An toàn Nhà thật (P1)**:
  - Định tuyến cả `Supervisor.run_manager_cycle()` (`ai_proactive`) và `ButlerUtilities._execute_custom_item()` (`user_preset_rule`) đi qua cổng ma trận tự chủ duy nhất `dispatch_governed_actions()` (không còn đường vòng bỏ qua `ApprovalQueue` ở `SUGGEST` hay hàng `A3`).
  - Loại bỏ retry mù trên `httpx.RemoteProtocolError` trong `HARestClient.call_service()` (chỉ retry `httpx.ConnectError` trước khi gửi gói tin, tuyệt đối không gửi lặp lệnh khi kết quả từ HA không rõ ràng).
  - Bổ sung bộ giới hạn tần suất HTTP API (`_APIRateLimiter` trả `429 Too Many Requests` + `Retry-After`) và khóa `proxy_headers=False` ở cả `main.py` lẫn `entrypoint.py`; loại bỏ toàn bộ khóa nội bộ bắt đầu bằng `_`, `command_origin` và `auto_confirm` khỏi payload API/LLM.
  - Siết chặt `PolicyEngine` & `ActionGateway`: chặn điều khiển thiết bị khi HA mất kết nối / chưa đồng bộ / entity `unavailable`/`unknown` (đặc biệt bảo vệ bình nước nóng và máy bơm `switch.*`), chặn AI tự tắt điều hòa trong phòng đang có người hoặc phòng `unknown`, và chặn `ProactiveEngine`/`PlanningEngine` cắt tải khi dữ liệu cảm biến `stale` hoặc pin yếu nhưng PV đang tăng sạc bù.
  - Nâng cấp `ReasoningEngine` nhận diện yêu cầu mơ hồ (`needs_clarification` + `clarifying_question`), lọc bỏ hành động vi phạm `PolicyEngine` (`rejected_unsafe_actions`), báo trung thực khi tool trả thiếu dữ liệu (`missing_data`), và sửa lỗi tranh chấp `model_override` đồng thời trên `ModelRouter`.
- **Chuẩn hóa Múi giờ & Quản lý Thói quen `LearningEngine` (P2)**:
  - Chuẩn hóa toàn bộ tính toán thời gian theo múi giờ tường minh `Asia/Ho_Chi_Minh` (kèm `ENV TZ=Asia/Ho_Chi_Minh` trong `Dockerfile`), xử lý chính xác ca đêm vắt qua nửa đêm (`23:30` và `00:30` cùng 1 đêm không bị tính thành 2 ngày), bỏ qua an toàn timestamp thiếu/lỗi.
  - Bổ sung cột `source` trên `user_overrides`, chỉ học từ thao tác thủ công `user_manual` (loại trừ AI, automation, sự cố thiết bị và chớp `unavailable/unknown`), đồng thời bổ sung API sửa/xóa thói quen `PUT/DELETE /learning/habits/{mem_key}`.
- **Ổn định vận hành 24/7 (P2) & CI Tự động (P1)**:
  - Ghi log đầy đủ mọi ngoại lệ background task trong `Supervisor`, cách ly lỗi callback `_on_event` trong `HAWebSocketClient` (không làm đứt vòng WebSocket), giới hạn trần hàng đợi `_pending_batch` trong `EventEngine`, dọn bộ nhớ định kỳ ở `ZaloNotifier`/`ProactiveEngine`/`ActionGateway`, bổ sung `MemoryEngine.check_integrity()` (`PRAGMA quick_check`) và tự dọn bản ghi `pending_approvals` / `execution_plans` cũ.
  - Bổ sung workflow GitHub Actions (`.github/workflows/ci.yml`) tự kiểm tra cú pháp Python, import, YAML/JSON, quét lộ secret/token, kiểm tra cú pháp JS Web UI, và chạy toàn bộ `pytest` với cổng **0 failed / 0 errors / 0 skipped**.
  - Tách biệt rõ ràng bộ benchmark logic tất định 12 tình huống biên (`tests/test_benchmark_deterministic.py`) và bộ đánh giá LLM thực tế (`tests/benchmark_real_llm.py`, không dùng mock).

## 3.0.0 — Nâng cấp Quản gia AI Toàn diện (HomeStateModel, Bộ nhớ 5 tầng FTS5, Suy luận ReAct, Tự chủ 3 cấp, Lập kế hoạch, Chủ động & Học hỏi)
- **Nhận thức ngữ cảnh tất định (`HomeStateModel` + `/api/template` + `GET /home-state`)**:
  - Đếm chính xác 100% thiết bị theo phạm vi quản lý (tự loại bỏ group entity & LED chẩn đoán, không cắt ngọn `[:25]`), tách biệt trạng thái thành viên ở nhà (`person.*`) với hiện diện cấp phòng (`occupied` / `empty` / `unknown`, hỗ trợ sẵn ESP32/BLE room tracking).
  - Chuẩn hóa toàn bộ năng lượng (`W`/`kW`, `Wh`/`kWh`, chiều sạc/xả, trung bình công suất xả trượt, kiểm tra freshness trước khi dự báo), phát hiện điều hòa phòng trống & điều hòa chạy lâu kém mát kèm cửa mở.
  - Kiểm tra cảm biến `stale` bằng `POST /api/template` (né lỗi HA REST `#181392`), phân tách rõ trạng thái `ok` / `partial` / `failed` / `expired` / `not_run` và xóa cache cũ ngay khi refresh thất bại.
- **Bộ nhớ 5 tầng (`MemoryEngine` + SQLite FTS5 có fallback `LIKE`)**:
  - Short-term (TTL RAM), Conversation (lưu bền lịch sử Chat qua F5/restart, `GET/DELETE /ai/chat/history`), Episodic, Semantic (chống trùng theo key, cập nhật & hết hạn), Procedural, cùng bảng `rollback_snapshots` bền qua restart và tìm kiếm hợp nhất `GET /memory/search`.
- **Công cụ có kiểm soát, Đa mô hình & Suy luận ReAct**:
  - `HARestClient.get_history()` + `ToolRegistry` (7 tool chỉ đọc/chẩn đoán chuẩn schema, chặn tuyệt đối gọi API tùy ý).
  - `ModelRouter` định tuyến 3 tầng `fast` (ưu tiên Ollama) / `reasoning` (AI Proxy `auto-smart` / 9Router) / `vision` kèm thống kê token, độ trễ & chi phí (`GET /ai/router/stats`).
  - `ReasoningEngine` (vòng ReAct ≤ 3 bước + fallback chẩn đoán cục bộ khi LLM offline, `POST /ai/reason`), cùng `execute_plan_paced()` cho lệnh "tắt hết" nhiều thiết bị trong Chat và câu trả lời Chat trung thực khi lệnh bị chặn/lỗi.
- **Tự chủ 3 cấp (`OBSERVE` / `SUGGEST` / `AUTO`) & Hàng đợi duyệt (`ApprovalQueue`)**:
  - Ma trận đầy đủ **3 chế độ × 4 cấp rủi ro × 4 nguồn lệnh `command_origin` do code Python server gắn cứng** (gồm cả hàng A3 `user_preset_rule × SENSITIVE_CONFIRM`), tách `security_manager` (LLM) về bucket `ai` để đèn răn đe tất định không bao giờ bị tranh suất.
  - `ApprovalQueue` bền SQLite có TTL hết hạn (30p/60p), **bắt buộc kiểm tra lại `Kill Switch` & `PolicyEngine` trên trạng thái live** ngay khi người dùng bấm Duyệt, đi kèm thẻ **Đề xuất chờ duyệt** trên Web UI và API `/approvals`.
- **Lập kế hoạch, Quản lý Chủ động & Học hỏi chống nhớ nhầm**:
  - `PlanningEngine` lập kế hoạch nhiều bước (tối ưu điện ngày mưa tôn trọng phòng có người) + rollback theo `plan_id` (`GET /plans`, `POST /plans/optimize-energy`, `POST /plans/{plan_id}/rollback`).
  - `ProactiveEngine` phát hiện 6 nhóm bất thường bằng Python 0-LLM, chấm điểm + chống spam + **báo thẳng Zalo kể cả khi LLM chết** (`GET /proactive/status`, `POST /proactive/scan`).
  - `LearningEngine` học từ duyệt/từ chối và thói quen lặp lại đa ngày (`≥ 3 lần` qua `≥ 2 ngày` lịch, tuyệt đối không biến 1 lần chỉnh tay thành quy tắc cố định — `GET /learning/summary`).
- **Kiểm chứng**: Pass **76/76 tests** (gồm trọn bộ **Benchmark 12 kịch bản thực tế** chạy lặp `N=3`).

## 2.6.3 — Củng cố Rate Limit, Vòng lặp Utilities & Kiểm thử Thực thi Thật (Pre-Stage 3 Hardening)
- **Tách biệt hạn mức Rate Limit theo nhóm nguồn lệnh (`ai` / `security` / `user` / `preset_rule`)**:
  - Lệnh an ninh (`security_vision_deterrent`, `security_manager`), lệnh trực tiếp từ người dùng (`api_gateway`, `butler_chat`, `user_direct_ui`) và lệnh tắt theo quy tắc cài sẵn (`butler_away`, `butler_room_away`, `butler_camera_occupancy`, `butler_curtain`, `butler_robot`, `butler_custom`) dùng **hạn mức riêng**, tuyệt đối không bị vòng lặp AI chiếm hết suất.
- **Giữ suất Rate Limit nguyên tử ngay lúc kiểm tra (`reserve_rate_limit=True`)**:
  - `PolicyEngine.validate_action(..., reserve_rate_limit=True)` khóa `threading.Lock` và giữ chỗ ngay thời điểm kiểm duyệt trong `ActionGateway.execute_plan()`, chặn triệt để tình huống nhiều lệnh song song trên nhiều thiết bị khác nhau cùng lọt qua cửa trước khi lệnh đầu tiên chạy xong.
- **Tách `utilities.tick()` ra khỏi `_watchdog_loop()` & chống chạy chồng**:
  - `Supervisor` chạy `_utilities_loop()` độc lập với `_watchdog_loop()` (pacing tắt cả nhà hoặc kiểm tra AI Vision không làm đứng watchdog), đồng thời `ButlerUtilitiesEngine.tick()` khóa `_tick_lock` bỏ qua lượt mới nếu lượt cũ chưa xong để 2 tick không bao giờ chồng lên nhau.
- **Bỏ `"testclient"` khỏi `_TRUSTED_LOCAL_PEERS` & kiểm thử qua `HARestClient.call_service` + middleware thật**:
  - `_TRUSTED_LOCAL_PEERS` chỉ giữ đúng 3 địa chỉ cục bộ/Ingress thật (`127.0.0.1`, `::1`, `172.30.32.2`).
  - Bộ test gọi `HARestClient.call_service` thật qua `httpx.MockTransport` và gửi HTTP request thật qua FastAPI `api_auth_middleware`.

## 2.6.2 — Bản vá An toàn, Bảo mật & Đồng thời khẩn cấp (Security & Safety Hotfix)
- **Khóa bất biến `IMMUTABLE_SAFETY_INVARIANTS` trong Python & sửa lỗi glob `*soc*`**:
  - Mọi domain/dịch vụ/entity nguy hiểm (`modbus`, `lock`, `automation`, `*inverter*`, `*soc*`, `*camera*`...) được khóa cứng trong `PolicyEngine` — không thể bị xóa hay vô hiệu hóa kể cả khi file `policies.yaml` hay `POST /setup/config` gửi lên cấu hình rỗng.
  - Sửa khớp `*soc*`: loại chuỗi `socket`/`sockets` trước khi kiểm tra để **không chặn nhầm ổ cắm thông minh (`switch.*socket*`)**, đồng thời vẫn chặn 100% `number.soc_limit`, `number.socmin`, `select.soc_mode`, `switch.soc_control`.
- **Xác thực API Fail-Closed & tắt `proxy_headers=False`**:
  - Tắt `proxy_headers=False` trong `uvicorn` để header `X-Forwarded-For` không bao giờ giả mạo được IP thật của socket.
  - Middleware chỉ tin cậy **peer IP TCP thật** là loopback (`127.0.0.1`, `::1`) hoặc HA Supervisor Ingress (`172.30.32.2`) — tuyệt đối không tin `X-Ingress-Path`. Mọi truy cập từ IP ngoài nếu chưa đặt `api_secret_token` sẽ bị **từ chối ngay (`403 Forbidden`)**; nếu đã đặt token thì bắt buộc `Authorization: Bearer <token>` (`401` nếu sai).
- **Kill Switch khẩn cấp bền qua restart (khóa 2 lớp `PolicyEngine` + `HARestClient`)**:
  - Thêm nút **Dừng khẩn (Kill Switch)** trên thanh Topbar Web UI và API `GET/POST /safety/kill-switch`.
  - Lưu bền trong SQLite và nạp trước khi khởi chạy Watchdog/Utilities → giữ nguyên trạng thái đóng băng ngay cả khi Add-on restart; khóa đồng thời ở cả `PolicyEngine` và `HARestClient.call_service` (vẫn cho phép gửi thông báo cảnh báo Zalo/TTS).
- **Global Rate Limiter + Xếp hàng pacing tắt cả nhà (`execute_plan_paced`)**:
  - Chặn vòng lặp AI spam quá 15 lệnh/phút, nhưng luồng tắt hàng loạt khi vắng nhà (`away_mode` / `room_away`) xếp hàng chạy dần qua từng cửa sổ để tắt sạch >30 thiết bị mà không bỏ sót giữa chừng (và dừng tức thì nếu bật Kill Switch).
- **Ổn định đồng thời & kết nối HA**:
  - Thêm **Per-Entity Lock** trong `ActionGateway`, tách riêng `_vision_lock` khỏi `_eval_lock`, bảo vệ snapshot cache bằng `deepcopy`, thêm application-level HA WebSocket `ping`/`pong` (hết báo stale giả ban đêm), và thêm retry socket cho `get_state` / `get_camera_snapshot`.

## 2.6.1 — Hiển thị nguồn AI Chính / Dự phòng trên cả bảng Quyết định & Lệnh thực thi
- **Cột `Nguồn AI` mới trong cả 2 bảng Lịch sử** (`Quyết định gần đây của Quản gia` & `Nhật ký Thực thi & Kiểm duyệt Policy`):
  - Hiển thị rõ huy hiệu **`AI Chính`** (xanh lá) hay **`AI Dự phòng`** (vàng cam) kèm đúng tên nhà cung cấp & model đã chạy (ví dụ `ai_proxy_router / auto-ai`, `9router / kr/claude-haiku-4.5`, hoặc `ollama / qwen2.5:7b`), phân biệt rõ với **`Quy tắc`** (tiện ích tự động không dùng LLM) và **`Thủ công`**.
  - Lưu bền `ai_provider`, `ai_model`, `ai_used_fallback` trong SQLite `action_results` (tự động migrate bảng cũ an toàn) và tự ghép ngược từ `decisions` cho cả các bản ghi lịch sử cũ đã lưu trước đó.
  - Ghi đầy đủ nguồn AI Chính/Dự phòng cho cả 4 Manager, **Chat Quản gia**, **AI Vision an ninh** và **Camera khu vực trống**.

## 2.6.0 — Tự tắt đèn & quạt khu vực trống bằng Camera (AI Vision xác minh 2 lớp)
- **Tiện ích mới `camera_occupancy_auto_off` (đa nhà, tùy chỉnh từng khu vực)**:
  - Tự động theo dõi các khu vực chung có camera (như **Phòng khách**, **Sân xe** — tự nhận diện thông minh từ `house_profile.rooms` & `camera_map`, đồng thời cho phép tự thêm/sửa/xóa/bật-tắt từng khu vực ngay trên giao diện **Tiện ích**).
  - **Cơ chế chống tắt nhầm 2 lớp & siêu tiết kiệm CPU**:
    1. Khi tất cả đèn/quạt trong khu vực đang tắt → **không chụp ảnh, không gọi AI Vision** (0% tải).
    2. Chỉ khi đèn hoặc quạt đang bật mà cảm biến người trên camera báo trống liên tục đủ thời gian chờ (mặc định 10 phút) → mới chụp ảnh từ camera và gửi **AI Vision (`check_room_occupancy_image`)** xác minh xem có người đang ngồi yên trên ghế/sofa hay không (nếu có người → giữ nguyên đèn/quạt và lùi lịch kiểm tra; nếu xác nhận trống → tự tắt đèn/quạt đang bật, ghi đầy đủ vào **Lịch sử**, và nhắn 1 tin tổng hợp gọn gàng lên Zalo).
  - An toàn tuyệt đối: chỉ tắt `light.*` và `fan.*` được gán trong khu vực, không bao giờ tắt nhầm đèn cổng/ban công ngoài trời hay điều khiển thiết bị cấm.

## 2.5.0 — Chi tiết lệnh điều khiển trong Lịch sử & Chế độ Giờ ngủ trưa yên tĩnh (chỉ gửi Zalo)
- **Lịch sử Quyết định & Thực thi hiển thị rõ từng thiết bị và lệnh điều khiển**:
  - Bảng **Quyết định gần đây của Quản gia**: mọi dòng **Có lệnh** nay hiển thị đầy đủ số lượng lệnh (`Có 1 lệnh`, `Có 2 lệnh`...), tên thiết bị thân thiện, thao tác + thông số cụ thể (ví dụ `Điều hòa phòng Nguyễn • Chỉnh nhiệt độ → 27°C`, `Đèn trần bếp • Tắt đèn`, `Rèm phòng Nguyễn • Đóng rèm`), trạng thái thực thi (`Đã chạy`, `Chặn Policy`, `Lỗi`), chuyển đổi `trước → sau` và lý do cụ thể.
  - Bảng **Nhật ký Thực thi & Kiểm duyệt Policy**: lưu bổ sung `data_json` & `reason` trong SQLite (tự động nâng cấp bảng cũ không mất dữ liệu) và dịch rõ lệnh sang tiếng Việt kèm thông số nhiệt độ / tốc độ quạt / nội dung tin nhắn; hỗ trợ đọc ngược cả các bản ghi cũ đã lưu trước đó.
  - Bổ sung ghi nhận đầy đủ lệnh chi tiết cho cả **Chat Quản gia** (`butler_chat`) và **AI Vision an ninh** (`security_vision`).
- **Chức năng Giờ ngủ trưa yên tĩnh (`nap_quiet_tts` — hạn chế loa, chỉ gửi Zalo)**:
  - Mặc định bật khung giờ ngủ trưa **`12:00 – 14:00`** (có công tắc bật/tắt riêng trong tab **Tiện ích**, nút **Sửa giờ** thân thiện tiếng Việt, và ô chỉnh nhanh trong tab **Thiết lập Nhà**).
  - Trong giờ ngủ trưa: tự động tắt toàn bộ thông báo **loa thông minh Google Home (TTS)** (cả nhắc trực tiếp lẫn đọc gương tin Zalo), nhưng **vẫn gửi đầy đủ tin nhắn qua Zalo**; các cảnh báo chỉ cấu hình đọc loa hoặc mất điện lưới tự động chuyển sang gửi Zalo để không bị bỏ sót.
  - Cảnh báo xâm nhập khẩn cấp từ AI Vision Camera vẫn ưu tiên phát loa nếu có người ở nhà.

## 2.4.2 — Tổng rà soát toàn dự án: Tối ưu kết nối cho cả 9Router / AI Proxy / Ollama & siết chặt an toàn toàn bộ Manager
- **Tối ưu sâu `9Router` và kết nối HTTP chung trong `AIBrain`**:
  - Tái sử dụng 1 `httpx.AsyncClient` connection pool chung (đóng sạch khi dừng Add-on) thay vì mở/đóng socket TCP/TLS & phân giải mDNS mới cho mỗi request sang `9Router`, `AI Proxy Router` và `Ollama`.
  - Khắc phục lỗ hổng trong `generate_text()` của `9Router`: đưa ngay model bị lỗi/hết quota vào cooldown (`_mark_model_failed`) thay vì lặp lại model chết ở mỗi lượt tạo giọng nói.
  - Tăng cache danh mục `/v1/models` của `9Router` lên **30 phút** kèm backoff **2 phút** khi offline để không spam `/v1/models`.
- **Siết chặt an toàn & chống gọi LLM thừa trên cả 4 Manager (`EnvironmentManager` & `SecurityManager`)**:
  - Gỡ quyền `cover.*` và `fan.turn_on` khỏi `EnvironmentManager`, khóa cứng trong `PolicyEngine` (không bao giờ tự đóng/mở rèm khi mưa hay tự bật quạt/điều hòa đang `off`).
  - Gỡ `light.turn_off` khỏi LLM của `SecurityManager` (đèn răn đe vẫn tự tắt đúng hẹn sau 5 phút qua bộ hẹn giờ độc lập).
  - Bỏ qua các lượt gọi LLM thừa cho `EnvironmentManager` (khi 0 AC/quạt chạy) và `SecurityManager` (khi mở cửa thường vào ban ngày lúc có người ở nhà — sự cố khẩn cấp như khóa cửa/máy chủ camera hay ban đêm/vắng nhà vẫn gọi ngay lập tức).

## 2.4.1 — Tối ưu sâu tải CPU & số request gửi sang AI Proxy Router (giảm ~80–90% gọi thừa)
- **Tối ưu kết nối sang `AI Proxy Router`**:
  - Chuyển kiểm tra sức khỏe nền từ `GET /v1/models` (nặng, chạy auth + gom danh mục mỗi 30 giây) sang `GET /health` siêu nhẹ và giãn chu kỳ kiểm tra AI nền sang **3 phút** (tự bỏ qua nếu vừa có lệnh AI thành công).
  - Tự động gửi header `X-AI-Proxy-Token-Saver: off` để AI Proxy Router không phải chạy bộ nén text `RTK/Headroom/Caveman/Ponytail` (vốn tốn CPU và không cần thiết cho JSON nhỏ của nhà thông minh).
- **Cắt triệt để các lần đánh thức LLM không cần thiết**:
  - Bỏ qua các sóng dao động công suất PV/tải ±300W thông thường đánh thức `EnergyManager` khi nhà đang có điện lưới ổn định, pin khỏe (`> 25%`) và không có lỗi inverter.
  - Bỏ qua các sự kiện cảm biến phòng đánh thức `HomeManager` khi không có điều hòa hay quạt nào đang bật và gia đình đang ở nhà.
  - `zalo_mirror_tts` chuyển trực tiếp câu Zalo đã được AI soạn sang giọng đọc loa (bỏ lượt gọi LLM thứ 2 trùng lặp cho cùng 1 tin nhắn → giảm 50% lượt gọi giọng nói & phát loa nhanh hơn).

## 2.4.0 — Trò chuyện AI 2 chiều, AI tự học thói quen, Cấu hình AI Proxy trực tiếp trên Web & Giao diện Mobile chuẩn UI UX Pro Max
- **Nâng cấp AI toàn diện**:
  - **Trò chuyện & Ra lệnh trực tiếp cho Quản gia AI (`POST /ai/chat`)** ngay trên màn hình Tổng quan (kèm 5 nút hỏi nhanh 1 chạm): hỏi tình trạng điện mặt trời/pin/cửa/thiết bị đang bật, nhờ soi camera AI Vision, hoặc ra lệnh bật/tắt/chỉnh thiết bị bằng tiếng Việt tự nhiên (100% đi qua `PolicyEngine` + `ActionGateway` an toàn, lọc CJK & bảo vệ vai vế thành viên).
  - **AI Tự học Thói quen Gia đình (`MemoryEngine.get_learned_preferences` + `GET /ai/insights`)**: tự phân tích lịch sử 30 ngày chỉnh tay điều hòa/quạt theo khung giờ ngày/đêm để đưa vào `HomeManager` và hiển thị minh bạch trên tab *Bộ não AI*.
  - **Cấu hình Base URL / API Key / Vision Model & Kiểm tra kết nối ngay trên Web Dashboard (`POST /model/config`, `POST /model/test`)**: hỗ trợ **AI Proxy Router (:1236)** có hoặc không có Proxy Key, áp dụng nóng không cần khởi động lại Add-on, lưu bền trong SQLite (ẩn bớt ký tự key khi hiển thị) kèm đo độ trễ thực tế (`ms`) và tỷ lệ thành công của từng nguồn AI.
- **Tối ưu triệt để giao diện Mobile theo chuẩn UI UX Pro Max (hết sạch lỗi tràn khung hình)**:
  - Khóa tràn ngang (`overflow-x: clip`, bỏ `100vw` gây vỡ iframe HA Ingress, thêm `min-width: 0` & `max-width: 100%` trên mọi lưới/card/select/badge/toggle).
  - Thanh điều hướng đáy Mobile chuyển sang lưới 7 cột chuẩn vừa khít 100% từ `360px` trở lên (không bị lọt tab ngoài màn hình, vùng chạm `>= 48px`).
  - Bảng Nhật ký Quyết định & Lệnh trên Mobile tự biến hình thành dạng **thẻ dọc (responsive cards)** thay vì bảng rộng `640px` gây tràn khung, loại bỏ emoji chrome thừa để giữ đồng nhất icon SVG sắc nét.

## 2.3.0 — Thay OpenAI bằng AI Proxy Router (:1236) & Tự thêm Tiện ích linh hoạt cho mọi ngôi nhà
- **Bỏ OpenAI API, tích hợp đầy đủ Add-on AI Proxy Router** (`https://github.com/trankhanhduy2929-beep/my_hass_addon_public`):
  - Hỗ trợ `ai_proxy_router` làm cả **AI chính** lẫn **AI dự phòng** (cùng `9router` và `ollama`), cấu hình ngay trong Add-on Options (`ai_proxy_base_url`, `ai_proxy_api_key`, `ai_proxy_model`, `ai_proxy_vision_model`) và đổi trực tiếp trên Web Dashboard.
  - Tương thích trọn vẹn các alias định tuyến thông minh của AI Proxy Router (`auto-ai`, `auto-fast`, `auto-smart`, `auto-cheap`, `auto-free`, `auto-vision`) + tự lấy danh sách model từ `/v1/models`, kiểm tra sức khỏe qua `/v1/models` hoặc `/health`, và gửi header `X-AI-Proxy-Cache: bypass` cho suy luận cảm biến/Vision camera và giọng nói AI để luôn nhận dữ liệu tươi mới.
- **Tự thêm / Sửa / Chạy thử / Xóa Tiện ích riêng cho từng ngôi nhà ngay trên giao diện Web**:
  - Bổ sung bộ tạo **Tiện ích Tự thêm** lưu bền trong SQLite (và sao lưu theo file Xuất/Nhập JSON) với 4 loại phổ quát cho mọi nhà Home Assistant + 5 mẫu nhanh 1 chạm + ô chọn entity HA tự động:
    1. **Hẹn giờ điều khiển thiết bị** (`schedule_action`): bật/tắt đèn, công tắc, quạt, điều hòa, đóng/mở rèm, chạy robot theo giờ, ngày trong tuần, điều kiện ở nhà/vắng nhà (đi qua `PolicyEngine`).
    2. **Nhắc lịch / Uống thuốc / Việc gia đình** (`schedule_reminder`): gửi Zalo và/hoặc đọc loa thông minh bằng giọng AI tự nhiên.
    3. **Theo dõi cảm biến / Trạng thái thiết bị** (`state_watch`): báo khi thiết bị vừa bật, cửa mở quá N giây, hoặc nhiệt độ/độ ẩm vượt ngưỡng, kèm hành động tự động tùy chọn.
    4. **Sổ bảo trì định kỳ** (`maintenance`): tự quản lý hoàn toàn trong SQLite không cần tạo `input_button` trên HA trước, bấm *"Ghi nhận hôm nay"* trực tiếp.
  - **Không còn ép cứng tiện ích của 1 nhà cố định**: các tiện ích dựng sẵn tự lọc theo thiết bị thực tế của từng nhà (*Phù hợp nhà bạn* / *Tất cả 15 mẫu*), hiển thị đúng khung giờ đang cấu hình và cho phép bấm **Sửa giờ** trực tiếp ngay trên giao diện.

## 2.2.4 — Giữ đúng danh xưng & vai vế thành viên gia đình khi AI tạo sinh câu nói
- **Sửa lỗi AI gọi sai danh xưng thành viên (ví dụ gọi nhầm "Mẹ Thuận" thành "anh Thuận")**:
  - `ContextEngine` nay giữ nguyên tên hiển thị đầy đủ từ `house.members` (ví dụ `"Mẹ Thuận"`, `"Chị Uyên"`) thay vì bị ghi đè bởi tên rút gọn trong `member_profiles`, đồng thời mang theo đầy đủ `role` (`"Mẹ chủ nhà"`) và `note`/`notes`.
  - `ButlerVoiceEngine` truyền đầy đủ `Tên hiển thị (vai vế, ghi chú)` vào ngữ cảnh tạo sinh câu nói, bổ sung quy tắc bắt buộc tôn trọng vai vế gia đình, và thêm bộ lọc tự động chặn ngay lập tức nếu AI lỡ gọi sai giới tính/vai vế (như gọi `"anh Thuận"` cho `"Mẹ Thuận"`).

## 2.2.3 — Tắt thông báo Zalo/Loa khi hết token hoặc tự chuyển sang AI dự phòng
- **Chuyển AI dự phòng hoàn toàn im lặng (không gửi Zalo, không phát loa Google Home)**:
  - Khi nguồn AI chính (`9Router`) tạm hết lượt/token (`429`/`402`/cooldown) hoặc tự chuyển sang chế độ dự phòng (`Ollama`), hệ thống chỉ ghi nhận nhẹ nhàng trong nhật ký Web Dashboard, không nhắn Zalo hay làm phiền gia đình qua loa nữa.

## 2.2.2 — Chặn tắt đèn khi đang sinh hoạt, khóa chặt lệnh điều hòa đang tắt & lọc tuyệt đối chữ Trung Quốc
- **Cấm `EnergyManager` tắt đèn sinh hoạt & cắt tải nhầm khi còn điện lưới/pin khỏe**:
  - Loại bỏ hoàn toàn `light.turn_off` khỏi `EnergyManager` và khóa cứng trong `PolicyEngine`: **không bao giờ** tắt đèn trong nhà vì mục đích tiết kiệm pin (ví dụ đang nấu ăn/ăn cơm dưới bếp với tải 8 kW, còn điện lưới và pin 56%).
  - Chỉ cho phép `EnergyManager` đề xuất giảm tải điều hòa/quạt khi thực sự **mất điện lưới (`offgrid_shed = on`)** hoặc **pin xuống thấp (`SOC ≤ 25%`)**.
- **Chặn tuyệt đối chỉnh điều hòa đang tắt & tắt đèn từ `HomeManager` khi có người ở nhà**:
  - `HomeManager` tự động gỡ bỏ toàn bộ dịch vụ `climate.*` khỏi `allowed_services` khi không có điều hòa nào đang bật (`active_ac_count = 0`), gỡ `fan.*` khi không có quạt nào bật, và gỡ `light.*` khi gia đình đang ở nhà (việc tắt đèn quên đã do tiện ích Vắng phòng / Vắng nhà xử lý an toàn).
  - Xóa câu ví dụ mồi chỉnh điều hòa trong prompt chung của `AIBrain` (nguyên nhân khiến model dự phòng Ollama `qwen2.5:7b` nhại nguyên văn câu `"Phòng đang mát nên em tăng nhẹ điều hòa cho dễ chịu ạ"` dù không bật điều hòa nào).
  - Khóa cứng trong `PolicyEngine`: chặn `home_manager` tự bật hoặc chỉnh điều hòa đang `off`, và chặn tắt đèn sinh hoạt khi đang có thành viên ở nhà.
- **Lọc tuyệt đối ký tự Trung Quốc / ngoại ngữ (CJK) từ model dự phòng Ollama**:
  - `ButlerVoiceEngine` và `AIBrain` tự động phát hiện và loại bỏ mọi phản hồi lẫn Hán tự/ký tự ngoại ngữ từ `qwen2.5:7b`, chuyển mượt sang câu tiếng Việt chuẩn để không bao giờ lọt chữ Trung Quốc lên Zalo hay loa Google Home.

## 2.2.1 — Chặn tuyệt đối entity ảo do AI tự bịa (hallucination)
- **Khóa cứng kiểm tra entity tồn tại trong `PolicyEngine` & `ActionGateway`**:
  - Mọi lệnh điều khiển thiết bị đều phải khớp với `known_entity_ids` có thật trên Home Assistant (`climate_details.units`, `fan_details`, `ContextEngine`).
  - Chặn ngay lập tức các entity không tồn tại do AI tự bịa (như `climate.daikin_ac_bep`) trước khi gọi HA và không gửi thông báo giả lên Zalo.
  - Làm rõ hướng dẫn tăng/giảm setpoint tiết kiệm điện trong `HomeManager`.

## 2.2.0 — Tự động phát lại tin nhắn Zalo ra loa Google Home khi có người ở nhà
- **Tiện ích mới `zalo_mirror_tts` (công tắc bật/tắt ngay trên tab Tiện ích Quản gia)**:
  - Khi có ít nhất 1 thành viên đang ở nhà, các tin nhắn Quản gia gửi lên Zalo (mở/đóng rèm, điều chỉnh thiết bị, bật máy bơm/bình nóng lạnh, tổng kết điện mặt trời 17:15, bản tin tối 21:30, pin đầy, nhắc bảo trì, báo động an ninh AI Vision...) sẽ được **tự động diễn đạt lại thành câu nói tự nhiên và đọc ra loa Google Home**.
  - Tự động quy đổi mượt các đơn vị sang tiếng Việt nói (`kWh → ki lô oát giờ`, `kW → ki lô oát`, `°C → độ xê`, `% → phần trăm`, bỏ emoji/gạch đầu dòng).
  - Thông minh & không làm phiền: im lặng hoàn toàn khi **không có ai ở nhà**, tôn trọng khung giờ yên tĩnh (`06:15–22:30`, chỉ ngoại lệ khi AI Vision xác nhận người xâm nhập ban đêm), né lúc loa đang phát nhạc (`playing`), và **chống đọc trùng** trên các tiện ích vốn đã có lời đọc loa riêng (tủ lạnh, cửa mưa, pin yếu/cạn, ngày lễ, robot hút bụi).

## 2.1.0 — Ngữ cảnh nói chuyện tự nhiên do AI tạo sinh (Zalo & Loa Google Home)
- **Bộ tạo sinh giọng nói Quản gia (`ButlerVoiceEngine`) dùng AI theo ngữ cảnh thực tế**:
  - Tự động biến tấu cách mở đầu, xưng hô và lời dặn dò theo **khung giờ trong ngày** (`sáng sớm`, `buổi sáng`, `buổi trưa`, `buổi chiều`, `buổi tối`, `đêm khuya`), **thời tiết & mùa**, **thành viên đang ở nhà** và **kênh phát** (`Zalo` vs `Loa Google Home TTS` không emoji/ký hiệu).
  - Ghi nhớ lịch sử 5 câu nói gần nhất của từng tình huống để AI chủ động diễn đạt mới, tránh lặp khuôn cứng nhắc.
  - Bộ kiểm chứng giữ nguyên 100% số liệu thực tế (`%`, `kWh`, `kW`, `°C`, phút, tên cửa/thiết bị/ngày lễ), cấm lọt mã kỹ thuật (`light.*`, `sensor.*`), và fallback siêu nhanh sang kho mẫu câu đa biến thể nếu AI tạm bận hoặc mất mạng (timeout ngắn `8s` không làm trễ cảnh báo khẩn và không ảnh hưởng watchdog).
- **3 phong cách giao tiếp & Công cụ thử câu nói ngay trên Web Dashboard**:
  - Hỗ trợ 3 phong cách: **Ấm áp gia đình** (`warm_family`), **Thân thiện, vui vẻ** (`cheerful`), **Ngắn gọn, tinh tế** (`concise`) — bật/tắt và chọn ngay trong mục **Nhật ký & Cài đặt**, lưu bền qua restart trong SQLite.
  - Thêm API `GET /voice/status`, `POST /voice/config`, `POST /voice/preview` và nút **Thử tạo câu nói AI** để xem trước ngay nhiều ngữ cảnh nói chuyện cho Zalo và Loa.

## 2.0.4 — Sửa triệt để xác minh rèm motor, chặn báo động an ninh chữ lặp không ảnh & tối ưu tải HA Ingress
- **Sửa triệt để lỗi rèm (`cover.*`) hay báo "chưa xác nhận xong trạng thái mới"**:
  - `ActionGateway` tăng thời gian xác minh riêng cho rèm motor lên `25s` (vì nhiều rèm Zigbee/Tuya nhảy thẳng `closed ↔ open` sau 10–22s chạy hành trình mà không qua `opening`/`closing`), đồng thời nhận diện ngay khi `attributes.current_position` dịch chuyển đúng chiều (`±5%`).
- **Sửa triệt để lỗi cảnh báo an ninh Zalo bị lặp và không có ảnh**:
  - Chặn các cảm biến phụ của Frigate (`*_all_occupancy`, `*_car_occupancy`, `*_motorcycle_occupancy`, `*_motion`, `camera.*`) không đánh thức bộ `SecurityManager` chỉ đọc chữ (nguyên nhân khiến hệ thống vừa bật đèn vừa bắn tin cảnh báo chữ không ảnh lặp lại mỗi 3 phút).
  - Mọi sự kiện camera khi bật `security_vision` chỉ đi qua duy nhất cổng **AI Vision** (chụp ảnh thật → xác minh người khả nghi → bật đèn răn đe nếu ban đêm → gửi **1 tin Zalo duy nhất kèm ảnh chụp**).
  - Bổ sung `security_vision.alert_cooldown_sec` (mặc định `300s` = 5 phút) chống lặp cảnh báo trên cùng 1 camera trong 1 lượt có người, và tăng nhẹ thời gian chờ flush file ảnh `camera.snapshot` trước khi gửi Zalo.
- **Giảm tải HA Ingress & CPU khi mở giao diện Quản gia**:
  - Tự động tạm dừng polling khi tab trình duyệt/app bị ẩn (`document.hidden`), giãn chu kỳ cập nhật từ `3s → 5s`, và cache snapshot `ContextEngine` 1 giây để tránh duyệt lại ~1.000 entity nhiều lần liên tiếp.

## 2.0.3 — Gia cố chạy 24/7 (WebSocket không nghẽn, SQLite WAL & tự dọn DB, chống spam Zalo & vá Policy)
- **Không làm treo WebSocket HA khi có sự kiện `critical`**:
  - Tách xử lý `handle_event_batch()` sang background task được quản lý vòng đời trong `Supervisor`, tránh gọi LLM 30–120s trực tiếp trên vòng đọc WebSocket gây ngắt kết nối do timeout ping.
  - Dọn bộ đệm chống lặp trên `EventEngine`, hủy sạch `_batch_task` khi dừng, và kiểm tra đúng `ack.id` khi subscribe sự kiện WebSocket HA.
- **Gia cố SQLite chạy dài ngày trên HA (SD/eMMC)**:
  - Bật `PRAGMA journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`, thêm `asyncio.Lock` chống xung đột ghi đồng thời giữa WebSocket/Watchdog/FastAPI.
  - Tự động dọn bản ghi cũ quá 30 ngày hoặc vượt 5.000 dòng mỗi ngày; chốt chống spam anomaly `AI Brain lỗi liên tiếp` (chỉ ghi 1 lần/đợt lỗi thay vì mỗi 30 giây).
- **Chống spam Zalo gấp đôi & khóa chặt PolicyEngine**:
  - Không gửi thêm tin Zalo lẻ cho từng đèn/quạt/robot khi tiện ích Vắng nhà (`butler_away`), Vắng phòng (`butler_room_away`) và Robot (`butler_robot`) đã gửi bản tin tổng hợp; bổ sung văn phong tự nhiên cho `vacuum.start` / `return_to_base`.
  - Giữ dấu vết hành động AI trong grace window 12s kể cả khi thiết bị IR/Tuya phản hồi chậm hơn 6s, tránh nhận nhầm thành "người dùng chỉnh tay"; đồng thời nhận diện thêm chỉnh tay đổi chế độ `hvac_mode` (`cool ↔ dry`).
  - Vá lỗ hổng `PolicyEngine` trên `climate.set_hvac_mode` (tôn trọng chỉnh tay, chống bật tải khi off-grid/SOC yếu, chống lệnh trùng) và `climate.turn_on` khi điều hòa đã chạy.
  - Khóa `_eval_lock` cho API đánh giá thủ công & soi camera, giới hạn tham số `limit` (`1..500`).
- **Tiện ích Quản gia, Proxy AI, Supervisor REST & Giao diện Web**:
  - Hỗ trợ chuẩn hóa công suất `kW → W` cho `pv_total_power` và `load_power` (tương thích mọi hãng inverter).
  - Thêm bộ đọc giờ `_parse_hhmm()` chịu lỗi (nhập sai định dạng giờ không làm dừng `tick()`), ưu tiên loa khẩn cấp (off-grid / pin ≤ 15%) vượt cooldown 60s, bỏ qua trạng thái `unavailable` ở off-grid và dự báo mưa.
  - Bắt lỗi `{"error": ...}` trong payload HTTP 200 từ proxy AI và fallback bỏ `response_format` cho `openai` Vision.
  - `HARestClient`: thêm retry 1 lần khi socket `get_states()` bị ngắt và bỏ qua bước gọi `/local/` luôn 404 qua Supervisor proxy.
  - Giao diện Web: chống chồng chéo request `pollAll()` trên mạng 4G chậm, hiển thị `--%` trung tính khi nhà không có pin thay vì `0%` màu đỏ, và mã hóa URL camera bằng `encodeURIComponent`.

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
