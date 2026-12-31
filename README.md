# EchoGate

Cổng trung gian đứng giữa ứng dụng và các dịch vụ bên ngoài. Bản hiện tại có: **chuyển tiếp HTTP có streaming**, nhận cả **HTTPS**, **ghi log**, **cache**, **LLM** (Microsoft Foundry và các dịch vụ khác), **Azure Blob Storage** có lưu file, và **trang web** để xem log, bật tắt cache, sửa output của LLM.

## Chạy

Cần Python 3.11 trở lên và [uv](https://docs.astral.sh/uv/).

```bash
cp echogate.example.toml echogate.toml
uv run echogate
curl http://127.0.0.1:8080/httpbin/get
```

Trên Windows, chỉ cần Python, không cần uv: bấm đúp `setup.bat` để tạo `.venv`, kiểm tra và cài thư viện, rồi bấm đúp `run.bat` để chạy. Sau khi kéo code mới về, chạy lại `setup.bat` để cài thư viện mới thêm.

Mỗi route trong `echogate.toml` ứng với một dịch vụ. Ứng dụng chỉ cần đổi địa chỉ gốc, ví dụ `https://api.github.com` thành `http://127.0.0.1:8080/github`.

Mở <http://127.0.0.1:8080/_echogate/> để xem log và bật tắt cache, hoặc <http://127.0.0.1:8080/_echogate/ui> để dùng giao diện mới nhất trên GitHub Pages.

## HTTPS

Cổng nhận HTTP và HTTPS cùng lúc ở hai port, chung route, log, cache và trang web. Gọi trong cùng một máy thì HTTP là đủ; HTTPS dành cho ứng dụng bắt buộc địa chỉ `https://`.

1. Tạo chứng chỉ. Windows: bấm đúp `https.bat`, không cần quyền admin, chọn *Yes* nếu Windows hỏi về "EchoGate local CA". Hệ điều hành khác: `uv run --extra https python -m echogate.certs`.
2. Thêm vào mục `[server]` của `echogate.toml` rồi khởi động lại cổng:

```toml
https_port = 8443
```

3. Ứng dụng gọi `https://localhost:8443/<route>/...`.

**Để ứng dụng tin chứng chỉ:** trên Windows, trình duyệt Edge, Chrome và ứng dụng .NET dùng danh sách tin cậy của Windows nên không phải làm gì thêm sau `https.bat`. Các loại khác khai báo file `certs/echogate-ca.crt`:

| Ứng dụng | Cách khai báo |
| --- | --- |
| Python `httpx`, SDK OpenAI và Anthropic | `OpenAI(http_client=httpx.Client(verify=ssl.create_default_context(cafile=".../echogate-ca.crt")), ...)` |
| Python `requests` | `requests.get(url, verify=".../echogate-ca.crt")` |
| Node.js | biến môi trường `NODE_EXTRA_CA_CERTS` |
| curl | `--cacert .../echogate-ca.crt` |

- Chứng chỉ dùng được 824 ngày, cho `localhost`, `127.0.0.1`, `::1` và `host` trong cấu hình. Cần thêm địa chỉ khác thì ghi sau lệnh, ví dụ `https.bat 192.168.1.5`. Chạy lại khi sắp hết hạn; còn dùng được thì chứng chỉ cũ được giữ nguyên.
- Khoá của CA bị bỏ ngay sau khi ký, nên không ai dùng nó để giả trang web khác được. `certs/echogate.key` là khoá riêng của cổng: không gửi cho ai, thư mục `certs/` đã nằm trong `.gitignore`.
- Có chứng chỉ do công ty cấp thì đặt `tls_cert` và `tls_key` (file PEM, khoá không đặt mật khẩu) trong `[server]`, không cần `https.bat`.

## Trang web

`/_echogate/` chạy ngay trong cổng, không cần cài thêm gì. Cùng giao diện đó còn có trên GitHub Pages, xem [bên dưới](#giao-diện-trên-github-pages).

- **Tìm log** trong đường dẫn, header và nội dung hai chiều, không phân biệt hoa thường; lọc theo dịch vụ, trạng thái cache hoặc chỉ xem lỗi. Từ khoá được tìm nguyên cụm.
- **Request cổng gửi tới dịch vụ**: địa chỉ đầy đủ và header thật, ghi lại đúng lúc gửi.
- **Copy** cả dòng log, hoặc riêng từng header, body.
- **Copy curl** của request như cổng đã gửi tới dịch vụ, với địa chỉ thật thay cho `127.0.0.1`. Có bản cho Command Prompt và bản cho bash, không có bản cho PowerShell. Khoá không được lưu trong log nên phải tự điền vào chỗ `THAY_KHOA_VAO_DAY`. Body quá dài so với giới hạn 8191 ký tự của Command Prompt thì trang cho tải thành file để lệnh đọc từ thư mục Downloads.
- **Thực hiện lại** một request: cổng gửi lại đúng request đó tới dịch vụ, không lấy từ cache, và ghi thành dòng log mới. Xem [bên dưới](#thực-hiện-lại-request).
- **Bật tắt cache** cho tất cả hoặc từng dịch vụ, và xoá cache. Giống lệnh ở phần Cache, trạng thái bật tắt trở về theo cấu hình khi khởi động lại.
- **Copy input và sửa output của LLM**, xem phần LLM.
- **Dashboard:** số lần gọi, tỉ lệ lấy từ cache và thời gian xử lý theo khoảng thời gian tự chọn, xem [bên dưới](#dashboard).
- **Số liệu 24 giờ qua:** số request, tỉ lệ trúng cache, độ trễ trung vị của dịch vụ và của cache.

Log hiển thị là bản đã che, trừ input gốc của LLM. Trang chỉ mở được bằng `localhost`, địa chỉ IP hoặc đúng `host` trong cấu hình; tên miền khác bị từ chối để trang web lạ không đọc được log.

API đứng sau trang: `GET /_echogate/logs` (`q`, `route`, `cache`, `failed`, `before`, `after`, `limit`), `GET /_echogate/logs/<id>`, `GET /_echogate/logs/<id>/curl`, `PUT /_echogate/logs/<id>/replay`, `GET`, `PUT` và `DELETE /_echogate/logs/<id>/llm`, `GET /_echogate/stats`, `GET /_echogate/usage` (`since`, `until`, `route`, `method`, `api`, `offset`).

### Dashboard

Bấm *Dashboard* trong trang web, chọn khoảng thời gian (có sẵn từ 1 giờ tới toàn bộ log, hoặc tự chọn giờ bắt đầu và kết thúc). Bảng cuối trang liệt kê từng dịch vụ; bấm một dịch vụ để xem từng API, bấm một API để xem riêng nó. Mọi số trên trang theo đúng khoảng và phạm vi đang chọn.

| Số | Nghĩa |
| --- | --- |
| Lấy từ cache | Số lần `hit` trên **mọi** lần gọi, kể cả `bypass`. Ô *Trúng cache* ở trang log chỉ tính trên `hit` và `miss` nên có thể cao hơn |
| Trung vị, P95 | Thời gian xử lý của những lần dịch vụ có trả lời, không tính lần lấy từ cache. 95% lần gọi nhanh hơn P95 |
| Tổng chờ | Cộng thời gian mọi lần không lấy từ cache, kể cả lần chờ rồi báo lỗi. Sắp xếp theo cột này để thấy chỗ đáng tối ưu nhất |
| Cache đỡ được | Ước tính: số lần từ cache nhân với chênh lệch trung vị giữa gọi dịch vụ và lấy từ cache, tính riêng từng API |

Lần bấm *Thực hiện lại* cũng được tính. Số liệu lấy từ file log, nên xoá log là mất.

### Thực hiện lại request

- Khoá trong log đã bị che, nên cổng giữ request gốc của các lượt gần đây **trong bộ nhớ**, tổng cộng tối đa 64 MB, không ghi xuống ổ đĩa. Tắt cổng là mất.
- Sau khi khởi động lại, dòng log cũ chỉ thực hiện lại được nếu không có khoá và log giữ đủ body. Khi đó JSON được gửi lại đúng giá trị nhưng khoảng trắng có thể khác. Không được thì trang nói rõ lý do, hãy gọi lại một lần từ ứng dụng.
- Body lớn hơn 8 MB không thực hiện lại được.
- Khoá, token hoặc SAS đã hết hạn thì dịch vụ sẽ từ chối như khi ứng dụng tự gửi lại.
- Kết quả mới thay bản trong cache nếu route đang bật cache, trừ output LLM bạn đã sửa.
- `POST`, `PUT`, `PATCH`, `DELETE` phải bấm hai lần, vì có thể ghi dữ liệu thêm lần nữa. Lời gọi LLM thì không, nhưng vẫn tính phí.
- Stream không kết thúc sẽ bị ngắt sau 10 phút.

## Giao diện trên GitHub Pages

Giao diện nằm riêng trong thư mục `ui/`. Mỗi lần `ui/` thay đổi trên `main`, workflow `pages.yml` đưa nó lên GitHub Pages, nên sửa giao diện không cần cập nhật hay khởi động lại cổng. Log đi thẳng từ cổng tới trình duyệt trên cùng máy, không qua GitHub.

**Bật một lần:** *Settings > Pages > Source: GitHub Actions*, rồi chạy lại workflow trong tab *Actions*.

**Mở:** `http://127.0.0.1:<port>/_echogate/ui`, hoặc nút *Mở bản GitHub Pages* trong trang của cổng. Edge và Chrome hỏi quyền truy cập mạng cục bộ ở lần đầu, chọn *Cho phép*. Cổng khởi động lại thì mở lại bằng địa chỉ này.

- Cổng chỉ nhận lời gọi từ trang khác khi đúng địa chỉ `ui_url` **và** có khoá. Khoá chỉ được trao khi bạn tự mở giao diện từ cổng, nằm trong phần `#` của địa chỉ, chỉ được giữ trong tab đó và đổi mỗi lần cổng khởi động. Mọi trang GitHub Pages của một tài khoản có chung origin, nên chỉ xét origin là chưa đủ.
- Ai đẩy được code lên `main` cũng đổi được trang này, và trang đọc được log khi bạn mở nó. Đặt `ui_url = ""` trong `[server]` để tắt, trang trong cổng vẫn dùng bình thường.
- Bản fork đặt `ui_url` là địa chỉ GitHub Pages của mình.
- Mạng hoặc trình duyệt chặn GitHub Pages hay quyền truy cập mạng cục bộ thì dùng `/_echogate/`.
- Trên GitHub Pages, giao diện có thể mới hơn cổng đang chạy. Khi sửa `ui/`, đừng coi một API mới là chắc chắn có.

**Sửa giao diện trên máy:** đặt `ui_url = "http://localhost:5500/"`, chạy `python -m http.server 5500 -d ui`, rồi mở `/_echogate/ui`.

## Hành vi

- Mọi method, query, header và body được giữ nguyên, trừ `Host`, `Expect` và các header chỉ dùng cho một chặng kết nối (`Connection`, `Transfer-Encoding`, `Proxy-Authorization`...). Phản hồi còn bỏ `Strict-Transport-Security` và `Alt-Svc`, vì chúng nói về tên miền của dịch vụ, không phải của cổng.
- Body được stream cả hai chiều, không gom vào bộ nhớ.
- Redirect trong cùng dịch vụ được viết lại để tiếp tục đi qua cổng.
- Lỗi do cổng sinh ra có header `x-echogate-error`:

| Mã | Giá trị | Khi nào |
| --- | --- | --- |
| 400 | `invalid_path` | Đường dẫn chứa `.` hoặc `..` |
| 404 | `unknown_route` | Route không có trong cấu hình |
| 502 | `upstream_unreachable` | Không kết nối được tới dịch vụ, `message` ghi rõ vì sao: DNS, proxy, bị từ chối... |
| 502 | `upstream_certificate` | Không tin được chứng chỉ HTTPS của dịch vụ |
| 502 | `upstream_disconnected` | Kết nối đứt sau khi đã mở, dịch vụ có thể đã nhận request |
| 504 | `upstream_connect_timeout` | Quá hạn khi mở kết nối |
| 504 | `upstream_timeout` | Dịch vụ không phản hồi kịp, có thể đã nhận request |

Với `upstream_unreachable`, `upstream_certificate` và `upstream_connect_timeout`, request chắc chắn chưa được gửi tới dịch vụ.

- Chứng chỉ HTTPS của dịch vụ luôn được kiểm tra. Trên Windows, cổng để Windows kiểm tra, nên tin cả CA mà công ty cài vào máy và tự tải chứng chỉ trung gian khi dịch vụ gửi thiếu. Hệ điều hành khác dùng danh sách `certifi`, hoặc file PEM trong biến môi trường `SSL_CERT_FILE`.
- `GET /_echogate/health` trả `{"status": "ok"}`.

## Log

Mỗi request thành một dòng trong bảng `exchanges` của file SQLite `echogate.db`. Đọc được ngay khi cổng đang chạy:

```bash
sqlite3 -box echogate.db "SELECT id, started_at, method, path, status, error, cache, round(duration_ms) AS ms FROM exchanges ORDER BY id DESC LIMIT 20"
sqlite3 echogate.db "SELECT request_body, response_body FROM exchanges WHERE id = 1"
```

- `ttfb_ms` là thời gian tới lúc nhận header của upstream, `duration_ms` là tới lúc gửi xong phản hồi.
- `cache`: `hit` (trả từ cache, `ttfb_ms` để trống), `miss` (đã tìm nhưng không có, phải gọi upstream), `bypass` (không dùng cache).
- `error` là mã ở bảng trên, hoặc `client_disconnected`, `internal_error`. `upstream_disconnected` còn dùng khi đứt giữa lúc trả lời.
- `request_body_state` và `response_body_state`: `full`, `empty`, `truncated` (chỉ có phần đầu, theo `max_body_bytes`), `binary` (không phải văn bản, không lưu nội dung), `encoded` (nén kiểu không đọc được như `br`, `zstd`, không lưu nội dung).
- `sent_url`, `sent_headers` là địa chỉ và header cổng gửi tới dịch vụ (hoặc định gửi, nếu lỗi khi kết nối), còn `path`, `query`, `request_headers` là những gì ứng dụng gửi tới cổng. Body hai bên giống hệt nhau. Để trống khi trả từ cache, gọi qua LiteLLM hoặc dòng log có từ bản cũ.
- `replay_of` là id của dòng log được thực hiện lại, để trống khi do ứng dụng gọi.
- `started_at` là giờ UTC.
- Bảng `cache_notes` (cùng `id`) ghi vì sao không dùng được cache: `why` là lý do không tìm trong cache, `saved` là `saved` hoặc lý do không lưu phản hồi, `parts` là dấu vân tay của từng thành phần trong khoá cache.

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

**Vì sao không trúng cache:** trong trang log, bấm *Gom theo API* rồi mở một API. Trang này nói lý do của từng lần gọi, phần nào của request đổi giữa các lần, và so sánh hai lần bất kỳ tới từng trường JSON của request lẫn kết quả. Các nguyên nhân hay gặp:

| Lý do | Cách xử lý |
| --- | --- |
| Gọi bằng `POST` | Thêm `cache_methods = ["GET", "POST"]` cho route, chỉ khi `POST` của dịch vụ đó không ghi dữ liệu |
| Hết hạn | Tăng `cache_ttl` của route |
| Một header hoặc trường đổi ở mỗi lần gọi | Bỏ phần đó ở ứng dụng nếu không cần |
| Dịch vụ yêu cầu không lưu, có `Set-Cookie`, hoặc không trả mã 200 | Không cache được ở route HTTP thường |

Số và mã trong đường dẫn được gộp thành `{id}`, còn với Azure Blob thì mỗi container là một nhóm. Chỉ xét 3000 dòng log gần nhất. Token đã che vẫn biết được có đổi hay không nhờ dấu vân tay: HMAC với khoá ngẫu nhiên nằm trong file cache, nên chỉ có file log thì không dò ngược ra token được. Dòng log ghi trước khi có tính năng này không có lý do, nhưng vẫn so sánh được.

**Bật tắt khi cổng đang chạy:**

```bash
curl http://127.0.0.1:8080/_echogate/cache                                    # trạng thái, số mục, dung lượng
curl -X PUT -H 'content-type: application/json' -d '{"enabled": false}' http://127.0.0.1:8080/_echogate/cache          # tắt tất cả
curl -X PUT -H 'content-type: application/json' -d '{"enabled": false}' http://127.0.0.1:8080/_echogate/cache/github   # tắt một route
curl -X DELETE http://127.0.0.1:8080/_echogate/cache                          # xoá hết, trừ output LLM đã sửa
```

Tắt không xoá dữ liệu: bật lại thì các mục còn hạn dùng tiếp. Khởi động lại cổng thì trạng thái bật tắt trở về theo file cấu hình.

Phản hồi được lưu **nguyên văn, không che** trong `echogate-cache.db` (chỉ chủ file đọc được), vì ứng dụng cần nhận đúng nội dung gốc. Thông tin đăng nhập trong request chỉ nằm ở dạng băm. Dịch vụ trả về dữ liệu quá nhạy cảm thì đặt `cache = false`.

## LLM

Khai báo route với `llm = true`. Với Microsoft Foundry:

```toml
[routes.foundry]
upstream = "https://<resource>.services.ai.azure.com"
llm = true
```

Ứng dụng giữ nguyên khoá, tên deployment và code, chỉ đổi địa chỉ:

```python
OpenAI(base_url="http://127.0.0.1:8080/foundry/openai/v1", api_key=...)       # các model dùng API kiểu OpenAI
AnthropicFoundry(base_url="http://127.0.0.1:8080/foundry/anthropic", api_key=...)   # Claude
```

Dùng được cả khoá API lẫn Entra ID, cả địa chỉ cũ `/openai/deployments/<tên>/...?api-version=...`. Nhà cung cấp khác có API Chat Completions, Responses, Messages (Anthropic) hoặc Gemini cũng khai báo như vậy.

**Khác với route HTTP thường:**

- Chỉ cache lời gọi sinh nội dung và embeddings, kể cả stream. Các đường dẫn khác như `files`, `models` chỉ được chuyển tiếp. Câu trả lời bị đứt hoặc báo lỗi giữa chừng không được lưu.
- Thời hạn theo `cache_ttl` hoặc `ttl`, không theo `Cache-Control` của nhà cung cấp.
- Khoá cache bỏ qua các header đổi theo từng lần thử lại (`Idempotency-Key`, `X-Stainless-*`). Token Entra ID được nhận theo tài khoản, nên token mới của cùng tài khoản vẫn dùng lại được cache.
- Cổng xin phản hồi không nén và bỏ `Set-Cookie` của nhà cung cấp.

**Copy input, sửa output:** mở một lần gọi trong trang web.

1. *Copy input* lấy toàn bộ tin nhắn dưới dạng chữ để dán vào agent chat; *Copy JSON gốc* lấy đúng từng ký tự ứng dụng đã gửi.
2. Dán câu trả lời vào ô Output, chọn thời hạn (mặc định 30 ngày) rồi *Lưu vào cache*.
3. Từ đó cùng input, cùng người gọi sẽ nhận output này, đúng dạng API và kiểu stream mà ứng dụng dùng, với số token bằng 0. Phản hồi có header `x-echogate-edited: 1`.

- Làm được cả khi lần gọi gốc bị lỗi, ví dụ hết hạn mức.
- Ứng dụng yêu cầu JSON thì output phải là JSON hợp lệ mới lưu được.
- Output đã sửa không bị ghi đè, không bị bỏ khi cache đầy và không mất khi bấm *Xoá cache*. Xoá từng cái bằng *Bỏ output đã sửa*, hoặc xoá hết kèm input gốc bằng `curl -X DELETE 'http://127.0.0.1:8080/_echogate/cache?everything=true'`.
- Chỉ sửa được output dạng chữ, không tạo được tool call. Ảnh và file trong input không copy được dưới dạng chữ.
- Khác một ký tự trong input, kể cả ngày giờ chèn vào prompt, là một input khác.

Input gốc được lưu **không che** trong `echogate-cache.db`, 7 ngày kể từ lần gọi gần nhất. Khoá API không nằm trong đó. Đặt `cache = false` cho route thì input gốc không được lưu, và không copy hay sửa được.

**LiteLLM:** nếu cần một địa chỉ kiểu OpenAI cho nhiều nhà cung cấp, chạy `uv sync --extra litellm` (Windows: `.venv\Scripts\python -m pip install "litellm<2"`) rồi khai báo `upstream = "litellm"`. Route này nhận `POST /v1/chat/completions` với `model` theo cách đặt tên của LiteLLM, ví dụ `azure_ai/<deployment>`. Khoá lấy từ `Authorization` của ứng dụng, không có thì lấy từ biến môi trường của cổng; địa chỉ Foundry đặt ở `AZURE_AI_API_BASE`.

## Azure Blob Storage

File đã tải qua cổng được lưu xuống ổ đĩa. Lần sau tải lại, cổng trả file đó mà không gọi Azure.

**1. `echogate.toml`:** thay tên tài khoản, không dán khoá hay SAS vào đây.

```toml
[routes.blob]
upstream = "https://<ten-tai-khoan>.blob.core.windows.net"
azure_blob = true
```

**2. Ứng dụng:** trong connection string, chỉ đổi phần `BlobEndpoint`, giữ nguyên `SharedAccessSignature` và các phần khác:

```
BlobEndpoint=http://127.0.0.1:8080/blob/;QueueEndpoint=...;SharedAccessSignature=...
```

Phải là `127.0.0.1`, không phải `localhost`: với `localhost`, SDK .NET hiểu nhầm `blob` là tên container. Connection string dùng `AccountKey` thì không chạy qua cổng được, vì chữ ký được tính theo địa chỉ; hãy dùng loại có `SharedAccessSignature`.

- **Được lưu:** tải file (`GET`), kể cả khi SDK chia file lớn thành nhiều đoạn; mỗi đoạn là một mục. Liệt kê, xem thuộc tính, kiểm tra file có tồn tại, tải lên và xoá luôn gọi Azure.
- **Thời hạn:** 30 ngày, đổi bằng `cache_ttl` (giây) của route. `Cache-Control` đặt trên blob không được dùng.
- **File bị sửa:** ghi hoặc xoá qua cổng thì bản đã lưu bị bỏ ngay. Sửa thẳng trên Azure thì cổng không biết và vẫn trả bản cũ tới khi hết hạn, bấm *Xoá cache*, hoặc request có `Cache-Control: no-cache`.
- **SAS mới:** file đã lưu vẫn dùng được, vì SAS không nằm trong khoá cache. Ngược lại, cổng không kiểm tra SAS khi trả file đã lưu: ai gọi được cổng cũng lấy được, kể cả khi SAS đã hết hạn.
- **Nơi lưu:** thư mục `echogate-files`, tối đa 10 GB, đầy thì bỏ file lâu không dùng nhất. Đổi bằng `files_path` và `files_max_total_bytes` trong `[cache]`. File được lưu nguyên văn, không mã hoá.
- **Log:** chữ ký `sig` luôn được ghi thành `***`.
- **Link SAS** trỏ thẳng tới `blob.core.windows.net` hoặc địa chỉ khác thì không đi qua cổng. Sao chép blob mà địa chỉ nguồn là địa chỉ của cổng sẽ lỗi, vì Azure không gọi được `127.0.0.1`.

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
- `tls.py`: kiểm tra chứng chỉ của dịch vụ, giải thích lỗi kết nối
- `masking.py`: che password, token
- `recorder.py`: ghi log vào SQLite
- `cache.py`: khoá, thời hạn và nơi lưu cache
- `azure_blob.py`: nhận ra lượt tải file từ Azure Blob
- `files.py`: lưu file đã tải xuống ổ đĩa
- `llm.py`: đọc input, output và dựng lại phản hồi của LLM
- `litellm_route.py`: route `upstream = "litellm"`
- `logs.py`: tìm và đọc log
- `usage.py`: số liệu cho dashboard
- `compare.py`: gom log theo API, tìm lý do không trúng cache, so sánh hai lần gọi
- `replay.py`: giữ request gốc trong bộ nhớ và gửi lại
- `curl.py`: dựng lệnh curl từ một dòng log
- `admin.py`: API dưới `/_echogate`
- `remote_ui.py`: cho giao diện trên GitHub Pages gọi API
- `ui/`: trang web, dùng chung cho cổng và GitHub Pages
- `server.py`: nghe HTTP và HTTPS cùng lúc
- `certs.py`: tạo chứng chỉ HTTPS
- `app.py`: ghép thành ứng dụng FastAPI
