(function () {
  const panel = document.getElementById("aiAssistantPanel");
  if (!panel) return;

  const enabled = panel.dataset.aiEnabled === "1";
  const disabledReason = panel.dataset.aiDisabledReason || "AI 助手未配置。";
  const sessionUrl = panel.dataset.sessionUrl;
  const historyUrl = panel.dataset.historyUrl;
  const chatUrl = panel.dataset.chatUrl;
  const streamUrl = panel.dataset.streamUrl || chatUrl;
  const clearUrl = panel.dataset.clearUrl;

  const messagesEl = document.getElementById("aiAssistantMessages");
  const statusEl = document.getElementById("aiAssistantStatus");
  const form = document.getElementById("aiAssistantForm");
  const input = document.getElementById("aiAssistantInput");
  const sendBtn = document.getElementById("aiAssistantSendBtn");
  const clearBtn = document.getElementById("aiAssistantClearBtn");
  const suggestionsEl = document.getElementById("aiAssistantSuggestions");
  const quickTaskListEl = document.getElementById("aiQuickTaskList");
  const quickTaskEmptyEl = document.getElementById("aiQuickTaskEmpty");
  const quickTaskEditorEl = document.getElementById("aiQuickTaskEditor");
  const quickTaskTextarea = document.getElementById("aiQuickTaskTextarea");
  const quickTaskEditBtn = document.getElementById("aiQuickTaskEditBtn");
  const quickTaskResetBtn = document.getElementById("aiQuickTaskResetBtn");
  const quickTaskCancelBtn = document.getElementById("aiQuickTaskCancelBtn");
  const quickTaskSaveBtn = document.getElementById("aiQuickTaskSaveBtn");
  const quickTaskStorageKey = `ai_assistant_quick_tasks:${panel.dataset.role || "user"}:${panel.dataset.currentUser || "anonymous"}`;
  const defaultQuickTasks = [
    "帮我诊断最近一个预约任务有没有问题",
    "帮我解释当前抢场关键配置",
    "帮我分析最近失败任务的主要原因",
    "帮我查看验证码池是否正常生效",
    "帮我列出我最近的预约任务和状态",
    "帮我分析某个任务的日志，判断是不是登录态或验证码问题"
  ];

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
    if (bubbleObj.wrapper) {
      bubbleObj.wrapper.classList.toggle("ai-bubble-streaming", !!options.streaming);
    }
    scrollToBottom();
  }

  function appendBubble(role, content) {
    return createBubble(role, content);
  }
  function normalizeQuickTasks(tasks) {
  return Array.from(new Set((tasks || [])
    .map((item) => String(item || "").trim())
    .filter(Boolean)))
    .slice(0, 12);
}

function loadQuickTasks() {
  try {
    const raw = window.localStorage.getItem(quickTaskStorageKey);
    if (!raw) return normalizeQuickTasks(defaultQuickTasks);
    return normalizeQuickTasks(JSON.parse(raw));
  } catch (err) {
    return normalizeQuickTasks(defaultQuickTasks);
  }
}

function saveQuickTasks(tasks) {
  const normalized = normalizeQuickTasks(tasks);
  try {
    if (!normalized.length) {
      window.localStorage.removeItem(quickTaskStorageKey);
    } else {
      window.localStorage.setItem(quickTaskStorageKey, JSON.stringify(normalized));
    }
  } catch (err) {
    // ignore storage write errors silently
  }
  return normalized;
}

function renderQuickTasks(tasks) {
  if (!quickTaskListEl || !quickTaskEmptyEl) return;

  const normalized = normalizeQuickTasks(tasks);
  quickTaskListEl.innerHTML = "";

  if (!normalized.length) {
    quickTaskEmptyEl.classList.remove("d-none");
    return;
  }

  quickTaskEmptyEl.classList.add("d-none");
  normalized.forEach((task) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn-sm btn-outline-dark ai-suggestion-chip";
    btn.textContent = task;
    btn.title = task;
    quickTaskListEl.appendChild(btn);
  });
}

function openQuickTaskEditor() {
  if (!quickTaskEditorEl || !quickTaskTextarea) return;
  quickTaskTextarea.value = loadQuickTasks().join("\n");
  quickTaskEditorEl.classList.remove("d-none");
  quickTaskTextarea.focus();
  quickTaskTextarea.setSelectionRange(quickTaskTextarea.value.length, quickTaskTextarea.value.length);
}

function closeQuickTaskEditor() {
  if (!quickTaskEditorEl) return;
  quickTaskEditorEl.classList.add("d-none");
}

function persistQuickTaskEditor() {
  if (!quickTaskTextarea) return;
  const tasks = saveQuickTasks((quickTaskTextarea.value || "").split(/\r?\n/));
  renderQuickTasks(tasks);
  closeQuickTaskEditor();
}

  function renderHistory(history) {
    messagesEl.innerHTML = "";
    const visible = (history || []).filter((msg) => {
      return msg && (msg.role === "user" || msg.role === "assistant");
    });

    if (!visible.length) {
      appendBubble(
        "assistant",
        "你好，我已经接入了当前账号可访问的数据库内容和系统说明文档。\n\n你可以让我诊断抢场日志、解释抢场配置、查看验证码池状态，也可以创建任务、取消任务或启动模拟抢场。"
      );
      return;
    }

    visible.forEach((msg) => {
      const raw = msg.content || "";
      if (msg.role === "assistant" && !raw.trim()) {
        // assistant 轮次可能只有 tool_calls（纯工具调用，无文本），
        // 历史回放时显示占位，避免出现空白气泡。
        appendBubble("assistant", "（AI 已调用工具处理，无文本回复）");
      } else {
        appendBubble(msg.role, raw);
      }
    });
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

    function createStreamingBubbleController() {
    const bubble = createBubble("assistant", "", { streaming: true });
    let text = "";
    let finished = false;
    let renderQueued = false;

    const flush = (forceDone = false) => {
      renderQueued = false;
      updateBubble(bubble, text, { streaming: !(finished || forceDone) });
    };

    const queueFlush = () => {
      if (renderQueued) return;
      renderQueued = true;
      window.requestAnimationFrame(() => flush());
    };

    return {
      append(delta) {
        if (!delta) return;
        text += String(delta);
        queueFlush();
      },
      set(newText) {
        text = String(newText || "");
        queueFlush();
      },
      finish(fallbackText) {
        finished = true;
        if (!text && fallbackText) {
          text = String(fallbackText);
        }
        flush(true);
      },
      hasContent() {
        return !!text;
      },
      getText() {
        return text;
      }
    };
  }

  function parseSSEBlock(block) {
    const lines = String(block || "").split(/\r?\n/);
    let eventName = "message";
    const dataLines = [];

    for (const line of lines) {
      if (!line) continue;
      if (line.startsWith("event:")) {
        eventName = line.slice(6).trim() || "message";
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trimStart());
      }
    }

    let payload = {};
    const dataText = dataLines.join("\n");
    if (dataText) {
      try {
        payload = JSON.parse(dataText);
      } catch (err) {
        payload = { raw: dataText };
      }
    }

    return { eventName, payload };
  }

  async function consumeSSE(response, handlers) {
    const reader = response.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    const emitBlock = (rawBlock) => {
      if (!rawBlock || !rawBlock.trim()) return;
      const { eventName, payload } = parseSSEBlock(rawBlock);
      const handler = handlers[eventName] || handlers.message;
      if (handler) handler(payload, eventName);
    };

    const processBuffer = (flush = false) => {
      while (true) {
        let boundaryIndex = buffer.indexOf("\n\n");
        let separatorLength = 2;
        if (boundaryIndex === -1) {
          boundaryIndex = buffer.indexOf("\r\n\r\n");
          separatorLength = 4;
        }
        if (boundaryIndex === -1) break;

        const rawBlock = buffer.slice(0, boundaryIndex);
        buffer = buffer.slice(boundaryIndex + separatorLength);
        emitBlock(rawBlock);
      }

      if (flush) {
        emitBlock(buffer);
        buffer = "";
      }
    };

    while (true) {
      const { value, done } = await reader.read();
      if (done) {
        buffer += decoder.decode();
        processBuffer(true);
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      processBuffer(false);
    }
  }

  async function sendMessage(message) {
    if (!message) return;
    if (loading) return;
    // 先置 loading，避免 ensureSession 异步期间用户连点导致并发发送
    setSendingState(true);
    if (!(await ensureSession())) {
      setSendingState(false);
      return;
    }

    appendBubble("user", message);
    const streamingBubble = createStreamingBubbleController();
    setSendingState(true);
    setStatus("AI 正在分析数据库、说明文档并准备回复...");

    try {
      const resp = await fetch(streamUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Requested-With": "XMLHttpRequest",
          Accept: "text/event-stream"
        },
        body: JSON.stringify({ message })
      });

      if (!resp.ok || !resp.body) {
        const data = await parseJsonSafe(resp);
        streamingBubble.finish(data.message || "AI 对话失败");
        setStatus(data.message || "AI 对话失败");
        return;
      }

      let sawError = false;
      let sawDone = false;

      await consumeSSE(resp, {
        ready(data) {
          if (data && data.current_user && data.role) {
            setStatus(`已连接：${data.current_user}（${data.role === "admin" ? "管理员" : "普通用户"}）`);
          }
        },
        status(data) {
          setStatus((data && data.message) || "AI 正在处理中...");
        },
        content(data) {
          streamingBubble.append(data && data.delta ? data.delta : "");
        },
        tool_start(data) {
          const toolName = (data && data.tool_name) || "未知工具";
          setStatus(`AI 正在调用工具：${toolName}`);
        },
        tool_result(data) {
          const toolName = (data && data.tool_name) || "未知工具";
          setStatus(`工具执行完成：${toolName}`);
        },
        done(data) {
          sawDone = true;
          streamingBubble.finish((data && data.answer) || "（本轮回复为空）");
          setStatus("已完成本轮处理");
        },
        error(data) {
          sawError = true;
          streamingBubble.finish((data && data.message) || "AI 对话失败");
          setStatus((data && data.message) || "AI 对话失败");
        },
        history() {
          // 当前轮已经在前端实时渲染，避免再刷新一次造成闪烁或重复感。
        },
        message() {
          // ignore
        }
      });

      if (!sawError && !sawDone) {
        streamingBubble.finish(streamingBubble.hasContent() ? streamingBubble.getText() : "（本轮回复为空）");
        setStatus("已完成本轮处理");
      }
    } catch (err) {
      streamingBubble.finish("请求失败，请稍后重试。");
      setStatus("请求失败");
    } finally {
      setSendingState(false);
      if (input) {
        input.value = "";
        input.focus();
      }
    }
  }

  renderQuickTasks(loadQuickTasks());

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

  if (quickTaskEditBtn) {
  quickTaskEditBtn.addEventListener("click", function () {
    openQuickTaskEditor();
  });
}

if (quickTaskCancelBtn) {
  quickTaskCancelBtn.addEventListener("click", function () {
    closeQuickTaskEditor();
  });
}

if (quickTaskSaveBtn) {
  quickTaskSaveBtn.addEventListener("click", function () {
    persistQuickTaskEditor();
  });
}

if (quickTaskTextarea) {
  quickTaskTextarea.addEventListener("keydown", function (e) {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
      e.preventDefault();
      persistQuickTaskEditor();
    }
  });
}

if (quickTaskResetBtn) {
  quickTaskResetBtn.addEventListener("click", function () {
    if (!window.confirm("确定要恢复默认快捷任务吗？")) return;
    saveQuickTasks(defaultQuickTasks);
    renderQuickTasks(defaultQuickTasks);
    closeQuickTaskEditor();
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
