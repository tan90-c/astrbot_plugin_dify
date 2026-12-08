const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;

const $ = (id) => document.getElementById(id);
const els = {
  navHome: $("nav-home"),
  search: $("search"),
  filters: $("filters"),
  wfList: $("wf-list"),
  sidebarFoot: $("sidebar-foot"),
  add: $("btn-add"),
  homeAdd: $("home-add"),
  save: $("btn-save"),
  refresh: $("btn-refresh"),
  saveState: $("save-state"),
  crumbCurrent: $("crumb-current"),
  defaultTimeout: $("default-timeout"),
  maxChars: $("max-output-chars"),
  statTotal: $("stat-total"),
  statEnabled: $("stat-enabled"),
  statDisabled: $("stat-disabled"),
  statMissing: $("stat-missing"),
  homeView: $("home-view"),
  editorView: $("editor-view"),
  pageError: $("page-error"),
  pageErrorText: $("page-error-text"),
  retry: $("btn-retry"),
  toast: $("toast"),
  modalMask: $("modal-mask"),
  modalTitle: $("modal-title"),
  modalMessage: $("modal-message"),
  modalOk: $("modal-ok"),
  modalCancel: $("modal-cancel"),
  tpl: $("editor-tpl"),
};

const state = {
  settings: { max_output_chars: 4000, default_timeout_seconds: 600 },
  workflows: [],
  selectedId: null,
  query: "",
  filter: "all",
};

let dirty = false;
let saving = false;
let expanded = new Set();
let seq = 0;
let modalResolve = null;
let toastTimer = null;

function uid() {
  seq += 1;
  return `wf_${Date.now().toString(36)}_${seq}`;
}

function errText(err) {
  if (!err) return "未知错误";
  if (typeof err === "string") return err;
  const raw = err.message || String(err);
  try {
    const parsed = JSON.parse(raw);
    if (parsed && parsed.message) return parsed.message;
  } catch (_) {
    /* not JSON */
  }
  return raw;
}

function toast(message, isError = false) {
  els.toast.textContent = message;
  els.toast.classList.toggle("error", isError);
  els.toast.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => els.toast.classList.remove("show"), 3200);
}

function askConfirm(message, title = "确认") {
  els.modalTitle.textContent = title;
  els.modalMessage.textContent = message;
  els.modalMask.classList.add("show");
  return new Promise((resolve) => {
    modalResolve = resolve;
  });
}

function finishModal(value) {
  els.modalMask.classList.remove("show");
  const resolve = modalResolve;
  modalResolve = null;
  if (resolve) resolve(value);
}

function applyTheme(context) {
  let dark = null;
  if (context && typeof context === "object") {
    if (typeof context.isDark === "boolean") dark = context.isDark;
    else if (context.theme === "dark" || context.theme === "light") dark = context.theme === "dark";
  }
  if (dark === null) {
    const current = document.documentElement.dataset.theme;
    if (current === "dark" || current === "light") dark = current === "dark";
  }
  if (dark === null && window.matchMedia) {
    dark = window.matchMedia("(prefers-color-scheme: dark)").matches;
  }
  document.documentElement.dataset.theme = dark ? "dark" : "light";
}

function parseExtra(raw) {
  const text = String(raw || "").trim();
  if (!text) return { ok: true, value: {} };
  try {
    const value = JSON.parse(text);
    if (!value || typeof value !== "object" || Array.isArray(value)) {
      return { ok: false, value: {}, error: "固定输入必须是 JSON 对象" };
    }
    return { ok: true, value };
  } catch (err) {
    return { ok: false, value: {}, error: `固定输入不是合法 JSON：${err.message}` };
  }
}

function normalizeItem(raw) {
  const extra =
    raw && typeof raw.extra_inputs === "object" && !Array.isArray(raw.extra_inputs)
      ? raw.extra_inputs
      : {};
  const hasExtra = extra && Object.keys(extra).length > 0;
  return {
    _id: uid(),
    name: String(raw?.name || ""),
    description: String(raw?.description || ""),
    base_url: String(raw?.base_url || ""),
    run_url: String(raw?.run_url || ""),
    api_key: "",
    api_key_masked: String(raw?.api_key_masked || ""),
    has_api_key: Boolean(raw?.has_api_key),
    original_name: String(raw?.original_name || raw?.name || ""),
    input_key: String(raw?.input_key ?? "query"),
    output_key: String(raw?.output_key ?? "result"),
    response_mode: String(raw?.response_mode || "auto"),
    timeout_seconds: Number(raw?.timeout_seconds || 0),
    extra_inputs: extra,
    required_inputs: (Array.isArray(raw?.required_inputs) ? raw.required_inputs : []).map((p) => ({
      name: String(p?.name || ""),
      description: String(p?.description || ""),
      required: p?.required !== false,
    })),
    enabled: raw?.enabled !== false,
    _extraRaw: hasExtra ? JSON.stringify(extra, null, 2) : "",
    _testText: "",
    _testInputsRaw: "",
  };
}

function hasKey(item) {
  return Boolean(item.has_api_key || item.api_key);
}

function setDirty(value) {
  dirty = Boolean(value);
  els.saveState.textContent = dirty ? "有未保存修改" : "已保存";
  els.saveState.classList.toggle("dirty", dirty);
  els.save.disabled = saving || !dirty;
}

function selectedItem() {
  return state.workflows.find((w) => w._id === state.selectedId) || null;
}

function counts() {
  const total = state.workflows.length;
  let enabled = 0;
  let disabled = 0;
  let missing = 0;
  for (const item of state.workflows) {
    if (item.enabled) enabled += 1;
    else disabled += 1;
    if (item.enabled && !hasKey(item)) missing += 1;
  }
  return { all: total, enabled, disabled, missing };
}

function filteredWorkflows() {
  const q = state.query.trim().toLowerCase();
  return state.workflows.filter((item) => {
    if (state.filter === "enabled" && !item.enabled) return false;
    if (state.filter === "disabled" && item.enabled) return false;
    if (state.filter === "missing" && !(item.enabled && !hasKey(item))) return false;
    if (!q) return true;
    return (
      item.name.toLowerCase().includes(q) ||
      item.description.toLowerCase().includes(q)
    );
  });
}

function renderSidebar() {
  const c = counts();
  for (const el of document.querySelectorAll("[data-count]")) {
    const key = el.dataset.count;
    el.textContent = String(c[key] ?? 0);
  }
  for (const btn of els.filters.querySelectorAll(".filter")) {
    btn.classList.toggle("active", btn.dataset.filter === state.filter);
  }
  els.sidebarFoot.textContent = `共 ${c.all} 个 · 已启用 ${c.enabled} 个`;
  els.navHome.classList.toggle("active", state.selectedId === null);

  const items = filteredWorkflows();
  els.wfList.replaceChildren();
  if (!items.length) {
    const empty = document.createElement("div");
    empty.className = "list-empty";
    empty.textContent = state.workflows.length ? "没有匹配的工作流" : "还没有工作流，点上方添加";
    els.wfList.appendChild(empty);
    return;
  }

  for (const item of items) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "wf-item";
    btn.dataset.id = item._id;
    if (item._id === state.selectedId) btn.classList.add("active");

    const dot = document.createElement("span");
    dot.className = "dot " + (!item.enabled ? "off" : hasKey(item) ? "ok" : "warn");

    const meta = document.createElement("span");
    meta.className = "wf-meta";
    const name = document.createElement("span");
    name.className = "wf-name";
    name.textContent = item.name || "未命名";
    const desc = document.createElement("span");
    desc.className = "wf-desc";
    desc.textContent = item.description || (item.enabled ? "已启用" : "已停用");
    meta.append(name, desc);

    btn.append(dot, meta);
    btn.addEventListener("click", () => selectItem(item._id));
    els.wfList.appendChild(btn);
  }
}

function renderHome() {
  els.defaultTimeout.value = state.settings.default_timeout_seconds ?? 600;
  els.maxChars.value = state.settings.max_output_chars ?? 4000;
  const c = counts();
  els.statTotal.textContent = String(c.all);
  els.statEnabled.textContent = String(c.enabled);
  els.statDisabled.textContent = String(c.disabled);
  els.statMissing.textContent = String(c.missing);
}

function renderEditor() {
  const item = selectedItem();
  if (!item) {
    els.editorView.hidden = true;
    els.editorView.replaceChildren();
    els.homeView.hidden = false;
    els.crumbCurrent.textContent = "首页";
    return;
  }

  els.homeView.hidden = true;
  els.editorView.hidden = false;
  els.crumbCurrent.textContent = item.name || "未命名";

  const node = els.tpl.content.firstElementChild.cloneNode(true);
  const field = (name) => node.querySelector(`[data-field="${name}"]`);

  field("enabled").checked = item.enabled;
  field("name").value = item.name;
  field("description").value = item.description;
  field("base_url").value = item.base_url;
  field("run_url").value = item.run_url;
  field("api_key").value = "";
  field("input_key").value = item.input_key;
  field("output_key").value = item.output_key;
  field("response_mode").value = item.response_mode;
  field("timeout_seconds").value = item.timeout_seconds || "";
  field("extra_inputs").value = item._extraRaw;
  field("test_text").value = item._testText || "";
  field("test_inputs").value = item._testInputsRaw || "";
  field("test_text").placeholder = item.input_key
    ? `测试输入，会写入 ${item.input_key}`
    : "该工作流没有主输入变量，请在下方测试参数中填写";

  const keyInput = field("api_key");
  keyInput.placeholder = item.api_key_masked
    ? `已保存 ${item.api_key_masked}，留空不修改`
    : "app-...";

  const advanced = node.querySelector('[data-role="advanced"]');
  const toggle = node.querySelector('[data-action="toggle-advanced"]');
  const autoOpen = Boolean(item.run_url || (item.extra_inputs && Object.keys(item.extra_inputs).length));
  if (autoOpen) expanded.add(item._id);
  advanced.hidden = !expanded.has(item._id);
  toggle.textContent = advanced.hidden ? "高级选项" : "收起高级选项";

  const paramsBox = node.querySelector('[data-role="params"]');
  if (paramsBox) {
    for (const param of item.required_inputs || []) {
      paramsBox.appendChild(renderParamRow(param));
    }
  }

  updateChip(node, item);
  els.editorView.replaceChildren(node);
}

function renderParamRow(param) {
  const row = document.createElement("div");
  row.className = "param-row";
  row.setAttribute("data-role", "param-row");

  const name = document.createElement("input");
  name.dataset.param = "name";
  name.placeholder = "变量名，如 role_id";
  name.maxLength = 64;
  name.value = param.name || "";

  const desc = document.createElement("input");
  desc.dataset.param = "description";
  desc.placeholder = "说明，如 角色 ID";
  desc.maxLength = 200;
  desc.value = param.description || "";

  const label = document.createElement("label");
  label.className = "param-required";
  const check = document.createElement("input");
  check.type = "checkbox";
  check.dataset.param = "required";
  check.checked = param.required !== false;
  label.append(check, document.createTextNode("必填"));

  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "btn small danger-ghost";
  remove.dataset.action = "remove-param";
  remove.textContent = "删除";

  row.append(name, desc, label, remove);
  return row;
}

function updateChip(node, item) {
  const chip = node.querySelector('[data-role="status"]');
  if (!chip) return;
  chip.classList.remove("warn", "off");
  if (!item.enabled) {
    chip.textContent = "已停用";
    chip.classList.add("off");
  } else if (hasKey(item)) {
    chip.textContent = "已配置";
  } else {
    chip.textContent = "缺少 Key";
    chip.classList.add("warn");
  }
}

function render() {
  renderSidebar();
  renderHome();
  renderEditor();
}

function selectItem(id) {
  if (state.selectedId === id) return;
  syncEditor();
  state.selectedId = id;
  render();
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function syncEditor() {
  const item = selectedItem();
  if (!item) return;
  for (const el of els.editorView.querySelectorAll("[data-field]")) {
    const name = el.dataset.field;
    if (name === "enabled") item.enabled = el.checked;
    else if (name === "api_key") item.api_key = el.value.trim();
    else if (name === "extra_inputs") item._extraRaw = el.value;
    else if (name === "test_text") item._testText = el.value;
    else if (name === "test_inputs") item._testInputsRaw = el.value;
    else if (name === "timeout_seconds") item.timeout_seconds = Number(el.value || 0);
    else item[name] = el.value;
  }
  const paramsBox = els.editorView.querySelector('[data-role="params"]');
  if (paramsBox) {
    item.required_inputs = [...paramsBox.querySelectorAll('[data-role="param-row"]')]
      .map((row) => ({
        name: row.querySelector('[data-param="name"]').value.trim(),
        description: row.querySelector('[data-param="description"]').value.trim(),
        required: row.querySelector('[data-param="required"]').checked,
      }))
      .filter((param) => param.name);
  }
}

function syncGlobals() {
  state.settings.max_output_chars = Math.max(
    0,
    Math.min(200000, Number(els.maxChars.value || 0))
  );
  state.settings.default_timeout_seconds = Math.max(
    10,
    Math.min(86400, Number(els.defaultTimeout.value || 600))
  );
}

function buildWorkflowPayload(item) {
  const extra = parseExtra(item._extraRaw);
  if (!extra.ok) throw new Error(extra.error);
  const name = (item.name || "").trim();
  if (!name) throw new Error("工作流名称不能为空");
  if (!item.base_url.trim() && !item.run_url.trim()) {
    throw new Error(`工作流「${name}」缺少 Dify 地址`);
  }
  const requiredInputs = [];
  const seenParams = new Set();
  for (const param of item.required_inputs || []) {
    const paramName = (param.name || "").trim();
    if (!paramName) continue;
    if (seenParams.has(paramName)) {
      throw new Error(`工作流「${name}」的调用参数重复：${paramName}`);
    }
    seenParams.add(paramName);
    requiredInputs.push({
      name: paramName,
      description: (param.description || "").trim(),
      required: param.required !== false,
    });
  }
  return {
    name,
    description: (item.description || "").trim(),
    base_url: item.base_url.trim(),
    run_url: item.run_url.trim(),
    api_key: item.api_key || "",
    original_name: item.original_name || name,
    input_key: (item.input_key || "").trim(),
    output_key: (item.output_key || "").trim(),
    response_mode: item.response_mode || "auto",
    timeout_seconds: Number(item.timeout_seconds || 0),
    extra_inputs: extra.value,
    required_inputs: requiredInputs,
    enabled: Boolean(item.enabled),
  };
}

function collectAll() {
  syncEditor();
  syncGlobals();
  const workflows = [];
  const names = new Set();
  for (const item of state.workflows) {
    const wf = buildWorkflowPayload(item);
    if (names.has(wf.name)) throw new Error(`工作流名称重复：${wf.name}`);
    names.add(wf.name);
    workflows.push(wf);
  }
  return {
    settings: { ...state.settings },
    workflows,
  };
}

async function load() {
  const currentName = selectedItem()?.name || "";
  els.pageError.hidden = true;
  try {
    const data = await bridge.apiGet("panel");
    if (!data || typeof data !== "object") throw new Error("面板返回数据格式错误");
    state.settings = Object.assign(
      { max_output_chars: 4000, default_timeout_seconds: 600 },
      data.settings || {}
    );
    state.workflows = (Array.isArray(data.workflows) ? data.workflows : []).map(normalizeItem);
    expanded = new Set();
    if (currentName) {
      const found = state.workflows.find((w) => w.name === currentName);
      state.selectedId = found ? found._id : null;
    }
    render();
    setDirty(false);
  } catch (err) {
    els.pageError.hidden = false;
    els.pageErrorText.textContent = `加载失败：${errText(err)}`;
  }
}

async function save() {
  if (saving) return;
  let payload;
  try {
    payload = collectAll();
  } catch (err) {
    toast(errText(err), true);
    return;
  }
  saving = true;
  els.save.disabled = true;
  els.save.textContent = "保存中…";
  try {
    await bridge.apiPost("panel/save", payload);
    toast(`已保存 ${payload.workflows.length} 个工作流`);
    setDirty(false);
    await load();
  } catch (err) {
    toast(`保存失败：${errText(err)}`, true);
  } finally {
    saving = false;
    els.save.textContent = "保存";
    els.save.disabled = !dirty;
  }
}

async function refresh() {
  if (dirty) {
    const ok = await askConfirm("有未保存的修改，刷新会丢失。继续？", "刷新");
    if (!ok) return;
  }
  await load();
}

function uniqueName() {
  const names = new Set(state.workflows.map((w) => (w.name || "").trim()));
  const base = "新工作流";
  if (!names.has(base)) return base;
  let i = 2;
  while (names.has(`${base} ${i}`)) i += 1;
  return `${base} ${i}`;
}

function addWorkflow() {
  syncEditor();
  const item = normalizeItem({
    name: uniqueName(),
    input_key: "query",
    output_key: "result",
    response_mode: "auto",
    enabled: true,
  });
  state.workflows.push(item);
  state.selectedId = item._id;
  state.query = "";
  state.filter = "all";
  els.search.value = "";
  expanded.add(item._id);
  setDirty(true);
  render();
  const nameInput = els.editorView.querySelector('[data-field="name"]');
  if (nameInput) {
    nameInput.focus();
    nameInput.select();
  }
  window.scrollTo({ top: 0, behavior: "smooth" });
}

async function deleteSelected() {
  const item = selectedItem();
  if (!item) return;
  const ok = await askConfirm(
    `删除工作流「${item.name || "未命名"}」？保存后生效。`,
    "删除工作流"
  );
  if (!ok) return;
  const index = state.workflows.indexOf(item);
  state.workflows = state.workflows.filter((w) => w !== item);
  expanded.delete(item._id);
  const next = state.workflows[Math.min(index, state.workflows.length - 1)];
  state.selectedId = next ? next._id : null;
  setDirty(true);
  render();
}

async function testSelected() {
  const item = selectedItem();
  if (!item) return;
  syncEditor();
  const button = els.editorView.querySelector('[data-action="run-test"]');
  const resultBox = els.editorView.querySelector('[data-role="result"]');
  const meta = els.editorView.querySelector('[data-role="test-meta"]');

  let wf;
  try {
    wf = buildWorkflowPayload(item);
  } catch (err) {
    toast(errText(err), true);
    return;
  }
  const testInputs = parseExtra(item._testInputsRaw);
  if (!testInputs.ok) {
    toast(testInputs.error, true);
    return;
  }

  if (button) {
    button.disabled = true;
    button.textContent = "测试中…";
  }
  if (resultBox) {
    resultBox.hidden = false;
    resultBox.classList.remove("error");
    resultBox.textContent = "正在执行工作流…";
  }
  if (meta) meta.textContent = "";
  try {
    const result = await bridge.apiPost("panel/test", {
      workflow: wf,
      test_text: (item._testText || "").trim() || "你好",
      inputs: testInputs.value,
    });
    if (result && result.ok) {
      if (resultBox) resultBox.textContent = result.output || "（工作流没有返回内容）";
      if (meta) meta.textContent = `${result.mode || "sync"} · ${result.elapsed ?? 0}s`;
    } else {
      if (resultBox) {
        resultBox.classList.add("error");
        resultBox.textContent = `失败：${(result && result.error) || "未知错误"}`;
      }
    }
  } catch (err) {
    if (resultBox) {
      resultBox.classList.add("error");
      resultBox.textContent = `失败：${errText(err)}`;
    }
  } finally {
    if (button) {
      button.disabled = false;
      button.textContent = "运行测试";
    }
  }
}

function bindEditorEvents() {
  els.editorView.addEventListener("input", (ev) => {
    const target = ev.target;
    const name = target?.dataset?.field;
    const paramName = target?.dataset?.param;
    if (!name && !paramName) return;
    const item = selectedItem();
    if (!item) return;
    if (paramName) {
      setDirty(true);
      return;
    }

    if (name === "enabled") {
      item.enabled = target.checked;
      updateChip(els.editorView, item);
      renderSidebar();
    } else if (name === "api_key") {
      item.api_key = target.value.trim();
      if (item.api_key) item.has_api_key = true;
      updateChip(els.editorView, item);
      renderSidebar();
    } else if (name === "extra_inputs") {
      item._extraRaw = target.value;
      const parsed = parseExtra(target.value);
      target.classList.toggle("invalid", !parsed.ok);
    } else if (name === "timeout_seconds") {
      item.timeout_seconds = Number(target.value || 0);
    } else if (name === "test_text") {
      item._testText = target.value;
      return;
    } else if (name === "test_inputs") {
      item._testInputsRaw = target.value;
      return;
    } else if (name === "name") {
      const old = item.name;
      item.name = target.value;
      els.crumbCurrent.textContent = target.value || "未命名";
      renderSidebar();
    } else {
      item[name] = target.value;
      if (name === "description") renderSidebar();
    }
    setDirty(true);
  });

  els.editorView.addEventListener("click", (ev) => {
    const action = ev.target?.dataset?.action;
    if (!action) return;
    if (action === "delete") {
      deleteSelected();
      return;
    }
    if (action === "run-test") {
      testSelected();
      return;
    }
    if (action === "add-param") {
      const box = els.editorView.querySelector('[data-role="params"]');
      if (!box) return;
      const row = renderParamRow({ name: "", description: "", required: true });
      box.appendChild(row);
      row.querySelector('[data-param="name"]')?.focus();
      setDirty(true);
      return;
    }
    if (action === "remove-param") {
      ev.target.closest('[data-role="param-row"]')?.remove();
      setDirty(true);
      return;
    }
    if (action === "toggle-advanced") {
      const advanced = els.editorView.querySelector('[data-role="advanced"]');
      const button = ev.target;
      const item = selectedItem();
      advanced.hidden = !advanced.hidden;
      if (item) {
        if (advanced.hidden) expanded.delete(item._id);
        else expanded.add(item._id);
      }
      button.textContent = advanced.hidden ? "高级选项" : "收起高级选项";
    }
  });
}

function bindStatic() {
  els.navHome.addEventListener("click", () => selectItem(null));
  els.add.addEventListener("click", addWorkflow);
  els.homeAdd.addEventListener("click", addWorkflow);
  els.save.addEventListener("click", save);
  els.refresh.addEventListener("click", refresh);
  els.retry.addEventListener("click", load);

  els.search.addEventListener("input", () => {
    state.query = els.search.value;
    renderSidebar();
  });

  els.filters.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".filter");
    if (!btn) return;
    state.filter = btn.dataset.filter || "all";
    renderSidebar();
  });

  els.defaultTimeout.addEventListener("input", () => {
    state.settings.default_timeout_seconds = Number(els.defaultTimeout.value || 600);
    setDirty(true);
  });
  els.maxChars.addEventListener("input", () => {
    state.settings.max_output_chars = Number(els.maxChars.value || 0);
    setDirty(true);
  });

  els.modalOk.addEventListener("click", () => finishModal(true));
  els.modalCancel.addEventListener("click", () => finishModal(false));
  els.modalMask.addEventListener("click", (ev) => {
    if (ev.target === els.modalMask) finishModal(false);
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && els.modalMask.classList.contains("show")) finishModal(false);
  });

  window.addEventListener("beforeunload", (ev) => {
    if (!dirty) return;
    ev.preventDefault();
    ev.returnValue = "";
  });

  window.addEventListener("unhandledrejection", (ev) => {
    toast(errText(ev.reason), true);
  });

  bindEditorEvents();
}

function boot() {
  bindStatic();

  if (!bridge) {
    els.pageError.hidden = false;
    els.pageErrorText.textContent = "面板桥接不可用，请从 AstrBot 插件页面打开。";
    return;
  }

  Promise.resolve()
    .then(() => bridge.ready())
    .then((context) => applyTheme(context))
    .catch(() => applyTheme(null))
    .then(() => load());
}

boot();
