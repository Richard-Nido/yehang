import { bindClock, clockPanel, setClock } from "./clock.js";
import { coachingPanel } from "./coaching.js";
import { visibleMetrics } from "./preferences.js";
import { plot } from "./charts.js";
import { $, $$, state, icon, esc, fmt, api, toast, switchProfile } from "./shared.js";
const metrics = {
  recovery: ["身体恢复度", "分", "spark", "#1e6b5a", "#d6f3e4"],
  stress: ["日级生理压力", "分", "hrv", "#7951a1", "#efe2ff"],
  sleep: ["睡眠", "分钟", "sleep", "#775f9d", "#efe8f7"],
  resting_hr: ["静息心率", "bpm", "heart", "#a34560", "#fae8eb"],
  hrv_sdnn: ["心率变异性", "ms", "hrv", "#247e73", "#e2f3ed"],
  heart_rate: ["心率", "bpm", "pulse", "#bd6244", "#ffede3"],
  steps: ["步数", "步", "steps", "#39754b", "#e4f0df"],
  active_energy: ["活动能量", "kcal", "energy", "#996e28", "#f8eed3"],
};
const scoreHints = {
  recovery: "0–100 · 50 为基线，越高越充分",
  stress: "0–100 · 50 为基线，越高越承压",
};
const scoreReqs = {
  recovery: "需 ≥14 天有效记录与夜间 HRV",
  stress: "需 ≥14 天有效记录与 ≥2 条 HRV",
};
let active = "sleep";
export function clearExplanation() {}
const score = (m) => m === "stress" || m === "recovery";
const bars = (m) => ["sleep", "steps", "active_energy"].includes(m);
function sleepText(v) {
  const n = Math.round(v);
  return `${Math.floor(n / 60)}小时${n % 60}分`;
}
function fmtMetricValue(m, v) {
  if (m === "sleep") return sleepText(v);
  return Math.round(v).toLocaleString("zh-CN") + " " + metrics[m][1];
}
function num(m, v) {
  if (v == null) return "—";
  if (m === "sleep") {
    let n = Math.round(v);
    return `${Math.floor(n / 60)}<small>小时</small> ${n % 60}<small>分</small>`;
  }
  return (
    Math.round(v).toLocaleString("zh-CN") + `<small>${metrics[m][1]}</small>`
  );
}
export function home(refresh) {
  const d = state.data,
    r = d.recommendation;
  $("#action").innerHTML =
    `<label><span class="offscreen">全局规划日期</span><input class="control" type="date" value="${d.now.slice(0,10)}" id="obsDay"></label>`;
  $("#obsDay").onchange = (e) => {
    if (e.target.value) setClock(e.target.value + "T" + d.now.slice(11,16) + "+08:00", refresh);
  };
  if (!visibleMetrics().includes(active)) active = visibleMetrics()[0];
  const any = Object.values(d.series).some((row) => row.some((v) => v != null));
  const emptyOnboarding = !any && !d.blocks.length;
  const heroHtml = emptyOnboarding
    ? `<section class="hero"><small class="inline">${icon("spark")} 开始使用夜航</small><h2>先导入健康数据或记录排班</h2><p>导入睡眠、心率或录入未来七天班次后，才会评估身体恢复状态并避开工作通勤安排短休。</p><div class="wrap"><a class="ghost inline heroCta" id="heroGo" href="#data">导入健康数据 ${icon("arrow")}</a><a href="#schedule" class="herolink">记录我的排班 ↗</a><button type="button" id="firstDemo" class="herolink">体验示例</button></div></section>`
    : `<section class="hero"><small class="inline">${icon("rest")} 建议休息时段</small><h2>${r ? r.start.slice(11, 16) + " – " + r.end.slice(11, 16) : "七日内暂无空档"}</h2><p>${r ? fmt(r.start).slice(0, 5) + " · 短休 " + r.minutes + " 分钟" : "可在七日安排中调整日程"}</p><div class="wrap"><button class="ghost inline" id="heroGo">${r ? "调整休息计划" : "查看七日安排"} ${icon("arrow")}</button>${!any ? '<a href="#data" class="herolink">导入我的数据 ↗</a><button type="button" id="firstDemo" class="herolink">体验示例</button>' : ""}</div></section>`;
  $("#screen").innerHTML =
    `${clockPanel(d)}${heroHtml}
 <section class="section"><div class="panelhead"><h2>生理指标</h2><small>${d.day.slice(5).replace("-", "/")} · 点选查看走势</small></div><div class="grid">${Object.entries(
   metrics,
 )
   .filter(([m]) => visibleMetrics().includes(m))
   .map(([m, [label, , i, c]]) => {
     const vals = d.series[m];
     const missingToday = score(m) && vals.at(-1) == null && any;
     const allMissing = vals.every((v) => v == null);
     return `<button class="card ${score(m) ? "computed" : ""} ${m === active ? "sel" : ""}" aria-pressed="${m === active}" data-m="${m}"><span class="cardtop"><span class="bubble">${icon(i)}</span>${label}</span>${score(m) ? `<small class="calculated">${scoreHints[m]}</small>` : ""}<div class="cardnum">${num(m, vals.at(-1))}</div>${missingToday && !allMissing ? `<small class="scoreReq">今日缺测 · ${scoreReqs[m]}</small>` : ""}${plot(vals, c, false, bars(m), score(m), 6, { emptyText: missingToday && allMissing ? scoreReqs[m] : undefined })}</button>`;
   })
   .join("")}</div></section>
 <div class="duo"><section class="panel"><div class="panelhead"><h3 id="trendTitle"></h3><small id="trendRange">近 7 日</small></div><div id="trend"></div><div class="chartDays">${d.days.map((x, i) => `<button data-point="${i}" aria-label="查看 ${x}">${x.slice(5).replace("-", "/")}</button>`).join("")}</div><p id="pointValue" class="detail"></p></section><section class="panel"><div class="panelhead"><h3 class="inline">${icon("spark")} 身体解读</h3></div><div id="insight" aria-live="polite">${any ? "正在读取解读…" : `<p class="onboardingNote">导入 Apple 健康导出文件或夜航 JSON 后，即可在这里查看睡眠、静息心率、HRV 与日级恢复状态解读。</p><div class="wrap onboardingActions"><a class="primary inline" href="#data">导入健康数据 →</a><button type="button" class="ghost inline" id="insightDemo">体验示例</button></div>`}</div></section></div>
 `;
  bindClock(d, refresh);
  if ($("#firstDemo"))
    $("#firstDemo").onclick = () => switchProfile("synthetic-demo", refresh);
  if ($("#insightDemo"))
    $("#insightDemo").onclick = () => switchProfile("synthetic-demo", refresh);
  if (!emptyOnboarding)
    $("#heroGo").onclick = () => (location.hash = r ? "rest" : "schedule");
  let point = 6;
  function draw() {
    const [name, unit, , color] = metrics[active];
    $("#trendTitle").textContent =
      active === "sleep"
        ? name + " · 时长"
        : score(active)
          ? name + " · 0–100"
          : name + " · " + unit;
    const valid = d.series[active].filter((v) => v != null);
    $("#trendRange").textContent =
      "近 7 日" +
      (valid.length
        ? " · " +
          fmtMetricValue(active, Math.min(...valid)) +
          "–" +
          fmtMetricValue(active, Math.max(...valid))
        : "");
    $("#trend").dataset.m = active;
    $("#trend").innerHTML = plot(
      d.series[active],
      color,
      true,
      bars(active),
      score(active),
      point,
      {
        emptyText: score(active) && any ? scoreReqs[active] : undefined,
        formatValue: active === "sleep" ? sleepText : undefined,
        formatAxis:
          active === "sleep"
            ? (v) => (v === 0 ? "0" : Number((v / 60).toFixed(1)) + "h")
            : undefined,
      },
    );
    $("#pointValue").textContent =
      d.days[point] +
      " · " +
      name +
      " " +
      (d.series[active][point] == null
        ? "暂无记录"
        : fmtMetricValue(active, d.series[active][point]));
    $$("[data-point]").forEach((el) => {
      el.setAttribute("aria-pressed", String(+el.dataset.point === point));
      el.onclick = () => {
        point = +el.dataset.point;
        draw();
      };
    });
  }
  $$("[data-m]").forEach(
    (el) =>
      (el.onclick = () => {
        active = el.dataset.m;
        $$("[data-m]").forEach((x) => {
          x.classList.toggle("sel", x === el);
          x.setAttribute("aria-pressed", x === el);
        });
        draw();
      }),
  );
  draw();
  if (any) coachingPanel($("#insight"), d, refresh);
}
