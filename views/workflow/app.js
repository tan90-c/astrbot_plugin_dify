const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;

const $ = (id) => document.getElementById(id);
const els = {
  list: $("workflow-list"),
  empty: $("empty-state"),
  count: $("workflow-count"),
  add: $("btn-add"),
  emptyAdd: $("empty-add"),
  save: $("btn-save"),
  refresh: $("btn-refresh"),
  saveState: $("save-state"),
  defaultWorkflow: $("default-workflow"),
  defaultTimeout: $("default-timeout"),
  maxChars: $("max-output-chars"),
  pageError: $("page-error"),
  pageErrorText: $("page-error-text"),
  retry: $("btn-retry"),
  toast: $("toast"),
  modalMask: $("modal-mask"),
  modalTitle: $("modal-title"),
  modalMessage: $("modal-message"),
  modalOk: $("modal-ok"),
  modalCancel: $("modal-cancel"),
  tpl: $("card-tpl"),
};

const state = {
  settings: { max_output_chars: 4000, default_timeout_seconds: 600 },
  default_workflow: "",
  workflows: [],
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
  const extra = raw && typeof raw.extra_inputs === "object" && !Array.isArray(raw.extra_inputs)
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
    enabled: raw?.enabled !== false,
    _extraRaw: hasExtra ? JSON.stringify(extra, null, 2) : "",
    _testText: "",
  };
}

function setDirty(value) {
  dirty = Boolean(value);
  els.saveState.textContent = dirty ? "有未保存修改" : "已保存";
  els.saveState.classList.toggle("dirty", dirty);
  els.save.disabled = saving || !dirty;
}

function renderDefaultOptions() {
  const current = state.default_workflow || els.defaultWorkflow.value || "";
  const names = state.workflows.map((w) => w.name.trim()).filter(Boolean);
  els.defaultWorkflow.replaceChildren();
  const auto = document.createElement("option");
  auto.value = "";
  auto.textContent = "第一个工作流";
  els.defaultWorkflow.appendChild(auto);
  for (const name of names) {
    const opt = document.createElement("option");
    opt.value = name;
    opt.textContent = name;
    els.defaultWorkflow.appendChild(opt);
  }
  els.defaultWorkflow.value = names.includes(current) ? current : "";
}

function render() {
  els.defaultTimeout.value = state.settings.default_timeout_seconds ?? 600;
  els.maxChars.value = state.settings.max_output_chars ?? 4000;
  renderDefaultOptions();

  els.list.replaceChildren();
  const hasItems = state.workflows.length > 0;
  els.empty.hidden = hasItems;
  els.list.hidden = !hasItems;
  els.count.textContent = `${state.workflows.length} 个`;

  for (const item of state.workflows) {
    els.list.appendChild(renderCard(item));
  }
}

function renderCard(item) {
  const node = els.tpl.content.firstElementChild.cloneNode(true);
  node.dataset.id = item._id;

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

  node.classList.toggle("disabled", !item.enabled);
  updateChip(node, item);
  bindCard(node, item);
  return node;
}

function updateChip(node, item) {
  const chip = node.querySelector('[data-role="status"]');
  chip.classList.remove("warn", "off");
  if (!item.enabled) {
    chip.textContent = "已停用";
    chip.classList.add("off");
  } else if (item.has_api_key || item.api_key) {
    chip.textContent = "已配置";
  } else {
    chip.textContent = "缺少 Key";
    chip.classList.add("warn");
  }
}

function syncCard(node, item) {
  node.querySelectorAll("[data-field]").forEach((el) => {
    const name = el.dataset.field;
    if (name === "enabled") item.enabled = el.checked;
    else if (name === "api_key") item.api_key = el.value.trim();
    else if (name === "extra_inputs") item._extraRaw = el.value;
    else if (name === "test_text") item._testText = el.value;
    else if (name === "timeout_seconds") item.timeout_seconds = Number(el.value || 0);
    else item[name] = el.value;
  });
}

function bindCard(node, item) {
  const field = (name) => node.querySelector(`[data-field="${name}"]`);

  node.addEventListener("input", (ev) => {
    const target = ev.target;
    const name = target?.dataset?.field;
    if (!name) return;
    if (name === "enabled") {
      item.enabled = target.checked;
      node.classList.toggle("disabled", !item.enabled);
      updateChip(node, item);
    } else if (name === "api_key") {
      item.api_key = target.value.trim();
      if (item.api_key) item.has_api_key = true;
      updateChip(node, item);
    } else if (name === "extra_inputs") {
      item._extraRaw = target.value;
      const parsed = parseExtra(target.value);
      target.classList.toggle("invalid", !parsed.ok);
    } else if (name === "timeout_seconds") {
      item.timeout_seconds = Number(target.value || 0);
    } else if (name === "test_text") {
      item._testText = target.value;
      return;
    } else {
      item[name] = target.value;
    }
    setDirty(true);
  });

  field("name").addEventListener("change", () => {
    renderDefaultOptions();
    setDirty(true);
  });

  node.querySelector('[data-action="toggle-advanced"]').addEventListener("click", (ev) => {
    const advanced = node.querySelector('[data-role="advanced"]');
    const button = ev.currentTarget;
    advanced.hidden = !advanced.hidden;
    if (advanced.hidden) expanded.delete(item._id);
    else expanded.add(item._id);
    button.textContent = advanced.hidden ? "高级选项" : "收起高级选项";
  });

  node.querySelector('[data-action="delete"]').addEventListener("click", async () => {
    const ok = await askConfirm(`删除工作流「${item.name || "未命名"}」？保存后生效。`, "删除工作流");
    if (!ok) return;
    state.workflows = state.workflows.filter((w) => w !== item);
    expanded.delete(item._id);
    setDirty(true);
    render();
  });

  node.querySelector('[data-action="test"]').addEventListener("click", async (ev) => {
    syncCard(node, item);
    const button = ev.currentTarget;
    const resultBox = node.querySelector('[data-role="result"]');
    const meta = node.querySelector('[data-role="test-meta"]');

    let wf;
    try {
      wf = buildWorkflowPayload(item);
    } catch (err) {
      toast(errText(err), true);
      return;
    }

    button.disabled = true;
    button.textContent = "测试中…";
    resultBox.hidden = false;
    resultBox.classList.remove("error");
    resultBox.textContent = "正在执行工作流…";
    meta.textContent = "";
    try {
      const result = await bridge.apiPost("panel/test", {
        workflow: wf,
        test_text: (item._testText || "").trim() || "你好",
      });
      if (result && result.ok) {
        resultBox.textContent = result.output || "（工作流没有返回内容）";
        meta.textContent = `${result.mode || "sync"} · ${result.elapsed ?? 0}s`;
      } else {
        resultBox.classList.add("error");
        resultBox.textContent = `失败：${(result && result.error) || "未知错误"}`;
      }
    } catch (err) {
      resultBox.classList.add("error");
      resultBox.textContent = `失败：${errText(err)}`;
    } finally {
      button.disabled = false;
      button.textContent = "测试";
    }
  });
}

function buildWorkflowPayload(item) {
  const extra = parseExtra(item._extraRaw);
  if (!extra.ok) throw new Error(extra.error);
  const name = (item.name || "").trim();
  if (!name) throw new Error("工作流名称不能为空");
  if (!item.base_url.trim() && !item.run_url.trim()) {
    throw new Error(`工作流「${name}」缺少 Dify 地址`);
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
    enabled: Boolean(item.enabled),
  };
}

function collectAll() {
  const workflows = [];
  const names = new Set();
  for (const item of state.workflows) {
    const node = els.list.querySelector(`[data-id="${item._id}"]`);
    if (node) syncCard(node, item);
    const wf = buildWorkflowPayload(item);
    if (names.has(wf.name)) throw new Error(`工作流名称重复：${wf.name}`);
    names.add(wf.name);
    workflows.push(wf);
  }

  const settings = {
    max_output_chars: Math.max(0, Math.min(200000, Number(els.maxChars.value || 0))),
    default_timeout_seconds: Math.max(10, Math.min(86400, Number(els.defaultTimeout.value || 600))),
  };
  const defaultWorkflow = els.defaultWorkflow.value || "";
  if (defaultWorkflow && !names.has(defaultWorkflow)) {
    throw new Error("默认工作流不存在，请重新选择");
  }
  return { settings, default_workflow: defaultWorkflow, workflows };
}

async function load() {
  els.pageError.hidden = true;
  try {
    const data = await bridge.apiGet("panel");
    if (!data || typeof data !== "object") throw new Error("面板返回数据格式错误");
    state.settings = Object.assign(
      { max_output_chars: 4000, default_timeout_seconds: 600 },
      data.settings || {}
    );
    state.default_workflow = String(data.default_workflow || "");
    const openNames = new Set();
    for (const item of state.workflows) {
      const node = els.list.querySelector(`[data-id="${item._id}"]`);
      if (node) {
        const adv = node.querySelector('[data-role="advanced"]');
        if (adv && !adv.hidden) openNames.add((item.name || "").trim());
      }
    }
    state.workflows = (Array.isArray(data.workflows) ? data.workflows : []).map(normalizeItem);
    expanded = new Set();
    for (const item of state.workflows) {
      if (openNames.has(item.name.trim())) expanded.add(item._id);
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
    els.save.textContent = "保存全部";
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
  const item = normalizeItem({
    name: uniqueName(),
    input_key: "query",
    output_key: "result",
    response_mode: "auto",
    enabled: true,
  });
  state.workflows.push(item);
  expanded.add(item._id);
  setDirty(true);
  render();
  const node = els.list.querySelector(`[data-id="${item._id}"]`);
  if (node) {
    node.scrollIntoView({ behavior: "smooth", block: "center" });
    const nameInput = node.querySelector('[data-field="name"]');
    if (nameInput) {
      nameInput.focus();
      nameInput.select();
    }
  }
}

function boot() {
  els.add.addEventListener("click", addWorkflow);
  els.emptyAdd.addEventListener("click", addWorkflow);
  els.save.addEventListener("click", save);
  els.refresh.addEventListener("click", refresh);
  els.retry.addEventListener("click", load);

  els.defaultWorkflow.addEventListener("change", () => setDirty(true));
  els.defaultTimeout.addEventListener("input", () => setDirty(true));
  els.maxChars.addEventListener("input", () => setDirty(true));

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