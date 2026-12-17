# Vbee TTS Tool — Studio Cục Bộ (Local Web UI)

Hệ thống công cụ chuyển văn bản thành giọng nói (TTS) Vbee chạy cục bộ trên `127.0.0.1`, tích hợp quản lý token Keycloak tự động gia hạn, hàng đợi xử lý hàng loạt, tách đoạn thông minh, ghép file MP3 bằng `ffmpeg`, Console đa tab trực tiếp và ghi log xoay vòng có che dữ liệu nhạy cảm.

## 1. Tính năng nổi bật
- **Xác thực & Token (Keycloak Auto-Refresh):**
  - Đọc hạn `exp` từ JWT cục bộ, hiển thị trạng thái kết nối và đồng hồ đếm ngược trên thanh tiêu đề.
  - Chủ động gia hạn trước khi hết hạn và tự động `401 -> refresh -> retry` (có khóa `mutex` chống gọi chồng chéo khi chạy song song).
  - Lưu token tách biệt tại `data/tokens.json` theo cơ chế **atomic write** và hỗ trợ nhiều **profile**.
- **Tạo giọng Single & Hàng loạt (Batch):**
  - Nhập văn bản trực tiếp hoặc nạp file `.txt`, `.docx`, `.csv`, `.xlsx`.
  - Tách đoạn thông minh theo câu/đoạn không cắt ngang từ; tự động ghép thành 1 file `.mp3` qua `ffmpeg` (nếu thiếu `ffmpeg` sẽ tự cảnh báo và giữ các đoạn lẻ trong `output/`).
  - Hỗ trợ lưu **Preset giọng đọc** và **Từ điển thay thế phát âm**.
- **Hàng đợi & Kho file:**
  - Tạm dừng / Tiếp tục / Hủy / Thử lại từng mục hoặc toàn bộ; cấu hình độ trễ chống rate-limit và retry có Exponential Backoff.
  - Tự khôi phục các job bị gián đoạn khi tắt máy đột ngột về trạng thái `Gián đoạn`.
  - Nghe thử trực tiếp (tua, chỉnh tốc độ 0.75x–2.0x), mở thư mục chứa file, tải lẻ hoặc nén `.zip` hàng loạt.
- **Giao diện Light Theme, Custom Modal & Dockable Console:**
  - Không dùng `alert()`/`confirm()`/`prompt()` mặc định của trình duyệt.
  - Modal xác nhận xóa hỗ trợ tùy chọn **"Xóa luôn file âm thanh trên ổ đĩa"**.
  - Console kéo đổi chiều cao / phóng to toàn màn hình gồm 5 tab: *Live App Console (SSE)*, *API / HTTP Inspector*, *Queue & Worker Monitor*, *Auth & Token Events*, và *Quick Diagnostics* (whitelist lệnh an toàn).

## 2. Cài đặt & Khởi chạy

### Yêu cầu
- Python 3.10 trở lên.
- (Khuyến nghị) Cài đặt `ffmpeg` vào PATH để tự động ghép các đoạn dài thành 1 file `.mp3` duy nhất.

### Cách chạy nhanh trên Windows
Nháy đúp file `run.bat` hoặc mở PowerShell tại thư mục `vbee-tts-tool`:
```powershell
pip install -r requirements.txt
python run.py
```
Ứng dụng mặc định chạy tại `http://127.0.0.1:5055` (nếu cổng 5055 đang bận sẽ tự động chuyển sang cổng trống tiếp theo và thông báo rõ trên màn hình).

## 3. Hướng dẫn lấy & cập nhật Token Vbee
1. Đăng nhập vào `https://studio.vbee.vn/` trên trình duyệt.
2. Mở **DevTools (F12) → tab Network**:
   - Tìm một request tới `vbee.vn/api/v1/...` → copy header `Authorization` (`Bearer eyJ...`) dán vào ô **Access Token** trong mục **Quản lý Token**.
   - Tìm request tới `accounts.vbee.vn/api/v1/auth/refresh-token` (hoặc tab Application → Cookies) → lấy giá trị cookie `aivoice_refresh_token` dán vào ô **Refresh Token**, và copy JSON ở tab Payload (nếu có) vào ô **Refresh Payload JSON**.
3. Bấm **Lưu Token** rồi bấm **Kiểm tra kết nối / Test Token**.
*(Tùy chọn nâng cao: nếu muốn tự động bắt token bằng trình duyệt, bạn có thể tham khảo hướng dẫn Playwright từ script gốc `test_token.py`.)*

## 4. Chạy kiểm thử (Unit & Smoke Tests)
```powershell
python -m unittest discover -s tests -v
```

## 5. Đóng gói thành file `.exe` offline (PyInstaller)
```powershell
pip install pyinstaller
pyinstaller --noconfirm --onedir --name "VbeeTTSTool" --add-data "frontend;frontend" --add-data "config;config" run.py
```

## 6. Xử lý lỗi thường gặp
- **Lỗi 401 Unauthorized:** Bấm **Làm mới token ngay** trong mục *Quản lý Token*. Nếu `refresh_token` đã quá hạn (~30 ngày), hãy lấy lại token mới từ trình duyệt và dán vào UI.
- **Không ghép được thành 1 file MP3:** Cài đặt `ffmpeg` vào PATH hoặc nhập đường dẫn `ffmpeg.exe` trong mục **Cài đặt → Đường dẫn ffmpeg**.
- **Trùng cổng 5055:** Ứng dụng tự động dò cổng trống kế tiếp (`5056`, `5057`...) và in địa chỉ mới ra terminal.
