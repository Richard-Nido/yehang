import { $, state, esc, timeWheel } from "./shared.js";

const key = () => "yh-planning-clock:" + state.p;
export const clockValue = () => sessionStorage.getItem(key());

export function setClock(value, refresh) {
  if (value) sessionStorage.setItem(key(), value);
  else sessionStorage.removeItem(key());
  state.week = state.scheduleStart = "";
  return refresh();
}

export function clockPanel(data) {
  const mode = data.testClock
    ? "测试时间"
    : data.profile === "synthetic-demo"
      ? "示例时间"
      : "实时";
  return `<div class="clockPanel"><div><small>${mode} · 上海</small><strong><time datetime="${esc(data.now)}">${esc(data.now.slice(0, 16).replace("T", " "))}</time></strong></div>
    <div class="wrap"><button class="ghost" id="changeClock">调整规划时间</button>${data.testClock ? `<button class="quiet" id="resetClock">${data.profile === "synthetic-demo" ? "恢复示例时间" : "恢复实时"}</button>` : ""}</div></div>`;
}

export function bindClock(data, refresh) {
  $("#changeClock").onclick = () =>
    timeWheel("调整全局规划时间", data.now, (value) =>
      setClock(value, refresh),
    );
  if ($("#resetClock"))
    $("#resetClock").onclick = () => setClock(null, refresh);
}
