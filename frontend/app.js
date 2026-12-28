/**
 * ScholarDefense Pipeline 单页 Web 工作台前端逻辑（纯原生 ES6 模块，零构建依赖）。
 * 严格对齐 orchestrator/schemas.py 锁死字段（asset_id, local_path, caption, chunk_id, citations）。
 */

const STAGE_ORDER = ["PARSING", "ALIGNING", "GENERATING_PPT", "DEFENSE_PREP"];
const SPEAKING_CHARS_PER_MINUTE = 190;

const LLM_PRESETS = {
  deepseek_v4_1_flash: {
    displayName: "DeepSeek-V4.1-Flash-1214",
    baseUrl: "https://api.deepseek.com",
    modelId: "deepseek-flash",
  },
  deepseek_v4_pro: {
    displayName: "DeepSeek-V4-Pro",
    baseUrl: "https://api.deepseek.com",
    modelId: "deepseek-v4-pro",
  },
  ollama_local: {
    displayName: "本地 Ollama",
    baseUrl: "http://127.0.0.1:11434/v1",
    modelId: "qwen3:8b",
  },
  custom: {
    displayName: "自定义 (OpenAI 兼容)",
    baseUrl: "",
    modelId: "",
  },
};

const state = {
  selectedFiles: [],
  currentTaskId: null,
  taskData: null,
  assetFilter: "all",
  eventSource: null,
  lastDegradedFlags: [],
  selectedAssetIds: new Set(),
  llmConfig: null,
};

const el = {
  healthStrip: document.getElementById("healthStrip"),
  demoModeToggle: document.getElementById("demoModeToggle"),
  llmConfigBtn: document.getElementById("llmConfigBtn"),
  refreshHealthBtn: document.getElementById("refreshHealthBtn"),
  llmModalBackdrop: document.getElementById("llmModalBackdrop"),
  closeLlmModalBtn: document.getElementById("closeLlmModalBtn"),
  llmPresetSelect: document.getElementById("llmPresetSelect"),
  llmBaseUrlInput: document.getElementById("llmBaseUrlInput"),
  llmModelIdInput: document.getElementById("llmModelIdInput"),
  llmApiKeyInput: document.getElementById("llmApiKeyInput"),
  toggleKeyVisBtn: document.getElementById("toggleKeyVisBtn"),
  llmKeyStatusHint: document.getElementById("llmKeyStatusHint"),
  llmTestResult: document.getElementById("llmTestResult"),
  testLlmBtn: document.getElementById("testLlmBtn"),
  saveLlmBtn: document.getElementById("saveLlmBtn"),
  dropzone: document.getElementById("dropzone"),
  pdfInput: document.getElementById("pdfInput"),
  fileList: document.getElementById("fileList"),
  durationSelect: document.getElementById("durationSelect"),
  startBtn: document.getElementById("startBtn"),
  demoRunBtn: document.getElementById("demoRunBtn"),
  demoMultiRunBtn: document.getElementById("demoMultiRunBtn"),
  multiPaperBadge: document.getElementById("multiPaperBadge"),
  taskMetaText: document.getElementById("taskMetaText"),
  progressPercent: document.getElementById("progressPercent"),
  progressFill: document.getElementById("progressFill"),
  degradedBanner: document.getElementById("degradedBanner"),
  logTerminal: document.getElementById("logTerminal"),
  emptyWorkspace: document.getElementById("emptyWorkspace"),
  assetCountBadge: document.getElementById("assetCountBadge"),
  qaCountBadge: document.getElementById("qaCountBadge"),
  rendererTag: document.getElementById("rendererTag"),
  downloadPptBtn: document.getElementById("downloadPptBtn"),
  pptSummaryBar: document.getElementById("pptSummaryBar"),
  slidesGrid: document.getElementById("slidesGrid"),
  assetsGrid: document.getElementById("assetsGrid"),
  assetSelectedCount: document.getElementById("assetSelectedCount"),
  regeneratePptBtn: document.getElementById("regeneratePptBtn"),
  execSummary: document.getElementById("execSummary"),
  crossPaperSection: document.getElementById("crossPaperSection"),
  crossPaperCountTag: document.getElementById("crossPaperCountTag"),
  crossPaperTableHead: document.querySelector("#crossPaperTable thead"),
  crossPaperTableBody: document.querySelector("#crossPaperTable tbody"),
  notesGrid: document.getElementById("notesGrid"),
  baselineTableBody: document.querySelector("#baselineTable tbody"),
  pacingOverview: document.getElementById("pacingOverview"),
  scriptsList: document.getElementById("scriptsList"),
  qaList: document.getElementById("qaList"),
  citationBackdrop: document.getElementById("citationBackdrop"),
  drawerChunkBadge: document.getElementById("drawerChunkBadge"),
  drawerTitle: document.getElementById("drawerTitle"),
  drawerMeta: document.getElementById("drawerMeta"),
  drawerBody: document.getElementById("drawerBody"),
  closeDrawerBtn: document.getElementById("closeDrawerBtn"),
  imageLightbox: document.getElementById("imageLightbox"),
  lightboxImg: document.getElementById("lightboxImg"),
  lightboxMeta: document.getElementById("lightboxMeta"),
  lightboxCaption: document.getElementById("lightboxCaption"),
  closeLightboxBtn: document.getElementById("closeLightboxBtn"),
};

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function renderCitationChips(citations) {
  if (!Array.isArray(citations) || citations.length === 0) return "";
  return citations
    .map(
      (c) =>
        `<button class="citation-chip" type="button" data-chunk-id="${escapeHtml(
          c.chunk_id
        )}" data-quote="${escapeHtml(c.quote_snippet || "")}" title="点击高亮查看原文对应片段">${escapeHtml(
          c.label
        )}</button>`
    )
    .join("");
}

function renderModelPill(cfg) {
  if (!el.llmConfigBtn || !cfg) return;
  const isOllama = cfg.provider === "ollama" || (cfg.base_url || "").includes(":11434");
  const isConfigured = cfg.has_api_key || isOllama;

  el.llmConfigBtn.classList.remove("up", "fallback");
  if (cfg.reachable) {
    el.llmConfigBtn.classList.add("up");
    el.llmConfigBtn.textContent = `🟢 ${cfg.display_name}`;
    el.llmConfigBtn.title = `当前模型已连通：${cfg.display_name} (${cfg.model_id}) · 点击切换或配置`;
  } else if (!isConfigured) {
    el.llmConfigBtn.classList.add("fallback");
    el.llmConfigBtn.textContent = "🟡 未配置模型";
    el.llmConfigBtn.title = "点击配置 DeepSeek-V4.1-Flash-1214 或本地 Ollama";
  } else {
    el.llmConfigBtn.classList.add("fallback");
    el.llmConfigBtn.textContent = `🟡 ${cfg.display_name}`;
    el.llmConfigBtn.title = `${cfg.status_detail || "模型未连通"} · 点击检查配置`;
  }
}

async function loadLlmConfig() {
  try {
    const resp = await fetch("/api/config/llm");
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const cfg = await resp.json();
    state.llmConfig = cfg;
    renderModelPill(cfg);
    return cfg;
  } catch (err) {
    console.error("Load LLM config error:", err);
    return null;
  }
}

function showLlmTestBox(kind, text) {
  if (!el.llmTestResult) return;
  el.llmTestResult.classList.remove("hidden", "ok", "err", "pending");
  el.llmTestResult.classList.add(kind);
  el.llmTestResult.textContent = text;
}

function hideLlmTestBox() {
  if (!el.llmTestResult) return;
  el.llmTestResult.classList.add("hidden");
}

function applyPresetToForm(presetId) {
  const preset = LLM_PRESETS[presetId];
  if (!preset) return;
  if (presetId !== "custom") {
    el.llmBaseUrlInput.value = preset.baseUrl;
    el.llmModelIdInput.value = preset.modelId;
  }
}

async function openLlmModal() {
  hideLlmTestBox();
  el.llmModalBackdrop.classList.remove("hidden");
  // 每次打开强制清空明文输入并还原密文态，防止路演投屏意外露馅
  el.llmApiKeyInput.value = "";
  el.llmApiKeyInput.type = "password";
  if (el.toggleKeyVisBtn) el.toggleKeyVisBtn.textContent = "👁";

  const cfg = (await loadLlmConfig()) || state.llmConfig;
  if (cfg) {
    const presetVal = LLM_PRESETS[cfg.preset] ? cfg.preset : "custom";
    el.llmPresetSelect.value = presetVal;
    el.llmBaseUrlInput.value = cfg.base_url || "";
    el.llmModelIdInput.value = cfg.model_id || "";
    if (cfg.has_api_key && cfg.masked_key) {
      el.llmApiKeyInput.placeholder = `已配置: ${cfg.masked_key}（留空保持原 Key 不变）`;
      el.llmKeyStatusHint.textContent = `当前已安全保存密钥 (${cfg.masked_key})，留空提交将保留原密钥。`;
    } else {
      el.llmApiKeyInput.placeholder = "请输入 API Key（本地 Ollama 可留空）";
      el.llmKeyStatusHint.textContent = "密钥仅持久化保存在本地 .env 文件中，严禁在前端明文回显。";
    }
  }
}

function closeLlmModal() {
  el.llmApiKeyInput.value = "";
  el.llmApiKeyInput.type = "password";
  el.llmModalBackdrop.classList.add("hidden");
}

async function testLlmConnection() {
  const baseUrl = el.llmBaseUrlInput.value.trim();
  const modelId = el.llmModelIdInput.value.trim();
  const apiKey = el.llmApiKeyInput.value.trim();
  if (!baseUrl || !modelId) {
    showLlmTestBox("err", "请先填写 Base URL 与 Model ID");
    return;
  }
  el.testLlmBtn.disabled = true;
  showLlmTestBox("pending", `正在向 ${modelId} 发送最小探测请求...`);
  try {
    const resp = await fetch("/api/config/llm/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        preset: el.llmPresetSelect.value,
        base_url: baseUrl,
        model_id: modelId,
        api_key: apiKey || null,
      }),
    });
    const data = await resp.json();
    if (resp.ok && data.ok) {
      showLlmTestBox(
        "ok",
        `连通成功！模型 ${data.model_id} 响应耗时 ${data.latency_ms} ms（回复: ${data.reply_preview || "OK"}）`
      );
    } else {
      showLlmTestBox(
        "err",
        `连接失败 (${data.latency_ms ?? 0} ms)：${data.error || data.detail || "未知错误"}`
      );
    }
  } catch (err) {
    showLlmTestBox("err", `请求异常：${err.message || err}`);
  } finally {
    el.testLlmBtn.disabled = false;
  }
}

async function saveLlmConfiguration() {
  const presetId = el.llmPresetSelect.value;
  const preset = LLM_PRESETS[presetId];
  const baseUrl = el.llmBaseUrlInput.value.trim();
  const modelId = el.llmModelIdInput.value.trim();
  const apiKey = el.llmApiKeyInput.value.trim();
  if (!baseUrl || !modelId) {
    showLlmTestBox("err", "Base URL 与 Model ID 不能为空");
    return;
  }
  el.saveLlmBtn.disabled = true;
  showLlmTestBox("pending", "正在保存配置并热更新 LLM 客户端...");
  try {
    const displayName = presetId !== "custom" && preset ? preset.displayName : modelId;
    const resp = await fetch("/api/config/llm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        preset: presetId,
        display_name: displayName,
        base_url: baseUrl,
        model_id: modelId,
        api_key: apiKey || null,
      }),
    });
    const data = await resp.json();
    if (!resp.ok) {
      throw new Error(data.detail || `HTTP ${resp.status}`);
    }
    state.llmConfig = data;
    renderModelPill(data);
    // 保存后立刻清空明文输入框并替换为脱敏占位符
    el.llmApiKeyInput.value = "";
    el.llmApiKeyInput.type = "password";
    if (data.has_api_key && data.masked_key) {
      el.llmApiKeyInput.placeholder = `已配置: ${data.masked_key}（留空保持原 Key 不变）`;
      el.llmKeyStatusHint.textContent = `当前已安全保存密钥 (${data.masked_key})，留空提交将保留原密钥。`;
    }
    showLlmTestBox(
      data.reachable ? "ok" : "err",
      data.reachable
        ? `已保存并热生效：${data.display_name} (${data.model_id}) 已连通`
        : `配置已保存至 .env，但当前探测未连通：${data.status_detail}`
    );
    await loadHealth();
  } catch (err) {
    showLlmTestBox("err", `保存失败：${err.message || err}`);
  } finally {
    el.saveLlmBtn.disabled = false;
  }
}

/* ==========================================================================
   1. 系统健康检查与顶栏状态灯
   ========================================================================== */
async function loadHealth() {
  try {
    const resp = await fetch("/health");
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();

    const pills = [
      `<span class="health-pill up" title="FastAPI Orchestrator :${data.port}"><span class="dot"></span>编排 :${data.port}</span>`,
    ];
    for (const svc of data.services || []) {
      if (svc.name === "llm") {
        // 顶部 LLM 状态由专属模型胶囊按钮统一展示
        renderModelPill({
          preset: data.extra?.llm_preset || "custom",
          display_name: data.extra?.llm_display_name || data.extra?.llm_model || "模型",
          provider: data.llm_provider,
          model_id: data.extra?.llm_model || "",
          base_url: svc.url,
          has_api_key: Boolean(data.extra?.llm_masked_key),
          masked_key: data.extra?.llm_masked_key || "",
          reachable: svc.reachable,
          status_detail: svc.detail,
        });
        continue;
      }
      const cls = svc.reachable ? "up" : "fallback";
      const labelMap = {
        docling: "Docling",
        open_notebook: "OpenNotebook",
        presenton: "Presenton",
        presenton_mcp: "MCP :8001",
        ollama: "Ollama",
      };
      const name = labelMap[svc.name] || svc.name;
      let tip = "";
      if (svc.name === "docling") {
        tip = svc.reachable
          ? `Docling 解析引擎已就绪 · ${svc.detail}`
          : `${svc.url} 离线 (${svc.detail}) - 已就绪兜底方案`;
      } else {
        tip = svc.reachable
          ? `${svc.url} 在线 (${svc.detail})`
          : `${svc.url} 离线 (${svc.detail}) - 已就绪兜底方案`;
      }
      pills.push(
        `<span class="health-pill ${cls}" data-service="${escapeHtml(
          svc.name
        )}" title="${escapeHtml(tip)}"><span class="dot"></span>${escapeHtml(
          name
        )}</span>`
      );
    }
    el.healthStrip.innerHTML = pills.join("");
  } catch (err) {
    el.healthStrip.innerHTML = `<span class="health-pill fallback"><span class="dot"></span>健康探测失败</span>`;
    console.error("Health check error:", err);
  }
}

/* ==========================================================================
   2. PDF 拖拽上传与文件列表
   ========================================================================== */
function updateMultiPaperBadge(isMulti, paperCount) {
  if (!el.multiPaperBadge) return;
  if (isMulti && paperCount >= 2) {
    el.multiPaperBadge.textContent = `多文献横向对比模式（${paperCount} 篇）`;
    el.multiPaperBadge.classList.remove("hidden");
  } else {
    el.multiPaperBadge.classList.add("hidden");
  }
}

function syncFileListUI() {
  el.fileList.innerHTML = state.selectedFiles
    .map(
      (f, idx) =>
        `<li class="file-chip"><span>${escapeHtml(f.name)} (${Math.max(
          1,
          Math.round(f.size / 1024)
        )} KB)</span><button type="button" data-remove-idx="${idx}" aria-label="移除文件">×</button></li>`
    )
    .join("");
  el.startBtn.disabled = state.selectedFiles.length === 0;
  if (!state.taskData || state.selectedFiles.length >= 2) {
    updateMultiPaperBadge(state.selectedFiles.length >= 2, state.selectedFiles.length);
  }
}

function addFiles(fileList) {
  for (const file of fileList) {
    if (file.name.toLowerCase().endsWith(".pdf")) {
      const exists = state.selectedFiles.some(
        (f) => f.name === file.name && f.size === file.size
      );
      if (!exists) state.selectedFiles.push(file);
    }
  }
  syncFileListUI();
}

/* ==========================================================================
   3. 任务提交、SSE 实时推流与状态机渲染
   ========================================================================== */
function updateStepper(stage, progress) {
  el.progressPercent.textContent = `${progress}%`;
  el.progressFill.style.width = `${progress}%`;

  const activeIdx = STAGE_ORDER.indexOf(stage);
  document.querySelectorAll("#stageStepper .step").forEach((node) => {
    const stepStage = node.dataset.stage;
    const stepIdx = STAGE_ORDER.indexOf(stepStage);
    node.classList.remove("active", "done");
    if (stage === "COMPLETED") {
      node.classList.add("done");
    } else if (activeIdx !== -1) {
      if (stepIdx < activeIdx) node.classList.add("done");
      else if (stepIdx === activeIdx) node.classList.add("active");
    }
  });
}

function updateDegradedBanner(flags, demoModeOverride = null) {
  state.lastDegradedFlags = Array.isArray(flags) ? flags : [];
  const isDemoMode =
    demoModeOverride !== null ? Boolean(demoModeOverride) : Boolean(el.demoModeToggle.checked);

  if (isDemoMode) {
    el.degradedBanner.classList.remove("hidden");
    el.degradedBanner.classList.add("demo-mode");
    el.degradedBanner.textContent = "演示容灾模式已开启：全本地缓存秒级响应";
    return;
  }

  el.degradedBanner.classList.remove("demo-mode");
  if (state.lastDegradedFlags.length === 0) {
    el.degradedBanner.classList.add("hidden");
    return;
  }
  const labelMap = {
    docling_fallback: "Docling 轻量回退",
    open_notebook_local_fallback: "Open Notebook 本地知识对齐兜底",
    python_pptx_fallback: "Presenton 离线 -> python-pptx 离线兜底渲染器",
  };
  const tags = state.lastDegradedFlags.map((f) => labelMap[f] || f).join(" · ");
  el.degradedBanner.textContent = `优雅降级已激活：${tags}`;
  el.degradedBanner.classList.remove("hidden");
}

function appendLog(entry) {
  if (!entry) return;
  const emptyNode = el.logTerminal.querySelector(".log-empty");
  if (emptyNode) emptyNode.remove();

  const row = document.createElement("div");
  row.className = `log-line ${entry.level || "info"}`;
  row.innerHTML = `<span class="tag">${escapeHtml(entry.stage)}</span>${escapeHtml(
    entry.message
  )}`;
  el.logTerminal.appendChild(row);
  el.logTerminal.scrollTop = el.logTerminal.scrollHeight;
}

function subscribeTaskEvents(taskId) {
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
  el.logTerminal.innerHTML = "";
  updateDegradedBanner([]);

  const es = new EventSource(`/api/tasks/${encodeURIComponent(taskId)}/events`);
  state.eventSource = es;

  es.addEventListener("snapshot", (evt) => {
    const snap = JSON.parse(evt.data);
    updateStepper(snap.stage, snap.progress);
    updateDegradedBanner(snap.degraded_flags, snap.demo_mode);
    updateMultiPaperBadge(snap.is_multi_paper, snap.paper_count);
    const modeLabel = snap.is_multi_paper
      ? `多文献横向对比 (${snap.paper_count} 篇)`
      : snap.demo_mode
      ? "断网演示缓存模式"
      : "标准在线模式";
    el.taskMetaText.textContent = `任务 ${snap.task_id} · ${modeLabel}`;
    (snap.logs || []).forEach(appendLog);
  });

  es.addEventListener("progress", (evt) => {
    const data = JSON.parse(evt.data);
    updateStepper(data.stage, data.progress);
    updateDegradedBanner(data.degraded_flags);
    if (typeof data.is_multi_paper === "boolean") {
      updateMultiPaperBadge(data.is_multi_paper, data.paper_count);
    }
    if (data.log) appendLog(data.log);
  });

  es.addEventListener("done", async (evt) => {
    const data = JSON.parse(evt.data);
    es.close();
    state.eventSource = null;
    updateStepper(data.stage, data.progress ?? 100);
    await loadTaskResult(taskId);
    setRunningButtons(false);
  });

  es.onerror = () => {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
    setTimeout(async () => {
      await loadTaskResult(taskId);
      setRunningButtons(false);
    }, 500);
  };
}

function setRunningButtons(running) {
  el.demoRunBtn.disabled = running;
  if (el.demoMultiRunBtn) el.demoMultiRunBtn.disabled = running;
  el.startBtn.disabled = running || state.selectedFiles.length === 0;
}

async function startUploadPipeline() {
  if (state.selectedFiles.length === 0) return;
  setRunningButtons(true);
  try {
    const form = new FormData();
    state.selectedFiles.forEach((f) => form.append("files", f));
    form.append("demo_mode", String(el.demoModeToggle.checked));
    form.append("duration_minutes", el.durationSelect.value);
    form.append("use_cache", String(el.demoModeToggle.checked));

    const resp = await fetch("/api/tasks", { method: "POST", body: form });
    if (!resp.ok) {
      const errBody = await resp.json().catch(() => ({}));
      throw new Error(errBody.detail || `上传失败 HTTP ${resp.status}`);
    }
    const created = await resp.json();
    state.currentTaskId = created.task_id;
    subscribeTaskEvents(created.task_id);
  } catch (err) {
    appendLog({ stage: "FAILED", level: "error", message: String(err.message || err) });
    setRunningButtons(false);
  }
}

async function startDemoPipeline(multiPaper = false) {
  setRunningButtons(true);
  try {
    const demoMode = el.demoModeToggle.checked;
    const duration = el.durationSelect.value;
    const resp = await fetch(
      `/api/tasks/demo?demo_mode=${demoMode}&duration_minutes=${duration}&multi_paper=${multiPaper}`,
      { method: "POST" }
    );
    if (!resp.ok) {
      const errBody = await resp.json().catch(() => ({}));
      throw new Error(errBody.detail || `演示启动失败 HTTP ${resp.status}`);
    }
    const created = await resp.json();
    state.currentTaskId = created.task_id;
    updateMultiPaperBadge(created.is_multi_paper, created.paper_count);
    subscribeTaskEvents(created.task_id);
  } catch (err) {
    appendLog({ stage: "FAILED", level: "error", message: String(err.message || err) });
    setRunningButtons(false);
  }
}

/* ==========================================================================
   4. 五大工作台视图渲染
   ========================================================================== */
function applyCompletedTaskData(data, { preserveSelection = false } = {}) {
  state.taskData = data;
  updateStepper(data.stage, data.progress);
  updateDegradedBanner(data.degraded_flags, data.demo_mode);
  updateMultiPaperBadge(data.is_multi_paper, data.paper_count);

  if (data.stage !== "COMPLETED" || !data.defense_pack) return;

  const allAssets = data.parse_result?.assets || [];
  if (!preserveSelection) {
    // 默认勾选当前 PPT 实际采用的核心图表；若全部采用则全选
    const usedIds = new Set();
    (data.slide_deck_plan?.slides || []).forEach((s) => {
      (s.asset_ids || []).forEach((aid) => usedIds.add(aid));
    });
    if (usedIds.size > 0) {
      state.selectedAssetIds = usedIds;
    } else {
      state.selectedAssetIds = new Set(allAssets.map((a) => a.asset_id));
    }
  }

  el.emptyWorkspace.classList.add("hidden");
  el.assetCountBadge.textContent = String(allAssets.length);
  el.qaCountBadge.textContent = String((data.defense_pack?.devil_qa || []).length);

  // 下载链接与渲染器标识
  el.downloadPptBtn.href = data.defense_pack.ppt_download_url;
  el.downloadPptBtn.classList.remove("disabled-link");

  const renderer = data.defense_pack.renderer_used;
  el.rendererTag.classList.remove("hidden", "primary");
  if (renderer === "presenton_mcp") {
    el.rendererTag.textContent = "渲染引擎: Presenton MCP";
    el.rendererTag.classList.add("primary");
  } else {
    el.rendererTag.textContent = "渲染引擎: python-pptx 离线兜底";
  }

  renderPptPanel(data);
  renderAssetsPanel(data);
  renderNotesPanel(data);
  renderScriptsPanel(data);
  renderQaPanel(data);

  const activeTabBtn = document.querySelector(".tabs .tab.active");
  switchTab(activeTabBtn ? activeTabBtn.dataset.tab : "ppt");
}

async function loadTaskResult(taskId) {
  const resp = await fetch(`/api/tasks/${encodeURIComponent(taskId)}`);
  if (!resp.ok) return;
  const data = await resp.json();
  applyCompletedTaskData(data, { preserveSelection: false });
}

function renderPptPanel(data) {
  const plan = data.slide_deck_plan;
  const pack = data.defense_pack;
  const totalAssetsBound = plan.slides.reduce((acc, s) => acc + (s.assets?.length || 0), 0);
  const totalScriptChars = (pack.slide_scripts || []).reduce(
    (sum, s) => sum + (s.verbatim_script || "").length,
    0
  );
  const estSpeakMins = (totalScriptChars / SPEAKING_CHARS_PER_MINUTE).toFixed(1);

  el.pptSummaryBar.innerHTML = `
    <div>
      <strong>${escapeHtml(plan.deck_title)}</strong>
      <div class="ppt-metrics-pills">
        <span class="metric-pill navy">预估总页数：${plan.slides.length} 页</span>
        <span class="metric-pill">预计总演讲时长：${estSpeakMins} 分钟（${totalScriptChars} 字 · 按 190 字/分钟）</span>
        <span class="metric-pill navy">目标档位：${plan.total_duration_minutes} 分钟</span>
        <span class="metric-pill">已嵌入原图：${totalAssetsBound} 处</span>
      </div>
    </div>
    <div>
      <span class="muted">文件产物: <code>${escapeHtml(pack.ppt_local_path)}</code></span>
    </div>
  `;

  el.slidesGrid.innerHTML = plan.slides
    .map((slide) => {
      const isCover = slide.layout_type === "title" && slide.slide_index === 1;
      const assets = slide.assets || [];
      const assetsHtml = assets
        .map(
          (a) => `
          <div class="slide-asset-thumb" data-lightbox-src="${escapeHtml(
            a.preview_url
          )}" data-lightbox-meta="${escapeHtml(
            `${a.asset_id} · ${a.asset_type.toUpperCase()} · ${a.paper_name} 第 ${a.page_number} 页`
          )}" data-lightbox-cap="${escapeHtml(a.caption)}">
            <img src="${escapeHtml(a.preview_url)}" alt="${escapeHtml(a.asset_id)}" loading="lazy" />
            <span>[${escapeHtml(a.asset_id)}] ${escapeHtml(a.caption)}</span>
          </div>`
        )
        .join("");

      const compRows = slide.comparison_table || [];
      let compTableHtml = "";
      if (compRows.length > 0 && compRows[0].entries?.length > 0) {
        const headers = ["对比维度", ...compRows[0].entries.map((e) => e.paper_short_name)];
        compTableHtml = `
          <div class="slide-mini-table-wrap">
            <table class="slide-mini-table">
              <thead><tr>${headers.map((h) => `<th>${escapeHtml(h)}</th>`).join("")}</tr></thead>
              <tbody>
                ${compRows
                  .map(
                    (r) =>
                      `<tr><td><strong>${escapeHtml(r.dimension)}</strong></td>${r.entries
                        .map(
                          (e) =>
                            `<td>${escapeHtml(e.summary)} <div style="margin-top:3px;">${renderCitationChips(
                              [e.citation]
                            )}</div></td>`
                        )
                        .join("")}</tr>`
                  )
                  .join("")}
              </tbody>
            </table>
          </div>
        `;
      }

      const bodyLayoutCls =
        assets.length >= 2 && compRows.length === 0
          ? "two-assets-layout"
          : assets.length > 0 && compRows.length === 0
          ? "has-assets"
          : "";

      return `
        <article class="slide-card">
          <div class="slide-canvas ${isCover ? "is-cover" : ""}">
            <div class="slide-top">
              <span class="slide-tag">P${slide.slide_index} · ${escapeHtml(slide.section_tag)}</span>
              <span class="slide-time">约 ${slide.estimated_seconds} 秒</span>
            </div>
            <h3 class="slide-title">${escapeHtml(slide.title)}</h3>
            <div class="slide-body ${bodyLayoutCls}">
              <ul class="slide-bullets">
                ${slide.bullets.map((b) => `<li>${escapeHtml(b)}</li>`).join("")}
              </ul>
              ${compTableHtml}
              ${assets.length > 0 && compRows.length === 0 ? `<div class="slide-assets-box">${assetsHtml}</div>` : ""}
            </div>
          </div>
          <div class="slide-notes-footer">
            <strong>备注区 (Speaker Notes)：</strong>${escapeHtml(slide.speaker_notes)}
            <div style="margin-top:6px;">${renderCitationChips(slide.citations)}</div>
          </div>
        </article>
      `;
    })
    .join("");
}

function updateAssetSelectionSummary() {
  const total = (state.taskData?.parse_result?.assets || []).length;
  const selected = state.selectedAssetIds.size;
  if (el.assetSelectedCount) {
    el.assetSelectedCount.textContent = `已选 ${selected} / ${total} 张`;
  }
}

function renderAssetsPanel(data) {
  const allAssets = data.parse_result?.assets || [];
  updateAssetSelectionSummary();

  const filtered =
    state.assetFilter === "all"
      ? allAssets
      : allAssets.filter((a) => a.asset_type === state.assetFilter);

  if (filtered.length === 0) {
    el.assetsGrid.innerHTML = `<p class="muted">当前筛选分类下暂无提取资产。</p>`;
    return;
  }

  el.assetsGrid.innerHTML = filtered
    .map((a) => {
      const checked = state.selectedAssetIds.has(a.asset_id);
      return `
      <article class="asset-card ${checked ? "is-selected" : "is-unselected"}" data-card-asset-id="${escapeHtml(
        a.asset_id
      )}">
        <label class="asset-select-box" title="勾选以纳入 PPT 排版">
          <input type="checkbox" class="asset-checkbox" data-asset-id="${escapeHtml(
            a.asset_id
          )}" ${checked ? "checked" : ""} />
          <span>${checked ? "已入选" : "已排除"}</span>
        </label>
        <div class="asset-img-wrap" data-lightbox-src="${escapeHtml(
          a.preview_url
        )}" data-lightbox-meta="${escapeHtml(
          `${a.asset_id} · ${a.asset_type.toUpperCase()} · ${a.paper_name} 第 ${a.page_number} 页`
        )}" data-lightbox-cap="${escapeHtml(a.caption)}" title="点击放大查看高清原图与完整图注">
          <img src="${escapeHtml(a.preview_url)}" alt="${escapeHtml(a.asset_id)}" loading="lazy" />
        </div>
        <div class="asset-info">
          <div class="asset-badges">
            <span class="asset-id-tag">${escapeHtml(a.asset_id)}</span>
            <span class="muted">${escapeHtml(a.asset_type.toUpperCase())} · 第 ${a.page_number} 页</span>
          </div>
          ${
            data.is_multi_paper
              ? `<span class="asset-paper-tag" title="${escapeHtml(a.paper_name)}">来源：${escapeHtml(
                  a.paper_name
                )}</span>`
              : ""
          }
          <p class="asset-caption">${escapeHtml(a.caption)}</p>
        </div>
      </article>
    `;
    })
    .join("");
}

async function regeneratePptFromSelected() {
  if (!state.currentTaskId || !state.taskData) return;
  const btn = el.regeneratePptBtn;
  const origText = btn.textContent;
  btn.disabled = true;
  btn.textContent = "正在按所选图表重新生成 PPT...";

  try {
    const selectedIds = Array.from(state.selectedAssetIds);
    const targetDuration = Number(el.durationSelect.value) || state.taskData.slide_deck_plan?.total_duration_minutes || 10;
    const resp = await fetch(
      `/api/tasks/${encodeURIComponent(state.currentTaskId)}/regenerate-ppt`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          selected_asset_ids: selectedIds,
          duration_minutes: targetDuration,
        }),
      }
    );
    if (!resp.ok) {
      const errBody = await resp.json().catch(() => ({}));
      throw new Error(errBody.detail || `局部重生成失败 HTTP ${resp.status}`);
    }
    const updated = await resp.json();
    // 刷新日志终端以呈现重生成记录
    el.logTerminal.innerHTML = "";
    (updated.logs || []).forEach(appendLog);
    applyCompletedTaskData(updated, { preserveSelection: true });
    switchTab("ppt");
  } catch (err) {
    appendLog({ stage: "GENERATING_PPT", level: "error", message: String(err.message || err) });
  } finally {
    btn.disabled = false;
    btn.textContent = origText;
  }
}

function renderNotesPanel(data) {
  const brief = data.knowledge_brief;
  el.execSummary.innerHTML = `<strong>总体学术拆解摘要：</strong>${escapeHtml(
    brief.executive_summary
  )}`;

  // 多文献横向对比学术三线表
  const matrix = brief.cross_paper_matrix || [];
  if (el.crossPaperSection && matrix.length > 0 && matrix[0].entries?.length >= 2) {
    el.crossPaperSection.classList.remove("hidden");
    const paperCount = matrix[0].entries.length;
    if (el.crossPaperCountTag) {
      el.crossPaperCountTag.textContent = `多文献横向对比（${paperCount} 篇 · 标准学术三线表）`;
    }
    const headers = ["对比维度", ...matrix[0].entries.map((e) => `${e.paper_id.toUpperCase()} · ${e.paper_short_name}`)];
    el.crossPaperTableHead.innerHTML = `<tr>${headers
      .map((h) => `<th>${escapeHtml(h)}</th>`)
      .join("")}</tr>`;
    el.crossPaperTableBody.innerHTML = matrix
      .map(
        (row) => `
        <tr>
          <td class="dim-col">${escapeHtml(row.dimension)}</td>
          ${row.entries
            .map(
              (cell) => `
              <td>
                <div>${escapeHtml(cell.summary)}</div>
                <div style="margin-top:6px;">${renderCitationChips([cell.citation])}</div>
              </td>
            `
            )
            .join("")}
        </tr>
      `
      )
      .join("");
  } else if (el.crossPaperSection) {
    el.crossPaperSection.classList.add("hidden");
  }

  el.notesGrid.innerHTML = brief.structured_notes
    .map(
      (sec) => `
      <article class="note-card">
        <h4>${escapeHtml(sec.section_title)}</h4>
        <p class="note-summary">${escapeHtml(sec.summary)}</p>
        ${sec.points
          .map(
            (pt) => `
            <div class="note-point">
              <div>${escapeHtml(pt.statement)}</div>
              <div style="margin-top:6px;">${renderCitationChips(pt.citations)}</div>
            </div>
          `
          )
          .join("")}
      </article>
    `
    )
    .join("");

  el.baselineTableBody.innerHTML = (brief.baseline_comparisons || [])
    .map(
      (row) => `
      <tr>
        <td><strong>${escapeHtml(row.method_name)}</strong></td>
        <td>${escapeHtml(row.dataset)}</td>
        <td>${escapeHtml(row.metric_name)}</td>
        <td>${escapeHtml(row.value)}</td>
        <td>${escapeHtml(row.delta_vs_ours)}</td>
        <td>${renderCitationChips(row.citations)}</td>
      </tr>
    `
    )
    .join("");
}

function renderScriptsPanel(data) {
  const scripts = data.defense_pack.slide_scripts || [];
  const totalSec = scripts.reduce((sum, s) => sum + s.allocated_seconds, 0);
  const mins = (totalSec / 60).toFixed(1);

  el.pacingOverview.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
      <div><strong>逐页时间分配总览：</strong>共 ${scripts.length} 页 · 合计 ${totalSec} 秒（约 ${mins} 分钟）</div>
      <button class="btn btn-secondary btn-sm" id="copyAllScriptsBtn" type="button">复制全部逐字稿</button>
    </div>
    <div class="pacing-bar">
      ${scripts
        .map(
          (s) =>
            `<div class="pacing-segment" style="flex:${s.allocated_seconds}" title="P${s.slide_index} ${escapeHtml(
              s.slide_title
            )}: ${s.allocated_seconds}秒"></div>`
        )
        .join("")}
    </div>
  `;

  el.scriptsList.innerHTML = scripts
    .map(
      (s) => `
      <article class="script-card">
        <div class="script-head">
          <h4>P${s.slide_index} · ${escapeHtml(s.slide_title)}</h4>
          <span class="count-pill">建议 ${s.allocated_seconds} 秒</span>
        </div>
        <div class="pacing-tip">节奏建议：${escapeHtml(s.pacing_tip)}</div>
        <p class="script-text">${escapeHtml(s.verbatim_script)}</p>
        <div>${renderCitationChips(s.citations)}</div>
      </article>
    `
    )
    .join("");

  const copyBtn = document.getElementById("copyAllScriptsBtn");
  if (copyBtn) {
    copyBtn.addEventListener("click", async () => {
      const fullText = scripts
        .map((s) => `=== P${s.slide_index} ${s.slide_title} (${s.allocated_seconds}s) ===\n${s.verbatim_script}`)
        .join("\n\n");
      try {
        await navigator.clipboard.writeText(fullText);
        copyBtn.textContent = "已复制到剪贴板";
        setTimeout(() => {
          copyBtn.textContent = "复制全部逐字稿";
        }, 1800);
      } catch {
        copyBtn.textContent = "复制受限，请手动选中";
      }
    });
  }
}

function renderQaPanel(data) {
  const qaList = data.defense_pack.devil_qa || [];
  const assetMap = new Map(
    (data.parse_result?.assets || []).map((a) => [a.asset_id, a])
  );

  el.qaList.innerHTML = qaList
    .map((qa, idx) => {
      const relatedBtns = (qa.related_asset_ids || [])
        .map((aid) => {
          const asset = assetMap.get(aid);
          if (!asset) return "";
          return `<button class="btn btn-ghost btn-sm" type="button" data-lightbox-src="${escapeHtml(
            asset.preview_url
          )}" data-lightbox-cap="${escapeHtml(
            `[${asset.asset_id} | p.${asset.page_number}] ${asset.caption}`
          )}">查看佐证原图 ${escapeHtml(aid)}</button>`;
        })
        .join("");

      return `
        <article class="qa-card">
          <div class="qa-question-head">
            <div>
              <span class="qa-cat ${escapeHtml(qa.attack_category)}">Q${idx + 1} · ${escapeHtml(
        qa.attack_category
      )}</span>
              <h4 class="qa-question-title">${escapeHtml(qa.sharp_question)}</h4>
            </div>
          </div>
          <div class="qa-body">
            <div class="qa-intent"><strong>评委考察意图：</strong>${escapeHtml(
              qa.why_judges_ask
            )}</div>
            <div class="qa-answer"><strong>高分应答话术：</strong>${escapeHtml(
              qa.recommended_answer
            )}</div>
            <div class="qa-evidence-row">
              ${(qa.key_evidence_numbers || [])
                .map((num) => `<span class="evidence-pill">${escapeHtml(num)}</span>`)
                .join("")}
            </div>
            <div class="qa-footer">
              <div>${renderCitationChips(qa.citations)}</div>
              <div style="display:flex;gap:6px;flex-wrap:wrap;">${relatedBtns}</div>
            </div>
          </div>
        </article>
      `;
    })
    .join("");
}

/* ==========================================================================
   5. Tab 切换、溯源原文高亮抽屉与原图灯箱
   ========================================================================== */
function switchTab(tabName) {
  document.querySelectorAll(".tabs .tab").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tabName);
  });
  if (!state.taskData || state.taskData.stage !== "COMPLETED") return;
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.classList.toggle("hidden", panel.id !== `panel-${tabName}`);
  });
}

async function openCitationDrawer(chunkId, quoteSnippet) {
  if (!state.currentTaskId) return;
  el.citationBackdrop.classList.remove("hidden");
  el.drawerChunkBadge.textContent = chunkId;
  el.drawerMeta.textContent = "正在定位原文对应片段...";
  el.drawerBody.innerHTML = `<div class="muted">加载中...</div>`;

  try {
    const resp = await fetch(
      `/api/tasks/${encodeURIComponent(state.currentTaskId)}/chunks/${encodeURIComponent(
        chunkId
      )}`
    );
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    const c = data.chunk;
    el.drawerTitle.textContent = `${c.section}（第 ${c.page_number} 页）`;
    el.drawerMeta.textContent = `来源文献：${c.paper_name} · 片段锚点：${c.chunk_id}`;

    let highlightedText = escapeHtml(c.content);
    const shortQuote = (quoteSnippet || "").replace(/\.\.\.$/, "").trim().slice(0, 60);
    if (shortQuote.length >= 12) {
      const escapedQuote = escapeHtml(shortQuote);
      if (highlightedText.includes(escapedQuote)) {
        highlightedText = highlightedText.replace(
          escapedQuote,
          `<mark class="quote-hl">${escapedQuote}</mark>`
        );
      }
    }

    const blocks = [];
    if (data.prev_chunk) {
      blocks.push(`
        <div class="chunk-block">
          <span class="chunk-block-label">上文参考 · ${escapeHtml(
            data.prev_chunk.section
          )} (p.${data.prev_chunk.page_number})</span>
          ${escapeHtml(data.prev_chunk.content)}
        </div>
      `);
    }
    blocks.push(`
      <div class="chunk-block highlighted">
        <span class="chunk-block-label">精确命中原文片段 · ${escapeHtml(
          c.chunk_id
        )} (p.${c.page_number})</span>
        ${highlightedText}
      </div>
    `);
    if (data.next_chunk) {
      blocks.push(`
        <div class="chunk-block">
          <span class="chunk-block-label">下文参考 · ${escapeHtml(
            data.next_chunk.section
          )} (p.${data.next_chunk.page_number})</span>
          ${escapeHtml(data.next_chunk.content)}
        </div>
      `);
    }
    el.drawerBody.innerHTML = blocks.join("");
  } catch (err) {
    el.drawerBody.innerHTML = `<div class="muted">加载原文片段失败：${escapeHtml(
      err.message || err
    )}</div>`;
  }
}

function openLightbox(src, caption, meta = "") {
  el.lightboxImg.src = src;
  if (el.lightboxMeta) {
    el.lightboxMeta.textContent = meta || "";
    el.lightboxMeta.classList.toggle("hidden", !meta);
  }
  el.lightboxCaption.textContent = caption || "";
  el.imageLightbox.classList.remove("hidden");
}

/* ==========================================================================
   6. 事件绑定与初始化
   ========================================================================== */
el.refreshHealthBtn.addEventListener("click", async () => {
  await Promise.all([loadHealth(), loadLlmConfig()]);
});
if (el.llmConfigBtn) {
  el.llmConfigBtn.addEventListener("click", openLlmModal);
}
if (el.closeLlmModalBtn) {
  el.closeLlmModalBtn.addEventListener("click", closeLlmModal);
}
if (el.llmModalBackdrop) {
  el.llmModalBackdrop.addEventListener("click", (e) => {
    if (e.target === el.llmModalBackdrop) closeLlmModal();
  });
}
if (el.llmPresetSelect) {
  el.llmPresetSelect.addEventListener("change", () => {
    applyPresetToForm(el.llmPresetSelect.value);
    hideLlmTestBox();
  });
}
if (el.toggleKeyVisBtn) {
  el.toggleKeyVisBtn.addEventListener("click", () => {
    const isHidden = el.llmApiKeyInput.type === "password";
    el.llmApiKeyInput.type = isHidden ? "text" : "password";
    el.toggleKeyVisBtn.textContent = isHidden ? "🙈" : "👁";
  });
}
if (el.testLlmBtn) {
  el.testLlmBtn.addEventListener("click", testLlmConnection);
}
if (el.saveLlmBtn) {
  el.saveLlmBtn.addEventListener("click", saveLlmConfiguration);
}
el.demoModeToggle.addEventListener("change", () => {
  updateDegradedBanner(state.lastDegradedFlags, el.demoModeToggle.checked);
});
el.startBtn.addEventListener("click", startUploadPipeline);
el.demoRunBtn.addEventListener("click", () => startDemoPipeline(false));
if (el.demoMultiRunBtn) {
  el.demoMultiRunBtn.addEventListener("click", () => startDemoPipeline(true));
}
if (el.regeneratePptBtn) {
  el.regeneratePptBtn.addEventListener("click", regeneratePptFromSelected);
}

el.assetsGrid.addEventListener("change", (e) => {
  const cb = e.target.closest(".asset-checkbox");
  if (!cb) return;
  const aid = cb.dataset.assetId;
  if (cb.checked) state.selectedAssetIds.add(aid);
  else state.selectedAssetIds.delete(aid);

  const card = cb.closest(".asset-card");
  if (card) {
    card.classList.toggle("is-selected", cb.checked);
    card.classList.toggle("is-unselected", !cb.checked);
    const lblSpan = card.querySelector(".asset-select-box span");
    if (lblSpan) lblSpan.textContent = cb.checked ? "已入选" : "已排除";
  }
  updateAssetSelectionSummary();
});

el.dropzone.addEventListener("click", () => el.pdfInput.click());
el.dropzone.addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") {
    e.preventDefault();
    el.pdfInput.click();
  }
});
el.dropzone.addEventListener("dragover", (e) => {
  e.preventDefault();
  el.dropzone.classList.add("dragover");
});
el.dropzone.addEventListener("dragleave", () => el.dropzone.classList.remove("dragover"));
el.dropzone.addEventListener("drop", (e) => {
  e.preventDefault();
  el.dropzone.classList.remove("dragover");
  if (e.dataTransfer?.files) addFiles(e.dataTransfer.files);
});
el.pdfInput.addEventListener("change", (e) => {
  if (e.target.files) addFiles(e.target.files);
  e.target.value = "";
});

el.fileList.addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-remove-idx]");
  if (!btn) return;
  const idx = Number(btn.dataset.removeIdx);
  state.selectedFiles.splice(idx, 1);
  syncFileListUI();
});

document.querySelectorAll(".tabs .tab").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

document.querySelectorAll(".filter-chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    state.assetFilter = chip.dataset.filter;
    document.querySelectorAll(".filter-chip").forEach((c) => {
      c.classList.toggle("active", c === chip);
    });
    if (state.taskData) renderAssetsPanel(state.taskData);
  });
});

// 全局委托：点击溯源角标 -> 侧滑高亮原文；点击原图 -> 灯箱放大
document.body.addEventListener("click", (e) => {
  if (e.target.closest(".asset-select-box")) return;
  const citBtn = e.target.closest(".citation-chip");
  if (citBtn) {
    openCitationDrawer(citBtn.dataset.chunkId, citBtn.dataset.quote);
    return;
  }
  const lbTarget = e.target.closest("[data-lightbox-src]");
  if (lbTarget) {
    openLightbox(
      lbTarget.dataset.lightboxSrc,
      lbTarget.dataset.lightboxCap,
      lbTarget.dataset.lightboxMeta || ""
    );
  }
});

el.closeDrawerBtn.addEventListener("click", () => el.citationBackdrop.classList.add("hidden"));
el.citationBackdrop.addEventListener("click", (e) => {
  if (e.target === el.citationBackdrop) el.citationBackdrop.classList.add("hidden");
});

el.closeLightboxBtn.addEventListener("click", () => el.imageLightbox.classList.add("hidden"));
el.imageLightbox.addEventListener("click", (e) => {
  if (e.target === el.imageLightbox) el.imageLightbox.classList.add("hidden");
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    el.citationBackdrop.classList.add("hidden");
    el.imageLightbox.classList.add("hidden");
    if (el.llmModalBackdrop) closeLlmModal();
  }
});

// 页面启动即探测服务健康状态、模型配置并同步演示容灾模式提示条
loadHealth();
loadLlmConfig();
updateDegradedBanner([], el.demoModeToggle.checked);
