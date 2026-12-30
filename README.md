# EchoGate

Cổng trung gian đứng giữa ứng dụng và các dịch vụ bên ngoài. Bản hiện tại làm chặng đầu của lộ trình: **chuyển tiếp HTTP, có streaming**.

## Chạy

Cần Python 3.11 trở lên và [uv](https://docs.astral.sh/uv/).

```bash
cp echogate.example.toml echogate.toml
uv run echogate
curl http://127.0.0.1:8080/httpbin/get
```

Trên Windows, chỉ cần Python, không cần uv: bấm đúp `setup.bat` để tạo `.venv`, kiểm tra và cài thư viện, rồi bấm đúp `run.bat` để chạy. Sau khi kéo code mới về, chạy lại `setup.bat` để cài thư viện mới thêm.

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

## Giới hạn

- Cổng chưa có xác thực và mặc định chỉ nghe ở `127.0.0.1`. Đừng mở ra mạng ngoài.
- Terminal chỉ in method, đường dẫn, status và thời gian. Chưa ghi input/output, chưa cache.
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
- `app.py`: ghép thành ứng dụng FastAPI
