"use strict";

const byId = (id) => document.getElementById(id);
const query = byId("sql");
const run = byId("run");
const clear = byId("clear");
const preview = byId("data-preview");
const exportButton = byId("export");
const names = { sqlite: "SQLite", duckdb: "DuckDB", csv: "CSV", python: "Медиатор · Python" };
const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 4 });
const date = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "short" });
let catalog;
let activeEntry;
let activeView = "workspace";
let running = false;
let previewRequest;
let currentResult;
let exporting = false;
const ratioFormat = new Intl.NumberFormat("ru-RU", {minimumFractionDigits: 1, maximumFractionDigits: 1});

function el(parent, tag, content = "", className) {
  const node = document.createElement(tag);
  node.textContent = content;
  if (className) node.className = className;
  parent.append(node);
  return node;
}

function status(id, value, error = false) {
  const line = byId(id);
  line.textContent = value;
  line.classList.toggle("error", error);
}

async function api(url, config) {
  const response = await fetch(url, config);
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error);
  return payload;
}

function ms(value) {
  return `${number.format(value)} мс`;
}

function valueText(value) {
  if (value === null) return "NULL";
  return typeof value === "number" ? number.format(value) : String(value);
}

function columns(root, table) {
  const list = el(root, "ul", "", "columns");
  for (const [name, type] of Object.entries(table.columns)) {
    const row = el(list, "li");
    el(row, "code", name);
    el(row, "span", type);
  }
}

function schema(root, table, open = false) {
  const detail = el(root, "details", "", "schema-item");
  detail.open = open;
  const summary = el(detail, "summary");
  el(summary, "code", table.name);
  el(summary, "span", `${names[table.source_id]} · ${number.format(table.rows)} строк`, "summary-note");
  columns(detail, table);
}

function calibration(root, values) {
  const labels = {
    startup_ms: "Запуск",
    scan_ms_per_row: "Чтение строки",
    stage_setup_ms: "Подготовка временной таблицы",
    stage_ms_per_row: "Загрузка строки",
    join_ms_per_row: "Обработка строки при JOIN",
    sample_rows: "Строк в пробе",
  };
  const detail = el(root, "details", "", "calibration");
  el(detail, "summary", "Параметры модели стоимости");
  const list = el(detail, "dl", "", "cost-list");
  for (const [key, label] of Object.entries(labels)) {
    if (!(key in values)) continue;
    const pair = el(list, "div");
    el(pair, "dt", label);
    el(pair, "dd", key === "sample_rows" ? number.format(values[key]) : ms(values[key]));
  }
}

function renderCatalog() {
  const navigation = byId("catalog-mini");
  const sourceCards = byId("sources");
  const mediatorProfile = byId("mediator-profile-content");
  navigation.replaceChildren();
  sourceCards.replaceChildren();
  mediatorProfile.replaceChildren();
  for (const table of catalog.tables) schema(navigation, table, true);
  for (const source of catalog.sources) {
    const isMediator = source.id === "python";
    const card = isMediator ? mediatorProfile : el(sourceCards, "article", "", "panel source-card");
    if (!isMediator) {
      card.dataset.source = source.id;
      const title = el(card, "div", "", "source-title");
      el(title, "h2", source.label);
      el(title, "span", source.id === "csv" ? "Файл" : "СУБД", "source-badge");
      el(card, "p", source.kind, "muted");
    }
    for (const table of catalog.tables.filter((item) => item.source_id === source.id)) {
      schema(card, table, true);
      const button = el(card, "button", "Посмотреть данные", "thin preview-button");
      button.type = "button";
      button.setAttribute("aria-label", `Посмотреть данные: ${table.name}`);
      button.addEventListener("click", () => previewTable(table.name));
    }
    el(card, "h3", "Операции");
    const list = el(card, "ul", "", "capabilities");
    for (const item of source.capabilities) el(list, "li", item.label);
    calibration(card, source.calibration);
  }
}

async function previewTable(name) {
  const request = new AbortController();
  previewRequest?.abort();
  previewRequest = request;
  byId("preview-title").textContent = `Данные таблицы ${name}`;
  byId("preview-content").hidden = true;
  status("preview-status", "Загружаем первые пять строк…");
  if (!preview.open) preview.showModal();
  try {
    const data = await api(`/api/preview/${encodeURIComponent(name)}`, { signal: request.signal });
    if (request.signal.aborted) return;
    renderTable(byId("preview-table"), data.columns, data.rows);
    byId("preview-content").hidden = false;
    status("preview-status", data.rows.length ? "" : "Таблица пуста.");
  } catch (error) {
    if (!request.signal.aborted) status("preview-status", error.message, true);
  }
}

preview.addEventListener("close", () => {
  if (!preview.open) previewRequest?.abort();
});

function renderTable(table, headers, rows) {
  const head = table.tHead ?? table.createTHead();
  const body = table.tBodies[0] ?? table.createTBody();
  head.replaceChildren();
  body.replaceChildren();
  const heading = el(head, "tr");
  for (const column of headers) el(heading, "th", column).scope = "col";
  for (const row of rows) {
    const tr = el(body, "tr");
    for (const value of row) el(tr, "td", valueText(value), typeof value === "number" ? "num" : "");
  }
}

function tile(parent, title, value) {
  const box = el(parent, "div", "", "tile");
  el(box, "span", title);
  el(box, "strong", value);
}

function showSteps(parent, steps) {
  const list = el(parent, "ul");
  for (const item of steps) {
    const entry = el(list, "li");
    const box = el(entry, "div", "", "plan-node");
    const header = el(box, "div", "", "node-head");
    el(header, "strong", item.operator);
    el(header, "span", names[item.engine], "node-engine");
    const rows = item.rows === undefined ? "" : ` · ≈ ${number.format(item.rows)} строк`;
    el(box, "div", item.detail + rows, "node-note");
    if (item.children.length) showSteps(entry, item.children);
  }
}

function showLogic(parent, logical) {
  const detail = el(parent, "details", "", "logic");
  el(detail, "summary", "Логический разбор запроса");
  const lines = [logical.operators.join(" → ")];
  for (const table of logical.tables) {
    lines.push(`${table.table} AS ${table.alias} [${names[table.source]}]: ${table.columns.join(", ")}`);
    for (const filter of table.filters) lines.push(`  Фильтр: ${filter}`);
  }
  if (logical.join) lines.push(`JOIN: ${logical.join}`);
  if (logical.residual.length) lines.push(`Фильтр после соединения: ${logical.residual.join(" AND ")}`);
  el(detail, "pre", lines.join("\n"));
}

function chartLabels(label) {
  const words = label.split(" ");
  if (label.length < 20 || words.length < 2) return label;
  const midpoint = Math.ceil(words.length / 2);
  return [words.slice(0, midpoint).join(" "), words.slice(midpoint).join(" ")];
}

function renderChart(canvas, data) {
  const chosen = (plan) => plan.id === data.plan.id;
  const labels = data.alternatives.map((plan) => chartLabels(plan.label));
  const summary = data.alternatives.map((plan) =>
    `${plan.label}: оценка ${ms(plan.estimated_ms)}${chosen(plan) ? `, факт ${ms(data.actual_ms)}` : ""}`
  );
  canvas.setAttribute("aria-label", summary.join(". "));
  new window.Chart(canvas, {
    type: "bar",
    data: {
      labels,
      datasets: [
        {
          label: "Оценка",
          data: data.alternatives.map((plan) => plan.estimated_ms),
          backgroundColor: data.alternatives.map((plan) => chosen(plan) ? "#729bee" : "#b4becb"),
          borderRadius: 3,
        },
        {
          label: "Факт",
          data: data.alternatives.map((plan) => chosen(plan) ? data.actual_ms : null),
          backgroundColor: "#204f9e",
          borderRadius: 3,
        },
      ],
    },
    options: {
      animation: false,
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: { ticks: { color: "#41536e", maxRotation: 0, autoSkip: false, font: { size: 10 } }, grid: { display: false } },
        y: { beginAtZero: true, title: { display: true, text: "мс", color: "#41536e" } },
      },
      plugins: {
        legend: { labels: { usePointStyle: true, boxWidth: 9 } },
        tooltip: { callbacks: { label: (context) => `${context.dataset.label}: ${ms(context.parsed.y)}` } },
      },
    },
  });
}

function renderPlan(root, data) {
  const template = byId("plan-template").content.cloneNode(true);
  const group = template.querySelector(".plan-summary");
  tile(group, "Выбранный план", data.plan.label);
  tile(group, "Оценка стоимости", ms(data.plan.estimated_ms));
  tile(group, "Фактическое время", ms(data.actual_ms));
  const tree = template.querySelector(".plan-tree");
  el(tree, "h3", "Дерево операторов");
  showSteps(tree, data.plan.steps);
  const alternatives = template.querySelector(".alternatives");
  const maximum = Math.max(0, ...data.alternatives.map((plan) => plan.estimated_ms));
  for (const plan of data.alternatives) {
    const winner = plan.id === data.plan.id;
    const detail = el(alternatives, "details", "", winner ? "estimate-item chosen" : "estimate-item");
    const summary = el(detail, "summary");
    el(summary, "span", winner ? `${plan.label} · выбран` : plan.label);
    el(summary, "span", ms(plan.estimated_ms), "estimate");
    const track = el(summary, "span", "", "cost-track");
    track.setAttribute("aria-hidden", "true");
    const fill = el(track, "span", "", "cost-fill");
    const share = maximum > 0 ? Math.min(100, Math.max(0, plan.estimated_ms / maximum * 100)) : 0;
    fill.style.width = `${share}%`;
    if (!winner && share === 100) detail.classList.add("highest-cost");
    const costs = el(detail, "dl", "", "cost-list");
    for (const [name, cost] of Object.entries(plan.cost_parts)) {
      const row = el(costs, "div");
      el(row, "dt", name);
      el(row, "dd", ms(cost));
    }
  }
  if (data.logical) showLogic(template.querySelector(".plan"), data.logical);
  const oldCanvas = root.querySelector("canvas");
  if (oldCanvas) window.Chart?.getChart(oldCanvas)?.destroy();
  const canvas = template.querySelector("#cost-chart");
  if (root.id === "history-plan") canvas.id = "history-cost-chart";
  root.replaceChildren(template);
  if (window.Chart) renderChart(canvas, data);
  else canvas.parentElement.hidden = true;
}

function updateExportButton() {
  exportButton.disabled = exporting || !currentResult?.rows.length;
}

async function downloadResult() {
  if (exportButton.disabled) return;
  const result = currentResult;
  exporting = true;
  updateExportButton();
  status("export-status", "");
  try {
    const response = await fetch("/api/export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ columns: result.columns, rows: result.rows }),
    });
    if (!response.ok) {
      const problem = await response.json();
      throw new Error(problem.error);
    }
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = "query_result.xlsx";
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    if (result === currentResult) status("export-status", error.message, true);
  } finally {
    exporting = false;
    updateExportButton();
  }
}

function renderInsights(data) {
  const panel = byId("insights");
  const maximum = Math.max(...data.alternatives.map((plan) => plan.estimated_ms));
  const chosen = data.plan.estimated_ms;
  panel.replaceChildren();
  panel.hidden = !data.rows.length || data.alternatives.length < 2 || chosen <= 0 ||
    !Number.isFinite(maximum / chosen);
  if (panel.hidden) return;
  const ratio = maximum / chosen;
  const text = Math.round(ratio * 10) > 10
    ? `Выбранный план быстрее худшей альтернативы в ${ratioFormat.format(ratio)} раза!`
    : "Оценки выбранного плана и худшей альтернативы близки.";
  el(panel, "strong", text);
  el(panel, "span", "По оценкам стоимости планов.");
}

exportButton.addEventListener("click", downloadResult);

function renderExecution(data) {
  currentResult = data;
  exportButton.hidden = false;
  updateExportButton();
  status("export-status", "");
  renderInsights(data);
  renderTable(byId("result-table"), data.columns, data.rows);
  byId("row-count").textContent = data.truncated
    ? `Первые ${number.format(data.rows.length)} строк`
    : `Строк: ${number.format(data.rows.length)}`;
  byId("no-rows").hidden = data.rows.length > 0;
  const execution = byId("execution");
  execution.hidden = false;
  execution.classList.remove("appearing");
  void execution.offsetWidth;
  execution.classList.add("appearing");
  renderPlan(byId("execution-plan"), data);
}

function editorState() {
  run.disabled = running || !catalog || !query.value.trim();
  clear.disabled = running || !catalog || !query.value;
  query.readOnly = running;
}

function selectView(next) {
  activeView = next;
  for (const button of document.querySelectorAll(".nav-button")) {
    const active = button.dataset.view === next;
    button.classList.toggle("active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
    byId(button.dataset.view).hidden = !active;
  }
  if (next === "history-view") loadHistory();
  window.scrollTo(0, 0);
}

async function openHistory(id) {
  try {
    activeEntry = await api(`/api/history/${id}`);
    byId("history-sql").textContent = activeEntry.sql;
    byId("history-entry-title").textContent = `Запрос №${activeEntry.id}`;
    byId("history-entry").hidden = false;
    renderPlan(byId("history-plan"), activeEntry);
    status("history-status", "");
  } catch (error) {
    status("history-status", error.message, true);
  }
}

async function loadHistory() {
  try {
    const items = await api("/api/history");
    byId("no-history").hidden = items.length > 0;
    const wrap = byId("history-table");
    wrap.hidden = items.length === 0;
    const table = document.createElement("table");
    renderTable(table, ["Запрос", "Время запуска", "Выбранный план", "Оценка", "Факт", "Строки"], []);
    const body = table.tBodies[0];
    for (const item of items) {
      const row = el(body, "tr");
      const button = el(el(row, "td"), "button", `№${item.id} · ${item.sql.split("\n")[0].slice(0, 75)}`, "thin sql-line");
      button.type = "button";
      button.addEventListener("click", () => openHistory(item.id));
      for (const value of [date.format(new Date(item.submitted_at)), item.plan_label, ms(item.estimated_ms),
        ms(item.actual_ms), number.format(item.returned_rows)]) el(row, "td", value);
    }
    wrap.replaceChildren(table);
    status("history-status", "");
  } catch (error) {
    status("history-status", error.message, true);
  }
}

for (const button of document.querySelectorAll(".nav-button")) {
  button.addEventListener("click", () => selectView(button.dataset.view));
}
byId("reuse").addEventListener("click", () => {
  if (!activeEntry || running) return;
  query.value = activeEntry.sql;
  byId("execution").hidden = true;
  status("query-status", "");
  editorState();
  selectView("workspace");
  query.focus();
});
query.addEventListener("input", () => {
  byId("execution").hidden = true;
  status("query-status", "");
  editorState();
});
clear.addEventListener("click", () => {
  query.value = "";
  query.dispatchEvent(new Event("input"));
  query.focus();
});
query.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
    event.preventDefault();
    if (!run.disabled) byId("query-form").requestSubmit();
  }
});

byId("query-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (run.disabled) return;
  const sql = query.value.trim();
  running = true;
  editorState();
  byId("execution").hidden = true;
  status("query-status", "Оцениваем планы и выполняем выбранный…");
  try {
    const result = await api("/api/query", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sql }),
    });
    renderExecution(result);
    status("query-status", "");
    if (activeView === "workspace") byId("execution-title").focus();
    if (activeView === "history-view") loadHistory();
  } catch (error) {
    status("query-status", error.message, true);
  } finally {
    running = false;
    editorState();
  }
});

(async () => {
  try {
    catalog = await api("/api/catalog");
    query.value = catalog.default_sql;
    renderCatalog();
    query.disabled = false;
    editorState();
  } catch (error) {
    status("query-status", error.message, true);
  }
})();
