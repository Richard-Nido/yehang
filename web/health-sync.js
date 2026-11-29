import { $, api, toast } from "./shared.js";

const names = {
  sleep: "睡眠",
  resting_hr: "静息心率",
  hrv_sdnn: "HRV",
  heart_rate: "心率",
  steps: "步数",
  active_energy: "活动能量",
};
const phaseNames = {
  waiting: "等待手机发送批次",
  receiving: "正在接收本批数据",
  decoding: "正在解析本批数据",
  checking: "正在核对本批记录",
  writing: "正在写入本批记录",
  committing: "正在提交本批记录",
  saved: "最近批次已保存",
  replayed: "已确认手机重传的批次",
  failed: "最近批次未能导入",
};
const localTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  dateStyle: "short",
  timeStyle: "medium",
});

export function syncPanel() {
  return `<section id="phoneSync" class="panel phoneSync" aria-labelledby="syncHeading">
    <div class="panelhead"><h2 id="syncHeading">手机健康同步 · 试运行</h2><span id="syncState" class="syncState">读取中</span></div>
    <p class="note">手机与电脑连接同一可信 Wi-Fi。开启后，PulsHealth 可通过局域网 HTTP 发送健康记录。</p>
    <div class="wrap"><button id="syncStart" class="primary">开启局域网同步</button><button id="syncStop" class="ghost" hidden>停止同步</button><button id="syncUpdate" class="quiet">刷新状态</button></div>
    <div class="syncMeter"><div class="row"><strong id="batchStage" role="status">等待同步</strong><span id="batchAmount"></span></div>
    <progress id="batchProgress" max="100" value="0" aria-labelledby="batchStage"></progress><small id="batchSummary"></small></div>
    <div id="syncPair" hidden class="syncPair"><p><b>PulsHealth → sync → ＋ → Your database</b></p><p class="detail">在 Database URL 填写电脑的连接地址，在 Token 填写连接口令，再点 Test Connection 和 Save &amp; Apply。</p>
    <div class="wrap"><button class="ghost" id="syncReveal" aria-expanded="false" aria-controls="syncAddressGroup">显示连接地址</button><button id="copyToken" class="ghost">复制连接口令</button></div>
    <div id="syncAddressGroup" hidden><label class="field" id="interfaceLabel" hidden>选择与手机同网的网卡<select id="syncInterface"></select></label>
    <div class="wrap"><input id="pairAddress" class="control" aria-label="电脑局域网连接地址" readonly><button id="copyAddress" class="ghost">复制地址</button></div>
    <p id="noAddress" class="detail" hidden>未检测到可用网卡。请在电脑网络设置中查看同一 Wi-Fi 的 IPv4 地址，按 http://电脑局域网IP:8520 填写。</p>
    <label class="field">连接口令<input readonly id="pairToken" spellcheck="false"></label></div>
    <p class="detail">在 Raw Samples 中选择睡眠、静息心率、HRV 等原始样本。首次同步时请保持手机解锁。</p></div>
    <p id="syncLast" class="detail"></p><p id="syncCounts" class="detail"></p><p id="syncCoverage" class="detail"></p><p id="syncError" class="detail" role="status"></p></section>`;
}

export function bindSync() {
  const root = $("#phoneSync");
  const get = (id) => $("#" + id, root);
  const put = (id, value) => {
    const el = get(id);
    if (el.textContent !== value) el.textContent = value;
  };
  let generation = 0,
    revision = null,
    detailsBusy = false,
    lastDetails = 0,
    token = "",
    port = 8520,
    known = [],
    running = false,
    controlling = false;
  function reveal(open) {
    get("syncAddressGroup").hidden = !open;
    get("syncReveal").setAttribute("aria-expanded", String(open));
    put("syncReveal", open ? "隐藏连接地址" : "显示连接地址");
    get("pairToken").value = open ? token : "";
    get("pairAddress").value =
      open && get("syncInterface").value
        ? `http://${get("syncInterface").value}:${port}`
        : "";
  }
  function connection(on) {
    running = on;
    get("syncStart").hidden = on;
    get("syncStop").hidden = !on;
    get("syncPair").hidden = !on;
    put("syncState", on ? "接收已开启" : "接收已关闭");
    if (!on) reveal(false);
  }
  function pairing(s) {
    token = s.token || "";
    port = s.port || 8520;
    const options = s.addresses || [],
      select = get("syncInterface");
    if (JSON.stringify(options) !== JSON.stringify(known)) {
      const prior = select.value;
      select.replaceChildren(
        ...options.map(
          (item) => new Option(item.interface + " · " + item.ip, item.ip),
        ),
      );
      if (options.some((o) => o.ip === prior)) select.value = prior;
      known = options;
    }
    get("interfaceLabel").hidden = options.length < 2;
    get("noAddress").hidden = !!options.length;
    get("copyAddress").hidden = get("pairAddress").hidden = !options.length;
    connection(s.running);
    if (!get("syncAddressGroup").hidden) reveal(true);
  }
  function meter(s) {
    connection(s.running);
    const total = s.total,
      knownTotal = total > 0,
      stage = s.stage,
      bar = get("batchProgress");
    const fraction = knownTotal
      ? Math.min(100, Math.floor((s.done * 100) / total))
      : null;
    put(
      "batchStage",
      s.running ? phaseNames[stage] || "等待手机" : "同步已停止",
    );
    put(
      "batchAmount",
      s.running && s.active && fraction !== null ? fraction + "%" : "",
    );
    const value = !s.running
      ? 0
      : !s.active
        ? ["replayed", "saved"].includes(stage)
          ? 100
          : 0
        : fraction;
    if (value === null) {
      if (bar.hasAttribute("value")) bar.removeAttribute("value");
    } else if (bar.getAttribute("value") !== String(value)) bar.value = value;
    put(
      "batchSummary",
      `本次已保存 ${s.completed} 批 · 新增 ${s.accepted} 条${s.replayed ? " · 重传 " + s.replayed + " 批" : ""}${s.failed ? " · 失败 " + s.failed + " 批" : ""}${s.active > 1 ? " · 正在处理 " + s.active + " 批" : ""}`,
    );
  }
  async function details(observedChange = revision) {
    const epoch = generation;
    if (detailsBusy) return;
    detailsBusy = true;
    lastDetails = Date.now();
    try {
      const s = await api("health-sync");
      if (!root.isConnected || epoch !== generation) return;
      pairing(s);
      revision = observedChange;
      put(
        "syncLast",
        s.last_sync
          ? "最后保存 · " + localTime.format(new Date(s.last_sync))
          : "尚未收到手机批次",
      );
      put(
        "syncCounts",
        Object.entries(names)
          .map(([k, n]) => n + " " + (s.counts[k] || 0) + " 条")
          .join(" · "),
      );
      put(
        "syncCoverage",
        s.coverage?.[0]
          ? "记录范围 · " +
              s.coverage[0].slice(0, 10) +
              " 至 " +
              s.coverage[1].slice(0, 10)
          : "",
      );
      put("syncError", "");
    } catch {
      if (root.isConnected)
        put("syncError", "状态暂时无法读取，可点刷新重试。");
    } finally {
      detailsBusy = false;
    }
  }
  async function poll() {
    if (!root.isConnected) return;
    let delay = running ? 1000 : 3000;
    try {
      if (!document.hidden && !controlling) {
        const epoch = generation;
        const s = await api("health-sync/progress");
        if (!root.isConnected) return;
        if (epoch === generation && !controlling) {
          const changed = running !== s.running;
          meter(s);
          if (
            !detailsBusy &&
            (changed ||
              (revision !== s.change &&
                Date.now() - lastDetails > (s.active ? 10000 : 3000)))
          ) {
            void details(s.change);
          }
          if (s.active) delay = 500;
        }
      }
    } catch {
      if (root.isConnected)
        put("syncError", "暂时无法读取同步进度，正在重试。");
    }
    if (root.isConnected) setTimeout(poll, delay);
  }
  async function toggle(action) {
    generation++;
    controlling = true;
    get("syncStart").disabled = get("syncStop").disabled = true;
    try {
      const s = await api("health-sync", { action });
      if (root.isConnected) {
        pairing(s);
        meter(await api("health-sync/progress"));
        void details();
      }
    } finally {
      controlling = false;
      get("syncStart").disabled = get("syncStop").disabled = false;
    }
  }
  async function copy(input, value) {
    if (!value) return;
    try {
      await navigator.clipboard.writeText(value);
      toast("已复制" + (input === "pairToken" ? "连接口令" : "连接地址"));
    } catch {
      reveal(true);
      get(input).select();
      toast("请复制选中的内容");
    }
  }
  get("syncReveal").onclick = () => reveal(get("syncAddressGroup").hidden);
  get("syncInterface").onchange = () => reveal(true);
  get("copyAddress").onclick = () =>
    copy("pairAddress", get("pairAddress").value);
  get("copyToken").onclick = () => copy("pairToken", token);
  get("syncStart").onclick = () => toggle("start");
  get("syncStop").onclick = () => toggle("stop");
  get("syncUpdate").onclick = () => details();
  void details();
  void poll();
}
