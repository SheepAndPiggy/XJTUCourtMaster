(function () {
  const panel = document.getElementById("aiAssistantPanel");
  if (!panel) return;

  const enabled = panel.dataset.aiEnabled === "1";
  const disabledReason = panel.dataset.aiDisabledReason || "AI 助手未配置。";
  const sessionUrl = panel.dataset.sessionUrl;
  const historyUrl = panel.dataset.historyUrl;
  const chatUrl = panel.dataset.chatUrl;
  const clearUrl = panel.dataset.clearUrl;

  const messagesEl = document.getElementById("aiAssistantMessages");
  const statusEl = document.getElementById("aiAssistantStatus");
  const form = document.getElementById("aiAssistantForm");
  const input = document.getElementById("aiAssistantInput");
  const sendBtn = document.getElementById("aiAssistantSendBtn");
  const clearBtn = document.getElementById("aiAssistantClearBtn");
  const suggestionsEl = document.getElementById("aiAssistantSuggestions");

  let sessionReady = false;
  let loading = false;

  function setStatus(text) {
    if (statusEl) statusEl.textContent = text || "准备就绪";
  }

  function setSendingState(flag) {
    loading = !!flag;
    if (sendBtn) sendBtn.disabled = loading;
    if (clearBtn) clearBtn.disabled = loading;
    if (input) input.disabled = loading;

    if (sendBtn) {
      sendBtn.innerHTML = loading
        ? '<span class="spinner-border spinner-border-sm me-1"></span>处理中'
        : '<i class="bi bi-send me-1"></i>发送';
    }
  }

  function scrollToBottom(force = false) {
    if (!messagesEl) return;
    const nearBottom =
      messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 120;
    if (force || nearBottom) {
      messagesEl.scrollTop = messagesEl.scrollHeight;
    }
  }

  function renderMarkdown(text) {
    const raw = String(text || "");
    if (!window.marked || !window.DOMPurify) {
      return raw
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/\n/g, "<br>");
    }

    marked.setOptions({
      breaks: true,
      gfm: true
    });

    const html = marked.parse(raw);
    return DOMPurify.sanitize(html);
  }

  function createBubble(role, content, options = {}) {
    const wrapper = document.createElement("div");
    wrapper.className = `ai-bubble ${role === "user" ? "ai-bubble-user" : "ai-bubble-assistant"}`;
    if (options.streaming) {
      wrapper.classList.add("ai-bubble-streaming");
    }

    const inner = document.createElement("div");
    inner.className = "ai-message-markdown";
    inner.innerHTML = renderMarkdown(content || "");
    wrapper.appendChild(inner);

    messagesEl.appendChild(wrapper);
    scrollToBottom(true);

    return { wrapper, inner };
  }

  function updateBubble(bubbleObj, content, options = {}) {
    if (!bubbleObj || !bubbleObj.inner) return;
    const suffix = options.streaming ? '<span class="ai-stream-cursor">▍</span>' : "";
    bubbleObj.inner.innerHTML = renderMarkdown(content || "") + suffix;
    scrollToBottom();
  }

  function appendBubble(role, content) {
    return createBubble(role, content);
  }

  function renderHistory(history) {
    messagesEl.innerHTML = "";
    const visible = (history || []).filter((msg) => {
      return msg && (msg.role === "user" || msg.role === "assistant");
    });

    if (!visible.length) {
      appendBubble(
        "assistant",
        "你好，我已经接入了当前账号可访问的数据库内容和系统说明文档。\n\n你可以直接问我问题，或者直接让我执行任务操作。"
      );
      return;
    }

    visible.forEach((msg) => appendBubble(msg.role, msg.content || ""));
  }

  async function parseJsonSafe(resp) {
    try {
      return await resp.json();
    } catch (e) {
      return { ok: false, message: "服务器返回格式异常" };
    }
  }

  async function ensureSession() {
    if (!enabled) {
      setStatus(disabledReason);
      return false;
    }
    if (sessionReady) return true;

    setStatus("正在初始化 AI 会话...");
    const resp = await fetch(sessionUrl, {
      method: "POST",
      headers: { "X-Requested-With": "XMLHttpRequest" }
    });

    const data = await parseJsonSafe(resp);
    if (!resp.ok || !data.ok) {
      setStatus(data.message || "AI 会话初始化失败");
      appendBubble("assistant", data.message || "AI 会话初始化失败");
      return false;
    }

    sessionReady = true;
    renderHistory(data.history || []);
    setStatus(`已连接：${data.current_user}（${data.role === "admin" ? "管理员" : "普通用户"}）`);
    return true;
  }

  async function refreshHistory() {
    const resp = await fetch(historyUrl, {
      headers: { "X-Requested-With": "XMLHttpRequest" }
    });
    const data = await parseJsonSafe(resp);
    if (!resp.ok || !data.ok) return;
    renderHistory(data.history || []);
  }

  async function animateAssistantMessage(finalText) {
    const bubble = createBubble("assistant", "", { streaming: true });
    const text = String(finalText || "");

    if (!text) {
      updateBubble(bubble, "（本轮回复为空）", { streaming: false });
      return;
    }

    let i = 0;
    const step = () => {
      const next = Math.min(i + 8, text.length);
      i = next;
      updateBubble(bubble, text.slice(0, i), { streaming: i < text.length });

      if (i < text.length) {
        const delay = i < 180 ? 12 : i < 700 ? 8 : 5;
        window.setTimeout(step, delay);
      } else {
        updateBubble(bubble, text, { streaming: false });
      }
    };

    step();
  }

  async function sendMessage(message) {
    if (!message || loading) return;
    if (!(await ensureSession())) return;

    appendBubble("user", message);
    setSendingState(true);
    setStatus("AI 正在分析数据库、说明文档并准备回复...");

    try {
      const resp = await fetch(chatUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Requested-With": "XMLHttpRequest"
        },
        body: JSON.stringify({ message })
      });

      const data = await parseJsonSafe(resp);
      if (!resp.ok || !data.ok) {
        appendBubble("assistant", data.message || "AI 对话失败");
        setStatus(data.message || "AI 对话失败");
        return;
      }

      await animateAssistantMessage(data.answer || "");
      setStatus("已完成本轮处理");
    } catch (err) {
      appendBubble("assistant", "请求失败，请稍后重试。");
      setStatus("请求失败");
    } finally {
      setSendingState(false);
      if (input) {
        input.value = "";
        input.focus();
      }
      setTimeout(() => refreshHistory(), 80);
    }
  }

  panel.addEventListener("shown.bs.offcanvas", async function () {
    await ensureSession();
    await refreshHistory();
    if (input && !loading) input.focus();
  });

  if (form) {
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      const message = (input.value || "").trim();
      sendMessage(message);
    });
  }

  if (input) {
    input.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        form.requestSubmit();
      }
    });
  }

  if (clearBtn) {
    clearBtn.addEventListener("click", async function () {
      if (!enabled) return;
      if (!window.confirm("确定要清空当前 AI 会话吗？")) return;

      setSendingState(true);
      try {
        const resp = await fetch(clearUrl, {
          method: "POST",
          headers: { "X-Requested-With": "XMLHttpRequest" }
        });
        const data = await parseJsonSafe(resp);
        if (!resp.ok || !data.ok) {
          appendBubble("assistant", data.message || "清空会话失败");
          return;
        }
        renderHistory([]);
        setStatus("当前会话已清空");
      } catch (err) {
        appendBubble("assistant", "清空会话失败，请稍后重试。");
      } finally {
        setSendingState(false);
      }
    });
  }

  if (suggestionsEl) {
    suggestionsEl.addEventListener("click", function (e) {
      const btn = e.target.closest(".ai-suggestion-chip");
      if (!btn) return;
      const text = (btn.textContent || "").trim();
      if (input) input.value = text;
      sendMessage(text);
    });
  }
})();