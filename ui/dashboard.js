"use strict";

// Nạp sau app.js và dùng chung $, el, api, ms, number, span... của file đó.

const STATES = [["hit", "Từ cache"], ["miss", "Chưa có cache"], ["bypass", "Không dùng cache"]];
const TIMES = [["upstream_ms", "Trung vị", "median"], ["upstream_p95_ms", "P95", "p95"]];
const HOUR = 3600;

const svg = (tag, attributes = {}, ...children) => {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  node.append(...children);
  return node;
};
const long = (value) => value != null && value >= 120000 ? span(value / 1000) : ms(value);
const percent = (part, whole) => {
  if (!whole) return "–";
  const value = (part / whole) * 100;
  // Không làm tròn thành 0% hay 100% khi chưa phải vậy.
  if (value > 0 && value < 1) return "<1%";
  return `${value > 99 && value < 100 ? 99 : Math.round(value)}%`;
};
const two = (value) => String(value).padStart(2, "0");
const clockOf = (date) => `${two(date.getHours())}:${two(date.getMinutes())}`;
const dayMonth = (date) => `${two(date.getDate())}/${two(date.getMonth() + 1)}`;

/* ---- Khoảng thời gian và phạm vi đang xem ---- */

const scope = { route: null, method: null, api: null };
let usage = null;
let sort = { by: "total", down: true };
let asking = new AbortController();

function range() {
  const now = new Date();
  const kind = $("u-range").value;
  if (kind === "all") return {};
  if (kind === "today") return { since: new Date(now.getFullYear(), now.getMonth(), now.getDate()) };
  if (kind !== "custom") return { since: new Date(now - Number(kind) * HOUR * 1000) };
  const [since, until] = [$("u-since").value, $("u-until").value].map((text) => text && new Date(text));
  return { since, until };
}

async function loadDashboard(quiet = false) {
  const { since, until } = range();
  asking.abort();
  asking = new AbortController();
  const { signal } = asking;
  const query = new URLSearchParams({ offset: -new Date().getTimezoneOffset() * 60 });
  if (since) query.set("since", since.toISOString());
  if (until) query.set("until", until.toISOString());
  for (const [name, value] of Object.entries(scope)) if (value != null) query.set(name, value);
  if (!quiet) $("u-body").classList.add("stale");
  try {
    const found = await api(`usage?${query}`, { signal });
    if (signal.aborted) return;
    usage = found;
    $("u-message").textContent = "";
    showDashboard();
  } catch (error) {
    if (error.name === "AbortError") return;
    $("u-message").textContent = error.shown ? old(error).message : "Không gọi được cổng.";
    if (!quiet) $("u-body").hidden = true;
  }
  $("u-body").classList.remove("stale");
}

/** Tự cập nhật, trừ khi khoảng thời gian đã cố định hoặc đang trỏ vào biểu đồ, bảng. */
function refreshDashboard() {
  const fixed = $("u-range").value === "custom" && $("u-until").value;
  if (fixed || $("u-body").matches(":hover") || $("u-body").contains(document.activeElement)) return;
  return loadDashboard(true);
}

function look(route, method = null, name = null) {
  Object.assign(scope, { route, method, api: name });
  loadDashboard();
}

function fillRoutes() {
  // Danh sách dịch vụ có sẵn ở bộ lọc log; dịch vụ đã bỏ khỏi cấu hình thì thêm vào khi mở nó.
  const names = [...$("route").options].map((option) => option.value).filter(Boolean);
  if (scope.route != null && !names.includes(scope.route)) names.push(scope.route);
  $("u-route").replaceChildren(el("option", { value: "", textContent: "Mọi dịch vụ" }),
    ...names.map((name) => el("option", { value: name, textContent: name })));
  $("u-route").value = scope.route ?? "";
}

$("u-range").onchange = () => {
  const custom = $("u-range").value === "custom";
  $("u-custom").hidden = !custom;
  if (custom && !$("u-since").value) {
    const local = (date) => `${date.getFullYear()}-${two(date.getMonth() + 1)}-${two(date.getDate())}T${clockOf(date)}`;
    const now = new Date();
    $("u-since").value = local(new Date(now - 24 * HOUR * 1000));
    $("u-until").value = local(now);
  }
  loadDashboard();
};
$("u-since").onchange = $("u-until").onchange = () => loadDashboard();
$("u-route").onchange = () => look($("u-route").value || null);
$("u-filters").onsubmit = (event) => event.preventDefault();

/* ---- Trang ---- */

function showDashboard() {
  const { total } = usage;
  fillRoutes();
  $("u-body").hidden = false;
  $("u-path").hidden = scope.route == null;
  if (scope.route != null) {
    $("u-path").replaceChildren(
      action("‹ Mọi dịch vụ", async () => look(null)),
      ...(scope.api == null ? [] : [action(`‹ ${scope.route}`, async () => look(scope.route))]),
      el("span", { className: "path" }, ...(scope.api == null ? [el("b", { textContent: scope.route })]
        : [el("b", { textContent: scope.method }), ` ${scope.api}`])),
      ...(scope.api == null ? [] : [action("Vì sao không lấy từ cache", async () => goTo(apiHash(scope)))]));
  }
  if (!total.total) {
    $("u-message").textContent = "Không có lần gọi nào trong khoảng thời gian này.";
    $("u-data").hidden = true;
    return;
  }
  $("u-data").hidden = false;
  tile("u-calls", number.format(total.total), total.failed ? `${number.format(total.failed)} lỗi` : "không có lỗi");
  tile("u-hits", percent(total.hit, total.total), `${number.format(total.hit)} trên ${number.format(total.total)} lần gọi`);
  tile("u-time", long(total.upstream_ms), `P95: ${long(total.upstream_p95_ms)}. Từ cache: ${ms(total.hit_ms)}`);
  tile("u-saved", total.saved_ms ? `≈ ${long(total.saved_ms)}` : "–", `Đã chờ dịch vụ: ${long(total.waited_ms)}`);
  $("u-legend").replaceChildren(...STATES.map(([state, name]) =>
    el("li", {}, el("i", { className: `key ${state}` }), `${name} `, el("b", { textContent: number.format(total[state]) }))));
  drawCharts();
  showColumns();
  showRows();
}

function tile(id, value, note) {
  $(id).textContent = value;
  $(`${id}-note`).textContent = note;
}

const columnName = ({ at }) => {
  const from = new Date(at * 1000);
  const year = new Date().getFullYear();
  const dayOf = (date) => dayMonth(date) + (date.getFullYear() === year ? "" : `/${date.getFullYear()}`);
  if (usage.step >= DAY) {
    const last = new Date((at + usage.step - DAY) * 1000);
    return usage.step === DAY ? dayOf(from) : `${dayOf(from)} – ${dayOf(last)}`;
  }
  return `${clockOf(from)} – ${clockOf(new Date((at + usage.step) * 1000))}, ${dayOf(from)}`;
};

function showColumns() {
  const names = ["Thời gian", "Số lần gọi", ...STATES.map(([, name]) => name), "Trung vị", "P95", "Lỗi"];
  $("u-columns").replaceChildren(
    el("thead", {}, el("tr", {}, ...names.map((textContent) => el("th", { textContent, scope: "col" })))),
    el("tbody", {}, ...usage.columns.filter((each) => each.total).reverse().map((each) => el("tr", {},
      el("th", { textContent: columnName(each), scope: "row" }),
      ...[number.format(each.total), ...STATES.map(([state]) => number.format(each[state])),
        long(each.upstream_ms), long(each.upstream_p95_ms), number.format(each.failed)]
        .map((textContent) => el("td", { textContent }))))));
}

const COLUMNS = [
  ["total", "Số lần gọi", (row) => number.format(row.total)],
  ["rate", "Từ cache", (row) => percent(row.hit, row.total)],
  ["upstream_ms", "Trung vị", (row) => long(row.upstream_ms)],
  ["upstream_p95_ms", "P95", (row) => long(row.upstream_p95_ms)],
  ["waited_ms", "Tổng chờ", (row) => long(row.waited_ms)],
  ["saved_ms", "Cache đỡ được", (row) => (row.saved_ms ? `≈ ${long(row.saved_ms)}` : "–")],
  ["failed", "Lỗi", (row) => number.format(row.failed)],
];
const sortValue = (row, by) => (by === "rate" ? row.hit / row.total : row[by]) ?? -1;

function showRows() {
  $("u-table").hidden = scope.api != null;
  if (scope.api != null) return;
  const byApi = scope.route != null;
  $("u-rows-title").textContent = byApi ? `Từng API của ${scope.route}` : "Từng dịch vụ";
  const rows = [...usage.rows].sort((a, b) =>
    (sortValue(b, sort.by) - sortValue(a, sort.by)) * (sort.down ? 1 : -1) || b.total - a.total);
  const most = Math.max(...rows.map((row) => row.total));
  $("u-rows").replaceChildren(
    el("thead", {}, el("tr", {},
      el("th", { textContent: byApi ? "API" : "Dịch vụ", scope: "col" }),
      ...COLUMNS.map(([by, name]) => {
        const button = el("button", { type: "button", textContent: name });
        button.onclick = () => {
          sort = { by, down: sort.by === by ? !sort.down : true };
          showRows();
          $("u-rows").querySelector("[aria-sort] button").focus();
        };
        const head = el("th", { scope: "col" }, button);
        if (sort.by === by) head.setAttribute("aria-sort", sort.down ? "descending" : "ascending");
        return head;
      }))),
    el("tbody", {}, ...rows.map((row) => {
      const name = byApi
        ? el("span", { className: "path" }, el("b", { textContent: row.method }), ` ${row.api}`)
        : el("span", { className: "path", textContent: row.route ?? "Không khớp dịch vụ nào" });
      const open = el("button", { type: "button", disabled: row.route == null }, name);
      open.onclick = () => (byApi ? look(row.route, row.method, row.api) : look(row.route));
      const bar = el("span", { className: "share", ariaHidden: "true" });
      for (const [state] of STATES) {
        if (!row[state]) continue;
        const part = el("i", { className: `key ${state}` });
        part.style.width = `${(row[state] / most) * 100}%`;
        bar.append(part);
      }
      return el("tr", {}, el("th", { scope: "row" }, open, bar),
        ...COLUMNS.map(([by, , show]) => el("td", { textContent: show(row), className: by === "failed" && row.failed ? "bad" : "" })));
    })));
  $("u-more").textContent = usage.more ? `Còn ${number.format(usage.more)} API ít được gọi hơn không hiện ở đây.` : "";
}

/* ---- Biểu đồ ---- */

const LEFT = 64, RIGHT = 12, TOP = 10, BOTTOM = 24, HEIGHT = 190;

/** Các mốc tròn của trục dọc, từ 0 tới ít nhất `top`. */
function ticks(top, whole) {
  if (!top) return [0, 1];
  const rough = top / 4;
  const power = 10 ** Math.floor(Math.log10(rough));
  let size = [1, 2, 5, 10].find((each) => each * power >= rough) * power;
  if (whole) size = Math.max(1, size);
  return Array.from({ length: Math.ceil(top / size) + 1 }, (_, index) => index * size);
}

function chart(host, top, whole, label, marks) {
  const width = host.clientWidth;
  const { columns } = usage;
  const marksY = ticks(top, whole);
  const plot = { width: width - LEFT - RIGHT, height: HEIGHT - TOP - BOTTOM };
  const slot = plot.width / columns.length;
  const x = (index) => LEFT + slot * index;
  const y = (value) => TOP + plot.height * (1 - value / marksY.at(-1));
  const root = svg("svg", { width, height: HEIGHT, role: "img", tabindex: 0 });
  root.setAttribute("aria-label", host.dataset.name);
  for (const value of marksY) {
    const text = svg("text", { x: LEFT - 8, y: y(value) + 4, class: "tick end" });
    text.textContent = label(value);
    root.append(svg("line", { x1: LEFT, x2: width - RIGHT, y1: y(value), y2: y(value), class: value ? "grid" : "base" }), text);
  }
  // Nhiều ngày thì đánh dấu đầu ngày, trong một ngày thì đánh dấu giờ.
  const dates = columns.map(({ at }) => new Date(at * 1000));
  const midnight = (date) => !date.getHours() && !date.getMinutes();
  const all = dates.map((_, index) => index);
  const days = all.filter((index) => midnight(dates[index]));
  const wanted = days.length > 2 ? days : all;
  const every = Math.ceil(wanted.length / Math.max(1, Math.floor(plot.width / 64)));
  for (const index of wanted.filter((_, order) => order % every === 0)) {
    const at = x(index) + (usage.step >= DAY ? slot / 2 : 0);
    if (at > width - RIGHT - 16) continue;
    const text = svg("text", { x: at, y: HEIGHT - 6, class: "tick middle" });
    text.textContent = midnight(dates[index]) ? dayMonth(dates[index]) : clockOf(dates[index]);
    root.append(text);
  }
  const hover = svg("rect", { y: TOP, width: slot, height: plot.height, class: "hover", visibility: "hidden" });
  root.append(hover, ...marks({ x, y, slot }));

  const tip = el("div", { className: "tip", hidden: true });
  let current = null;
  const show = (index) => {
    current = index;
    hover.setAttribute("visibility", index == null ? "hidden" : "visible");
    tip.hidden = index == null;
    if (index == null) return;
    hover.setAttribute("x", x(index));
    const each = columns[index];
    const line = (key, value, name) => el("p", {}, el("i", { className: `key line ${key}` }), el("b", { textContent: value }), ` ${name}`);
    tip.replaceChildren(el("p", { className: "muted", textContent: columnName(each) }),
      ...(host.id === "u-calls-chart"
        ? [...STATES.map(([state, name]) => line(state, number.format(each[state]), name.toLowerCase())),
          el("p", { className: "muted", textContent: `Tổng ${number.format(each.total)}, ${number.format(each.failed)} lỗi` })]
        : [...TIMES.map(([name, title, key]) => line(key, long(each[name]), title)),
          el("p", { className: "muted", textContent: `Từ cache: ${ms(each.hit_ms)}` })]));
    const at = x(index) + slot / 2;
    const left = at + 12 + tip.offsetWidth > width ? at - 12 - tip.offsetWidth : at + 12;
    tip.style.left = `${Math.max(0, left)}px`;
  };
  const clamp = (index) => Math.min(columns.length - 1, Math.max(0, index));
  root.onpointermove = root.onpointerdown = (event) =>
    show(clamp(Math.floor((event.clientX - root.getBoundingClientRect().left - LEFT) / slot)));
  root.onpointerleave = () => show(null);
  root.onfocus = () => { if (root.matches(":focus-visible")) show(columns.length - 1); };
  root.onblur = () => show(null);
  root.onkeydown = (event) => {
    const move = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
    if (!move) return;
    event.preventDefault();
    show(clamp((current ?? columns.length) + move));
  };
  host.replaceChildren(root, tip);
}

function drawCalls() {
  const most = Math.max(...usage.columns.map((each) => each.total));
  chart($("u-calls-chart"), most, true, (value) => number.format(value), ({ x, y, slot }) => {
    const width = Math.max(1, Math.min(24, slot - 2));
    return usage.columns.flatMap((each, index) => {
      const left = x(index) + (slot - width) / 2;
      const present = STATES.filter(([state]) => each[state]);
      let below = 0;
      return present.map(([state], order) => {
        const last = order === present.length - 1;
        const bottom = y(below) - (order ? 2 : 0); // Khe 2px giữa hai phần.
        below += each[state];
        const top = Math.min(y(below), bottom - 1);
        const round = last ? Math.min(4, width / 2, bottom - top) : 0;
        return svg("path", { class: `fill ${state}`,
          d: `M${left} ${bottom}V${top + round}q0 ${-round} ${round} ${-round}h${width - 2 * round}q${round} 0 ${round} ${round}V${bottom}z` });
      });
    });
  });
}

function drawTimes() {
  const most = Math.max(0, ...usage.columns.map((each) => each.upstream_p95_ms ?? 0));
  chart($("u-time-chart"), most, false, ms, ({ x, y, slot }) => TIMES.toReversed().flatMap(([name, , key]) => {
    // Đứt nét ở chỗ không có lần gọi nào, thay vì nối qua như thể có số liệu.
    const runs = [];
    usage.columns.forEach((each, index) => {
      if (each[name] == null) return;
      const point = [x(index) + slot / 2, y(each[name]), index];
      if (runs.at(-1)?.at(-1)[2] === index - 1) runs.at(-1).push(point);
      else runs.push([point]);
    });
    return runs.map((run) => run.length === 1
      ? svg("circle", { cx: run[0][0], cy: run[0][1], r: 4, class: `dot ${key}` })
      : svg("path", { d: `M${run.map(([a, b]) => `${a} ${b}`).join("L")}`, class: `stroke ${key}` }));
  }));
}

function drawCharts() {
  if (!usage?.total.total || !$("u-calls-chart").clientWidth) return;
  drawCalls();
  drawTimes();
}

let drawnWidth = 0;
new ResizeObserver(([{ contentRect }]) => {
  if (contentRect.width === drawnWidth) return;
  drawnWidth = contentRect.width;
  drawCharts();
}).observe($("u-calls-chart"));
