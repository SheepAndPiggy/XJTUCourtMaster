/* Daily Challenge 结果页 + 排行榜 */
(function () {
  "use strict";

  var body = document.body;

  // 从 <script type="application/json"> 块读取（LaTeX 反斜杠不被双重转义）
  function readJsonBlock(id) {
    var el = document.getElementById(id);
    if (!el) return null;
    try { return JSON.parse(el.textContent); } catch (e) { return null; }
  }
  var attempt = readJsonBlock("dc-result-attempt-json") || {};
  var questions = readJsonBlock("dc-result-questions-json") || [];
  var csrfToken = body.dataset.csrfToken || "";
  var dateStr = body.dataset.dateStr || "";

  var grading = attempt.grading || {};
  var perQ = grading.per_question || [];
  var totalScore = attempt.total_score != null ? parseInt(attempt.total_score, 10) : 0;
  var duration = attempt.duration_seconds != null ? parseInt(attempt.duration_seconds, 10) : 0;

  var stageScoring = document.getElementById("dcStageScoring");
  var stageScore = document.getElementById("dcStageScore");
  var stageRanking = document.getElementById("dcStageRanking");
  var reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // 题干/答案里的反引号代码转 <code>/<pre><code>，安全转义 + 保留 LaTeX
  function renderInlineMarkdown(raw) {
    var text = esc(raw == null ? "" : raw);
    text = text.replace(/```([\s\S]*?)```/g, function (_, code) {
      return "<pre><code>" + code.replace(/\n$/, "") + "</code></pre>";
    });
    text = text.replace(/`([^`\n]+)`/g, function (_, code) {
      return "<code>" + code + "</code>";
    });
    // 保留换行结构（AI 出题常用多段证明），HTML 会折叠空白导致长题变一团。
    text = text.replace(/\r\n/g, "\n")
      .replace(/\n{3,}/g, "\n\n")
      .replace(/\n\n/g, "<br><br>")
      .replace(/\n/g, "<br>");
    return text;
  }

  var mathWaiters = [];
  function whenMathReady(cb) {
    if (window.renderMathInElement) { cb(); return; }
    mathWaiters.push(cb);
    if (!window.__dcResultMathLoading) {
      window.__dcResultMathLoading = true;
      var tries = 0;
      var timer = setInterval(function () {
        tries++;
        if (window.renderMathInElement) {
          clearInterval(timer);
          var ws = mathWaiters.splice(0, mathWaiters.length);
          ws.forEach(function (w) { try { w(); } catch (e) {} });
        } else if (tries > 40) {
          clearInterval(timer);
          var ws2 = mathWaiters.splice(0, mathWaiters.length);
          ws2.forEach(function (w) { try { w(); } catch (e) {} });
        }
      }, 100);
    }
  }
  function renderMath(container) {
    whenMathReady(function () {
      if (!window.renderMathInElement) return;
      try {
        renderMathInElement(container, {
          delimiters: [
            { left: "$$", right: "$$", display: true },
            { left: "\\[", right: "\\]", display: true },
            { left: "$", right: "$", display: false },
            { left: "\\(", right: "\\)", display: false }
          ],
          throwOnError: false
        });
      } catch (e) { /* ignore */ }
    });
  }
  function highlightCode(container) {
    if (window.hljs) {
      container.querySelectorAll("pre code").forEach(function (el) {
        try { hljs.highlightElement(el); } catch (e) { /* ignore */ }
      });
    }
  }

  function formatDuration(sec) {
    sec = sec || 0;
    var m = Math.floor(sec / 60), s = sec % 60;
    if (m > 0) return m + "m " + s + "s";
    return s + "s";
  }

  function catLabel(cat) {
    return { math: "Math", programming: "Programming", algorithm: "Algorithm" }[cat] || cat;
  }
  function catClass(cat) {
    return { math: "cat-math", programming: "cat-programming", algorithm: "cat-algorithm" }[cat] || "";
  }

  /* ============ 阶段 1：评分动画（简洁、不重播冗长） ============ */
  function runScoring(cb) {
    if (reduceMotion) { cb(); return; }
    var steps = document.querySelectorAll(".dc-scoring-step");
    var stepIdx = 0;
    steps.forEach(function (s, i) { s.classList.toggle("active", i === 0); });
    var timer = setInterval(function () {
      stepIdx++;
      if (stepIdx >= steps.length) {
        clearInterval(timer);
        setTimeout(cb, 300);
        return;
      }
      steps[stepIdx - 1].classList.remove("active");
      steps[stepIdx - 1].classList.add("done");
      steps[stepIdx].classList.add("active");
    }, 480);
  }

  /* ============ 阶段 2：分数 count-up ============ */
  function countUp(el, target, durationMs, done) {
    if (reduceMotion) { el.textContent = target; if (done) done(); return; }
    var start = 0;
    var startTime = null;
    function tick(ts) {
      if (!startTime) startTime = ts;
      var p = Math.min((ts - startTime) / durationMs, 1);
      var eased = 1 - Math.pow(1 - p, 3);
      el.textContent = Math.round(start + (target - start) * eased);
      if (p < 1) { requestAnimationFrame(tick); } else if (done) { done(); }
    }
    requestAnimationFrame(tick);
  }

  function renderScoreStage() {
    document.getElementById("dcScoreValue").dataset.target = totalScore;
    document.getElementById("dcScoreDuration").textContent = "Time " + formatDuration(duration);

    // 每题结果卡
    var container = document.getElementById("dcScorePerQ");
    container.innerHTML = "";
    (perQ || []).forEach(function (pq, i) {
      var g = pq.grading || {};
      var score = parseInt(g.score || 0, 10);
      var max = parseInt(g.max_score || 25, 10);
      var card = document.createElement("div");
      card.className = "dc-pq-card";
      card.dataset.idx = i;
      card.innerHTML =
        '<div class="dc-pq-top">' +
        '<span class="dc-pq-cat">Q' + (i + 1) + ' · ' + esc(catLabel(pq.category)) + '</span>' +
        '<span class="dc-pq-score">' + score + '<small> /' + max + '</small></span>' +
        '</div>' +
        '<div class="dc-pq-domain">' + esc(pq.domain || "") + '</div>';
      card.addEventListener("click", function () { openDrawer(i); });
      container.appendChild(card);
    });

    // 排名
    fetch("/api/daily-challenge/leaderboard", { headers: { "X-Requested-With": "XMLHttpRequest" } })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d.ok && d.current_user_rank) {
          document.getElementById("dcScoreRank").textContent = "Rank #" + d.current_user_rank;
        } else {
          document.getElementById("dcScoreRank").textContent = "Rank –";
        }
      })
      .catch(function () { document.getElementById("dcScoreRank").textContent = "Rank –"; });
  }

  /* ============ 阶段 3：排行榜 ============ */
  function buildRanking(rows) {
    var list = document.getElementById("dcRankingList");
    list.innerHTML = "";
    var maxRows = rows.length ? Math.min(rows.length, 10) : 0;
    var myRank = null;
    var rowsData = rows;

    for (var i = 0; i < rowsData.length; i++) {
      var r = rowsData[i];
      var rank = i + 1;
      var isMe = r.user_key === (body.dataset.currentUser || "");
      var avatar = (r.user_key || "?").slice(0, 2).toUpperCase();
      var row = document.createElement("div");
      row.className = "dc-rank-row" +
        (rank <= 3 ? " dc-rank-top3" : "") +
        (isMe ? " dc-rank-me" : "");
      var posClass = rank === 1 ? "top1" : rank === 2 ? "top2" : rank === 3 ? "top3" : "";
      var medal = rank === 1 ? "🥇" : rank === 2 ? "🥈" : rank === 3 ? "🥉" : "";
      row.innerHTML =
        '<div class="dc-rank-pos ' + posClass + '">' + medal + ' ' + rank + '</div>' +
        '<div class="dc-rank-avatar">' + esc(avatar) + '</div>' +
        '<div class="dc-rank-name">' + esc(r.user_key) + (isMe ? '<span class="dc-rank-me-tag">你</span>' : '') + '</div>' +
        '<div class="dc-rank-score" data-score="' + r.total_score + '">0</div>' +
        '<div class="dc-rank-time">' + formatDuration(r.duration_seconds) + '</div>';
      list.appendChild(row);
      if (isMe) myRank = rank;
    }

    if (!rowsData.length) {
      list.innerHTML = '<div class="dc-rank-empty" style="color:var(--dc-text-dim);padding:30px;text-align:center;">还没有人完成今日挑战，快来当第一！</div>';
    }

    return { rows: rowsData, myRank: myRank };
  }

  function animateRanking(data) {
    var rows = data.rows;
    var list = document.getElementById("dcRankingList");
    var rowEls = list.querySelectorAll(".dc-rank-row");
    var i = 0;
    var scoreEls = [];
    rowEls.forEach(function (el, idx) {
      setTimeout(function () {
        el.classList.add("dc-rank-visible");
        var scoreEl = el.querySelector(".dc-rank-score");
        if (scoreEl) {
          var target = parseInt(scoreEl.dataset.score, 10) || 0;
          scoreEls.push({ el: scoreEl, target: target });
        }
      }, 60 * idx);
    });

    // count-up 分数
    setTimeout(function () {
      scoreEls.forEach(function (item, idx) {
        setTimeout(function () {
          countUp(item.el, item.target, 700);
        }, idx * 40);
      });
    }, 300 + rows.length * 60);

    // 当前用户进前三 → 粒子效果
    if (data.myRank && data.myRank <= 3) {
      setTimeout(function () {
        burstConfetti();
      }, 500 + rows.length * 60);
    }
  }

  function burstConfetti() {
    var layer = document.createElement("div");
    layer.className = "dc-confetti-burst";
    document.body.appendChild(layer);
    var colors = ["#6d8dff", "#4ade80", "#fcd34d", "#f87171", "#c084fc"];
    for (var i = 0; i < 28; i++) {
      var p = document.createElement("div");
      p.className = "dc-confetti-piece";
      p.style.left = (20 + Math.random() * 60) + "%";
      p.style.top = (55 + Math.random() * 20) + "%";
      p.style.background = colors[Math.floor(Math.random() * colors.length)];
      p.style.animationDelay = (Math.random() * 0.3) + "s";
      p.style.animationDuration = (0.8 + Math.random() * 0.6) + "s";
      layer.appendChild(p);
    }
    setTimeout(function () { layer.remove(); }, 1800);
  }

  /* ============ 详情抽屉 ============ */
  function openDrawer(idx) {
    var pq = (perQ || [])[idx];
    if (!pq) return;
    var drawer = document.getElementById("dcDetailDrawer");
    document.getElementById("dcDrawerKicker").textContent =
      "Q" + (idx + 1) + " · " + catLabel(pq.category);
    document.getElementById("dcDrawerTitle").textContent = pq.domain || "题目解析";

    var g = pq.grading || {};
    var bodyEl = document.getElementById("dcDrawerBody");
    var html = "";

    html += '<div class="dc-drawer-section"><div class="dc-drawer-section-title">题目</div>';
    html += '<div class="dc-question-text">' + renderInlineMarkdown(pq.question) + '</div></div>';

    html += '<div class="dc-drawer-section"><div class="dc-drawer-section-title">你的答案</div>';
    html += '<div class="dc-drawer-own">' + renderInlineMarkdown(pq.user_answer || "（未作答）") + '</div></div>';

    html += '<div class="dc-drawer-section"><div class="dc-drawer-section-title">标准答案</div>';
    html += '<div class="dc-drawer-answer">' + renderInlineMarkdown(pq.reference_answer || "") + '</div></div>';

    html += '<div class="dc-drawer-section"><div class="dc-drawer-section-title">详细解析</div>';
    html += '<div class="dc-drawer-answer" style="background:transparent;border-color:var(--dc-card-border);">' + renderInlineMarkdown(pq.reference_reasoning || "") + '</div></div>';

    var criteria = g.criteria || [];
    if (criteria.length) {
      html += '<div class="dc-drawer-section"><div class="dc-drawer-section-title">评分细则</div>';
      criteria.forEach(function (cr) {
        html += '<div class="dc-criterion-row">' +
          '<div><div>' + esc(cr.criterion || "") + '</div>' +
          (cr.comment ? '<div class="dc-criterion-comment">' + esc(cr.comment) + '</div>' : '') +
          '</div>' +
          '<div class="dc-criterion-earned">' + cr.earned + ' / ' + cr.max + '</div></div>';
      });
      html += '</div>';
    }

    if (g.summary) {
      html += '<div class="dc-drawer-section"><div class="dc-drawer-section-title">总评</div>';
      html += '<div class="dc-drawer-answer" style="background:transparent;border-color:var(--dc-card-border);">' + esc(g.summary) + '</div></div>';
    }
    if ((g.strengths || []).length) {
      html += '<div class="dc-drawer-section"><div class="dc-drawer-section-title">做得好的</div>';
      (g.strengths || []).forEach(function (s) { html += '<div class="dc-strength-item">✓ ' + esc(s) + '</div>'; });
      html += '</div>';
    }
    if ((g.issues || []).length) {
      html += '<div class="dc-drawer-section"><div class="dc-drawer-section-title">扣分原因</div>';
      (g.issues || []).forEach(function (s) { html += '<div class="dc-issue-item">• ' + esc(s) + '</div>'; });
      html += '</div>';
    }
    if ((pq.common_mistakes || []).length) {
      html += '<div class="dc-drawer-section"><div class="dc-drawer-section-title">容易误解的地方</div>';
      (pq.common_mistakes || []).forEach(function (s) { html += '<div class="dc-mistake-item">• ' + esc(s) + '</div>'; });
      html += '</div>';
    }

    bodyEl.innerHTML = html;
    renderMath(bodyEl);
    highlightCode(bodyEl);
    drawer.hidden = false;
  }

  document.querySelectorAll("#dcDetailDrawer [data-close]").forEach(function (el) {
    el.addEventListener("click", function () {
      document.getElementById("dcDetailDrawer").hidden = true;
    });
  });

  /* ============ 流程控制 ============ */
  document.getElementById("dcScoreNextBtn").addEventListener("click", function () {
    stageScore.hidden = true;
    stageRanking.hidden = false;
    fetch("/api/daily-challenge/leaderboard", { headers: { "X-Requested-With": "XMLHttpRequest" } })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        var data = d.ok ? buildRanking(d.rows || []) : { rows: [], myRank: null };
        animateRanking(data);
      })
      .catch(function () { buildRanking([]); });
  });

  document.getElementById("dcEnterBtn").addEventListener("click", function () {
    window.location.href = "/";
  });

  // 主流程
  runScoring(function () {
    stageScoring.hidden = true;
    stageScore.hidden = false;
    renderScoreStage();
    countUp(document.getElementById("dcScoreValue"), totalScore, 1200);
  });
})();
