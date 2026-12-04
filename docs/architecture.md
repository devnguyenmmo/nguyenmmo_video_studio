# Kiến trúc hệ thống — NguyenMMO Video Studio

Tài liệu này mô tả phân tầng module, nhóm API Flask/Blueprint, giao thức vận chuyển **Noise XX over WebSocket**, cơ chế tạm giữ hạn mức giao dịch trên SQLite và quy trình kiểm thử giao diện Playwright.

---

## 1. Phân tách tầng (Layered Architecture)

| Tầng | Đường dẫn | Trách nhiệm |
| --- | --- | --- |
| **Web Application Core** | `app.py` | Điểm khởi chạy Flask (`31` route lõi), điều phối hàng đợi tác vụ nền, quản lý tài khoản dịch vụ, tải tệp media và ghép các Blueprint tính năng. |
| **Auth, Security & Runtime** | `studio/auth.py`, `studio/web_guard.py`, `studio/video_cache.py`, `studio/server_lifecycle.py` | Xác thực người dùng + phân quyền (`14` route), tạm giữ/quyết toán credit trên SQLite, CSRF/guard middleware, bộ nhớ đệm video và vòng đời tiến trình Windows. |
| **Feature Blueprints** | `studio/blueprints/` (`audio_tts.py`, `image_edit_api.py`, `workflow_shuffle.py`) | Ba Flask Blueprint độc lập cho tổng hợp giọng đọc (`edge-tts` + DSP), chỉnh sửa ảnh (`Pillow`) và xáo trộn/nối video không hủy clip gốc (`ffmpeg`). |
| **AI Service & Analysis Clients** | `studio/clients/muse_client.py`, `studio/clients/phantich.py`, `prompts/kichban.txt` | Client giao tiếp dịch vụ sinh video qua **Noise XX handshake trên WebSocket** (`NoiseXXInitiator`, `CipherState`, `SymmetricState`, `NoiseTransport`) và động cơ phân tích 2 lượt tạo prompt có khóa nhận dạng vật thể/trạng thái cảnh. |
| **Frontend Assets** | `templates/`, `static/` | Giao diện Jinja2 (`index.html`, `auth.html`, `admin.html`, `sidebar.html`) cùng CSS/JS responsive (desktop 1440px, mobile 390px, compact 320px). |
| **Verification & Diagnostics** | `tools/check_ui.py`, `tools/check_luna_diag.py` | Bộ kiểm thử Playwright trên 3 viewport với API giả lập và công cụ đọc chẩn đoán JSON self-repair từ `outputs/*/meta.json`. |

---

## 2. Danh mục nhóm API chính

### 2.1 Core Studio (`app.py` — 31 routes)

| Nhóm | Endpoint tiêu biểu | Chức năng |
| --- | --- | --- |
| **Cấu hình & Tài khoản dịch vụ** | `/api/config`, `/api/accounts/login-email`, `/api/accounts/<id>/login`, `/api/accounts/<id>/refresh`, `/api/accounts/<id>/video-check` | Quản lý pool tài khoản sinh video, đăng nhập OTP hàng loạt, làm mới hạn mức tự động và kiểm tra trạng thái slot. |
| **Tạo nội dung & Quy trình** | `/api/prompts`, `/api/generate`, `/api/workflows`, `/api/workflows/rules`, `/api/jobs/<id>/image-edit` | Chạy phân tích 2 lượt, áp quy tắc B1 (ảnh) / B2 (video) theo tài khoản và khởi chạy chuỗi sinh media. |
| **Vòng đời Job & Tải xuống** | `/api/jobs`, `/api/jobs/<id>`, `/api/jobs/<id>/retry`, `/api/jobs/<id>/cancel`, `/api/workflows/<id>/download`, `/api/videos/download`, `/api/images/download` | Giám sát tiến độ, thử lại/hủy tác vụ, tải từng ảnh/video hoặc gói toàn bộ quy trình. |
| **Quản trị & Thống kê** | `/api/admin/analytics`, `/api/accounts/<id>/analytics`, `/api/admin/video-slots/<id>/release`, `/api/admin/usage/<id>` | Giải phóng slot bị treo và thống kê tiêu thụ theo tài khoản/người dùng. |

### 2.2 Auth & Credit Ledger (`studio/auth.py` — 14 routes)

- Các trang và API: `/login`, `/register`, `/password`, `/admin`, `/api/auth/*`, `/api/admin/users*`, `/api/admin/permissions-default`, `/api/admin/registration`.
- **Cơ chế giữ chỗ credit (Reservation Ledger)**:
  - Khi người dùng gửi tác vụ mới, `StudioAuth` ghi nhận số credit tạm giữ (`reserved`) trong SQLite tách biệt với phần đã tiêu thụ (`used`).
  - Khi tác vụ hoàn tất hoặc thất bại/hủy, hệ thống quyết toán chính xác phần đã dùng hoặc hoàn trả phần tạm giữ, ngăn vượt hạn mức khi chạy nhiều tác vụ song song.
- Mật khẩu quản trị ban đầu được nạp từ biến môi trường `STUDIO_ADMIN_PASSWORD` và lưu dưới dạng hash (`werkzeug.security.generate_password_hash`).

---

## 3. Noise XX Transport & Two-Pass Prompt Engine

- **Noise XX over WebSocket (`studio/clients/muse_client.py`)**:
  - Triển khai đầy đủ chuỗi bắt tay 3 bước Noise XX (`NoiseXXInitiator`, `SymmetricState`, `CipherState`, `NoiseTransport`) kết hợp `MuseNoiseWebSocketClient` và bộ giải mã khung dịch vụ (`DecodedServiceFrame`).
- **Two-Pass Analysis Engine (`studio/clients/phantich.py` + `prompts/kichban.txt`)**:
  - Lượt 1 phân tích khung hình tham chiếu, khóa nhận dạng vật thể và cơ chế vật lý.
  - Lượt 2 kết hợp kết quả lượt 1, ảnh crop tham chiếu và đặc tả tại `prompts/kichban.txt` để sinh prompt nối cảnh liên tục (`prepare_mode2_prompt`).

---

## 4. Kiểm thử giao diện tự động (`tools/check_ui.py`)

- Render trực tiếp `templates/index.html` bằng Jinja2 cùng tài nguyên cục bộ trong `static/` và chặn toàn bộ lời gọi `/api/*` bằng phản hồi giả lập.
- Kiểm tra tràn ngang (`scrollWidth <= innerWidth`) trên 8 tab ở 3 kích thước màn hình (`1440px`, `390px`, `320px`), luồng nhập email hàng loạt, kiểm tra định dạng OTP và định tuyến gửi mã.
- Tự động chụp lại ảnh kiểm chứng tại `docs/assets/ui-desktop.png` và `docs/assets/ui-mobile.png`.
