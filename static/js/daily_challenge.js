/* Daily Challenge 前端逻辑 */
(function () {
  "use strict";

  var body = document.body;

  // 从 <script type="application/json"> 块读取（LaTeX 反斜杠不被双重转义）
  function readJsonBlock(id) {
    var el = document.getElementById(id);
    if (!el) return null;
    try { return JSON.parse(el.textContent); } catch (e) { return null; }
  }
  var questions = readJsonBlock("dc-questions-json") || [];

  var csrfToken = body.dataset.csrfToken || "";
  var qsetId = body.dataset.questionSetId || "";
  var skippedMode = body.dataset.skippedView === "true";

  var currentIdx = 0;
  var answers = {}; // qid -> string (单选为 "A"，多选为 "A,B,C" 逗号分隔，文本为 string)

  // 恢复草稿
  var savedAttempt = readJsonBlock("dc-attempt-json") || null;
  if (savedAttempt && savedAttempt.answers) {
    var savedInner = savedAttempt.answers.answers || savedAttempt.answers;
    if (typeof savedInner === "object" && savedInner !== null) {
      answers = savedInner;
    }
    if (typeof savedAttempt.answers.current_question === "number") {
      currentIdx = Math.min(savedAttempt.answers.current_question, questions.length - 1);
      if (currentIdx < 0) currentIdx = 0;
    }
  }

  var qCard = document.getElementById("dcQuestionCard");
  var counterEl = document.getElementById("dcCounter");
  var progressEl = document.getElementById("dcProgress");
  var prevBtn = document.getElementById("dcPrevBtn");
  var nextBtn = document.getElementById("dcNextBtn");
  var hintEl = document.getElementById("dcHint");
  var reviewModal = document.getElementById("dcReviewModal");

  function getQid(q) { return String(q.id || ""); }

  var mathReady = false;
  var mathWaiters = [];
  function whenMathReady(cb) {
    if (window.renderMathInElement) { mathReady = true; cb(); return; }
    // KaTeX 脚本是 defer 加载，可能未就绪：等它加载完成再渲染
    mathWaiters.push(cb);
    if (!window.__dcMathLoading) {
      window.__dcMathLoading = true;
      var tries = 0;
      var timer = setInterval(function () {
        tries++;
        if (window.renderMathInElement) {
          clearInterval(timer);
          mathReady = true;
          var ws = mathWaiters.splice(0, mathWaiters.length);
          ws.forEach(function (w) { try { w(); } catch (e) {} });
        } else if (tries > 40) { // ~4s 超时，避免永久卡住
          clearInterval(timer);
          mathReady = true;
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

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function answerToString(ans) {
    if (Array.isArray(ans)) return ans.join(",");
    return String(ans == null ? "" : ans);
  }

  // 把题干/选项里的 Markdown 反引号代码转成 <code>（行内）或 <pre><code>（块级），
  // 并安全转义 HTML，避免注入。保留 $ 以便 KaTeX 渲染。
  function renderInlineMarkdown(raw) {
    var text = esc(raw == null ? "" : raw);
    // 先处理 ``` 代码块
    text = text.replace(/```([\s\S]*?)```/g, function (_, code) {
      return "<pre><code>" + code.replace(/\n$/, "") + "</code></pre>";
    });
    // 再处理行内 `code`
    text = text.replace(/`([^`\n]+)`/g, function (_, code) {
      return "<code>" + code + "</code>";
    });
    // 保留换行结构：AI 出题常用多段证明（\n\n 分段、\n 换行），
    // HTML 默认折叠空白会让长题干挤成一团。\n\n → 段落间距，\n → <br>。
    text = text.replace(/\r\n/g, "\n")
      .replace(/\n{3,}/g, "\n\n")   // 多余空行折叠成一段
      .replace(/\n\n/g, "<br><br>")
      .replace(/\n/g, "<br>");
    return text;
  }

  function renderQuestion() {
    if (!questions.length) {
      qCard.innerHTML = '<div class="dc-loading"><div class="dc-spinner"></div>题目加载中…</div>';
      return;
    }
    var q = questions[currentIdx];
    var qid = getQid(q);
    var type = q.type || "blank";

    // 进度
    counterEl.textContent = "Question " + (currentIdx + 1) + " / " + questions.length;
    var dots = progressEl.children;
    for (var i = 0; i < dots.length; i++) {
      dots[i].classList.toggle("done", i <= currentIdx);
    }
    prevBtn.disabled = currentIdx === 0;
    nextBtn.textContent = currentIdx === questions.length - 1
      ? (skippedMode ? "查看排行榜" : "Review Answers")
      : "下一题 →";
    hintEl.textContent = type === "multiple_choice"
      ? "多选题：选择所有你认为正确的选项。"
      : type === "judgment"
        ? "判断题：先选正确/错误，再写一句理由。"
        : type === "blank"
          ? "填空题：在空白处填入关键的一步/公式/条件。"
          : "选择题：点击选项选择。";

    var catClass = q.category === "math" ? "cat-math" : q.category === "programming" ? "cat-programming" : "cat-algorithm";
    var typeLabel = type === "single_choice" ? "Single Choice"
      : type === "multiple_choice" ? "Multiple Choice"
        : type === "judgment" ? "Judgment"
          : "Fill Blank";

    var html = "";
    html += '<div class="dc-q-meta">';
    html += '<span class="dc-chip ' + catClass + '">' + esc(q.category) + '</span>';
    html += '<span class="dc-chip">' + esc(typeLabel) + '</span>';
    html += '<span class="dc-q-domain">' + esc(q.domain || "") + '</span>';
    html += '</div>';

    html += '<div class="dc-question-text">' + renderInlineMarkdown(q.question) + '</div>';

    // 选项 / 输入
    if (type === "single_choice" || type === "multiple_choice") {
      var opts = q.options || [];
      if (type === "multiple_choice") {
        html += '<div class="dc-multi-hint"><i class="dc-multi-dot"></i> 可选多项</div>';
      }
      // 跳过模式：解析正确答案选项 id（如 "B" 或 "A,B,D"）
      var correctSet = skippedMode ? String(q.reference_answer || "").split(",").map(function (s) { return s.trim(); }).filter(Boolean) : [];
      html += '<div class="dc-options">';
      for (var oi = 0; oi < opts.length; oi++) {
        var opt = opts[oi];
        var optId = String(opt.id || String.fromCharCode(65 + oi));
        var selected = false;
        if (type === "multiple_choice") {
          var selSet = answerToString(answers[qid]).split(",").map(function (s) { return s.trim(); }).filter(Boolean);
          selected = selSet.indexOf(optId) !== -1;
        } else {
          selected = answerToString(answers[qid]) === optId;
        }
        var isCorrect = skippedMode && correctSet.indexOf(optId) !== -1;
        var cls = "dc-option";
        if (skippedMode) {
          cls += isCorrect ? " dc-option-correct" : " dc-option-readonly";
        } else if (selected) {
          cls += type === "multiple_choice" ? " dc-option-selected-multi" : " dc-option-selected";
        }
        html += '<div class="' + cls + '" data-opt="' + esc(optId) + '">';
        html += '<div class="dc-option-id">' + esc(optId) + (isCorrect ? ' ✓' : '') + '</div>';
        html += '<div class="dc-option-text">' + renderInlineMarkdown(opt.text) + '</div>';
        html += '</div>';
      }
      html += '</div>';
    } else if (type === "judgment") {
      // 判断题：正确/错误 两个大按钮
      var jSel = answerToString(answers[qid]);
      var jCorrect = skippedMode ? String(q.reference_answer || "").toLowerCase() : "";
      var jTrueCorrect = skippedMode && jCorrect.indexOf("true") !== -1;
      var jFalseCorrect = skippedMode && jCorrect.indexOf("false") !== -1;
      html += '<div class="dc-options dc-judgment-options">';
      html += '<div class="dc-option dc-judgment-opt' + (jSel === "true" ? " dc-option-selected" : "") + (jTrueCorrect ? " dc-option-correct" : "") + (skippedMode && !jTrueCorrect ? " dc-option-readonly" : "") + '" data-opt="true">';
      html += '<div class="dc-option-id">✓' + (jTrueCorrect ? ' ✓' : '') + '</div><div class="dc-option-text">正确</div></div>';
      html += '<div class="dc-option dc-judgment-opt' + (jSel === "false" ? " dc-option-selected" : "") + (jFalseCorrect ? " dc-option-correct" : "") + (skippedMode && !jFalseCorrect ? " dc-option-readonly" : "") + '" data-opt="false">';
      html += '<div class="dc-option-id">✗' + (jFalseCorrect ? ' ✓' : '') + '</div><div class="dc-option-text">错误</div></div>';
      html += '</div>';
      if (skippedMode) {
        // 只读：展示参考理由
        html += '<div class="dc-skipped-answer-box">' + renderInlineMarkdown(q.reference_answer || "") + '</div>';
      } else {
        var jReason = answerToString(answers[qid + "_reason"]);
        html += '<div class="dc-answer-label" style="margin-top:18px;"><span>理由（必填，说明为什么对/错）</span></div>';
        html += '<textarea class="dc-answer-input dc-reason-input" id="dcReasonInput" rows="4" placeholder="写下你的理由…">' + esc(jReason) + '</textarea>';
      }
    } else if (type === "blank") {
      if (skippedMode) {
        // 只读：展示应填答案
        html += '<div class="dc-skipped-answer-box"><span class="dc-skipped-answer-label">参考答案：</span>' + renderInlineMarkdown(q.reference_answer || "") + '</div>';
      } else {
        var curVal = answerToString(answers[qid]);
        html += '<div class="dc-answer-label" style="margin-top:6px;"><span>在 ______ 处填入关键内容</span></div>';
        html += '<input class="dc-blank-input" id="dcBlankInput" type="text" placeholder="填写答案…" value="' + esc(curVal) + '">';
        html += '<div class="dc-answer-label"><span>只填一个关键步骤/公式/条件，答案要简短。</span></div>';
      }
    } else {
      // 兜底（不应出现 text_answer）：短填空
      var curVal = answerToString(answers[qid]);
      html += '<input class="dc-blank-input" id="dcBlankInput" type="text" placeholder="填写答案…" value="' + esc(curVal) + '">';
    }

    // 跳过模式：展示参考解析（每题下方）
    if (skippedMode && (q.reference_reasoning || "")) {
      html += '<div class="dc-skipped-reasoning"><span class="dc-skipped-answer-label">解析：</span>' + renderInlineMarkdown(q.reference_reasoning) + '</div>';
    }

    qCard.innerHTML = html;
    renderMath(qCard);
    highlightCode(qCard);

    // 绑定选项点击（跳过模式不绑定——只读）
    if (!skippedMode && (type === "single_choice" || type === "multiple_choice")) {
      qCard.querySelectorAll(".dc-option").forEach(function (el) {
        el.addEventListener("click", function () {
          var optId = el.dataset.opt;
          if (type === "single_choice") {
            answers[qid] = optId;
            qCard.querySelectorAll(".dc-option").forEach(function (o) { o.classList.remove("dc-option-selected"); });
            el.classList.add("dc-option-selected");
          } else {
            var selSet = answerToString(answers[qid]).split(",").map(function (s) { return s.trim(); }).filter(Boolean);
            var idx = selSet.indexOf(optId);
            if (idx === -1) { selSet.push(optId); } else { selSet.splice(idx, 1); }
            answers[qid] = selSet.join(",");
            el.classList.toggle("dc-option-selected-multi", selSet.indexOf(optId) !== -1);
          }
          saveDraft();
        });
      });
    } else if (!skippedMode && type === "judgment") {
      // 判断题：选项绑定
      qCard.querySelectorAll(".dc-judgment-opt").forEach(function (el) {
        el.addEventListener("click", function () {
          answers[qid] = el.dataset.opt;
          qCard.querySelectorAll(".dc-judgment-opt").forEach(function (o) { o.classList.remove("dc-option-selected"); });
          el.classList.add("dc-option-selected");
          saveDraft();
        });
      });
      // 理由输入
      var reasonInput = document.getElementById("dcReasonInput");
      if (reasonInput) {
        reasonInput.addEventListener("input", function () {
          answers[qid + "_reason"] = reasonInput.value;
          saveDraft();
        });
      }
    } else if (!skippedMode) {
      // 填空题：单行输入
      var blankInput = document.getElementById("dcBlankInput");
      if (blankInput) {
        blankInput.addEventListener("input", function () {
          answers[qid] = blankInput.value;
          saveDraft();
        });
        blankInput.addEventListener("keydown", function (e) {
          if (e.key === "Enter" && !e.shiftKey) {
            e.preventDefault();
            nextBtn.click();
          }
        });
      }
    }
  }

  // ---------- 草稿保存（防刷新丢失） ----------
  var saveTimer = null;
  function saveDraft() {
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(function () {
      fetch("/api/daily-challenge/answer", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Requested-With": "XMLHttpRequest",
          "X-CSRF-Token": csrfToken
        },
        body: JSON.stringify({ answers: answers, current_question: currentIdx })
      }).catch(function () { /* 草稿保存失败静默 */ });
    }, 400);
  }

  // ---------- 导航 ----------
  prevBtn.addEventListener("click", function () {
    if (currentIdx > 0) { currentIdx--; renderQuestion(); }
  });
  nextBtn.addEventListener("click", function () {
    if (currentIdx < questions.length - 1) {
      currentIdx++;
      renderQuestion();
    } else if (skippedMode) {
      // 跳过模式：最后一题 → 查看排行榜
      window.location.href = "/daily-challenge/leaderboard";
    } else {
      openReview();
    }
  });

  // 键盘导航
  document.addEventListener("keydown", function (e) {
    if (reviewModal.hidden) return;
    if (e.key === "Escape") { closeReview(); }
  });

  // ---------- Review ----------
  function openReview() {
    var list = document.getElementById("dcReviewList");
    list.innerHTML = "";
    var allAnswered = true;
    questions.forEach(function (q, i) {
      var qid = getQid(q);
      var val = answerToString(answers[qid]);
      var answered = val.trim() !== "";
      // 判断题：判定 + 理由都必须填
      if (q.type === "judgment") {
        var reason = answerToString(answers[qid + "_reason"]);
        answered = answered && reason.trim() !== "";
      }
      if (!answered) allAnswered = false;
      var item = document.createElement("div");
      item.className = "dc-review-item" + (answered ? "" : " dc-review-missing");
      var preview = (q.question || "").replace(/[#*$`\\[\]{}()]/g, "").slice(0, 60);
      item.innerHTML =
        '<div class="dc-review-item-label"><span class="dc-chip">Q' + (i + 1) + '</span>' +
        '<span>' + esc(preview) + '…</span></div>' +
        '<div class="dc-review-item-status">' + (answered ? '<span class="dc-review-ok">✓ 已作答</span>' : '<span class="dc-review-no">✗ 未作答</span>') + '</div>';
      list.appendChild(item);
    });
    reviewModal.hidden = false;
    var submitBtn = document.getElementById("dcSubmitBtn");
    submitBtn.disabled = !allAnswered;
  }
  function closeReview() { reviewModal.hidden = true; }

  document.querySelectorAll("#dcReviewModal [data-close]").forEach(function (el) {
    el.addEventListener("click", closeReview);
  });

  // ---------- 提交 ----------
  document.getElementById("dcSubmitBtn").addEventListener("click", function () {
    var btn = this;
    btn.disabled = true;
    btn.textContent = "提交中…";
    var errEl = document.getElementById("dcSubmitError");
    errEl.hidden = true;

    // 校验 4 题都有答案
    var missing = questions.filter(function (q) {
      var qid = getQid(q);
      var answered = answerToString(answers[qid]).trim() !== "";
      if (q.type === "judgment") {
        answered = answered && answerToString(answers[qid + "_reason"]).trim() !== "";
      }
      return !answered;
    });
    if (missing.length) {
      errEl.textContent = "还有 " + missing.length + " 题未完成（判断题需选判定并填理由），请返回修改。";
      errEl.hidden = false;
      btn.disabled = false;
      btn.textContent = "提交全部答案";
      return;
    }

    // 显示全屏等待覆盖层 + 步骤动画
    closeReview();
    showSubmittingOverlay();

    fetch("/api/daily-challenge/submit", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        "X-CSRF-Token": csrfToken
      },
      body: JSON.stringify({ answers: answers })
    })
      .then(function (resp) { return resp.json().then(function (d) { return { ok: resp.ok, d: d }; }); })
      .then(function (res) {
        if (!res.ok || !res.d.ok) {
          hideSubmittingOverlay();
          errEl.textContent = (res.d && res.d.message) || "提交失败，请重试。";
          errEl.hidden = false;
          btn.disabled = false;
          btn.textContent = "提交全部答案";
          reviewModal.hidden = false;
          return;
        }
        // 成功 → 跳转结果页
        window.location.href = "/daily-challenge/result";
      })
      .catch(function () {
        hideSubmittingOverlay();
        errEl.textContent = "网络错误，请重试。";
        errEl.hidden = false;
        btn.disabled = false;
        btn.textContent = "提交全部答案";
        reviewModal.hidden = false;
      });
  });

  // ---------- 提交等待覆盖层 ----------
  var submitTimer = null;
  var submitTitleEl = document.getElementById("dcSubmittingTitle");
  var submitSteps = Array.prototype.slice.call(document.querySelectorAll("#dcSubmittingOverlay .dc-scoring-step"));
  var SUBMIT_LABELS = ["提交答案…", "AI 正在评分…", "正在生成反馈…"];
  function showSubmittingOverlay() {
    var overlay = document.getElementById("dcSubmittingOverlay");
    overlay.hidden = false;
    submitSteps.forEach(function (s, i) {
      s.classList.remove("active", "done");
      s.textContent = SUBMIT_LABELS[i];
    });
    // 每 4.5s 前进一个步骤，让用户感知到进度而不是卡死
    var idx = 0;
    submitSteps[0].classList.add("active");
    submitTimer = setInterval(function () {
      if (idx < submitSteps.length - 1) {
        submitSteps[idx].classList.remove("active");
        submitSteps[idx].classList.add("done");
        idx++;
        submitSteps[idx].classList.add("active");
      } else {
        submitTitleEl.textContent = "评分仍在进行，请稍候…";
      }
    }, 4500);
  }
  function hideSubmittingOverlay() {
    if (submitTimer) { clearInterval(submitTimer); submitTimer = null; }
    document.getElementById("dcSubmittingOverlay").hidden = true;
    submitTitleEl.textContent = "正在提交并评分…";
    submitSteps.forEach(function (s) { s.classList.remove("active", "done"); });
  }

  // ---------- 跳过本次答题 ----------
  var skipBtn = document.getElementById("dcSkipBtn");
  var skipModal = document.getElementById("dcSkipModal");
  var skipConfirmBtn = document.getElementById("dcSkipConfirmBtn");
  var skipErrorEl = document.getElementById("dcSkipError");
  if (skipBtn && skipModal) {
    skipBtn.addEventListener("click", function () {
      skipModal.hidden = false;
      skipErrorEl.hidden = true;
    });
    document.querySelectorAll("#dcSkipModal [data-skip-close]").forEach(function (el) {
      el.addEventListener("click", function () { skipModal.hidden = true; });
    });
    skipConfirmBtn.addEventListener("click", function () {
      skipConfirmBtn.disabled = true;
      skipConfirmBtn.textContent = "跳过中…";
      fetch("/api/daily-challenge/skip", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Requested-With": "XMLHttpRequest",
          "X-CSRF-Token": csrfToken
        },
        body: JSON.stringify({})
      })
        .then(function (resp) { return resp.json().then(function (d) { return { ok: resp.ok, d: d }; }); })
        .then(function (res) {
          if (!res.ok || !res.d.ok) {
            skipErrorEl.textContent = (res.d && res.d.message) || "跳过失败，请重试。";
            skipErrorEl.hidden = false;
            skipConfirmBtn.disabled = false;
            skipConfirmBtn.textContent = "确认跳过";
            return;
          }
          // 成功 → 跳回主页，全局小精灵脚本会在主页出现捣蛋
          window.location.href = "/";
        })
        .catch(function () {
          skipErrorEl.textContent = "网络错误，请重试。";
          skipErrorEl.hidden = false;
          skipConfirmBtn.disabled = false;
          skipConfirmBtn.textContent = "确认跳过";
        });
    });
  }

  renderQuestion();
})();
