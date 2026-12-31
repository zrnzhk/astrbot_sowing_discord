const triggerLabels = {
  schedule: ["定时搬运", "good"],
  panel: ["面板试发", "good"],
  manual: ["手动指令", ""],
  ambient: ["读空气", ""],
};
const typeLabels = {
  text: "文字",
  image: "图片",
  gif: "动图",
  chat_record: "合并转发",
  video_link: "视频链接",
  video_file: "视频",
};
const dates = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "medium" });
const manualOption = "__manual__";
const get = (id) => document.getElementById(id);

const groupDialog = get("group-dialog");
const groupForm = get("group-form");
const settingsForm = get("settings-form");

let bridge;
let connected = false;
let data;
let dialogRole = "source"; // "source" | "target"
let loading = false;
let actionsInProgress = 0;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function feedback(id, message = "", tone = "") {
  const node = get(id);
  node.textContent = message;
  node.dataset.tone = tone;
  node.hidden = !message;
}

function badge(label, tone = "") {
  const node = element("span", "badge", label);
  node.dataset.tone = tone;
  return node;
}

function errorMessage(error) {
  return error?.message || "请求未完成，请重试。";
}

function timestamp(seconds) {
  const date = new Date(Number(seconds) * 1000);
  return Number(seconds) > 0 && Number.isFinite(date.getTime()) ? date : null;
}

function formatInterval(seconds) {
  const s = Number(seconds) || 0;
  if (s >= 3600 && s % 3600 === 0) return `${s / 3600} 小时`;
  if (s >= 60 && s % 60 === 0) return `${s / 60} 分钟`;
  return `${s} 秒`;
}

async function request(endpoint, body) {
  const response = body === undefined
    ? await bridge.apiGet(endpoint)
    : await bridge.apiPost(endpoint, body);
  if (response?.status === "ok") return response.data ?? response;
  if (response == null || ["error", "fail", "failed"].includes(response.status)) {
    throw new Error(response?.message || "插件未返回有效结果。");
  }
  return response;
}

function updateReloadButton() {
  get("reload-dashboard").disabled = loading || actionsInProgress > 0 || !data;
}

async function runAction(control, messageId, pending, action) {
  if (control && control.disabled) return;
  if (control) control.disabled = true;
  actionsInProgress += 1;
  updateReloadButton();
  feedback(messageId, pending);
  try {
    await action();
  } catch (error) {
    feedback(messageId, errorMessage(error), "error");
  } finally {
    if (control) control.disabled = false;
    actionsInProgress -= 1;
    updateReloadButton();
  }
}

function renderStatus() {
  const st = data.status ?? {};
  const isSchedule = st.delivery_mode !== "ambient";
  const tickState = get("tick-state");
  tickState.textContent = st.last_tick_error ? "异常" : isSchedule ? "定时运行" : "读空气模式";
  tickState.dataset.tone = st.last_tick_error ? "error" : "good";
  const lastTick = timestamp(st.last_tick_at);
  get("tick-detail").textContent = lastTick
    ? `间隔 ${formatInterval(st.schedule_interval_sec)} · 上次 ${dates.format(lastTick)}`
    : `间隔 ${formatInterval(st.schedule_interval_sec)} · 尚无调度记录`;
  const tickErr = get("tick-error");
  tickErr.textContent = st.last_tick_error || "";
  tickErr.hidden = !st.last_tick_error;

  const isLatest = st.local_capture_mode !== "emoji_like";
  const capState = get("capture-state");
  capState.textContent = st.last_capture_error ? "异常" : isLatest ? "最新消息" : "贴表情";
  capState.dataset.tone = st.last_capture_error ? "error" : st.onebot_count > 0 ? "good" : "warn";
  const lastCap = timestamp(st.last_capture_at);
  const adFiltered = Number(st.ad_filtered_count) || 0;
  const chatFiltered = Number(st.daily_chat_filtered_count ?? st.short_text_filtered_count) || 0;
  const filterParts = [];
  if (adFiltered > 0) filterParts.push(`已滤广告 ${adFiltered}`);
  if (chatFiltered > 0) filterParts.push(`已滤闲聊 ${chatFiltered}`);
  const filterSuffix = filterParts.length ? ` · ${filterParts.join(" · ")}` : "";
  get("capture-detail").textContent = lastCap
    ? `源群 ${st.source_count ?? 0} · OneBot ${st.onebot_count ?? 0}${filterSuffix} · 上次 ${dates.format(lastCap)}`
    : `源群 ${st.source_count ?? 0} · OneBot ${st.onebot_count ?? 0}${filterSuffix} · 等待拉取`;
  const capErr = get("capture-error");
  capErr.textContent = st.last_capture_error || "";
  capErr.hidden = !st.last_capture_error;

  get("sent-count").textContent = st.sent_records ?? "0";
  get("cached-count").textContent = st.cached_items ?? "0";
}

function renderGroups() {
  const sources = data.source_groups ?? [];
  const targets = data.target_groups ?? [];
  const discovered = data.groups ?? [];

  get("groups-summary").textContent = `已发现 ${discovered.length} 个 QQ 群 · 源群 ${sources.length} · 目标群 ${targets.length}`;
  get("source-count-badge").textContent = `${sources.length} 个`;
  get("target-count-badge").textContent = `${targets.length} 个`;
  get("source-empty").hidden = sources.length > 0;
  get("target-empty").hidden = targets.length > 0;

  const sourceSilent = (data.settings?.source_group_silent ?? data.status?.source_group_silent) !== false;
  get("source-list").replaceChildren(...sources.map((row) => {
    const li = element("li");
    const meta = element("div", "route-meta");
    const nameRow = element("div", "route-name-row");
    nameRow.append(
      element("strong", "", row.name || `QQ群 ${row.group_id}`),
      badge(sourceSilent ? "只采集 · 禁言" : "采集源", "good"),
    );
    meta.append(nameRow, element("div", "muted numeric", row.group_id || row.spec));
    meta.title = row.target || row.spec;

    const actions = element("div", "actions");
    const removeBtn = element("button", "text-button danger-text", "移除");
    removeBtn.type = "button";
    removeBtn.addEventListener("click", () => {
      runAction(removeBtn, "groups-message", "正在移除源群…", async () => {
        const res = await request("source-groups", { action: "remove", group: row.spec || row.group_id });
        data.source_groups = res.source_groups;
        data.target_groups = res.target_groups;
        data.groups = res.groups;
        data.latest_items = res.latest_items;
        data.status = res.status;
        renderGroups();
        renderLatest();
        renderStatus();
        feedback("groups-message", `已移除源群 ${row.group_id}。`, "good");
      });
    });
    actions.append(removeBtn);
    li.append(meta, actions);
    return li;
  }));

  get("target-list").replaceChildren(...targets.map((row) => {
    const li = element("li");
    const meta = element("div", "route-meta");
    const nameRow = element("div", "route-name-row");
    nameRow.append(
      element("strong", "", row.name || `QQ群 ${row.group_id}`),
      badge(row.enabled ? "已启用" : "已暂停", row.enabled ? "good" : "warn"),
    );
    const lastSent = timestamp(row.last_sent_at);
    const subText = lastSent
      ? `${row.group_id} · 上次投递 ${dates.format(lastSent)}`
      : `${row.group_id} · 尚未投递`;
    meta.append(nameRow, element("div", "muted numeric", subText));
    meta.title = row.target || row.spec;

    const actions = element("div", "actions");
    const sendNowBtn = element("button", "text-button", "立即搬一条");
    sendNowBtn.type = "button";
    sendNowBtn.addEventListener("click", () => {
      runAction(sendNowBtn, "groups-message", `正在向 ${row.group_id} 搬运…`, async () => {
        const res = await request("deliver-now", { target: row.target || row.spec });
        data.latest_items = res.latest_items;
        data.target_groups = res.target_groups;
        data.recent = res.recent;
        data.status = res.status;
        renderGroups();
        renderLatest();
        renderRecent();
        renderStatus();
        feedback("groups-message", `已成功向群 ${row.group_id} 投递一条消息。`, "good");
      });
    });

    const toggleBtn = element("button", "text-button", row.enabled ? "暂停" : "启用");
    toggleBtn.type = "button";
    toggleBtn.addEventListener("click", () => {
      runAction(toggleBtn, "groups-message", "正在更新群状态…", async () => {
        const res = await request("target-groups", {
          action: "toggle",
          target: row.target || row.spec,
          enabled: !row.enabled,
        });
        data.target_groups = res.target_groups;
        data.groups = res.groups;
        data.status = res.status;
        renderGroups();
        renderStatus();
        feedback("groups-message", row.enabled ? `已暂停向群 ${row.group_id} 搬运。` : `已启用向群 ${row.group_id} 搬运。`, "good");
      });
    });

    const removeBtn = element("button", "text-button danger-text", "移除");
    removeBtn.type = "button";
    removeBtn.addEventListener("click", () => {
      runAction(removeBtn, "groups-message", "正在移除目标群…", async () => {
        const res = await request("target-groups", { action: "remove", target: row.target || row.spec });
        data.target_groups = res.target_groups;
        data.groups = res.groups;
        data.status = res.status;
        renderGroups();
        renderStatus();
        feedback("groups-message", `已移除目标群 ${row.group_id}。`, "good");
      });
    });

    actions.append(sendNowBtn, toggleBtn, removeBtn);
    li.append(meta, actions);
    return li;
  }));
}

function syncCaptureModeVisibility() {
  const checked = settingsForm.querySelector('input[name="local_capture_mode"]:checked');
  get("emoji-threshold-field").hidden = checked?.value !== "emoji_like";
}

function syncMediaOnlyVisibility() {
  get("min-text-length-field").hidden = get("local-media-only").checked;
}

function syncAdFilterVisibility() {
  get("ad-keywords-field").hidden = !get("local-filter-ads").checked;
}

function renderSettings() {
  const cfg = data.settings ?? {};
  const dm = settingsForm.querySelector(`input[name="delivery_mode"][value="${cfg.delivery_mode === "ambient" ? "ambient" : "schedule"}"]`);
  if (dm) dm.checked = true;
  const cm = settingsForm.querySelector(`input[name="local_capture_mode"][value="${cfg.local_capture_mode === "emoji_like" ? "emoji_like" : "latest"}"]`);
  if (cm) cm.checked = true;
  get("schedule-interval").value = String(cfg.schedule_interval_sec ?? 1800);
  get("quiet-hours").value = cfg.quiet_hours ?? "";
  get("emoji-threshold").value = String(cfg.local_emoji_threshold ?? 3);
  get("source-group-silent").checked = cfg.source_group_silent !== false;
  get("local-skip-stickers").checked = cfg.local_skip_stickers !== false;
  get("local-filter-daily-chat").checked = cfg.local_filter_daily_chat !== false;
  get("local-media-only").checked = Boolean(cfg.local_media_only);
  get("local-min-text-length").value = String(cfg.local_min_text_length ?? 20);
  get("local-filter-ads").checked = cfg.local_filter_ads !== false;
  get("ad-filter-keywords").value = (cfg.ad_filter_keywords ?? []).join("\n");
  get("qq-native-forward").checked = Boolean(cfg.qq_native_forward);
  get("official-hub-enabled").checked = Boolean(cfg.official_hub_enabled);
  syncCaptureModeVisibility();
  syncMediaOnlyVisibility();
  syncAdFilterVisibility();
}

function renderLatest() {
  const items = data.latest_items ?? [];
  get("latest-empty").hidden = items.length > 0;
  get("latest-list").replaceChildren(...items.map((item) => {
    const li = element("li");
    const head = element("div", "label-row");
    head.append(element("strong", "", item.group_name || `QQ群 ${item.group_id}`));
    const ts = timestamp(item.msg_ts);
    if (ts) {
      const timeEl = element("time", "muted", dates.format(ts));
      timeEl.dateTime = ts.toISOString();
      head.append(timeEl);
    }
    const summary = element("p", "capture-summary", item.summary || "（无文本内容）");
    const badges = element("div", "badge-row");
    for (const t of item.types ?? []) badges.append(badge(typeLabels[t] || t));
    if (item.image_count > 0) badges.append(badge(`图片 ${item.image_count} 张`));
    li.append(head, summary, badges);
    return li;
  }));
}

function renderRecent() {
  const rows = data.recent ?? [];
  const labelByTarget = new Map((data.groups ?? []).map((g) => [g.target, g.name]));
  get("delivery-empty").hidden = rows.length > 0;
  get("delivery-list").replaceChildren(...rows.map((entry) => {
    const li = element("li");
    const head = element("div", "label-row");
    const [tLabel, tTone] = triggerLabels[entry.trigger_type] ?? [entry.trigger_type || "投递", ""];
    const gid = String(entry.group_umo || "").split(":").pop();
    const gName = labelByTarget.get(entry.group_umo) || (gid ? `QQ群 ${gid}` : entry.group_umo);
    head.append(element("strong", "", gName), badge(tLabel, tTone));
    const summary = element("p", "delivery-summary", entry.summary || "（媒体/转发消息）");
    const meta = element("p", "muted");
    const ts = timestamp(entry.sent_at);
    if (ts) {
      const timeEl = element("time", "", dates.format(ts));
      timeEl.dateTime = ts.toISOString();
      meta.append(timeEl);
    } else {
      meta.append("时间未知");
    }
    if (entry.image_count > 0) meta.append(` · 图片 ${entry.image_count} 张`);
    li.append(head, summary, meta);
    return li;
  }));
}

function showManualGroupField() {
  const show = get("group-select").value === manualOption;
  get("group-manual-field").hidden = !show;
  get("group-manual").required = show;
}

function openGroupDialog(role) {
  dialogRole = role;
  const isSource = role === "source";
  groupForm.reset();
  get("group-dialog-title").textContent = isSource ? "添加源 QQ 群" : "添加目标 QQ 群";
  get("group-dialog-desc").textContent = isSource
    ? "插件将自动从该源群获取最近一条有效消息（无需贴表情或标签）。"
    : "定时任务将按设定间隔把源群最新消息发往该群。";
  const select = get("group-select");
  const options = (data.groups ?? []).map((g) => {
    const value = isSource ? g.group_id : g.target;
    const text = `${g.name}（${g.group_id} · ${g.platform_id}）`;
    return new Option(text, value);
  });
  select.replaceChildren(
    new Option(options.length ? "选择已发现的 QQ 群" : "暂未发现 QQ 群，可先点「刷新 QQ 群」", ""),
    ...options,
    new Option("手动填写群号或群会话标识…", manualOption),
  );
  get("group-manual").value = "";
  showManualGroupField();
  feedback("group-dialog-message");
  groupDialog.showModal();
  select.focus();
}

async function loadDashboard() {
  if (loading || actionsInProgress) return;
  loading = true;
  updateReloadButton();
  const workspace = get("workspace");
  workspace.inert = true;
  const pageMessage = get("page-message");
  get("page-state").hidden = false;
  get("retry-dashboard").hidden = true;
  pageMessage.textContent = data ? "正在刷新面板…" : "正在载入搬史控制台…";
  pageMessage.dataset.tone = "";
  try {
    if (!connected) {
      bridge = window.AstrBotPluginView ?? window.AstrBotPluginPage;
      if (!bridge) throw new Error("请在 AstrBot WebUI 的「扩展功能 → 搬史控制台」中打开此面板。");
      await bridge.ready();
      connected = true;
    }
    data = await request("dashboard");
    renderStatus();
    renderGroups();
    renderSettings();
    renderLatest();
    renderRecent();
    workspace.hidden = false;
    get("page-state").hidden = true;
  } catch (error) {
    pageMessage.textContent = errorMessage(error);
    pageMessage.dataset.tone = "error";
    get("retry-dashboard").hidden = false;
  } finally {
    loading = false;
    workspace.inert = false;
    updateReloadButton();
  }
}

get("reload-dashboard").addEventListener("click", loadDashboard);
get("retry-dashboard").addEventListener("click", loadDashboard);

get("refresh-groups").addEventListener("click", (event) => {
  runAction(event.currentTarget, "groups-message", "正在向 OneBot 获取 QQ 群列表…", async () => {
    const res = await request("groups/refresh", {});
    data.groups = res.groups;
    data.source_groups = res.source_groups;
    data.target_groups = res.target_groups;
    data.status = res.status;
    renderGroups();
    renderStatus();
    feedback("groups-message", `已发现 ${data.groups.length} 个 QQ 群。`, "good");
  });
});

get("add-source-group").addEventListener("click", () => openGroupDialog("source"));
get("add-target-group").addEventListener("click", () => openGroupDialog("target"));
get("group-select").addEventListener("change", showManualGroupField);
groupDialog.querySelector("[data-close]").addEventListener("click", () => groupDialog.close());
groupDialog.addEventListener("cancel", (event) => {
  if (get("group-controls").disabled) event.preventDefault();
});

groupForm.addEventListener("submit", (event) => {
  event.preventDefault();
  runAction(get("group-controls"), "group-dialog-message", "正在保存…", async () => {
    const picked = get("group-select").value;
    const value = picked === manualOption ? get("group-manual").value.trim() : picked;
    if (!value) throw new Error("请选择一个 QQ 群或手动填写群号。");
    if (dialogRole === "source") {
      const res = await request("source-groups", { action: "add", group: value });
      data.source_groups = res.source_groups;
      data.target_groups = res.target_groups;
      data.groups = res.groups;
      data.latest_items = res.latest_items;
      data.status = res.status;
      renderGroups();
      renderLatest();
      renderStatus();
      groupDialog.close();
      feedback("groups-message", "已添加源 QQ 群。", "good");
    } else {
      const res = await request("target-groups", { action: "add", target: value });
      data.target_groups = res.target_groups;
      data.groups = res.groups;
      data.status = res.status;
      renderGroups();
      renderStatus();
      groupDialog.close();
      feedback("groups-message", "已添加目标 QQ 群。", "good");
    }
  });
});

settingsForm.querySelectorAll('input[name="local_capture_mode"]').forEach((radio) => {
  radio.addEventListener("change", syncCaptureModeVisibility);
});
get("local-media-only").addEventListener("change", syncMediaOnlyVisibility);
get("local-filter-ads").addEventListener("change", syncAdFilterVisibility);

settingsForm.querySelectorAll(".preset-btn[data-interval]").forEach((btn) => {
  btn.addEventListener("click", () => {
    get("schedule-interval").value = btn.dataset.interval;
    get("settings-hint").textContent = "已填入预设，点击「保存设置」生效。";
  });
});

settingsForm.querySelectorAll(".preset-btn[data-min-len]").forEach((btn) => {
  btn.addEventListener("click", () => {
    get("local-min-text-length").value = btn.dataset.minLen;
    get("settings-hint").textContent = "已填入预设字数，点击「保存设置」生效。";
  });
});

settingsForm.addEventListener("submit", (event) => {
  event.preventDefault();
  runAction(get("settings-controls"), "settings-message", "正在保存设置…", async () => {
    const deliveryMode = settingsForm.querySelector('input[name="delivery_mode"]:checked')?.value || "schedule";
    const captureMode = settingsForm.querySelector('input[name="local_capture_mode"]:checked')?.value || "latest";
    const rawMinLen = get("local-min-text-length").value.trim();
    const payload = {
      delivery_mode: deliveryMode,
      local_capture_mode: captureMode,
      schedule_interval_sec: Number(get("schedule-interval").value),
      quiet_hours: get("quiet-hours").value.trim(),
      local_emoji_threshold: Number(get("emoji-threshold").value || 3),
      source_group_silent: get("source-group-silent").checked,
      local_skip_stickers: get("local-skip-stickers").checked,
      local_filter_daily_chat: get("local-filter-daily-chat").checked,
      local_media_only: get("local-media-only").checked,
      local_min_text_length: rawMinLen === "" ? 20 : Number(rawMinLen),
      local_filter_ads: get("local-filter-ads").checked,
      ad_filter_keywords: get("ad-filter-keywords").value
        .split(/[\r\n,，;；]+/)
        .map((s) => s.trim())
        .filter(Boolean),
      qq_native_forward: get("qq-native-forward").checked,
      official_hub_enabled: get("official-hub-enabled").checked,
    };
    const res = await request("settings", payload);
    data.settings = res.settings;
    data.target_groups = res.target_groups;
    data.latest_items = res.latest_items;
    data.status = res.status;
    renderSettings();
    renderGroups();
    renderLatest();
    renderStatus();
    get("settings-hint").textContent = "";
    feedback("settings-message", "设置已保存并热生效。", "good");
  });
});

get("run-tick").addEventListener("click", (event) => {
  runAction(event.currentTarget, "settings-message", "正在执行一次搬运…", async () => {
    const res = await request("tick", {});
    data.latest_items = res.latest_items;
    data.target_groups = res.target_groups;
    data.recent = res.recent;
    data.status = res.status;
    renderGroups();
    renderLatest();
    renderRecent();
    renderStatus();
    const n = (res.delivered ?? []).length;
    feedback("settings-message", n > 0 ? `本次已向 ${n} 个目标群投递最新消息。` : "本次没有需要投递的新消息（可能均已发过或处于免打扰时段）。", n > 0 ? "good" : "warn");
  });
});

get("refresh-latest").addEventListener("click", (event) => {
  runAction(event.currentTarget, "capture-message", "正在拉取源群最新消息…", async () => {
    const res = await request("refresh-latest", {});
    data.latest_items = res.latest_items;
    data.status = res.status;
    renderLatest();
    renderStatus();
    const count = res.captured_count ?? 0;
    feedback("capture-message", count > 0 ? `已拉取 ${count} 个源群的最新消息。` : "未拉取到新的有效消息，请确认源群与 OneBot 连接。", count > 0 ? "good" : "warn");
  });
});

loadDashboard();
