# EchoGate

Cổng trung gian đứng giữa ứng dụng và các dịch vụ bên ngoài. Bản hiện tại có: **chuyển tiếp HTTP có streaming**, **ghi log**, **cache** và **trang web** để xem log, bật tắt cache.

## Chạy

Cần Python 3.11 trở lên và [uv](https://docs.astral.sh/uv/).

```bash
cp echogate.example.toml echogate.toml
uv run echogate
curl http://127.0.0.1:8080/httpbin/get
```

Trên Windows, chỉ cần Python, không cần uv: bấm đúp `setup.bat` để tạo `.venv`, kiểm tra và cài thư viện, rồi bấm đúp `run.bat` để chạy. Sau khi kéo code mới về, chạy lại `setup.bat` để cài thư viện mới thêm.

Mỗi route trong `echogate.toml` ứng với một dịch vụ. Ứng dụng chỉ cần đổi địa chỉ gốc, ví dụ `https://api.github.com` thành `http://127.0.0.1:8080/github`.

Mở <http://127.0.0.1:8080/_echogate/> để xem log và bật tắt cache.

## Trang web

`/_echogate/` chạy ngay trong cổng, không cần cài thêm gì:

- **Tìm log** trong đường dẫn, header và nội dung hai chiều, không phân biệt hoa thường; lọc theo dịch vụ, trạng thái cache hoặc chỉ xem lỗi. Từ khoá được tìm nguyên cụm.
- **Copy** cả dòng log, hoặc riêng từng header, body.
- **Bật tắt cache** cho tất cả hoặc từng dịch vụ, và xoá cache. Giống lệnh ở phần Cache, trạng thái bật tắt trở về theo cấu hình khi khởi động lại.
- **Số liệu 24 giờ qua:** số request, tỉ lệ trúng cache, độ trễ trung vị của dịch vụ và của cache.

Log hiển thị là bản đã che. Trang chỉ mở được bằng `localhost`, địa chỉ IP hoặc đúng `host` trong cấu hình; tên miền khác bị từ chối để trang web lạ không đọc được log.

API đứng sau trang: `GET /_echogate/logs` (`q`, `route`, `cache`, `failed`, `before`, `after`, `limit`), `GET /_echogate/logs/<id>`, `GET /_echogate/stats`.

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
- `cache`: `hit` (trả từ cache, `ttfb_ms` để trống), `miss` (đã tìm nhưng không có, phải gọi upstream), `bypass` (không dùng cache).
- `error` là mã ở bảng trên, hoặc `client_disconnected`, `upstream_disconnected`, `internal_error`.
- `request_body_state` và `response_body_state`: `full`, `empty`, `truncated` (chỉ có phần đầu, theo `max_body_bytes`), `binary` (không phải văn bản, không lưu nội dung), `encoded` (nén kiểu không đọc được như `br`, `zstd`, không lưu nội dung).
- `started_at` là giờ UTC.

Trước khi ghi, cổng thay bằng `***`:

- Giá trị của trường có tên như `password`, `secret`, `*_token`, `api_key`, `Authorization`, `Cookie`, ở header, query, JSON, form, multipart và XML. `max_tokens`, `total_tokens` không bị che.
- Chuỗi có dạng khoá quen thuộc ở bất kỳ đâu: JWT, `Bearer ...`, `sk-...`, `ghp_...`, khoá riêng PEM.
- Các tên khai báo thêm trong `mask`.

Bí mật nằm trong văn bản tự do, không có tên trường và không có dạng quen thuộc, sẽ không bị nhận ra. File log được tạo với quyền chỉ chủ file đọc được; vẫn nên coi nó là dữ liệu nhạy cảm.

## Cache

Gặp lại đúng request cũ khi cache còn hạn, cổng trả ngay kết quả đã lưu. Phản hồi có header `x-echogate-cache: hit` hoặc `miss`.

**Thế nào là cùng request:** cùng route, method, đường dẫn, query, body và mọi header, kể cả `Authorization`, `Cookie` và header tự đặt như `X-Tenant`. Vì vậy hai người dùng có thông tin đăng nhập khác nhau không dùng chung kết quả. Các request không mang thông tin nhận dạng nào thì dùng chung. Chỉ bỏ qua `User-Agent`, `Cache-Control`, `Pragma`, `Content-Length` và các header truy vết như `X-Request-Id`, `traceparent`.

**Khi nào được lưu:** mặc định chỉ `GET` có mã 200, trong 300 giây. Không lưu nếu phản hồi có `Set-Cookie`, là `text/event-stream`, lớn hơn `max_entry_bytes`, hoặc upstream yêu cầu không lưu (`no-store`, `no-cache`, đã hết hạn). `max-age` và `Expires` của upstream có thể rút ngắn thời hạn, không kéo dài.

**Khi nào bị xoá sớm:** `POST`, `PUT`, `PATCH`, `DELETE` thành công xoá các bản đã lưu của đúng đường dẫn đó. Đường dẫn khác, ví dụ danh sách chứa mục vừa sửa, vẫn giữ tới khi hết hạn.

**Từng request:** gửi `Cache-Control: no-cache` để lấy bản mới và lưu lại, `no-store` để bỏ qua cache.

**Bật tắt khi cổng đang chạy:**

```bash
curl http://127.0.0.1:8080/_echogate/cache                                    # trạng thái, số mục, dung lượng
curl -X PUT -H 'content-type: application/json' -d '{"enabled": false}' http://127.0.0.1:8080/_echogate/cache          # tắt tất cả
curl -X PUT -H 'content-type: application/json' -d '{"enabled": false}' http://127.0.0.1:8080/_echogate/cache/github   # tắt một route
curl -X DELETE http://127.0.0.1:8080/_echogate/cache                          # xoá hết
```

Tắt không xoá dữ liệu: bật lại thì các mục còn hạn dùng tiếp. Khởi động lại cổng thì trạng thái bật tắt trở về theo file cấu hình.

Phản hồi được lưu **nguyên văn, không che** trong `echogate-cache.db` (chỉ chủ file đọc được), vì ứng dụng cần nhận đúng nội dung gốc. Thông tin đăng nhập trong request chỉ nằm ở dạng băm. Dịch vụ trả về dữ liệu quá nhạy cảm thì đặt `cache = false`.

## Giới hạn

- Cổng chưa có xác thực và mặc định chỉ nghe ở `127.0.0.1`. Đừng mở ra mạng ngoài: ai vào được cổng cũng xem được log.
- Trang web của một dịch vụ mở qua cổng (`/<route>/...`) có cùng địa chỉ gốc với trang log, nên JavaScript của nó đọc được log. Chỉ khai báo dịch vụ mà bạn tin tưởng.
- Request giống nhau đến cùng lúc khi chưa có cache thì mỗi request vẫn gọi upstream một lần.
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
- `cache.py`: khoá, thời hạn và nơi lưu cache
- `logs.py`: tìm và đọc log
- `admin.py`, `ui/`: trang web và API dưới `/_echogate`
- `app.py`: ghép thành ứng dụng FastAPI
