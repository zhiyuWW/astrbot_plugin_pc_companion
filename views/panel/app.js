/*
 * 电脑助手面板前端（离线可用，零外部依赖）。
 * 取数只走宿主注入的页面桥接 SDK：
 *   window.AstrBotPluginView.apiGet("panel/overview")
 *   window.AstrBotPluginView.apiGet("panel/items", { kind, limit })
 * 其中 "panel/..." 是相对本插件的路径，宿主会拼成
 *   /api/v1/plugins/extensions/<插件目录名>/panel/...
 * SDK 不存在时显示明确的降级提示，不白屏。
 */
(function () {
  "use strict";

  var KIND_LABELS = { audit: "审计记录", shots: "截图列表" };
  var state = { kind: "audit", limit: 50, busy: false, page: "data", configLoaded: false };

  function $(id) { return document.getElementById(id); }

  function showBanner(text) {
    var node = $("banner");
    if (!node) return;
    node.textContent = text;
    node.classList.add("show");
  }

  function clearChildren(node) {
    while (node && node.firstChild) node.removeChild(node.firstChild);
  }

  function element(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function fmtBytes(size) {
    var value = Number(size);
    if (!isFinite(value) || value < 0) return "—";
    if (value < 1024) return value + " B";
    if (value < 1024 * 1024) return (value / 1024).toFixed(1) + " KB";
    return (value / 1024 / 1024).toFixed(2) + " MB";
  }

  function onOff(value) {
    if (value === true) return { text: "已启用", cls: "ok" };
    if (value === false) return { text: "已停用", cls: "bad" };
    return { text: "未读到", cls: "warn" };
  }

  // 宿主响应信封：{status:"ok",data} / {status:"error",code,message,data}。
  // ★ 注意页面桥接已经剥过一层：父页面处理 api:get 时取 `a.data.data ?? a.data`
  //   （AstrBot webui PluginViewFrame），所以 iframe 里的 sdk.apiGet 拿到的就是 data 本体，
  //   不再是 {status,data} 信封。这里只有在真的拿到信封（带 status）时才剥；
  //   绝不能按「有 data 字段就再取一层」判断 —— 概览本体自己就有 data 字段
  //   （data.root / data.audit / data.shots），误取会把 plugin/enabled/port/screen/tasks
  //   全丢掉，面板上表现为版本「—」、启用「未读到」、端口/屏幕原因「unknown」。
  function unwrap(response) {
    if (!response || typeof response !== "object") {
      throw new Error("宿主返回了空的响应。");
    }
    if (response.status === "error") {
      var err = new Error(response.message || "面板接口返回错误。");
      err.code = response.code || "";
      err.data = response.data || null;
      throw err;
    }
    if (response.status === "ok") return response.data || {};
    if (response.ok === true && response.data !== undefined) return response.data || {};
    return response;
  }

  function renderOverview(data) {
    var host = $("overview-cards");
    if (!host) return;
    clearChildren(host);

    var plugin = data.plugin || {};
    var port = data.port || {};
    var screen = data.screen || {};
    var tasks = data.tasks || {};
    var audit = (data.data || {}).audit || {};
    var shots = (data.data || {}).shots || {};
    var enabled = onOff(data.enabled);

    function card(label, value, cls, hint) {
      var node = element("div", "card");
      node.appendChild(element("div", "label", label));
      node.appendChild(element("div", "value" + (cls ? " " + cls : ""), value));
      if (hint) node.appendChild(element("div", "hint", hint));
      host.appendChild(node);
    }

    card("插件版本", plugin.version || "—", "", plugin.name || "");
    card("启用状态", enabled.text, enabled.cls, "");
    card(
      "陪伴端口",
      port.available ? "就绪" : "未就绪",
      port.available ? "ok" : "bad",
      port.available
        ? "provider=" + (port.provider_id || "—") + " · 工具 " + (port.tools || 0) + " 个"
        : "原因：" + (port.reason || "后端未返回原因（port.reason 为空）")
    );
    card(
      "屏幕能力",
      screen.available ? "可用" : "不可用",
      screen.available ? "ok" : "warn",
      screen.available
        ? "平台 " + (screen.platform || "—")
        : "原因：" + (screen.reason || "后端未返回原因（screen.reason 为空）")
    );
    card(
      "运行中任务",
      tasks.running === null || tasks.running === undefined ? "—" : String(tasks.running),
      "",
      tasks.source === "jobs_dir" ? "按 state/jobs 任务事件文件数统计" : ""
    );
    card(
      "审计记录数",
      audit.count === undefined ? "—" : String(audit.count),
      "",
      audit.exists ? (audit.bad_lines ? "坏行 " + audit.bad_lines + " 条已跳过" : "") : "暂无审计文件"
    );
    card(
      "截图文件数",
      shots.count === undefined ? "—" : String(shots.count),
      "",
      shots.exists ? "" : "暂无截图目录"
    );

    var last = data.last_error;
    if (last && last.message) {
      card("最近一次错误", "有", "bad", (last.where ? "[" + last.where + "] " : "") + last.message);
    } else {
      card("最近一次错误", "无", "ok", "");
    }
  }

  function renderAudit(data) {
    var body = $("audit-body");
    if (!body) return;
    clearChildren(body);
    var rounds = $("host-round-list");
    if (rounds) {
      clearChildren(rounds);
      (data.host_rounds || []).forEach(function (r) {
        var count = Number.isInteger(r.input) && Number.isInteger(r.output)
          ? "输入 " + r.input + " / 输出 " + r.output : "未完整报告";
        rounds.appendChild(element("div", "", r.time + " UTC · " + r.calls + " 个工具调用 · " + count));
      });
      if (!rounds.firstChild) rounds.textContent = data.host_rounds ? "最近事件中没有电脑工具请求" : "宿主计量源不可用";
    }
    var items = data.items || [];
    if (!items.length) {
      var row = element("tr");
      var cell = element("td", "empty", data.exists ? "还没有审计记录。" : "审计文件不存在：" + (data.path || ""));
      cell.colSpan = 6;
      row.appendChild(cell);
      body.appendChild(row);
      return;
    }
    items.forEach(function (item) {
      var row = element("tr");
      row.appendChild(element("td", "mono", item.time || item.ts || "—"));
      row.appendChild(element("td", "", item.action || "—"));
      var allowed = item.allowed;
      row.appendChild(element(
        "td",
        allowed === true ? "ok" : allowed === false ? "bad" : "",
        allowed === true ? "允许" : allowed === false ? "拒绝" : "—"
      ));
      row.appendChild(element("td", "mono", item.uid || "—"));
      var usage = item.round_usage;
      row.appendChild(element("td", "", usage && Number.isInteger(usage.input) && Number.isInteger(usage.output)
        ? "本轮共 " + (usage.input + usage.output) + "（入 " + usage.input + " / 出 " + usage.output + "）"
        : "未报告"));
      row.appendChild(element("td", "", item.summary || ""));
      body.appendChild(row);
    });
  }

  function renderShots(data) {
    var body = $("shots-body");
    if (!body) return;
    clearChildren(body);
    var items = data.items || [];
    if (!items.length) {
      var row = element("tr");
      var cell = element("td", "empty", data.exists ? "还没有截图。" : "截图目录不存在：" + (data.path || ""));
      cell.colSpan = 3;
      row.appendChild(cell);
      body.appendChild(row);
      return;
    }
    items.forEach(function (item) {
      var row = element("tr");
      row.appendChild(element("td", "mono", item.name || "—"));
      row.appendChild(element("td", "mono", item.time || "—"));
      row.appendChild(element("td", "", fmtBytes(item.size)));
      body.appendChild(row);
    });
  }

  function setListError(message) {
    var node = $("list-error");
    if (!node) return;
    if (!message) {
      node.textContent = "";
      node.classList.add("hidden");
      return;
    }
    node.textContent = message;
    node.classList.remove("hidden");
  }

  function selectKind(kind) {
    state.kind = kind;
    $("tab-audit").classList.toggle("active", kind === "audit");
    $("tab-shots").classList.toggle("active", kind === "shots");
    $("host-rounds").classList.toggle("hidden", kind !== "audit");
    $("audit-table").classList.toggle("hidden", kind !== "audit");
    $("shots-table").classList.toggle("hidden", kind !== "shots");
  }

  function errorText(error) {
    var text = (error && error.message) || String(error);
    if (error && error.code === "admin_identity_unavailable") {
      text += "\n无法确认 AstrBot 管理员身份：请确认能从插件读到全局配置（dashboard.username / admins_id）。";
    }
    if (error && error.code === "not_admin") {
      text += "\n本面板仅 AstrBot 管理员（仪表盘账号 / 访问控制里的管理员 ID）可查看。";
    }
    if (error && error.code === "unauthenticated") {
      text += "\n请从 AstrBot 仪表盘登录后打开本页面。";
    }
    if (error && error.code === "config_path_unavailable") {
      text += "\n宿主没有提供本插件的配置文件路径；为避免写错位置已拒绝保存。";
    }
    if (error && error.code === "invalid_values") {
      text += "\n整次保存已取消，没有写入任何内容；请按标红的字段修正后重试。";
    }
    return text;
  }

  // ---------------- 配置页 ----------------
  function setConfigError(message) {
    var node = $("config-error");
    if (!node) return;
    if (!message) { node.textContent = ""; node.classList.add("hidden"); return; }
    node.textContent = message;
    node.classList.remove("hidden");
  }

  function setConfigResult(message) {
    var node = $("config-result");
    if (!node) return;
    if (!message) { node.textContent = ""; node.classList.add("hidden"); return; }
    node.textContent = message;
    node.classList.remove("hidden");
  }

  function showPage(page) {
    state.page = page;
    var dataPane = $("page-data");
    var configPane = $("page-config");
    var dataButton = $("page-btn-data");
    var configButton = $("page-btn-config");
    if (dataPane) dataPane.classList.toggle("hidden", page !== "data");
    if (configPane) configPane.classList.toggle("hidden", page !== "config");
    if (dataButton) dataButton.classList.toggle("active", page === "data");
    if (configButton) configButton.classList.toggle("active", page === "config");
    if (page === "config" && !state.configLoaded) loadConfig();
  }

  function textForValue(type, value) {
    if (value === undefined || value === null) {
      if (type === "list") return "[]";
      if (type === "object") return "{}";
      return "";
    }
    if (type === "list" || type === "object") {
      try { return JSON.stringify(value, null, 2); } catch (error) { return ""; }
    }
    return String(value);
  }

  function buildInput(field) {
    var type = field.type || "string";
    var value = field.value;
    var node;
    if (type === "bool") {
      node = document.createElement("input");
      node.type = "checkbox";
      node.checked = value === true;
    } else if (field.options && field.options.length) {
      node = document.createElement("select");
      var current = value === undefined || value === null ? "" : String(value);
      var matched = false;
      field.options.forEach(function (option) {
        var opt = document.createElement("option");
        opt.value = String(option);
        opt.textContent = String(option);
        if (!matched && String(option) === current) { opt.selected = true; matched = true; }
        node.appendChild(opt);
      });
    } else if (type === "list" || type === "object" || type === "text") {
      node = document.createElement("textarea");
      node.value = textForValue(type, value);
    } else if (type === "int" || type === "float") {
      node = document.createElement("input");
      node.type = "number";
      if (field.min !== null && field.min !== undefined) node.min = String(field.min);
      if (field.max !== null && field.max !== undefined) node.max = String(field.max);
      if (type === "int") {
        node.step = "1";
      } else {
        node.step = field.step !== null && field.step !== undefined ? String(field.step) : "any";
      }
      node.value = value === undefined || value === null ? "" : String(value);
    } else {
      node = document.createElement("input");
      node.type = "text";
      node.value = value === undefined || value === null ? "" : String(value);
    }
    node.setAttribute("data-key", field.key);
    node.setAttribute("data-type", type);
    if (field.secret) node.setAttribute("data-secret", "1");
    return node;
  }

  function renderConfigField(groupNode, field) {
    var wrap = element("div", "field");
    wrap.setAttribute("data-field", field.key);
    var nameCell = element("div", "name");
    nameCell.appendChild(element("div", "", field.label || field.name || field.key));
    var detail = element("details", "key");
    detail.appendChild(element("summary", "", "配置键"));
    detail.appendChild(element("code", "", field.key));
    nameCell.appendChild(detail);
    if (field.hint) nameCell.appendChild(element("div", "hint", field.hint));
    if (field.reload_needed) nameCell.appendChild(element("span", "badge need", "需重载"));
    wrap.appendChild(nameCell);

    var inputCell = element("div");
    inputCell.appendChild(buildInput(field));
    if (field.secret) {
      if (field.configured) inputCell.appendChild(element("div", "hint", "已配置；留空表示不修改。"));
    } else if (field.default !== null && field.default !== undefined && field.type !== "bool") {
      var shown = textForValue(field.type, field.default).split("\n").join(" ");
      inputCell.appendChild(element("div", "hint", "默认：" + shown));
    }
    wrap.appendChild(inputCell);
    groupNode.appendChild(wrap);
  }

  function renderGroup(host, group, nested) {
    var box = element("details", nested ? "subgroup" : "group");
    box.open = group.key !== "advanced";
    box.appendChild(element("summary", "", group.title || group.name || group.key));
    if (group.hint) box.appendChild(element("div", "ghint", group.hint));
    (group.fields || []).forEach(function (field) { renderConfigField(box, field); });
    (group.subgroups || []).forEach(function (sub) { renderGroup(box, sub, true); });
    host.appendChild(box);
  }

  function renderConfig(data) {
    var host = $("config-form");
    if (!host) return;
    clearChildren(host);
    (data.groups || []).forEach(function (group) { renderGroup(host, group); });
    var meta = $("config-meta");
    if (meta) {
      meta.textContent = (data.count === undefined ? "" : data.count + " 项") +
        " · " + (data.config_path || "配置路径未知") +
        (data.config_exists ? "" : "（文件尚未创建，保存时新建）");
    }
    var notice = $("config-notice");
    if (notice) {
      notice.textContent = data.reload_note || "";
      notice.classList.toggle("hidden", !data.reload_note);
    }
    var warnings = data.warnings || [];
    setConfigResult(warnings.length ? warnings.join("\n") : "");
  }

  function clearFieldErrors() {
    var form = $("config-form");
    if (!form) return;
    var marked = form.querySelectorAll(".field.invalid");
    Array.prototype.forEach.call(marked, function (fieldNode) {
      fieldNode.classList.remove("invalid");
      var note = fieldNode.querySelector(".ferr");
      if (note && note.parentNode) note.parentNode.removeChild(note);
    });
  }

  function markFieldError(key, message) {
    var form = $("config-form");
    if (!form) return;
    var fieldNode = form.querySelector('[data-field="' + key + '"]');
    if (!fieldNode) return;
    fieldNode.classList.add("invalid");
    fieldNode.appendChild(element("div", "ferr", message));
  }

  function collectValues() {
    var form = $("config-form");
    var values = {};
    var errors = {};
    if (!form) return { values: values, errors: errors };
    var nodes = form.querySelectorAll("input[data-key], select[data-key], textarea[data-key]");
    Array.prototype.forEach.call(nodes, function (node) {
      var key = node.getAttribute("data-key");
      var type = node.getAttribute("data-type") || "string";
      var secret = node.getAttribute("data-secret") === "1";
      if (type === "bool") { values[key] = node.checked === true; return; }
      var raw = String(node.value === undefined || node.value === null ? "" : node.value);
      if (secret) { if (raw.trim() !== "") values[key] = raw; return; }
      if (type === "int" || type === "float") {
        if (raw.trim() === "") return;
        var num = Number(raw);
        if (!isFinite(num)) { errors[key] = "请填写数字。"; return; }
        if (type === "int" && Math.floor(num) !== num) { errors[key] = "需要整数。"; return; }
        values[key] = type === "int" ? Math.floor(num) : num;
        return;
      }
      if (type === "list" || type === "object") {
        if (raw.trim() === "") { values[key] = type === "list" ? [] : {}; return; }
        var parsed;
        try { parsed = JSON.parse(raw); } catch (error) { errors[key] = "需要合法的 JSON。"; return; }
        if (type === "list" && !Array.isArray(parsed)) { errors[key] = "需要 JSON 数组，例如 [\"a\", \"b\"]。"; return; }
        if (type === "object" && (parsed === null || Array.isArray(parsed) || typeof parsed !== "object")) {
          errors[key] = "需要 JSON 对象，例如 {\"a\": 1}。";
          return;
        }
        values[key] = parsed;
        return;
      }
      values[key] = raw;
    });
    return { values: values, errors: errors };
  }

  async function loadConfig() {
    var sdk = withSdk();
    if (!sdk || typeof sdk.apiGet !== "function") return;
    var status = $("config-status");
    var button = $("config-save");
    if (button) button.disabled = true;
    try {
      clearFieldErrors();
      setConfigError("");
      if (status) status.textContent = "正在读取配置…";
      var data = unwrap(await sdk.apiGet("panel/config"));
      renderConfig(data);
      state.configLoaded = true;
      if (status) status.textContent = "配置读取成功 · 更新于 " + (data.generated_at || "—");
    } catch (error) {
      if (status) status.textContent = "";
      setConfigError(errorText(error));
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function saveConfig() {
    var sdk = withSdk();
    if (!sdk || typeof sdk.apiPost !== "function") {
      setConfigError("当前页面桥接 SDK 没有 apiPost，无法保存配置。请从 AstrBot 仪表盘的「插件页面」打开本页面。");
      return;
    }
    var button = $("config-save");
    var status = $("config-status");
    clearFieldErrors();
    setConfigError("");
    setConfigResult("");
    var collected = collectValues();
    var failed = Object.keys(collected.errors);
    var keys = Object.keys(collected.values);
    if (failed.length) {
      failed.forEach(function (key) { markFieldError(key, collected.errors[key]); });
      setConfigError("有 " + failed.length + " 项填写有误，未提交保存。");
      return;
    }
    if (!keys.length) {
      setConfigError("没有可提交的内容（敏感项留空表示不修改）。");
      return;
    }
    if (button) button.disabled = true;
    if (status) status.textContent = "正在保存 " + keys.length + " 项…";
    try {
      var data = unwrap(await sdk.apiPost("panel/config/save", { values: collected.values }));
      var message = data.message || "已保存。";
      message += "\n备份：" + (data.backup || "—") + " · 生效时间：" + (data.applied_at || "—");
      state.configLoaded = false;
      await loadConfig();
      setConfigResult(message);
      if (status) status.textContent = "已保存 " + (data.saved === undefined ? keys.length : data.saved) + " 项";
    } catch (error) {
      var fields = (error && error.data && error.data.errors) || [];
      fields.forEach(function (item) {
        if (item && item.key) markFieldError(item.key, item.message || "校验未通过");
      });
      if (status) status.textContent = "";
      setConfigError(errorText(error));
    } finally {
      if (button) button.disabled = false;
    }
  }

  function withSdk() {
    return window.AstrBotPluginView || window.AstrBotPluginPage || null;
  }

  async function refresh() {
    if (state.busy) return;
    var sdk = withSdk();
    if (!sdk || typeof sdk.apiGet !== "function") return;
    state.busy = true;
    var refreshButton = $("refresh");
    if (refreshButton) refreshButton.disabled = true;
    var status = $("list-status");
    try {
      setListError("");
      if (status) status.textContent = "正在读取概览…";
      var overview = unwrap(await sdk.apiGet("panel/overview"));
      renderOverview(overview);

      if (status) status.textContent = "正在读取" + KIND_LABELS[state.kind] + "…";
      var items = unwrap(await sdk.apiGet("panel/items", { kind: state.kind, limit: state.limit }));
      if (state.kind === "audit") renderAudit(items);
      else renderShots(items);
      if (status) {
        status.textContent = "共 " + (items.total === undefined ? (items.items || []).length : items.total) +
          " 条，显示 " + (items.items || []).length + " 条 · 更新于 " + (items.generated_at || overview.generated_at || "—");
      }
    } catch (error) {
      setListError(errorText(error));
      if (status) status.textContent = "";
    } finally {
      state.busy = false;
      if (refreshButton) refreshButton.disabled = false;
    }
  }

  function bind() {
    var sdk = withSdk();
    if (!sdk || typeof sdk.apiGet !== "function") {
      showBanner(
        "当前 AstrBot 没有注入页面桥接 SDK（window.AstrBotPluginView 不存在），面板无法取数。\n" +
        "请确认本页面是从 AstrBot 仪表盘的「插件页面」打开的；若宿主版本过旧，请升级 AstrBot。"
      );
      var tabs = $("tab-audit");
      if (tabs) tabs.disabled = true;
      var refreshButton = $("refresh");
      if (refreshButton) refreshButton.disabled = true;
      var configButton = $("config-save");
      if (configButton) configButton.disabled = true;
      var configReload = $("config-reload");
      if (configReload) configReload.disabled = true;
      return;
    }

    $("tab-audit").addEventListener("click", function () { selectKind("audit"); refresh(); });
    $("tab-shots").addEventListener("click", function () { selectKind("shots"); refresh(); });
    $("refresh").addEventListener("click", refresh);
    $("limit").addEventListener("change", function (event) {
      state.limit = Number(event.target.value) || 50;
      refresh();
    });

    var pageDataButton = $("page-btn-data");
    if (pageDataButton) pageDataButton.addEventListener("click", function () { showPage("data"); });
    var pageConfigButton = $("page-btn-config");
    if (pageConfigButton) pageConfigButton.addEventListener("click", function () { showPage("config"); });
    var configSaveButton = $("config-save");
    if (configSaveButton) configSaveButton.addEventListener("click", saveConfig);
    var configReloadButton = $("config-reload");
    if (configReloadButton) {
      configReloadButton.addEventListener("click", function () {
        state.configLoaded = false;
        loadConfig();
      });
    }

    if (typeof sdk.ready === "function") {
      try { sdk.ready(); } catch (error) { /* ready 只是排版辅助，失败不影响取数 */ }
    }
    refresh();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bind, { once: true });
  } else {
    bind();
  }
})();
