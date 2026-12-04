# NguyenMMO Video Studio — AI Video Production & Multi-Stage Workflow Platform

Ứng dụng web full-stack xây dựng bằng **Flask + Jinja2 + SQLite** phục vụ quy trình sản xuất video AI khép kín: chuẩn bị và chỉnh sửa ảnh tham chiếu, phân tích kịch bản 2 lượt, tổng hợp giọng đọc TTS, điều phối hàng đợi sinh video đa tài khoản qua **Noise XX WebSocket**, ghép/xáo trộn clip không hủy bản gốc và quản lý hạn mức người dùng theo giao dịch.

![NguyenMMO Video Studio — Giao diện Desktop](docs/assets/ui-desktop.png)

---

## Điểm nhấn kỹ thuật (Engineering Highlights)

- **Kiến trúc Flask Modular + Feature Blueprints (`app.py`, `studio/`)**:
  - `31` API/view route lõi kết hợp `14` route xác thực/quản trị và `3` Blueprint độc lập cho **TTS Audio** (`studio/blueprints/audio_tts.py`), **Image Edit** (`studio/blueprints/image_edit_api.py`) và **Video Workflow Shuffle** (`studio/blueprints/workflow_shuffle.py`).
- **Triển khai giao thức Noise XX over WebSocket (`studio/clients/muse_client.py`)**:
  - Xây dựng đầy đủ tầng mã hóa bắt tay **Noise XX** (`NoiseXXInitiator`, `SymmetricState`, `CipherState`, `NoiseTransport`) và `MuseNoiseWebSocketClient` trên `cryptography` + `websockets`, hỗ trợ giải mã khung dịch vụ (`DecodedServiceFrame`) và khôi phục phiên.
- **Động cơ phân tích kịch bản 2 lượt (`studio/clients/phantich.py`, `prompts/kichban.txt`)**:
  - Chuyển đổi ảnh/video tham chiếu thành đặc tả sản xuất hoàn chỉnh (Master Identity Lock, World Lock, Object State Ledger, Scene Handoff) kèm cơ chế tự sửa JSON đầu ra và công cụ đọc chẩn đoán (`tools/check_luna_diag.py`).
- **Quản trị người dùng & Sổ cái tạm giữ Credit trên SQLite (`studio/auth.py`)**:
  - Hỗ trợ RBAC (duyệt đăng ký, phân quyền mặc định, khóa/đổi mật khẩu) và cơ chế **tạm giữ hạn mức (`reserved`) tách biệt với hạn mức đã tiêu thụ (`used`)** khi chạy nhiều tác vụ song song.
- **Tối ưu bảo mật & Kiểm thử giao diện tự động (`studio/web_guard.py`, `tools/check_ui.py`)**:
  - Tích hợp `WebGuard` bảo vệ CSRF/request, bộ nhớ đệm video (`studio/video_cache.py`) và bộ test **Playwright** xác minh bố cục responsive trên `1440px` / `390px` / `320px`, luồng nhập email hàng loạt và kiểm tra OTP mà không cần tài khoản thật.

---

## Kiến trúc tổng quan

```mermaid
flowchart TB
    User["Người dùng / Quản trị viên"]

    subgraph WebUI["Frontend (templates/ · static/)"]
        UI["Responsive Web Studio<br/>Desktop 1440px · Mobile 390px · Compact 320px"]
    end

    subgraph AppLayer["Flask Application (app.py · studio/)"]
        CoreApp["Core Controller & Job Queue<br/>app.py (31 routes)"]
        Auth["RBAC & Credit Reservation Ledger<br/>studio/auth.py (14 routes · SQLite)"]
        Guard["Security Guard & Video Cache<br/>studio/web_guard.py · video_cache.py"]
        BP["Feature Blueprints<br/>audio_tts · image_edit_api · workflow_shuffle"]
    end

    subgraph EngineLayer["AI Clients & Prompt Engine"]
        Muse["Noise XX WebSocket Client<br/>studio/clients/muse_client.py"]
        Analysis["Two-Pass Analysis Engine<br/>studio/clients/phantich.py"]
        Prompt["Master Prompt Spec v3.0<br/>prompts/kichban.txt"]
    end

    User --> UI
    UI --> CoreApp
    UI --> Auth
    CoreApp --> Guard
    CoreApp --> Auth
    CoreApp --> BP
    CoreApp --> Muse
    CoreApp --> Analysis
    Analysis --> Prompt
```

Chi tiết nhóm API, lược đồ giữ chỗ credit và luồng xử lý xem tại [`docs/architecture.md`](docs/architecture.md).

---

## Giao diện Mobile (Responsive 390px)

<details>
<summary>Xem ảnh giao diện trên màn hình di động (390px)</summary>

![NguyenMMO Video Studio — Giao diện Mobile](docs/assets/ui-mobile.png)

</details>

---

## Cấu trúc thư mục

```text
nguyenmmo_video_studio/
├── README.md                          # Tổng quan kỹ thuật, ảnh giao diện và hướng dẫn chạy
├── .gitignore                         # Loại trừ .env, SQLite DB, accounts/, outputs/, *.har
├── .env.example                       # Mẫu biến môi trường khởi tạo (STUDIO_ADMIN_PASSWORD)
├── requirements.txt                   # Danh sách thư viện Python theo nhóm
├── app.py                             # Entrypoint Flask chính (31 routes + đăng ký Blueprint)
│
├── studio/                            # Gói lõi của ứng dụng web
│   ├── auth.py                        # StudioAuth, StudioSessionInterface, RBAC & credit ledger
│   ├── web_guard.py                   # WebGuard middleware & bảo vệ CSRF
│   ├── video_cache.py                 # VideoCache lưu trữ và đọc thời lượng clip
│   ├── server_lifecycle.py            # Quản lý tiến trình khởi động/dừng trên Windows
│   ├── blueprints/                    # Các Flask Blueprint tính năng
│   │   ├── audio_tts.py               # Tổng hợp giọng đọc Edge-TTS & xử lý tín hiệu
│   │   ├── image_edit_api.py          # API chỉnh sửa & xuất ảnh tham chiếu
│   │   └── workflow_shuffle.py        # Ghép & xáo trộn biến thể video không sửa clip gốc
│   └── clients/                       # Tầng giao tiếp AI & phân tích kịch bản
│       ├── muse_client.py             # Muse HTTP/WebSocket + bắt tay mã hóa Noise XX
│       └── phantich.py                # Động cơ phân tích 2 lượt sinh prompt video
│
├── prompts/                           # Bộ đặc tả prompt cho động cơ phân tích
│   └── kichban.txt
├── templates/                         # Jinja2 templates (index, auth, admin, sidebar)
├── static/                            # Tài nguyên frontend (app, auth, sidebar CSS/JS)
├── tools/                             # Công cụ kiểm thử UI & chẩn đoán job
│   ├── check_ui.py                    # Playwright kiểm tra 3 viewport & xuất ảnh preview
│   └── check_luna_diag.py             # Đọc chẩn đoán JSON self-repair từ outputs/*/meta.json
└── docs/                              # Tài liệu kiến trúc & ảnh giao diện
    ├── architecture.md
    └── assets/
        ├── ui-desktop.png
        └── ui-mobile.png
```

---

## Công nghệ sử dụng

| Nhóm | Công nghệ |
| --- | --- |
| **Backend** | Python 3.10+, Flask, Jinja2, Werkzeug, SQLite3 |
| **Crypto & Realtime** | `cryptography`, `websockets` (Noise XX Handshake), `aiohttp`, `curl_cffi`, `zstandard` |
| **Media & Audio** | `edge-tts`, `Pillow`, `numpy`, `scipy`, `ffmpeg` |
| **Frontend & Testing** | Vanilla JavaScript, Responsive CSS3, `playwright` (Chromium) |

---

## Hướng dẫn cài đặt & chạy thử

### 1. Cài đặt môi trường

```bash
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env
```

### 2. Chạy kiểm thử giao diện không cần tài khoản thật

```bash
python -m playwright install chromium
python tools/check_ui.py
```

Bộ kiểm thử sử dụng template thật tại `templates/`, tài nguyên tĩnh tại `static/` và phản hồi API giả lập để xác minh 8 tab trên 3 độ rộng màn hình (`1440px`, `390px`, `320px`), kiểm tra OTP và tự động xuất lại ảnh vào `docs/assets/`.

### 3. Khởi chạy máy chủ Studio

```bash
# Lần khởi tạo cơ sở dữ liệu đầu tiên cần thiết lập STUDIO_ADMIN_PASSWORD
python app.py
```

---

## Bảo mật & quản lý cấu hình

- Không lưu mật khẩu quản trị, khóa phiên, cơ sở dữ liệu `studio.sqlite3`, thư mục `accounts/`, video đầu ra `outputs/` hay bản ghi mạng `*.har` trong Git.
- Tham số khởi tạo tài khoản quản trị đầu tiên truyền qua biến môi trường `STUDIO_ADMIN_PASSWORD` (xem [`.env.example`](.env.example)).
