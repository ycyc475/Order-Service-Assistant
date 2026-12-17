const state = {
  threadId: `ui-thread-${Date.now()}`,
  activeTicketId: null,
  activeStatus: null,
  userToken: "",
  operatorToken: "",
};

async function fetchDemoToken(channel, actorId, role) {
  const res = await fetch("/api/v1/dev/token", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      channel,
      tenant_id: "tenant-demo",
      actor_id: actorId,
      role,
      session_id: state.threadId,
    }),
  });
  if (!res.ok) throw new Error("Dev token endpoint unavailable (ENABLE_DEV_SEED=true required)");
  const data = await res.json();
  return data.token;
}

async function ensureUserToken() {
  const actorId = document.getElementById("userActorSelect").value;
  state.userToken = await fetchDemoToken("USER", actorId, "USER");
  return state.userToken;
}

async function ensureOperatorToken() {
  const [actorId, role] = document.getElementById("operatorActorSelect").value.split("|");
  state.operatorToken = await fetchDemoToken("OPERATOR", actorId, role);
  return state.operatorToken;
}

function escapeHtml(raw) {
  return String(raw)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

function renderTraceHtml(toolTrace) {
  if (!Array.isArray(toolTrace) || !toolTrace.length) return "";
  const steps = toolTrace
    .map((step, idx) => {
      const risk = step.risk_level || "L0";
      const cls = !step.ok ? "fail" : risk === "L2" ? "l2" : risk === "L0" ? "l0" : "";
      const pillCls = !step.ok ? "err" : risk.toLowerCase();
      const statusText = !step.ok
        ? `拦截 (${step.error_code || "ERROR"})`
        : step.execution_status === "PENDING_APPROVAL"
          ? "挂起人工审批 (HITL)"
          : step.execution_status || "执行成功";
      const detailPayload = {
        args: step.args || {},
        result: step.data ?? step.message,
      };
      return `
        <div class="trace-step ${cls}">
          <div class="trace-meta">
            <strong>#${idx + 1} ${escapeHtml(step.tool_name)}</strong>
            <span class="pill ${pillCls}">${escapeHtml(risk)}</span>
            <span>${escapeHtml(statusText)}</span>
          </div>
          <details>
            <summary>查看工具入参（不含鉴权）与落库返回 JSON</summary>
            <pre>${escapeHtml(JSON.stringify(detailPayload, null, 2))}</pre>
          </details>
        </div>
      `;
    })
    .join("");
  return `<div class="trace-box"><div class="trace-title">Agent 工具调用与策略执行轨迹</div>${steps}</div>`;
}

function appendChat(role, text, toolTrace = []) {
  const log = document.getElementById("chatLog");
  const div = document.createElement("div");
  div.className = `msg ${role}`;
  if (role === "agent" && toolTrace && toolTrace.length) {
    div.innerHTML = `${renderTraceHtml(toolTrace)}<div>${escapeHtml(text)}</div>`;
  } else {
    div.textContent = text;
  }
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
}

function updateModeBadge(llmMode) {
  if (!llmMode) return;
  const el = document.getElementById("llmModeBadge");
  el.textContent =
    llmMode === "LOCAL_RULE_FALLBACK"
      ? "引擎：本地演示规则引擎（配 LLM_API_KEY 可切大模型）"
      : `引擎：${llmMode}`;
}

function updateTicketControls(ticketId, status) {
  state.activeTicketId = ticketId ?? null;
  state.activeStatus = status ?? null;
  const badge = document.getElementById("activeTicketBadge");
  badge.textContent = state.activeTicketId
    ? `${state.activeTicketId} · ${state.activeStatus || "OPEN"}`
    : "暂无工单";

  const canCancel = ["OPEN", "IN_PROGRESS", "WAITING_USER", "PENDING_APPROVAL"].includes(state.activeStatus);
  const canConfirm = state.activeStatus === "RESOLVED";
  document.getElementById("btnCancelTicket").disabled = !canCancel;
  document.getElementById("btnConfirmOk").disabled = !canConfirm;
  document.getElementById("btnConfirmDispute").disabled = !canConfirm;

  if (state.activeTicketId) {
    document.getElementById("auditTicketInput").value = state.activeTicketId;
  }
}

async function sendUserMessage(text) {
  appendChat("user", text);
  const token = await ensureUserToken();
  const res = await fetch("/api/v1/chat/messages", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${token}`,
    },
    body: JSON.stringify({
      thread_id: state.threadId,
      message: text,
      ticket_id: state.activeTicketId,
    }),
  });
  const data = await res.json();
  if (!res.ok) {
    appendChat("agent", `请求失败：${JSON.stringify(data)}`);
    return;
  }
  updateModeBadge(data.llm_mode);
  appendChat("agent", data.reply, data.tool_trace || []);
  if (data.ticket_id) {
    updateTicketControls(data.ticket_id, data.status);
  }
  await refreshOperatorPanels();
}

async function refreshOperatorPanels() {
  let token;
  try {
    token = await ensureOperatorToken();
  } catch {
    return;
  }
  const headers = { Authorization: `Bearer ${token}` };

  const appRes = await fetch("/api/v1/operator/approvals", { headers });
  const appContainer = document.getElementById("approvalsList");
  if (appRes.ok) {
    const { items } = await appRes.json();
    if (!items.length) {
      appContainer.textContent = "暂无待审批单";
    } else {
      appContainer.innerHTML = "";
      for (const item of items) {
        const card = document.createElement("div");
        card.className = "card";
        card.innerHTML = `
          <div><strong>${escapeHtml(item.action_type)}</strong> · 工单 ${escapeHtml(item.ticket_id)} · 订单 ${escapeHtml(item.order_id)}</div>
          <div>触发风控：${escapeHtml((item.risk_reasons || []).join(", "))}</div>
          <pre>${escapeHtml(JSON.stringify(item.action_payload_snapshot, null, 2))}</pre>
          <div class="inline-controls">
            <input type="text" placeholder="审批意见" value="人工核验完成" data-reason-for="${escapeHtml(item.approval_id)}" />
            <button class="btn success" data-approve="${escapeHtml(item.approval_id)}">批准</button>
            <button class="btn danger" data-reject="${escapeHtml(item.approval_id)}">拒绝</button>
          </div>
        `;
        appContainer.appendChild(card);
      }
    }
  }

  const escRes = await fetch("/api/v1/operator/tickets/escalated", { headers });
  const escContainer = document.getElementById("escalatedList");
  if (escRes.ok) {
    const { items } = await escRes.json();
    if (!items.length) {
      escContainer.textContent = "暂无人工接管工单";
    } else {
      escContainer.innerHTML = "";
      for (const item of items) {
        const card = document.createElement("div");
        card.className = "card";
        card.innerHTML = `
          <div><strong>${escapeHtml(item.ticket_id)}</strong> · 订单 ${escapeHtml(item.order_id)} · 用户 ${escapeHtml(item.owner_user_id)}</div>
          <pre>${escapeHtml(JSON.stringify(item.handoff_summary || {}, null, 2))}</pre>
          <div class="inline-controls">
            <input type="text" placeholder="结单说明" value="人工客服已妥善处理" data-close-note="${escapeHtml(item.ticket_id)}" />
            <button class="btn primary" data-close-ticket="${escapeHtml(item.ticket_id)}">人工结单 (CLOSED)</button>
          </div>
        `;
        escContainer.appendChild(card);
      }
    }
  }
}

async function loadAuditTimeline(ticketId) {
  if (!ticketId) return;
  const token = await ensureOperatorToken();
  const res = await fetch(`/api/v1/operator/tickets/${encodeURIComponent(ticketId)}/audit-logs`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  const list = document.getElementById("auditTimeline");
  if (!res.ok) {
    list.textContent = `审计日志查询失败 (${res.status})`;
    return;
  }
  const { items } = await res.json();
  list.innerHTML = "";
  for (const row of items) {
    const div = document.createElement("div");
    div.className = "audit-row";
    div.textContent = `[${row.timestamp}] ${row.actor_type}:${row.actor_id} | ${row.action_type} (${row.from_state || "-"} -> ${row.to_state || "-"}) | ${row.decision_result} | ${row.reason}`;
    list.appendChild(div);
  }
}

document.getElementById("btnSeed").addEventListener("click", async () => {
  const res = await fetch("/api/v1/dev/seed", { method: "POST" });
  const el = document.getElementById("seedStatus");
  if (res.ok) {
    const data = await res.json();
    el.textContent = `已预置：${data.seeded_orders.join(", ")}`;
  } else {
    el.textContent = `Seed 未启用 (${res.status})`;
  }
});

document.getElementById("btnNewSession").addEventListener("click", () => {
  state.threadId = `ui-thread-${Date.now()}`;
  updateTicketControls(null, null);
  document.getElementById("chatLog").innerHTML = "";
  appendChat("agent", "已开启新会话，请点击上方快捷指令或输入订单号与售后诉求。");
});

document.getElementById("chatForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const input = document.getElementById("chatInput");
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  await sendUserMessage(text);
});

document.querySelectorAll(".chip").forEach((btn) => {
  btn.addEventListener("click", () => sendUserMessage(btn.dataset.msg));
});

document.getElementById("btnCancelTicket").addEventListener("click", async () => {
  if (!state.activeTicketId) return;
  const token = await ensureUserToken();
  const res = await fetch(`/api/v1/tickets/${state.activeTicketId}/cancel`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: JSON.stringify({ reason: "用户界面点击撤单" }),
  });
  const data = await res.json();
  appendChat("agent", data.message || JSON.stringify(data));
  if (data.ok) updateTicketControls(state.activeTicketId, data.data.status);
  await refreshOperatorPanels();
});

async function handleConfirm(satisfied) {
  if (!state.activeTicketId) return;
  const token = await ensureUserToken();
  const res = await fetch(`/api/v1/tickets/${state.activeTicketId}/confirm`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: JSON.stringify({ satisfied, feedback: satisfied ? "确认解决" : "未解决需继续处理" }),
  });
  const data = await res.json();
  appendChat("agent", data.message || JSON.stringify(data));
  if (data.ok) updateTicketControls(state.activeTicketId, data.data.status);
}

document.getElementById("btnConfirmOk").addEventListener("click", () => handleConfirm(true));
document.getElementById("btnConfirmDispute").addEventListener("click", () => handleConfirm(false));
document.getElementById("btnRefreshOp").addEventListener("click", refreshOperatorPanels);
document.getElementById("btnLoadAudit").addEventListener("click", () => {
  loadAuditTimeline(document.getElementById("auditTicketInput").value.trim());
});

document.getElementById("approvalsList").addEventListener("click", async (e) => {
  const approveId = e.target.dataset.approve;
  const rejectId = e.target.dataset.reject;
  const id = approveId || rejectId;
  if (!id) return;
  const decision = approveId ? "APPROVED" : "REJECTED";
  const reasonInput = document.querySelector(`[data-reason-for="${id}"]`);
  const reason = reasonInput ? reasonInput.value.trim() || "审批处理" : "审批处理";
  const token = await ensureOperatorToken();
  const res = await fetch(`/api/v1/operator/approvals/${id}/decision`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: JSON.stringify({ decision, reason }),
  });
  const data = await res.json();
  if (!res.ok) {
    alert(`审批拦截 (${res.status}): ${data.detail}`);
  } else {
    appendChat("agent", `[审批恢复通知] ${data.notification}`);
    updateTicketControls(data.ticket_id, data.ticket_status);
    await loadAuditTimeline(data.ticket_id);
  }
  await refreshOperatorPanels();
});

document.getElementById("escalatedList").addEventListener("click", async (e) => {
  const ticketId = e.target.dataset.closeTicket;
  if (!ticketId) return;
  const noteInput = document.querySelector(`[data-close-note="${ticketId}"]`);
  const note = noteInput ? noteInput.value.trim() || "人工处理完成" : "人工处理完成";
  const token = await ensureOperatorToken();
  const res = await fetch(`/api/v1/operator/tickets/${ticketId}/close`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: JSON.stringify({ target_status: "CLOSED", resolution_note: note }),
  });
  const data = await res.json();
  if (res.ok) {
    appendChat("agent", `[人工客服结单] ${data.resolution_note}`);
    updateTicketControls(data.ticket_id, data.status);
    await loadAuditTimeline(data.ticket_id);
  }
  await refreshOperatorPanels();
});
