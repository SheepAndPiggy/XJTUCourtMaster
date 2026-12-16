(() => {
  const id = name => document.getElementById(name);
  const root = id("bookingLab");
  const form = id("labForm");
  const presets = {
    normal: {},
    busy: {rivals: 18, queue_ms: 90, spread_ms: 45},
    slow: {transit_ms: 240, jitter_ms: 180, loss_pct: 20, slow_pct: 55, visible_ms: 45000},
    late: {skew_ms: 200, jitter_ms: 30}
  };
  const labels = {send:"发起请求", won:"获场", occupied:"已占用", early:"尚未开放", duplicate:"已有订单",
    unknown:"回执不明", connect:"连接失败", verified:"核单确认"};
  const verdicts = {confirmed:"直接确认", reconciled:"核单找回", miss:"未获场", uncertain:"回执待核实"};
  const node = (tag, text) => {
    const el = document.createElement(tag);
    el.textContent = text;
    return el;
  };
  function drawSummary(result, c) {
    id("labSummary").hidden = false;
    id("labSample").textContent = c.runs + " 局 · 种子 " + c.seed;
    const bars = id("labBars"), rows = id("labRows");
    bars.replaceChildren();
    rows.replaceChildren();
    for (const [key, label] of [["trial","实验策略"],["live","当前基线"],["legacy","旧版近似"]]) {
      const s = result[key];
      const bar = node("div", "");
      bar.className = "lab-bar";
      const meter = document.createElement("progress");
      meter.max = 100;
      meter.value = s.score;
      meter.setAttribute("aria-label", label + "得分");
      bar.append(node("span", label), meter, node("b", s.score.toFixed(1)));
      bars.append(bar);
      const row = node("tr", "");
      for (const value of [label, (100*s.wins/c.runs).toFixed(1)+"%", s.reached,
                           s.first_valid_ms ?? "—", s.direct, s.recovered,
                           s.uncertain, s.worst+"%", s.requests]) row.append(node("td",value));
      rows.append(row);
    }
  }
  function drawRace(r, http, seed) {
    id("labRound").textContent = (http ? "HTTP 实跑" : "首局回放") + " · " + seed;
    id("labVerdict").textContent = (r.won ? "服务端已分配" : "服务端未分配") +
      " · " + verdicts[r.status] + " · 本方 " + r.attempts + " 次请求 · 实际开放 " + r.open_ms + " ms";
    const list = id("labTimeline");
    list.replaceChildren();
    for (const item of r.trace) {
      const line = node("div", "");
      line.className = "lab-event" + (item.actor === 0 ? " mine" : "");
      const actor = item.actor ? "对手 " + item.actor : item.lane ? "本方 " + item.lane + " 路" : "本方";
      const label = item.event.startsWith("reply_") ? "回执 · " + labels[item.event.slice(6)] : labels[item.event];
      line.append(node("time", item.at+" ms"), node("span", actor+" · "+item.court+" 号场"), node("b",label));
      list.append(line);
    }
    if (!r.trace.length) list.append(node("p","准备完成时已超过提交窗口。"));
  }
  const status = id("labStatus");
  function changed() {
    status.textContent = "参数已变化，请重新运行实验。";
    id("labSummary").hidden = true;
    id("labTimeline").replaceChildren();
    id("labRound").textContent = id("labVerdict").textContent = "";
  }
  form.onreset = changed;
  form.oninput = event => {
    if (event.target.name) id("labPreset").value = "custom";
    changed();
  };
  id("labPreset").onchange = event => {
    const preset = presets[event.target.value];
    if (!preset) return;
    for (const input of form.querySelectorAll("details:last-of-type input")) {
      input.value = preset[input.name] ?? input.defaultValue;
    }
  };
  async function run(mode) {
    if (!form.reportValidity() || form.inert) return;
    const config = Object.fromEntries([...new FormData(form)].map(([k,v]) => [k, Number(v)]));
    form.inert = true;
    status.classList.remove("error");
    status.textContent = "正在运行隔离实验…";
    try {
      const response = await fetch(root.dataset[mode], {method:"POST",
        headers:{"Content-Type":"application/json"}, body:JSON.stringify(config)});
      const data = await response.json();
      if (!data.ok) throw new Error(data.message);
      const http = mode === "race";
      if (!http) drawSummary(data.result, config);
      drawRace(http ? data.result : data.result.example, http, config.seed);
      status.textContent = (http ? "单局 HTTP 竞赛完成" : "同种子对比完成") + " · " +
        config.rivals + " 个对手 · " + config.courts + " 片场地 · 提前 " + config.lead_ms + " ms";
      if (window.innerWidth < 850) status.scrollIntoView({block:"center"});
    } catch (error) {
      status.classList.add("error");
      status.textContent = error instanceof SyntaxError ? "请重新登录后再试。" : error.message;
    } finally {
      form.inert = false;
    }
  }
  form.onsubmit = e => { e.preventDefault(); run("compare"); };
  id("labRace").onclick = () => run("race");
})();
