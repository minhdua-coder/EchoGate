# EchoGate

Cổng trung gian đứng giữa ứng dụng và các dịch vụ bên ngoài. Bản hiện tại làm hai chặng đầu của lộ trình: **chuyển tiếp HTTP có streaming** và **ghi log**.

## Chạy

Cần Python 3.11 trở lên và [uv](https://docs.astral.sh/uv/).

```bash
cp echogate.example.toml echogate.toml
uv run echogate
curl http://127.0.0.1:8080/httpbin/get
```

Mỗi route trong `echogate.toml` ứng với một dịch vụ. Ứng dụng chỉ cần đổi địa chỉ gốc, ví dụ `https://api.github.com` thành `http://127.0.0.1:8080/github`.

## Hành vi

- Mọi method, query, header và body được giữ nguyên, trừ `Host`, `Expect` và các header chỉ dùng cho một chặng kết nối (`Connection`, `Transfer-Encoding`, `Proxy-Authorization`...).
- Body được stream cả hai chiều, không gom vào bộ nhớ.
- Redirect trong cùng dịch vụ được viết lại để tiếp tục đi qua cổng.
- Lỗi do cổng sinh ra có header `x-echogate-error`:

| Mã | Giá trị | Khi nào |
| --- | --- | --- |
| 400 | `invalid_path` | Đường dẫn chứa `.` hoặc `..` |
| 404 | `unknown_route` | Route không có trong cấu hình |
| 502 | `upstream_unreachable` | Không kết nối được tới dịch vụ |
| 504 | `upstream_timeout` | Dịch vụ không phản hồi kịp |

- `GET /_echogate/health` trả `{"status": "ok"}`.

## Log

Mỗi request thành một dòng trong bảng `exchanges` của file SQLite `echogate.db`. Đọc được ngay khi cổng đang chạy:

```bash
sqlite3 -box echogate.db "SELECT id, started_at, method, path, status, error, cache, round(duration_ms) AS ms FROM exchanges ORDER BY id DESC LIMIT 20"
sqlite3 echogate.db "SELECT request_body, response_body FROM exchanges WHERE id = 1"
```

- `ttfb_ms` là thời gian tới lúc nhận header của upstream, `duration_ms` là tới lúc gửi xong phản hồi.
- `cache` hiện luôn là `bypass`, để sẵn cho chặng cache.
- `error` là mã ở bảng trên, hoặc `client_disconnected`, `upstream_disconnected`, `internal_error`.
- `request_body_state` và `response_body_state`: `full`, `empty`, `truncated` (chỉ có phần đầu, theo `max_body_bytes`), `binary` (không phải văn bản, không lưu nội dung), `encoded` (nén kiểu không đọc được như `br`, `zstd`, không lưu nội dung).
- `started_at` là giờ UTC.

Trước khi ghi, cổng thay bằng `***`:

- Giá trị của trường có tên như `password`, `secret`, `*_token`, `api_key`, `Authorization`, `Cookie`, ở header, query, JSON, form, multipart và XML. `max_tokens`, `total_tokens` không bị che.
- Chuỗi có dạng khoá quen thuộc ở bất kỳ đâu: JWT, `Bearer ...`, `sk-...`, `ghp_...`, khoá riêng PEM.
- Các tên khai báo thêm trong `mask`.

Bí mật nằm trong văn bản tự do, không có tên trường và không có dạng quen thuộc, sẽ không bị nhận ra. File log được tạo với quyền chỉ chủ file đọc được; vẫn nên coi nó là dữ liệu nhạy cảm.

## Giới hạn

- Cổng chưa có xác thực và mặc định chỉ nghe ở `127.0.0.1`. Đừng mở ra mạng ngoài.
- Chưa cache.
- Log không tự xoá dòng cũ, file sẽ lớn dần.
- Không chuyển tiếp WebSocket.
- `Path` và `Domain` trong `Set-Cookie` không được viết lại.

## Phát triển

```bash
uv run pytest
uv run ruff check
```

- `config.py`: đọc cấu hình
- `headers.py`: lọc header, viết lại redirect
- `proxy.py`: chuyển tiếp và xử lý lỗi
- `masking.py`: che password, token
- `recorder.py`: ghi log vào SQLite
- `app.py`: ghép thành ứng dụng FastAPI
