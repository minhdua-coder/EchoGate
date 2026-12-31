"use strict";

const PAGE = 50;
const POLL_MS = 3000;
const STATS_MS = 15000;

const $ = (id) => document.getElementById(id);
// Nội dung log do bên ngoài gửi tới, nên chỉ đưa vào trang dưới dạng text, không bao giờ là HTML.
const el = (tag, props = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
};

const number = new Intl.NumberFormat("vi-VN", { maximumFractionDigits: 1 });
const ms = (value) =>
  value == null ? "–"
  : value >= 1000 ? `${number.format(value / 1000)} giây`
  : `${number.format(value < 10 ? value : Math.round(value))} ms`;
const bytes = (value) =>
  value < 1024 ? `${value} B`
  : value < 1048576 ? `${number.format(value / 1024)} KB`
  : `${number.format(value / 1048576)} MB`;
const time = (iso) => {
  const date = new Date(iso);
  const clock = date.toLocaleTimeString("vi-VN", { hour12: false });
  return date.toDateString() === new Date().toDateString()
    ? clock : `${clock} ${date.toLocaleDateString("vi-VN")}`;
};
const target = (log) => log.path + (log.query ? `?${log.query}` : "");
const isBad = (log) => log.error || !log.status || log.status >= 400;
const CACHE = { hit: "từ cache", miss: "chưa có cache", bypass: "không dùng cache" };
const ERRORS = {
  invalid_path: "đường dẫn không hợp lệ",
  unknown_route: "không có dịch vụ này",
  upstream_unreachable: "không kết nối được",
  upstream_certificate: "không tin chứng chỉ của dịch vụ",
  upstream_connect_timeout: "quá thời gian kết nối",
  upstream_timeout: "quá thời gian chờ",
  client_disconnected: "ứng dụng ngắt giữa chừng",
  upstream_disconnected: "dịch vụ ngắt giữa chừng",
  internal_error: "lỗi trong cổng",
};
const result = (log) =>
  [log.status, log.error && (ERRORS[log.error] ?? log.error)].filter(Boolean).join(" ") || "–";

/* ---- Lý do không lấy từ cache ---- */

const WHY_SHORT = {
  off: "đang tắt", route_off: "đang tắt cho dịch vụ này", no_store: "ứng dụng yêu cầu",
  body_too_large: "nội dung quá lớn", replay: "thực hiện lại", no_cache: "ứng dụng đòi bản mới",
  other_call: "kiểu gọi không cache", method: "method không được cache",
};
const NOT_SAVED = {
  status: "dịch vụ không trả mã 200",
  set_cookie: "phản hồi có Set-Cookie",
  no_length: "phản hồi không cho biết độ dài nên không chắc là đã đủ",
  event_stream: "phản hồi là stream (text/event-stream)",
  vary: "header Vary của dịch vụ không cho dùng chung",
  forbidden: "dịch vụ yêu cầu không lưu (Cache-Control: no-store hoặc no-cache)",
  no_time: "dịch vụ báo phản hồi đã hết hạn ngay (max-age=0 hoặc Expires)",
  too_large: "phản hồi lớn hơn mức cho phép",
  incomplete: "phản hồi bị đứt hoặc chưa trọn vẹn",
  full: "cache đã đầy",
  error: "cổng không ghi được cache",
};
const partName = (name) => {
  const [kind, ...rest] = name.split(":");
  if (kind === "header") return `header ${rest.join(":")}`;
  if (kind === "query") return rest.length ? `tham số ${rest.join(":")}` : "thứ tự hoặc cách viết tham số";
  return { path: "đường dẫn", body: "body", upstream: "địa chỉ dịch vụ trong cấu hình" }[name] ?? name;
};
const partNames = (names) =>
  names.slice(0, 4).map(partName).join(", ") + (names.length > 4 ? ` và ${names.length - 4} chỗ khác` : "");
const span = (seconds) =>
  seconds >= 172800 ? `${number.format(seconds / 86400)} ngày`
  : seconds >= 7200 ? `${number.format(seconds / 3600)} giờ`
  : seconds >= 120 ? `${number.format(seconds / 60)} phút`
  : `${number.format(seconds)} giây`;

function reasonText(reason, method) {
  switch (reason.code) {
    case "hit": return "Lấy từ cache.";
    case "off": return "Cache đang tắt cho tất cả lúc gọi.";
    case "route_off": return "Cache đang tắt cho dịch vụ này lúc gọi.";
    case "method": return `${method} không nằm trong cache_methods của dịch vụ này nên không được cache.`;
    case "no_store": return "Ứng dụng gửi Cache-Control: no-store nên bỏ qua cache.";
    case "no_cache": return "Ứng dụng yêu cầu lấy bản mới (Cache-Control: no-cache, max-age=0 hoặc Pragma).";
    case "replay": return "Bấm Thực hiện lại nên không lấy từ cache.";
    case "other_call": return "Kiểu gọi này không được cache.";
    case "body_too_large": return "Nội dung gửi lên quá lớn để cache.";
    case "gate_error": return "Request dừng ở cổng, trước khi tới phần cache.";
    case "first": return "Lần đầu gọi, chưa có gì để dùng lại.";
    case "concurrent": return `Gọi cùng lúc với log ${reason.with}, khi kết quả chưa có.`;
    case "not_saved": return `Giống hệt log ${reason.with}, nhưng lần đó không lưu được: ${NOT_SAVED[reason.detail] ?? "không rõ"}${reason.detail === "status" && reason.status ? ` (mã ${reason.status})` : ""}.`;
    case "expired": return `Giống hệt log ${reason.with} nhưng đã hết hạn: giữ ${span(reason.ttl)}, gọi lại sau ${span(reason.age)}.`;
    case "removed": return `Giống hệt log ${reason.with} và còn hạn, nhưng bản lưu đã bị xoá: do bấm Xoá cache, có lệnh ghi vào cùng đường dẫn, hoặc cache đầy.`;
    case "changed": return `Khác lần giống nhất (log ${reason.with}) ở ${partNames(reason.changed)}.`;
    default: return "Log ghi bằng bản EchoGate cũ nên không biết lý do.";
  }
}
/** Thêm so sánh với lần giống nhất, khi lý do chưa nói tới. */
function whyText(log) {
  const nearest = log.nearest && !log.reason.with && log.cache !== "hit"
    ? log.changed.length ? ` So với log ${log.nearest}: khác ${partNames(log.changed)}.` : ` Request giống hệt log ${log.nearest}.` : "";
  return reasonText(log.reason, log.method) + nearest;
}
const REASON_GROUP = {
  off: "cache đang tắt", route_off: "cache tắt cho dịch vụ này", method: "method không được cache",
  no_store: "ứng dụng yêu cầu bỏ qua cache", no_cache: "ứng dụng đòi bản mới", replay: "bấm thực hiện lại",
  other_call: "kiểu gọi không cache", body_too_large: "nội dung quá lớn", gate_error: "dừng ở cổng",
  first: "lần đầu gọi", concurrent: "gọi cùng lúc", expired: "hết hạn", removed: "bản lưu đã bị xoá",
  changed: "nội dung gửi lên khác nhau", old_log: "log cũ, không rõ lý do",
};
const reasonGroup = ({ code, detail }) =>
  code === "not_saved" ? `lần trước không lưu được: ${NOT_SAVED[detail] ?? "không rõ"}` : REASON_GROUP[code] ?? code;

/* ---- Kết nối với cổng ---- */

// Trang này chạy ở hai nơi: trong cổng tại /_echogate/, hoặc trên GitHub Pages và gọi về cổng trên
// máy. Ở GitHub Pages, cổng trao địa chỉ và khoá qua phần # khi người dùng mở trang từ cổng.
const INSIDE = location.pathname.startsWith("/_echogate/");
const link = INSIDE ? null : findLink();

function gateOrigin(text) {
  try {
    const url = new URL(text);
    const local = ["127.0.0.1", "localhost"].includes(url.hostname);
    return local && /^https?:$/.test(url.protocol) ? url.origin : null;
  } catch {
    return null;
  }
}

function findLink() {
  const given = new URLSearchParams(location.hash.slice(1));
  if (given.has("key")) {
    history.replaceState(null, "", location.pathname);
    const gate = gateOrigin(given.get("gate"));
    if (gate) {
      // Khoá chỉ nằm trong tab này. localStorage thì mọi trang GitHub Pages cùng tài khoản đọc được.
      sessionStorage.setItem("echogate", JSON.stringify({ gate, key: given.get("key") }));
      localStorage.setItem("echogate-address", gate);
    }
  }
  return JSON.parse(sessionStorage.getItem("echogate"));
}

let refused = false; // Khoá không còn đúng, vì cổng đã khởi động lại.
function askToConnect(why) {
  const show = () => {
    $("bookmark").textContent = `${gateOrigin($("address").value) ?? "http://127.0.0.1:8080"}/_echogate/ui`;
  };
  $("connect-why").textContent = why;
  $("address").value = localStorage.getItem("echogate-address") ?? "http://127.0.0.1:8080";
  $("address").oninput = () => {
    $("address").setCustomValidity("");
    show();
  };
  show();
  $("connect").hidden = false;
}
$("connect-form").onsubmit = (event) => {
  event.preventDefault();
  const gate = gateOrigin($("address").value);
  if (!gate) {
    $("address").setCustomValidity("Địa chỉ phải là 127.0.0.1 hoặc localhost, ví dụ http://127.0.0.1:8080");
    $("address").reportValidity();
    return;
  }
  localStorage.setItem("echogate-address", gate);
  // Còn output nhập dở trong tab này thì mở cổng ở tab khác.
  if (refused) open(`${gate}/_echogate/`, "_blank", "noopener");
  else location.href = `${gate}/_echogate/`;
};

async function showOffline() {
  let text = "Mất kết nối với cổng, đang thử lại…";
  if (link) {
    // Trình duyệt cũ không biết tên quyền này và báo lỗi.
    const permission = await navigator.permissions?.query({ name: "loopback-network" }).catch(() => null);
    if (permission?.state === "denied") {
      text = "Trình duyệt đang chặn trang này gọi tới cổng. Bấm biểu tượng bên trái thanh địa chỉ để cho phép,"
        + ` hoặc dùng ${link.gate}/_echogate/`;
    } else if (permission?.state === "prompt") {
      text = "Hãy chọn Cho phép khi trình duyệt hỏi quyền truy cập cổng trên máy này.";
    }
  }
  if ($("offline").textContent !== text) $("offline").textContent = text;
  $("offline").hidden = false;
}

async function api(path, { headers, ...options } = {}) {
  if (refused) throw Object.assign(new Error("Cần mở lại giao diện từ cổng."), { shown: true });
  let response;
  try {
    response = link
      ? await fetch(`${link.gate}/_echogate/${path}`, {
        ...options, headers: { ...headers, "x-echogate-key": link.key },
      })
      : await fetch(path, { ...options, headers });
  } catch (error) {
    if (error.name !== "AbortError") await showOffline();
    throw error;
  }
  $("offline").hidden = true;
  if (link && response.status === 401) {
    refused = true;
    askToConnect("Cổng đã khởi động lại nên cần mở lại giao diện từ cổng. Nội dung đang nhập dở vẫn còn trong tab này.");
  }
  if (!response.ok) {
    const { detail } = await response.json().catch(() => ({}));
    const text = typeof detail === "string" ? detail : `Cổng trả lỗi ${response.status}.`;
    throw Object.assign(new Error(text), { shown: true });
  }
  return response.json();
}

let toastTimer;
function toast(text) {
  // Popover nằm trên cả dialog đang mở; ẩn rồi hiện lại để luôn ở lớp trên cùng.
  $("toast").textContent = text;
  $("toast").hidePopover();
  $("toast").showPopover();
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => $("toast").hidePopover(), 2200);
}
const report = (error) =>
  error.name === "AbortError" || toast(error.shown ? error.message : "Không gọi được cổng.");

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // Mở qua địa chỉ IP trong mạng nội bộ (http) thì trình duyệt không cho dùng clipboard API.
    const area = el("textarea", { value: text, readOnly: true });
    ($("detail").open ? $("detail") : document.body).append(area);
    area.select();
    const done = document.execCommand("copy");
    area.remove();
    if (!done) return toast("Trình duyệt không cho copy.");
  }
  toast("Đã copy");
}

/* ---- Cache ---- */

let clearArmed;
function disarmClear() {
  clearTimeout(clearArmed);
  clearArmed = undefined;
  $("clear").textContent = "Xoá cache";
}

function toggle(button, path) {
  button.onclick = async () => {
    const enabled = button.getAttribute("aria-checked") !== "true";
    button.disabled = true;
    switched += 1;
    try {
      showCache(await api(path, {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ enabled }),
      }));
    } catch (error) {
      report(error);
    }
    button.disabled = false;
  };
}

toggle($("cache-all"), "cache");

function showCache(cache) {
  $("cache-all").setAttribute("aria-checked", cache.enabled);
  $("cache-all").disabled = false;
  $("cache-size").textContent =
    `${cache.enabled ? "Đang bật" : "Đang tắt cho tất cả"}, đã lưu ${number.format(cache.entries)} kết quả (${bytes(cache.bytes)})`
    + (cache.edited ? `, trong đó ${number.format(cache.edited)} là output đã sửa` : "");
  $("clear").disabled = cache.entries === cache.edited;
  $("routes").classList.toggle("off", !cache.enabled);
  const routes = Object.entries(cache.routes);
  if (!$("routes").children.length) {
    for (const [name] of routes) {
      const button = el("button", { type: "button", className: "switch", role: "switch" });
      button.setAttribute("aria-label", `Cache cho ${name}`);
      toggle(button, `cache/${name}`);
      $("routes").append(el("li", { className: "line" },
        el("div", {}, el("div", { textContent: name }), el("p", { className: "muted" })), button));
      $("route").append(el("option", { value: name, textContent: name }));
    }
  }
  routes.forEach(([, route], index) => {
    const row = $("routes").children[index];
    row.querySelector(".switch").setAttribute("aria-checked", route.enabled);
    row.querySelector("p").textContent = route.methods.length
      ? `${route.methods.join(", ")}, giữ ${route.ttl % DAY ? `${number.format(route.ttl)} giây` : `${number.format(route.ttl / DAY)} ngày`}`
      : "Không có method nào được cache";
  });
}

let switched = 0;
async function loadCache() {
  const before = switched;
  const cache = await api("cache");
  // Vừa bấm công tắc trong lúc chờ thì câu trả lời này đã cũ.
  if (before === switched) showCache(cache);
}

$("clear").onclick = async () => {
  if (!clearArmed) {
    $("clear").textContent = "Bấm lại để xoá";
    clearArmed = setTimeout(disarmClear, 4000);
    return;
  }
  disarmClear();
  try {
    const { deleted, edited } = await api("cache", { method: "DELETE" });
    toast(`Đã xoá ${number.format(deleted)} kết quả`
      + (edited ? `, giữ lại ${number.format(edited)} output đã sửa` : ""));
    await loadCache();
  } catch (error) {
    report(error);
  }
};

/* ---- Số liệu ---- */

async function loadStats() {
  const s = await api("stats");
  const looked = s.hits + s.misses;
  $("s-total").textContent = number.format(s.total);
  $("s-failed").textContent = `request, ${s.failed ? number.format(s.failed) : "không"} lỗi`;
  $("s-rate").textContent = looked ? `${Math.round((s.hits / looked) * 100)}%` : "–";
  $("s-hits").textContent = `${number.format(s.hits)}/${number.format(looked)} lượt`;
  $("s-upstream").textContent = ms(s.upstream_ms);
  $("s-hit-ms").textContent = `Từ cache: ${ms(s.hit_ms)}`;
  $("stats").hidden = false;
}

/* ---- Danh sách log ---- */

let search = new AbortController();
let loading = false;
let latest = 0; // Id mới nhất đã tìm tới.
let next = null; // Chỗ tìm tiếp về phía cũ hơn.

function filters() {
  const params = new URLSearchParams();
  if ($("q").value.trim()) params.set("q", $("q").value.trim());
  if ($("route").value) params.set("route", $("route").value);
  if ($("cache-state").value) params.set("cache", $("cache-state").value);
  if ($("failed").checked) params.set("failed", "true");
  return params;
}

/** Gọi tới khi đủ một trang hoặc hết log, vì mỗi lượt cổng chỉ tìm trong thời gian ngắn. */
async function collect({ before, after }, signal, onItems) {
  const params = filters();
  let found = 0;
  let newest;
  if (after) params.set("after", after);
  while (true) {
    if (before != null) params.set("before", before);
    params.set("limit", PAGE - found);
    const page = await api(`logs?${params}`, { signal });
    signal.throwIfAborted();
    newest ??= page.latest;
    found += page.items.length;
    onItems(page.items);
    before = page.next;
    if (before == null || found >= PAGE) return { next: before, latest: newest };
  }
}

function row(log) {
  const status = el("span", { textContent: result(log), className: isBad(log) ? "status bad" : "status" });
  const open = el("button", { type: "button", className: "open" },
    el("span", { className: "path" },
      el("b", { textContent: log.method }), ` ${target(log)}`),
    el("span", { className: "meta" }, status,
      ...(log.replay_of ? [el("span", { textContent: `thực hiện lại ${log.replay_of}`, className: "tag" })] : []),
      ...(log.llm ? [el("span", { textContent: "LLM", className: "tag" })] : []),
      el("span", { textContent: CACHE[log.cache] + (WHY_SHORT[log.why] ? `: ${WHY_SHORT[log.why]}` : ""),
        className: log.cache === "hit" ? "hit" : "" }),
      el("span", { textContent: ms(log.duration_ms) }),
      el("span", { textContent: time(log.started_at) })));
  open.onclick = () => goTo(log.id);
  const button = el("button", { type: "button", textContent: "Copy" });
  button.setAttribute("aria-label", `Copy log ${log.id}`);
  button.onclick = async () => {
    try {
      await copy(asText(await api(`logs/${log.id}`)));
    } catch (error) {
      report(error);
    }
  };
  return el("li", {}, open, button);
}

function showMessage() {
  $("more").hidden = next == null;
  $("message").textContent = $("logs").children.length ? ""
    : filters().size ? "Không có log nào khớp."
    : "Chưa có request nào đi qua cổng.";
}

async function reload() {
  search.abort();
  search = new AbortController();
  const { signal } = search;
  $("more").hidden = true;
  $("message").textContent = "Đang tìm…";
  let fresh = true;
  loading = true;
  try {
    const end = await collect({}, signal, (items) => {
      // Giữ kết quả cũ tới khi có kết quả mới, để danh sách không nhấp nháy lúc đang gõ.
      if (fresh) $("logs").replaceChildren();
      fresh = false;
      $("logs").append(...items.map(row));
    });
    ({ next, latest } = end);
    loading = false;
    showMessage();
  } catch (error) {
    if (error.name === "AbortError") return;
    loading = false;
    latest = 0;
    $("logs").replaceChildren();
    $("message").textContent = error.shown ? error.message : "Không gọi được cổng.";
  }
}

$("more").onclick = async () => {
  const { signal } = search;
  $("more").disabled = true;
  $("message").textContent = "Đang tìm…";
  try {
    const end = await collect({ before: next }, signal,
      (items) => $("logs").append(...items.map(row)));
    next = end.next;
    showMessage();
  } catch (error) {
    report(error);
    if (!signal.aborted) $("message").textContent = "";
  }
  $("more").disabled = false;
};

async function addNew() {
  // Đang đọc phần cũ hơn thì để yên danh sách, khi cuộn về đầu mới thêm dòng mới.
  const top = $("logs").firstElementChild;
  if (top && top.getBoundingClientRect().bottom < 0) return;
  const { signal } = search;
  const items = [];
  const end = await collect({ after: latest }, signal, (page) => items.push(...page));
  // Log bị xoá và đánh số lại, có quá nhiều dòng mới, hoặc danh sách đã quá dài: tải lại từ đầu.
  const length = $("logs").children.length + items.length;
  if (end.latest < latest || end.next != null || (items.length && length > 1000)) return reload();
  latest = end.latest;
  if (!items.length) return;
  $("logs").prepend(...items.map(row));
  showMessage();
}

let typing;
$("q").oninput = () => {
  clearTimeout(typing);
  typing = setTimeout(reload, 300);
};
for (const id of ["route", "cache-state", "failed"]) $(id).onchange = reload;
$("filters").onsubmit = (event) => {
  event.preventDefault();
  clearTimeout(typing);
  $("q").blur(); // Đóng bàn phím trên điện thoại.
  reload();
};

/* ---- Chi tiết ---- */

/** Xuống dòng cho JSON mà không đổi giá trị: JSON.stringify sẽ làm tròn các số lớn. */
function pretty(text) {
  try {
    if (!/^\s*[{[]/.test(text)) return text;
    JSON.parse(text);
  } catch {
    return text;
  }
  const tokens = text.match(/"(?:\\.|[^"\\])*"|[{}[\],:]|[^\s{}[\],:"]+/g);
  let depth = 0;
  const out = [];
  const newline = () => out.push("\n", "  ".repeat(depth));
  tokens.forEach((token, i) => {
    if (token === "{" || token === "[") {
      out.push(token);
      if (tokens[i + 1] === "}" || tokens[i + 1] === "]") return;
      depth += 1;
      newline();
    } else if (token === "}" || token === "]") {
      if (tokens[i - 1] !== "{" && tokens[i - 1] !== "[") {
        depth -= 1;
        newline();
      }
      out.push(token);
    } else if (token === ",") {
      out.push(token);
      newline();
    } else {
      out.push(token === ":" ? ": " : token);
    }
  });
  return out.join("");
}

function bodyText(log, side) {
  const size = bytes(log[`${side}_bytes`]);
  const text = pretty(log[`${side}_body`] ?? "");
  switch (log[`${side}_body_state`]) {
    case "empty": return { note: "Không có nội dung" };
    case "binary": return { note: `Dữ liệu nhị phân ${size}, không lưu nội dung` };
    case "encoded": return { note: `Nén kiểu cổng không đọc được, ${size}, không lưu nội dung` };
    case "truncated": return { text, note: `Chỉ lưu phần đầu, nội dung gốc ${size}` };
    default: return { text, note: size };
  }
}
const headerText = (headers) => headers.map(([name, value]) => `${name}: ${value}`).join("\n");

const summary = (log) => [
  `${result(log)}, ${CACHE[log.cache]}, ${ms(log.duration_ms)}`,
  `${new Date(log.started_at).toLocaleString("vi-VN", { hour12: false })}`,
  ...(log.reason && log.cache !== "hit" ? [`Cache: ${whyText(log)}`] : []),
];
/** Request ở phía dịch vụ, ghi lại lúc cổng gửi đi. */
function sentText(log) {
  if (log.sent_url) {
    return {
      text: `${log.method} ${log.sent_url}\n${headerText(log.sent_headers)}`,
      note: log.request_bytes ? "Body gửi đi giống hệt body ứng dụng gửi" : "Không có body",
    };
  }
  if (log.cache === "hit") return { note: "Trả từ cache nên cổng không gửi gì đi" };
  if (log.ttfb_ms == null && !/^upstream_/.test(log.error)) return { note: "Cổng không gửi request này đi" };
  return { note: "Không có: log này được ghi bằng bản EchoGate cũ, hoặc được gọi qua LiteLLM" };
}
// Lỗi xảy ra lúc mở kết nối, trước khi gửi bất cứ gì của request.
const neverSent = (log) => log.sent_url && /^upstream_(unreachable|certificate|connect_timeout)$/.test(log.error);
const parts = (log) => [
  neverSent(log)
    ? ["CHƯA GỬI tới dịch vụ", { ...sentText(log), note: "Lỗi khi kết nối nên dịch vụ chưa nhận gì. Request dưới đây là cổng định gửi" }]
    : ["Cổng gửi tới dịch vụ", sentText(log)],
  ["Header ứng dụng gửi tới cổng", { text: headerText(log.request_headers) }],
  ["Body ứng dụng gửi tới cổng", bodyText(log, "request")],
  ["Response header", { text: headerText(log.response_headers) }],
  ["Response body", bodyText(log, "response")],
];

function asText(log) {
  const sections = parts(log).map(([title, { text, note }]) =>
    `--- ${title}${note ? ` (${note})` : ""}${text ? `\n${text}` : ""}`);
  return [`#${log.id} ${log.method} ${target(log)}`, ...summary(log), "", sections.join("\n\n")]
    .join("\n");
}

function highlighted(text) {
  const wanted = $("q").value.trim();
  if (!wanted) return [text];
  const pattern = new RegExp(wanted.replace(/[\\^$.*+?()[\]{}|/-]/g, "\\$&"), "gi");
  const out = [];
  let position = 0;
  for (const match of text.matchAll(pattern)) {
    out.push(text.slice(position, match.index), el("mark", { textContent: match[0] }));
    position = match.index + match[0].length;
    if (out.length > 1000) break;
  }
  return [...out, text.slice(position)];
}

/* ---- Copy input và sửa output của LLM ---- */

const DAY = 86400;
const TTLS = [["1 ngày", DAY], ["7 ngày", 7 * DAY], ["30 ngày", 30 * DAY], ["Không hết hạn", null]];
const DEFAULT_TTL = 2;
const drafts = new Map(); // Output đang nhập dở theo id log, để lỡ đóng chi tiết cũng không mất.

function action(textContent, run, className = "") {
  const button = el("button", { type: "button", textContent, className });
  button.onclick = async () => {
    button.disabled = true;
    try {
      await run();
    } catch (error) {
      report(error);
    }
    button.disabled = false;
  };
  return button;
}

function outputNote(llm) {
  if (llm.edited) {
    const until = llm.expires_at
      ? `tới ${new Date(llm.expires_at * 1000).toLocaleString("vi-VN", { hour12: false })}` : "không hết hạn";
    return `Đang trả output đã sửa cho input này, ${until}.`;
  }
  if (llm.output == null) return "Chưa có output đọc được, hãy dán output vào đây.";
  if (llm.source === "log" && llm.output.includes("***")) {
    return "Output lấy từ log, chỗ *** là phần đã bị che.";
  }
  return "Output hiện tại của LLM. Sửa hoặc dán output mới rồi lưu.";
}

function llmSection(log, llm) {
  const section = el("section", { id: "llm" });
  const path = `logs/${log.id}/llm`;
  const show = (fresh) => {
    drafts.delete(log.id);
    section.replaceWith(llmSection(log, fresh));
    loadCache().catch(() => {});
  };
  section.append(
    el("h3", { textContent: `LLM ${llm.model}` }),
    el("p", { className: "muted", textContent: "Input gốc, không che và không cắt. Dán vào agent chat để làm thay." }),
    el("div", { className: "actions" },
      action("Copy input", () => copy(llm.input), "primary"),
      action("Copy JSON gốc", () => copy(llm.raw))));
  if (!llm.editable) return section;

  const area = el("textarea", { id: "output", rows: 10, spellcheck: false,
    value: drafts.get(log.id) ?? llm.output ?? "" });
  area.oninput = () => drafts.set(log.id, area.value);
  const ttl = el("select", {}, ...TTLS.map(([textContent]) => el("option", { textContent })));
  ttl.setAttribute("aria-label", "Giữ trong cache");
  ttl.selectedIndex = DEFAULT_TTL;
  section.append(
    el("label", { htmlFor: "output", textContent: "Output" }),
    el("p", { className: "muted", textContent: outputNote(llm) }),
    ...(llm.only_text ? [] : [el("p", { className: "bad",
      textContent: "Output gốc có gọi tool. Bản lưu ở đây chỉ gồm chữ, không gọi tool." })]),
    ...(llm.active ? [] : [el("p", { className: "bad",
      textContent: "Cache của dịch vụ này đang tắt, output đã lưu chỉ được dùng khi bật lại." })]),
    area,
    el("div", { className: "actions" }, ttl,
      action("Lưu vào cache", async () => {
        const fresh = await api(path, {
          method: "PUT",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ text: area.value, ttl: TTLS[ttl.selectedIndex][1] }),
        });
        show(fresh);
        toast("Đã lưu, lần gọi sau với input này sẽ nhận output mới");
      }, "primary"),
      ...(llm.edited ? [action("Bỏ output đã sửa", async () => {
        show(await api(path, { method: "DELETE" }));
        toast("Đã bỏ, lần gọi sau sẽ gọi lại LLM");
      })] : [])));
  return section;
}

function download({ name, text }) {
  const url = URL.createObjectURL(new Blob([text], { type: "application/octet-stream" }));
  el("a", { href: url, download: name }).click();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

function curlSection({ notes, cmd, bash }) {
  const files = cmd.file ?? bash.file;
  return el("section", { id: "curl" },
    el("h3", { textContent: "curl gửi thẳng tới dịch vụ" }),
    el("p", { className: "muted", textContent: "Dán vào Command Prompt (cmd), không phải PowerShell. Bản bash dùng cho Git Bash, macOS, Linux." }),
    ...(notes.length ? [el("ul", { className: "notes" },
      ...notes.map((textContent) => el("li", { textContent })))] : []),
    ...(files ? [el("p", { className: "notes", textContent:
      `Bấm Tải body trước: ${cmd.file && !bash.file ? "bản cmd" : "lệnh"} đọc body từ ${files.name} trong thư mục Downloads.` })] : []),
    el("div", { className: "actions" },
      action("Copy curl (cmd)", () => copy(cmd.command), "primary"),
      action("Copy curl (bash)", () => copy(bash.command)),
      ...(files ? [action("Tải body", async () => download(files))] : [])),
    el("details", {}, el("summary", { textContent: "Xem lệnh cmd" }),
      el("pre", { textContent: cmd.command })));
}

/** Đổi sang log khác mà không thêm bước lùi, để nút Đóng vẫn về danh sách. */
const switchTo = (id) => location.replace(`#${id}`);

function replaySection(log) {
  // Trang trên GitHub Pages có thể mới hơn cổng đang chạy.
  if (!log.replay) {
    return el("p", { className: "muted", textContent: "Cập nhật và chạy lại cổng để dùng nút Thực hiện lại." });
  }
  const from = log.replay_of
    ? [action(`Xem log gốc ${log.replay_of}`, async () => switchTo(log.replay_of))] : [];
  if (log.replay.blocked) {
    return el("section", { id: "replay" },
      el("h3", { textContent: "Thực hiện lại" }),
      el("p", { className: "muted", textContent: log.replay.blocked }),
      ...(from.length ? [el("div", { className: "actions" }, ...from)] : []));
  }
  // Request có thể ghi dữ liệu thì hỏi lại một lần.
  const risky = !log.llm && !["GET", "HEAD", "OPTIONS"].includes(log.method);
  const label = "Thực hiện lại";
  let armed;
  const disarm = () => {
    clearTimeout(armed);
    armed = undefined;
    button.textContent = label;
  };
  const button = action(label, async () => {
    if (risky && !armed) {
      button.textContent = `Bấm lại để gửi ${log.method}`;
      armed = setTimeout(disarm, 4000);
      return;
    }
    disarm();
    button.textContent = "Đang gọi…";
    try {
      const { id } = await api(`logs/${log.id}/replay`, { method: "PUT" });
      // Người dùng đã chuyển sang chỗ khác thì chỉ báo, không kéo họ về.
      if (button.isConnected && $("detail").open) switchTo(id);
      toast(`Đã thực hiện lại, kết quả ở log ${id}`);
    } finally {
      button.textContent = label;
    }
  }, "primary");
  return el("section", { id: "replay" },
    el("h3", { textContent: label }),
    el("p", { className: "muted", textContent:
      "Gửi lại đúng request này tới dịch vụ, không lấy từ cache. Kết quả thành một dòng log mới."
      + (risky ? ` ${log.method} có thể ghi hoặc xoá dữ liệu thêm lần nữa.` : "") }),
    el("div", { className: "actions" }, button, ...from));
}

/* ---- Gom theo API và so sánh ---- */

const apiHash = (each) => "api/" + [each.route, each.method, each.api].map(encodeURIComponent).join("/");
const compareHash = (a, b) => `so/${a}/${b}`;
const old = (error) => /^(Not Found|Cổng trả lỗi 404\.)$/.test(error.message)
  ? Object.assign(new Error("Cập nhật và chạy lại cổng để dùng phần này."), { shown: true }) : error;

async function loadApis() {
  let items;
  try {
    ({ items } = await api("apis"));
  } catch (error) {
    $("api-message").textContent = error.shown ? old(error).message : "Không gọi được cổng.";
    return;
  }
  $("api-message").textContent = items.length ? "" : "Chưa có request nào đi qua cổng.";
  // Đang dùng bàn phím ở một dòng thì để yên, nếu không sẽ mất chỗ đang đứng.
  if ($("api-list").contains(document.activeElement)) return;
  $("api-list").replaceChildren(...items.map((each) => {
    const open = el("button", { type: "button", className: "open" },
      el("span", { className: "path" }, el("b", { textContent: each.method }), ` ${each.api}`),
      el("span", { className: "meta" },
        el("span", { textContent: `${number.format(each.total)} lần gọi`, className: "status" }),
        el("span", { textContent: `${number.format(each.hits)} từ cache`, className: each.hits ? "hit" : "" }),
        el("span", { textContent: time(each.started_at) })),
      ...(each.reasons.length ? [el("span", { className: "why muted", textContent:
        `Không lấy từ cache: ${each.reasons.slice(0, 2).map((r) => `${reasonGroup(r)} (${r.count})`).join("; ")}` })] : []));
    open.onclick = () => goTo(apiHash(each));
    return el("li", {}, open);
  }));
}

const VIEWS = { logs: "log-view", apis: "apis", dashboard: "dashboard" };
let showing = "logs";
function showView(name) {
  showing = name;
  for (const [each, id] of Object.entries(VIEWS)) {
    $(id).hidden = each !== name;
    $(`view-${each}`).setAttribute("aria-pressed", each === name);
  }
  // Dashboard có số liệu theo khoảng thời gian riêng, để cả hai thì dễ nhầm.
  $("main").classList.toggle("no-stats", name === "dashboard");
  if (name === "apis") loadApis();
  if (name === "dashboard") loadDashboard();
}
for (const name of Object.keys(VIEWS)) $(`view-${name}`).onclick = () => showView(name);

function adviceFor(found) {
  const main = found.reasons.find(({ code }) => code !== "first");
  const lines = [];
  let config;
  if (found.reasons.some(({ code }) => code === "method") && found.method === "POST") {
    lines.push("EchoGate chỉ cache GET nếu không khai báo thêm. Nếu mọi lời gọi POST tới dịch vụ này chỉ truy vấn, không ghi dữ liệu,"
      + ` thêm dòng dưới đây vào mục [routes.${found.route}] trong echogate.toml rồi chạy lại cổng.`);
    if (found.repeats) lines.push(`${number.format(found.repeats)} lần gọi ở đây giống hệt một lần trước đó.`);
    config = 'cache_methods = ["GET", "POST"]';
  } else if (main?.code === "expired") {
    lines.push(`Muốn giữ lâu hơn thì tăng cache_ttl (giây) trong mục [routes.${found.route}] của echogate.toml.`
      + (found.special ? "" : " Dịch vụ tự đặt hạn ngắn hơn thì cổng theo hạn của dịch vụ."));
  } else if (main?.code === "changed") {
    lines.push("Cache chỉ dùng lại khi mọi thành phần giống hệt. Phần nào đổi ở mọi lần gọi, ví dụ giờ hoặc mã ngẫu nhiên, thì lần nào cũng thành request mới.");
  }
  if (!lines.length) return [];
  return [el("section", { className: "advice" },
    el("h3", { textContent: "Cách để trúng cache nhiều hơn" }),
    ...lines.map((textContent) => el("p", { textContent })),
    ...(config ? [el("pre", { textContent: config }),
      el("div", { className: "actions" }, action("Copy dòng cấu hình", () => copy(config)))] : []))];
}

function showApi(found) {
  const picked = [];
  const start = action("So sánh hai lần đã chọn", async () => {
    const [a, b] = picked.map((box) => Number(box.value)).sort((x, y) => x - y);
    switchTo(compareHash(a, b));
  }, "primary");
  start.disabled = true;
  const pick = (run) => {
    const box = el("input", { type: "checkbox", value: run.id });
    box.setAttribute("aria-label", `Chọn log ${run.id} để so sánh`);
    box.onchange = () => {
      if (box.checked) picked.push(box);
      else picked.splice(picked.indexOf(box), 1);
      if (picked.length > 2) picked.shift().checked = false; // Giữ hai lần chọn gần nhất.
      start.disabled = picked.length !== 2;
    };
    return el("label", { className: "pick" }, box);
  };
  const runs = found.runs.map((run) => {
    const open = el("button", { type: "button", className: "open" },
      el("span", { className: "path", textContent: `Log ${run.id}${found.api === run.path ? "" : ` ${run.path}`}` }),
      el("span", { className: "meta" },
        el("span", { textContent: result(run), className: isBad(run) ? "status bad" : "status" }),
        el("span", { textContent: CACHE[run.cache], className: run.cache === "hit" ? "hit" : "" }),
        el("span", { textContent: ms(run.duration_ms) }),
        el("span", { textContent: time(run.started_at) })),
      ...(run.cache === "hit" ? [] : [el("span", { className: "why muted", textContent: whyText(run) })]));
    open.onclick = () => switchTo(before(run) ? compareHash(before(run), run.id) : run.id);
    return el("li", {}, pick(run), open);
  });
  $("d-title").textContent = "Các lần gọi API";
  $("copy-all").hidden = true;
  $("d-body").replaceChildren(
    el("div", {},
      el("p", { className: "path", textContent: `${found.method} ${found.api}` }),
      el("p", { className: "muted", textContent: `${number.format(found.total)} lần gọi gần đây, ${number.format(found.hits)} lần lấy từ cache` })),
    ...(found.reasons.length ? [el("section", {},
      el("h3", { textContent: "Vì sao không lấy từ cache" }),
      el("ul", { className: "names" }, ...found.reasons.map((each) =>
        el("li", { textContent: `${number.format(each.count)} lần: ${reasonGroup(each)}` }))))] : []),
    ...adviceFor(found),
    el("section", {},
      el("h3", { textContent: "Phần thay đổi giữa các lần gọi" }),
      found.varying.length
        ? el("ul", { className: "names" }, ...found.varying.map((each) => el("li", { textContent:
          `${partName(each.name)}: ${number.format(each.values)} giá trị khác nhau trong ${number.format(each.of)} lần` })))
        : el("p", { className: "muted", textContent: found.reasons.some(({ code }) => code === "old_log")
          ? "Chưa rõ, vì có log ghi bằng bản EchoGate cũ. Chọn hai lần bên dưới để so sánh."
          : "Không có, các lần gọi giống hệt nhau." })),
    el("section", {},
      el("h3", { textContent: "Từng lần gọi" }),
      el("p", { className: "muted", textContent: "Bấm một lần để so với lần giống nhất trước đó, hoặc chọn hai lần bất kỳ." }),
      el("div", { className: "actions" }, start),
      el("ol", { className: "rows runs" }, ...runs),
      ...(found.total > runs.length ? [el("p", { className: "muted", textContent: `Chỉ hiện ${runs.length} lần gần nhất.` })] : [])));
}

const HOW = {
  masked: "Khác nhau, nhưng giá trị đã được che trong log.",
  unknown: "Giá trị đã được che trong log nên không biết có giống nhau không.",
  hidden: "Địa chỉ dịch vụ trong echogate.toml đã đổi.",
  order: "Cùng tham số nhưng khác thứ tự hoặc cách viết.",
};
const BODY_HOW = {
  same: "Giống hệt nhau.",
  masked: "Khác nhau ở phần đã được che trong log.",
  format: "Cùng nội dung, chỉ khác khoảng trắng, thứ tự trường hoặc cách viết.",
  beyond: "Khác nhau ở phần sau, log chỉ giữ phần đầu.",
  unreadable: "Khác nhau, nhưng log không giữ nội dung dạng chữ để so.",
};

function change(title, note, a, b, ids) {
  const side = (id, text) => el("div", {}, el("span", { className: "muted", textContent: `Log ${id}` }),
    text == null ? el("p", { className: "muted", textContent: "(không có)" }) : el("pre", { textContent: text || "(rỗng)" }));
  return el("div", { className: "change" }, el("p", {}, el("b", { textContent: title })),
    ...(note ? [el("p", { className: "muted", textContent: note })] : []),
    ...(a == null && b == null || note === HOW.masked ? [] : [el("div", { className: "sides" }, side(ids[0], a), side(ids[1], b))]));
}

function bodyChanges(found, ids, partial) {
  if (found.how === "unknown") return [el("p", { className: "muted", textContent: partial })];
  if (found.how !== "value") return [el("p", { textContent: BODY_HOW[found.how] })];
  return [
    ...found.changes.map((each) => change(each.path || "Nội dung", "", each.a, each.b, ids)),
    ...(found.more ? [el("p", { className: "muted", textContent: `Chỉ hiện ${found.changes.length} chỗ khác đầu tiên.` })] : []),
  ];
}

function showCompare(found) {
  const { a, b } = found;
  const ids = [a.id, b.id];
  const line = (log) => el("li", {},
    el("b", { textContent: `Log ${log.id}` }), `: ${result(log)}, ${CACHE[log.cache]}, ${ms(log.duration_ms)}, ${time(log.started_at)}`);
  const body = found.request_body;
  $("d-title").textContent = `So sánh ${a.id} và ${b.id}`;
  $("copy-all").hidden = true;
  $("d-body").replaceChildren(
    el("div", {},
      el("p", { className: "path", textContent: `${b.method} ${found.api ?? b.path}` }),
      el("ul", { className: "names" }, line(a), line(b)),
      el("div", { className: "actions" },
        ...(found.api ? [action("Các lần gọi API này", async () => switchTo(apiHash({ route: b.route, method: b.method, api: found.api })))] : []),
        ...ids.map((id) => action(`Xem log ${id}`, async () => switchTo(id))))),
    ...(!found.in_key.length && body.how !== "same" ? [] : [el("section", {},
      el("h3", { textContent: "Request: phần khác nhau làm cache không dùng lại được" }),
      ...(found.in_key.length
        ? found.in_key.map((each) => change(partName(each.name), HOW[each.how] ?? "", each.a, each.b, ids))
        : [el("p", { textContent: "Không có, hai request giống hệt nhau với cache." })]))]),
    ...(body.how === "same" ? [] : [el("section", {},
      el("h3", { textContent: body.how === "unknown" ? "Body gửi lên" : "Body gửi lên khác nhau nên cache không dùng lại được" }),
      ...bodyChanges(body, ids, "Phần ghi trong log giống nhau, nhưng có chỗ đã che hoặc không được giữ nên không chắc chắn."))]),
    el("section", {},
      el("h3", { textContent: "Kết quả trả về" }),
      ...(a.status !== b.status ? [el("p", { textContent: `Mã trả về khác nhau: ${result(a)} và ${result(b)}.` })] : []),
      ...bodyChanges(found.response_body, ids, "Phần ghi trong log giống nhau, nhưng có chỗ đã che hoặc không được giữ nên không chắc chắn.")),
    ...(found.ignored.length ? [el("details", {},
      el("summary", { textContent: `${found.ignored.length} chỗ khác nhau không ảnh hưởng tới cache` }),
      ...found.ignored.map((each) => change(partName(each.name), HOW[each.how] ?? "", each.a, each.b, ids)))] : []));
}

function reasonSection(log) {
  if (!log.reason) return [];
  return [el("section", { id: "reason" },
    el("h3", { textContent: "Cache" }),
    el("p", { textContent: whyText(log) }),
    el("div", { className: "actions" },
      ...(before(log) ? [action(`So sánh với log ${before(log)}`, async () => switchTo(compareHash(before(log), log.id)))] : []),
      action("Các lần gọi API này", async () => switchTo(apiHash(log)))))];
}

const goTo = (hash) => {
  openedHere = true;
  location.hash = hash;
};

const before = (log) => log.reason.with ?? log.nearest;

/** Trang gom nhóm hoặc so sánh, null nếu địa chỉ không phải loại này. */
function otherPage() {
  const [kind, ...rest] = location.hash.slice(1).split("/");
  if (kind === "api" && rest.length === 3) {
    const [route, method, name] = rest.map(decodeURIComponent);
    return [`api?${new URLSearchParams({ route, method, api: name })}`, showApi];
  }
  if (kind === "so" && rest.length === 2) {
    return [`compare?${new URLSearchParams({ a: rest[0], b: rest[1] })}`, showCompare];
  }
  return null;
}

let opened = 0;
let openedHere = false; // Mở bằng cách bấm trong danh sách, nên lùi một bước là về danh sách.
async function openFromHash() {
  const id = Number(location.hash.slice(1));
  const turn = ++opened;
  const other = otherPage();
  if (other) {
    try {
      const found = await api(other[0]);
      if (turn !== opened) return;
      other[1](found);
    } catch (error) {
      report(old(error));
      if (turn === opened) history.replaceState(null, "", location.pathname);
      return;
    }
    if (!$("detail").open) $("detail").showModal();
    $("detail").scrollTop = 0;
    return;
  }
  if (!Number.isSafeInteger(id) || id <= 0) return $("detail").close();
  let log;
  let llm = [];
  let curl;
  try {
    log = await api(`logs/${id}`);
    curl = await api(`logs/${id}/curl`).then(curlSection, (error) =>
      el("p", { className: "muted", textContent: error.message }));
    if (log.llm) {
      llm = [await api(`logs/${id}/llm`).then((found) => llmSection(log, found), (error) =>
        el("p", { className: "muted", textContent: error.message }))];
    }
  } catch (error) {
    report(error);
    if (turn === opened) history.replaceState(null, "", location.pathname);
    return;
  }
  if (turn !== opened) return;
  $("d-title").textContent = `Log ${log.id}`;
  $("copy-all").hidden = false;
  $("copy-all").onclick = () => copy(asText(log));
  const [line, when] = summary(log);
  $("d-body").replaceChildren(
    el("div", {},
      el("p", { className: "path" }, ...highlighted(`${log.method} ${target(log)}`)),
      el("p", { className: isBad(log) ? "bad" : "muted", textContent: line }),
      el("p", { className: "muted", textContent: when })),
    ...reasonSection(log),
    replaySection(log),
    ...llm,
    curl,
    ...parts(log).map(([title, { text, note }]) => {
      const head = el("div", { className: "part-head" },
        el("div", {}, el("h3", { textContent: title }),
          ...(note ? [el("p", { className: "muted", textContent: note })] : [])));
      const section = el("section", {}, head);
      if (text) {
        const button = el("button", { type: "button", textContent: "Copy" });
        button.setAttribute("aria-label", `Copy ${title}`);
        button.onclick = () => copy(text);
        head.append(button);
        section.append(el("pre", {}, ...highlighted(text)));
      }
      return section;
    }));
  if (!$("detail").open) $("detail").showModal();
  $("detail").scrollTop = 0;
}

// Mỗi log có địa chỉ riêng, nên nút Back của điện thoại đóng chi tiết thay vì rời trang.
addEventListener("hashchange", openFromHash);
$("close").onclick = () => $("detail").close();
$("detail").onclick = (event) => { if (event.target === $("detail")) $("detail").close(); };
$("detail").onclose = () => {
  if (location.hash && openedHere) history.back();
  else if (location.hash) history.replaceState(null, "", location.pathname);
  openedHere = false;
};

/* ---- Chạy ---- */

let statsAt = 0;
async function refresh() {
  if (document.hidden) return;
  if (Date.now() - statsAt > STATS_MS || !$("offline").hidden) {
    statsAt = Date.now();
    await Promise.all([loadCache(), loadStats(), showing === "apis" && loadApis(),
      showing === "dashboard" && refreshDashboard()]);
  }
  if ($("live").checked && !loading) await addNew();
}

async function poll() {
  await refresh().catch(() => {});
  if (!refused) setTimeout(poll, POLL_MS);
}

if (INSIDE || link) {
  $("main").hidden = false;
  $("gate").textContent = link ? link.gate.replace(/^https?:\/\//, "") : location.host;
  // Trang trên GitHub Pages chỉ gọi được cổng qua hai tên này.
  $("remote").hidden = !INSIDE || !gateOrigin(location.origin);
  poll();
  reload();
  openFromHash();
} else {
  askToConnect("Trang này đọc log từ cổng EchoGate đang chạy trên máy của bạn. Log đi thẳng từ cổng tới trình duyệt, không qua GitHub.");
}
