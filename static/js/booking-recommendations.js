/* Aggregate historical hints only. Does not change booking selections or requests. */
(function () {
  "use strict";

  const source = document.getElementById("slotRecommendationsData");
  let data = {};
  try {
    data = source ? JSON.parse(source.textContent) : {};
  } catch (_) {
    data = {};
  }
  const available = data.available === true;
  const lookback = Number(data.lookback_days) || 90;
  const slots = data.slots && typeof data.slots === "object" ? data.slots : {};
  const normalizeTime = (value) => {
    const text = String(value || "").trim().replace(/：/g, ":");
    const match = text.match(/^(\d{1,2}):(\d{2})\s*(?:-|–|—|~|～|至)\s*(\d{1,2}):(\d{2})$/);
    if (!match) return "";
    const [h1, m1, h2, m2] = match.slice(1).map(Number);
    if (h1 >= 24 || m1 >= 60 || h2 > 24 || m2 >= 60 ||
        (h2 === 24 && m2 !== 0) || h1 * 60 + m1 >= h2 * 60 + m2) return "";
    return `${String(h1).padStart(2, "0")}:${String(m1).padStart(2, "0")}-${String(h2).padStart(2, "0")}:${String(m2).padStart(2, "0")}`;
  };
  const normalizedSlots = new Map(Object.entries(slots).map(([key, value]) => [normalizeTime(key), value]));
  const count = (value) => Number.isFinite(Number(value)) ? Math.max(0, Math.floor(Number(value))) : 0;

  function getStats(time) {
    if (!available) return null;
    const stats = normalizedSlots.get(normalizeTime(time));
    return stats && typeof stats === "object" ? stats : null;
  }

  function describe(stats) {
    const success = count(stats.success_count);
    const samples = count(stats.sample_count);
    const orders = count(stats.order_count);
    const rate = Number(stats.success_rate);
    const percent = stats.success_rate !== null && stats.success_rate !== undefined && Number.isFinite(rate)
      ? `（${Math.round(Math.min(1, Math.max(0, rate)) * 100)}%）` : "";
    return samples > 0
      ? `历史成功 ${success} / ${samples}${percent} · 确认订单 ${orders}`
      : `暂无已确认任务样本 · 确认订单 ${orders}`;
  }

  function element(tag, className, text) {
    const node = document.createElement(tag);
    node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function renderModal(container, times) {
    if (!container) return;
    container.replaceChildren();
    const uniqueTimes = Array.from(new Set(times.map(normalizeTime).filter(Boolean)));
    if (!available || !uniqueTimes.length) {
      container.hidden = true;
      return;
    }
    container.hidden = false;
    const heading = element("div", "slot-insight-heading");
    heading.append(element("span", "slot-insight-spark", "✦"),
      element("strong", "", "看一眼历史，再确认选择"),
      element("span", "slot-insight-window", `全站近 ${lookback} 天`));
    container.append(heading);
    const list = element("div", "slot-insight-list");
    uniqueTimes.forEach((time) => {
      const stats = getStats(time);
      const row = element("div", "slot-insight-row");
      row.append(element("span", "slot-insight-time", time));
      row.append(element("span", "slot-insight-values", stats ? describe(stats) : "该时段暂无历史样本"));
      if (stats && stats.recommended === true) {
        row.append(element("span", "slot-insight-badge", "推荐"));
      }
      list.append(row);
    });
    container.append(list, element("p", "slot-insight-footnote",
      "按场馆与时段汇总，不区分具体场地；待确认结果不计入成功率。历史表现仅供参考，不改变你的选择。"));
  }

  window.BookingRecommendations = Object.freeze({ renderModal });
  if (!available) return;

  const tooltip = element("div", "slot-history-tooltip");
  tooltip.setAttribute("role", "tooltip");
  tooltip.hidden = true;
  document.body.append(tooltip);
  let active = null;

  function hide() {
    tooltip.hidden = true;
    active = null;
  }

  function show(target) {
    const time = target.dataset.recommendationTime;
    const stats = getStats(time);
    if (!stats) return;
    active = target;
    tooltip.replaceChildren();
    const heading = element("div", "slot-tooltip-heading");
    heading.append(element("strong", "", stats.recommended === true ? "✦ 推荐时段" : "历史预约情况"),
      element("span", "", time));
    tooltip.append(heading,
      element("div", "slot-tooltip-values", describe(stats)),
      element("p", "slot-tooltip-note", stats.recommended === true
        ? `全站近 ${lookback} 天，成功率在本场馆内相对较高，且已有足够订单样本。`
        : `全站近 ${lookback} 天的已确认结果；样本较少时暂不标记推荐。`),
      element("p", "slot-tooltip-disclaimer", "按时段统计，不是该场地的成功预测。"));
    tooltip.hidden = false;
    const bounds = target.getBoundingClientRect();
    const width = Math.min(320, window.innerWidth - 24);
    tooltip.style.width = `${width}px`;
    const left = Math.min(window.innerWidth - width - 12, Math.max(12, bounds.left + bounds.width / 2 - width / 2));
    tooltip.style.left = `${left}px`;
    const height = tooltip.getBoundingClientRect().height;
    const below = bounds.bottom + 10;
    tooltip.style.top = `${below + height <= window.innerHeight - 12 ? below : Math.max(12, bounds.top - height - 10)}px`;
  }

  document.querySelectorAll("[data-recommendation-time]").forEach((target) => {
    target.addEventListener("pointerenter", (event) => {
      if (event.pointerType !== "touch") show(target);
    });
    target.addEventListener("pointerleave", () => {
      if (document.activeElement !== target) hide();
    });
    target.addEventListener("focus", () => show(target));
    target.addEventListener("blur", hide);
    // This separate info control is touch-friendly; booking buttons keep their original click action.
    if (target.classList.contains("slot-history-summary")) {
      target.addEventListener("click", () => show(target));
    }
  });
  document.addEventListener("keydown", (event) => { if (event.key === "Escape") hide(); });
  document.addEventListener("pointerdown", (event) => {
    if (active && !active.contains(event.target)) hide();
  });
  window.addEventListener("scroll", hide, true);
  window.addEventListener("resize", hide);
})();
