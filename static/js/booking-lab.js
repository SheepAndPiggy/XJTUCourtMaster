/* Read-only figures. All times are measured in ms relative to nominal opening. */
(() => {
  const byId = id => document.getElementById(id);
  const paper = byId("bookingLab");
  const pct = p => (100 * p).toFixed(1) + "%";
  const signed = n => n > 0 ? "+" + n : String(n).replace("-", "−");
  const svgText = (x, y, value, anchor = "middle", fill = "#536574") =>
    `<text x="${x}" y="${y}" fill="${fill}" text-anchor="${anchor}">${value}</text>`;

  function drawArrival() {
    const lead = Number(byId("launch").value);
    const arrival = 110 - lead;
    const x = ms => 268 + ms * 1.21;
    const tone = arrival < 0 ? "#b74722" : "#007a72";
    byId("launchValue").value = lead + " ms";
    const ticks = [-180, -120, -60, 0, 60, 120].map(ms =>
      `<path d="M${x(ms)} 40V181" stroke="#dae1e4" stroke-dasharray="3 4"/>` +
      svgText(x(ms), 204, signed(ms))).join("");
    byId("arrivalPlot").innerHTML = `
      <rect x="32" y="40" width="236" height="141" rx="4" fill="#f1f3f4"/>
      <rect x="268" y="40" width="165" height="141" rx="4" fill="#e1f4ed"/>
      ${ticks}
      <path d="M268 31V183" stroke="#154c55" stroke-width="1.5"/>
      ${svgText(268, 21, "开场  0", "middle", "#154c55")}
      <path d="M32 91H433 M32 154H433" stroke="#b6c5cb"/>
      <path d="M${x(-lead)} 91H${x(arrival)}" stroke="${tone}" stroke-width="5"/>
      <circle cx="${x(-lead)}" cy="91" r="5" stroke="${tone}" stroke-width="3" fill="white"/>
      <circle cx="${x(arrival)}" cy="91" r="7" fill="${tone}"/>
      ${svgText(x(-lead), 73, "发出", "middle", tone)}
      ${svgText(x(arrival), 73, "到达 " + signed(arrival), "middle", tone)}
      ${svgText(x(75), 135, "对手 +75", "middle", "#6545ae")}
      <path d="M${x(75)} 146l8 8-8 8-8-8Z" fill="#7450c3"/>`;
    byId("arrivalStory").textContent = arrival < 0
      ? `早到了 ${-arrival} 毫秒，还没开放。` : arrival === 75
      ? "两条请求同时抵达，要看服务器怎样判定平局。"
      : arrival < 75 ? `赶上了！比对手早到 ${75 - arrival} 毫秒。`
      : `对手先到，差了 ${arrival - 75} 毫秒。`;
  }

  function chance(d) {
    const a = Math.max(0, 40 - d);
    const b = Math.max(0, 180 - d);
    return (Math.exp(-a / 100) - Math.exp(-b / 100)) * 100 / 140;
  }

  function drawCurve() {
    const lead = Number(byId("lead").value);
    const x = n => 54 + n * 2.27;
    const y = p => 240 - 318 * p;
    const path = Array.from({length:181}, (_, i) => `${x(i)},${y(chance(i))}`).join(" ");
    const lines = [0, .2, .4, .6].map(p =>
      `<path d="M54 ${y(p)}H463" stroke="#d7dee1"/>` + svgText(43, y(p)+4, Math.round(100*p)+"%", "end")).join("");
    byId("analyticPlot").innerHTML = `
      <defs><linearGradient id="probFill" x1="0" y1="0" x2="0" y2="1">
        <stop stop-color="#1eac96" stop-opacity=".29"/><stop offset="1" stop-color="#1eac96" stop-opacity=".02"/>
      </linearGradient></defs>
      ${lines}
      ${[0, 40, 80, 120, 160, 180].map(d => svgText(x(d), 264, d)).join("")}
      <polygon points="54,240 ${path}" fill="url(#probFill)"/>
      <polyline points="${path}" fill="none" stroke="#00786f" stroke-width="3.5"/>
      <path d="M${x(40)} 50V240" stroke="#00786f" stroke-dasharray="4 5"/>
      ${svgText(x(40), 25, "峰值 53.8%", "middle", "#00675d")}
      <circle cx="${x(40)}" cy="${y(chance(40))}" r="5" fill="#00786f"/>
      <path d="M${x(lead)} 240V${y(chance(lead))}" stroke="#6b4bb5" stroke-width="2"/>
      <circle cx="${x(lead)}" cy="${y(chance(lead))}" r="7" fill="#7251c4" stroke="white" stroke-width="2"/>`;
    byId("leadValue").value = lead + " ms";
    byId("chosenP").textContent = pct(chance(lead));
  }

  byId("launch").oninput = drawArrival;
  byId("lead").oninput = drawCurve;
  byId("findPeak").onclick = () => { byId("lead").value = 40; drawCurve(); };
  drawArrival();
  drawCurve();

  // These invented times illustrate censoring. They are not school order data.
  const times = [.22, .32, .47, .73, .98, 1.36, 2.05, 3.2];
  byId("sampleMean").textContent = (times.reduce((a, b) => a + b, 0) / times.length).toFixed(2);
  function drawCensoring() {
    const limit = Number(byId("timeout").value);
    byId("timeoutValue").value = limit.toFixed(1) + " s";
    const seen = times.filter(time => time <= limit);
    const naive = seen.reduce((a, b) => a + b, 0) / seen.length;
    const fitted = times.reduce((sum, t) => sum + Math.min(t, limit), 0) / seen.length;
    byId("censorBars").innerHTML = times.map(t => {
      const elapsed = Math.min(t, limit);
      return `<div><div class="bar-base" style="--end:${t/3.5*100}%;--cut:${limit/3.5*100}%">
        <span class="${t>limit ? 'censored' : ''}" style="width:${elapsed/3.5*100}%"></span>
        </div><span>${t>limit ? '>' : ''}${elapsed.toFixed(2)}</span></div>`;
    }).join("");
    byId("censorResult").textContent = `收到 ${seen.length} 条。只算这些回复，平均等 ${naive.toFixed(2)} 秒。把超时也计入，模型估计为 ${fitted.toFixed(2)} 秒。`;
  }
  byId("timeout").oninput = drawCensoring;
  drawCensoring();

  function renderReport(data) {
    const n = data.n;
    const columns = data.leads.length;
    const grid = byId("mapCells");
    const switches = [...paper.querySelectorAll("[data-case]")];
    const gapName = value => value ? value + " ms" : "自动";
    const label = c => `提前 ${c.lead} ms，未开放后${c.gap ? "等 " + gapName(c.gap) : "自动等待"}`;
    const node = (tag, content) => {
      const el = document.createElement(tag);
      el.textContent = content;
      return el;
    };

    const traffic = [0, 100, 260, 450];
    const clock = byId("clockShift");
    const load = byId("campusLoad");
    const rules = paper.querySelectorAll("[data-judge]");
    let judge = 0;
    function drawCampus() {
      const shift = Number(clock.value);
      const background = traffic[Number(load.value)];
      const c = data.campus.find(row =>
        row.clock === shift && row.background === background && row.judge === judge);
      const clockText = shift === 0 ? "两边一致" : (shift < 0 ? "慢 " : "快 ") + Math.abs(shift) + " ms";
      const loadText = background + " 次 / 800 ms";
      byId("clockLabel").value = clockText;
      byId("loadLabel").value = loadText;
      clock.setAttribute("aria-valuetext",clockText);
      load.setAttribute("aria-valuetext",loadText);
      rules.forEach(btn => btn.setAttribute("aria-pressed",String(Number(btn.dataset.judge) === judge)));
      const gate = shift === 0 ? "08:40:00.000" : shift < 0
        ? "08:40:00." + (-shift) : "08:39:59." + (1000-shift);
      byId("gateNote").textContent = `预约机显示 ${gate} 时开场。模拟服务在${judge ? "排到队首" : "到达入口"}时判定。`;
      for (const [name, ms] of [["access", c.access], ["server", c.queue]]) {
        byId(name+"Bar").style.width = Math.min(100,ms/30) + "%";
        byId(name+"Time").textContent = ms.toFixed(1) + " ms";
      }
      const table = byId("campusRows");
      table.replaceChildren();
      for (const [text, prefix] of [["前版", "previous_"], ["新版", ""]]) {
        const tr = node("tr","");
        [text, pct(c[prefix+"wins"]/n), c[prefix+"unknown"], (c[prefix+"calls"]/n).toFixed(2)]
          .forEach(v => tr.append(node("td",v)));
        table.append(tr);
      }
      const delta = c.wins - c.previous_wins;
      const diff = delta ? `新版${delta > 0 ? "多" : "少"}拿到 ${Math.abs(delta)} 场` : "两版拿到的场次一样多";
      byId("campusNote").textContent = `${diff}。新版有 ${c.reached} 局在开场后抵达判定点，首次有效抵达的延迟中位数为 ${c.valid} ms。`;
    }
    rules.forEach(btn => { btn.onclick = () => { judge = Number(btn.dataset.judge); drawCampus(); }; });
    clock.oninput = load.oninput = drawCampus;
    drawCampus();
    byId("campusFigure").hidden = false;

    function drawMap(key) {
      const cells = data.cases[key];
      const base = cells.find(c => c.lead === 20 && c.gap === 0);
      const best = cells.slice()
        .sort((a, b) => b.wins - a.wins || a.calls - b.calls)[0];
      switches.forEach(btn => btn.setAttribute("aria-pressed", String(btn.dataset.case === key)));
      grid.replaceChildren();
      const buttons = [];
      let active;
      function select(i, focus = false) {
        active = i;
        const c = cells[i];
        buttons.forEach((btn, j) => {
          btn.tabIndex = j === i ? 0 : -1;
          btn.setAttribute("aria-pressed", String(j === i));
        });
        if (focus) buttons[i].focus({preventScroll: true});
        byId("selectionName").textContent = c === best ? "★ 选参集最优" : "所选组合";
        byId("sampleRate").textContent = pct(c.wins/n);
        byId("choice").textContent = label(c) + `。平均每局尝试 ${(c.calls/n).toFixed(2)} 次，${n} 局中拿到 ${c.wins} 场。`;
        byId("bestCell").disabled = c === best;
      }
      cells.forEach((c, i) => {
        if (i % columns === 0) grid.append(node("span", c.gap || "自动"));
        const button = node("button", c === best ? "★" : Math.round(100*c.wins/n));
        button.type = "button";
        button.style.setProperty("--heat", Math.min(100, (c.wins/n)*100/.75) + "%");
        button.classList.toggle("light", c.wins/n > .36);
        button.title = label(c) + "，获场率 " + pct(c.wins/n) + (c === best ? "，获场率最高" : "");
        button.setAttribute("aria-label", button.title);
        button.onclick = () => select(i);
        buttons.push(button);
        grid.append(button);
      });
      grid.append(node("span", ""));
      data.leads.forEach(v => grid.append(node("span", v)));
      grid.onkeydown = e => {
        const step = {ArrowLeft:-1, ArrowRight:1, ArrowUp:-columns, ArrowDown:columns}[e.key];
        if (!step) return;
        e.preventDefault();
        const next = active + step;
        if (next >= 0 && next < cells.length) select(next, true);
      };
      byId("bestCell").onclick = () => select(cells.indexOf(best), true);
      select(cells.indexOf(best));

      const diff = (best.gain - best.loss)/n;
      const half = 1.96 * Math.sqrt((best.gain + best.loss - n*diff*diff)/(n*(n-1)));
      const pp = x => (x*100).toFixed(1);
      const hold = byId("holdout");
      hold.replaceChildren(node("strong", "换一批独立样本再检验"), node("p",
        `选定${label(best)}。留出的 ${n} 局中，获场率从基线的 ${pct(base.held/n)} 变成 ${pct(best.held/n)}。平均尝试 ${(best.cost/n).toFixed(2)} 次，${best.uncertain} 局没有确认结果。`),
        node("b", `差值 ${diff > 0 ? "+" : ""}${pp(diff)} 个百分点 · 约 95% 区间 [${pp(diff-half)}, ${pp(diff+half)}]`));
      byId("interpretation").textContent = {
        steady:"准点开场这一组，40 毫秒又出现了。它和简化模型共用相同的最短上行时间，所以两者给出相同答案，并不算独立验证。",
        variable:"开场时刻一旦浮动，偶尔早到就有了另一层意义。要是学校已提前开放，这片场可能还空着。要是还没开，等第一条回执回来再试，机会也许就过去了。",
        congested:"拥堵时，最难判断的是没收到回复的那批请求。模拟器知道库存最后归谁，真实用户只能再查订单。这里的获场率和当场能确认的比例会差得很远。"
      }[key];
    }
    switches.forEach(btn => { btn.onclick = () => drawMap(btn.dataset.case); });
    drawMap("steady");
    byId("surfaceBody").hidden = false;
    byId("reportState").hidden = true;

    // Choose one policy across scenarios using ONLY selection-set outcomes.
    const cases = switches.map(btn => data.cases[btn.dataset.case]);
    const worst = group => Math.min(...group.map(c => c.wins));
    const cost = group => group.reduce((sum, c) => sum + c.calls, 0);
    const robust = cases[0].map((_, i) => cases.map(cells => cells[i]))
      .sort((a,b) => worst(b) - worst(a) || cost(a) - cost(b))[0];
    const baseline = cases.map(cells => cells.find(c => c.lead === 20 && c.gap === 0));
    byId("robustChoice").textContent = `先找出每个组合表现最差的场景，再选其中获场率最高的组合。并列时优先选总请求少的。这次选中${label(robust[0])}，选参集最低获场率为 ${pct(worst(robust)/n)}。`;
    robust.forEach((trial, i) => {
      const group = node("div", "");
      group.append(node("b", switches[i].textContent));
      for (const c of [baseline[i], trial]) {
        const line = node("div", "");
        const bar = node("span", "");
        bar.style.width = pct(c.held/n);
        line.append(bar, node("small", pct(c.held/n)));
        group.append(line);
      }
      byId("robustBars").append(group);
    });
    const floor = group => pct(Math.min(...group.map(c => c.held))/n);
    byId("robustLimit").textContent = `留出样本里，最低获场率从 ${floor(baseline)} 到了 ${floor(robust)}。准点开场时，基线拿到 ${baseline[0].held} 场，跨场景方案拿到 ${robust[0].held} 场。这个比较只覆盖三种假设，不能直接推算真实开场的最优提前量。`;
    byId("robust").hidden = false;

    let maxError = 0;
    for (const row of data.check.checks) {
      const tr = document.createElement("tr");
      const estimate = row.wins/data.check.n;
      const error = 100*(estimate-row.exact);
      maxError = Math.max(maxError, Math.abs(error));
      const value = p => (100*p).toFixed(2)+"%";
      [row.lead+" ms", value(row.exact), value(estimate), error.toFixed(3)].forEach(v => tr.append(node("td", v)));
      byId("checkRows").append(tr);
    }
    byId("checkResult").textContent = `六个提前量中，最大绝对误差为 ${maxError.toFixed(3)} 个百分点，${maxError <= .5 ? "低于" : "超过"}本页设定的 0.5 个百分点容差。这项检查只覆盖单次请求的概率计算。`;
  }
  fetch(paper.dataset.source).then(response => {
    if (!response.ok) throw new Error("Missing simulation data");
    return response.json();
  }).then(renderReport).catch(() => {
    byId("reportState").hidden = false;
    byId("reportState").textContent = "模拟数据暂时未能加载，请刷新后重试。";
    paper.querySelectorAll("[data-case]").forEach(btn => { btn.disabled = true; });
  });
})();
