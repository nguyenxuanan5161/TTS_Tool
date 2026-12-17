# Hướng dẫn Deploy Vbee TTS Tool lên VPS (`ahntts.io.vn`)

Tài liệu này hướng dẫn đẩy mã nguồn lên GitHub và triển khai ứng dụng bằng **Docker + Nginx + SSL (Let's Encrypt)** cho tên miền `ahntts.io.vn`.

---

## 1. Trỏ DNS tên miền `ahntts.io.vn` về VPS

Tại trang quản lý DNS của nhà cung cấp tên miền (`io.vn` hoặc Cloudflare), tạo 2 bản ghi **A**:

| Type | Name / Host | Value / IPv4 | Proxy (nếu dùng Cloudflare) |
| :--- | :--- | :--- | :--- |
| `A` | `@` | `<IP_VPS_CỦA_BẠN>` | DNS Only (tắt mây cam khi cấp SSL) |
| `A` | `www` | `<IP_VPS_CỦA_BẠN>` | DNS Only |

> Kiểm tra DNS đã nhận chưa bằng lệnh: `nslookup ahntts.io.vn`

---

## 2. Đẩy code lên GitHub (từ máy Windows của bạn)

Mở PowerShell tại thư mục dự án và chạy:

```powershell
git add .
git commit -m "Add VPS deployment config for ahntts.io.vn"
git push origin main
```

---

## 3. Deploy lần đầu lên VPS (Ubuntu / Debian)

SSH vào VPS của bạn với quyền `root` (hoặc tài khoản có `sudo`):

```bash
ssh root@<IP_VPS_CỦA_BẠN>
```

Clone repo và chạy script cài đặt tự động (thay `your-email@example.com` bằng email của bạn để nhận thông báo gia hạn SSL Let's Encrypt):

```bash
git clone https://github.com/nguyenxuanan5161/TTS_Tool.git /opt/vbee-tts-tool
cd /opt/vbee-tts-tool
sudo bash deploy/setup-vps.sh your-email@example.com
```

Script `deploy/setup-vps.sh` sẽ tự động làm toàn bộ các bước:
1. Cài đặt **Docker**, **Nginx**, **Certbot**.
2. Tạo file `.env` và thư mục dữ liệu (`data/`, `output/`, `logs/`, `temp/`).
3. Build & chạy container `vbee-tts-tool` (có sẵn `ffmpeg`, chạy `gunicorn` 1 worker + 8 threads tối ưu cho hàng đợi TTS & Live Console SSE).
4. Cấu hình Reverse Proxy Nginx cho `ahntts.io.vn` (hỗ trợ upload 25MB và SSE không bị buffering).
5. Cấp chứng chỉ **HTTPS SSL miễn phí** từ Let's Encrypt và tự động chuyển hướng `http://` → `https://`.

Sau khi xong, truy cập: **https://ahntts.io.vn**

> Nếu bước cấp SSL bị bỏ qua do DNS chưa kịp cập nhật, sau khi DNS nhận hãy chạy lại:
> ```bash
> sudo certbot --nginx -d ahntts.io.vn -d www.ahntts.io.vn --redirect
> ```

---

## 4. [Khuyến nghị] Bật mật khẩu bảo vệ trang web

Vì ứng dụng lưu token Vbee trên server (`data/tokens.json`), bạn **nên bật mật khẩu Nginx Basic Auth** để tránh người lạ truy cập `https://ahntts.io.vn` và dùng hết quota tài khoản của bạn:

```bash
sudo apt-get install -y apache2-utils
sudo htpasswd -c /etc/nginx/.htpasswd_ahntts admin
```

Sau đó mở file `/etc/nginx/sites-available/ahntts.io.vn`, bỏ dấu `#` ở 2 dòng:

```nginx
auth_basic "Vbee TTS Studio - Đăng nhập";
auth_basic_user_file /etc/nginx/.htpasswd_ahntts;
```

Kiểm tra và tải lại Nginx:

```bash
sudo nginx -t && sudo systemctl reload nginx
```

---

## 5. Cấu hình tự động Deploy mỗi khi `git push` (GitHub Actions)

File `.github/workflows/deploy.yml` đã được thiết lập sẵn. Để GitHub tự động cập nhật VPS mỗi khi bạn push lên nhánh `main`:

1. Vào repo GitHub → **Settings → Secrets and variables → Actions → New repository secret**.
2. Thêm các secret sau:
   - `VPS_HOST`: Địa chỉ IP của VPS (ví dụ `103.x.x.x`).
   - `VPS_USER`: Tên user SSH (ví dụ `root`).
   - `VPS_SSH_KEY`: Nội dung **private key** SSH (tương ứng với public key đã nằm trong `~/.ssh/authorized_keys` trên VPS).
   - `VPS_PORT` *(tùy chọn)*: Cổng SSH nếu bạn đổi khác `22`.

Nếu chưa cấu hình secrets, workflow vẫn sẽ chạy bài test tự động mà không báo lỗi.

---

## 6. Các lệnh quản trị nhanh trên VPS

```bash
# Xem log ứng dụng trực tiếp
cd /opt/vbee-tts-tool && docker compose logs -f

# Cập nhật thủ công từ GitHub
cd /opt/vbee-tts-tool && bash deploy/update.sh

# Khởi động lại ứng dụng
cd /opt/vbee-tts-tool && docker compose restart

# Kiểm tra trạng thái hoạt động
curl -s https://ahntts.io.vn/health

# Sao lưu dữ liệu (database + token + config)
tar -czf ~/vbee-backup-$(date +%F).tar.gz -C /opt/vbee-tts-tool data
```

---

## 7. (Tùy chọn) Chạy không dùng Docker bằng `systemd`

Nếu VPS của bạn có cấu hình rất thấp và muốn chạy trực tiếp bằng Python venv:

```bash
sudo apt-get update && sudo apt-get install -y python3 python3-venv ffmpeg nginx certbot python3-certbot-nginx
cd /opt/vbee-tts-tool
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
sudo cp deploy/systemd/vbee-tts.service /etc/systemd/system/vbee-tts.service
sudo systemctl daemon-reload
sudo systemctl enable --now vbee-tts
```
