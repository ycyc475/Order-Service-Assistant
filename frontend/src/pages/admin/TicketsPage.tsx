import React, { useCallback, useEffect, useState } from "react";
import { Search, RefreshCw, X } from "lucide-react";
import { apiRequest, ApiError, STATUS_COLORS } from "../../api/client";
import { useAuth } from "../../contexts/AuthContext";

interface TicketRow {
  ticket_id: string;
  order_id: string;
  owner_user_id: string;
  action_type: string;
  status: string;
  summary: string;
  handoff_summary: Record<string, unknown> | null;
  updated_at: string;
}

interface TicketDetailResp {
  ticket: TicketRow;
  messages: Array<{
    message_id: string;
    sender_type: string;
    sender_id: string;
    content: string;
    created_at: string;
  }>;
  approvals: Array<{
    approval_id: string;
    status: string;
    risk_reasons: string[];
    decision_reason: string | null;
  }>;
}

export const TicketsPage: React.FC = () => {
  const { operatorSession } = useAuth();
  const [statusFilter, setStatusFilter] = useState("ALL");
  const [query, setQuery] = useState("");
  const [items, setItems] = useState<TicketRow[]>([]);
  const [selected, setSelected] = useState<TicketDetailResp | null>(null);
  const [closeTarget, setCloseTarget] = useState<"CLOSED" | "RESOLVED" | "CANCELLED">("CLOSED");
  const [closeNote, setCloseNote] = useState("人工客服已核实并妥善结单");
  const [feedback, setFeedback] = useState<string | null>(null);

  const canCloseEscalated =
    operatorSession?.role === "HUMAN_AGENT" || operatorSession?.role === "SUPERVISOR";

  const load = useCallback(async () => {
    const params = new URLSearchParams();
    if (statusFilter !== "ALL") params.set("status", statusFilter);
    if (query.trim()) params.set("q", query.trim());
    const res = await apiRequest<{ items: TicketRow[] }>(
      `/api/v1/operator/tickets?${params.toString()}`,
      { channel: "OPERATOR" },
    );
    setItems(res.items);
  }, [statusFilter, query]);

  useEffect(() => {
    void load();
  }, [load]);

  const openDetail = async (ticketId: string) => {
    setFeedback(null);
    const res = await apiRequest<TicketDetailResp>(`/api/v1/operator/tickets/${ticketId}`, {
      channel: "OPERATOR",
    });
    setSelected(res);
  };

  const handleClose = async () => {
    if (!selected) return;
    try {
      await apiRequest(`/api/v1/operator/tickets/${selected.ticket.ticket_id}/close`, {
        method: "POST",
        channel: "OPERATOR",
        body: { target_status: closeTarget, resolution_note: closeNote },
      });
      setFeedback(`已将工单 ${selected.ticket.ticket_id} 人工结单至 ${closeTarget}`);
      await load();
      await openDetail(selected.ticket.ticket_id);
    } catch (err) {
      setFeedback(err instanceof ApiError ? err.detail : "人工结单失败");
    }
  };

  return (
    <div className="space-y-5">
      <div className="flex items-center justify-between flex-wrap gap-3">
        <div>
          <h1 className="text-2xl font-bold text-slate-900">全量工单与人工接管中心</h1>
          <p className="text-xs text-slate-500 mt-0.5">
            支持 8 态筛选、查看结构化 Handoff 交接摘要与完整对话历史，并对 ESCALATED 工单执行人工结单
          </p>
        </div>
        <button
          onClick={load}
          className="flex items-center gap-1.5 px-3 py-2 rounded-lg bg-white border border-slate-300 text-xs font-medium cursor-pointer"
        >
          <RefreshCw className="w-3.5 h-3.5" />
          <span>刷新</span>
        </button>
      </div>

      <div className="bg-white rounded-xl border border-slate-200 p-4 flex flex-wrap gap-3 items-center">
        <div className="relative flex-1 min-w-56">
          <Search className="w-4 h-4 text-slate-400 absolute left-3 top-2.5" />
          <input
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="搜索工单号 / 订单号 / 用户 ID / 摘要..."
            className="w-full pl-9 pr-3 py-2 rounded-lg border border-slate-300 text-xs"
          />
        </div>
        <select
          value={statusFilter}
          onChange={(e) => setStatusFilter(e.target.value)}
          className="px-3 py-2 rounded-lg border border-slate-300 text-xs bg-white"
        >
          <option value="ALL">全部状态</option>
          <option value="ESCALATED">ESCALATED（人工接管）</option>
          <option value="PENDING_APPROVAL">PENDING_APPROVAL（待审批）</option>
          <option value="IN_PROGRESS">IN_PROGRESS</option>
          <option value="WAITING_USER">WAITING_USER</option>
          <option value="RESOLVED">RESOLVED</option>
          <option value="CLOSED">CLOSED</option>
          <option value="CANCELLED">CANCELLED</option>
        </select>
      </div>

      <div className="bg-white rounded-xl border border-slate-200 overflow-x-auto shadow-xs">
        <table className="w-full text-left text-xs">
          <thead className="bg-slate-50 border-b border-slate-200 text-slate-600">
            <tr>
              <th className="px-4 py-3 font-semibold">工单号</th>
              <th className="px-4 py-3 font-semibold">订单号</th>
              <th className="px-4 py-3 font-semibold">用户</th>
              <th className="px-4 py-3 font-semibold">动作类型</th>
              <th className="px-4 py-3 font-semibold">状态</th>
              <th className="px-4 py-3 font-semibold">诉求摘要</th>
              <th className="px-4 py-3 font-semibold">操作</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {items.map((row) => (
              <tr key={row.ticket_id} className="hover:bg-slate-50">
                <td className="px-4 py-3 font-mono font-semibold text-slate-900">
                  {row.ticket_id}
                </td>
                <td className="px-4 py-3 font-mono text-slate-700">{row.order_id}</td>
                <td className="px-4 py-3 text-slate-600">{row.owner_user_id}</td>
                <td className="px-4 py-3 font-mono">{row.action_type}</td>
                <td className="px-4 py-3">
                  <span
                    className={`px-2 py-0.5 rounded-full text-[11px] font-semibold border ${
                      STATUS_COLORS[row.status] || "bg-slate-100"
                    }`}
                  >
                    {row.status}
                  </span>
                </td>
                <td className="px-4 py-3 max-w-xs truncate text-slate-600">{row.summary}</td>
                <td className="px-4 py-3">
                  <button
                    onClick={() => openDetail(row.ticket_id)}
                    className="text-blue-600 hover:underline font-medium cursor-pointer"
                  >
                    查看详情
                  </button>
                </td>
              </tr>
            ))}
            {items.length === 0 && (
              <tr>
                <td colSpan={7} className="px-4 py-8 text-center text-slate-400">
                  暂无匹配工单
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      {/* Detail Drawer */}
      {selected && (
        <div className="fixed inset-0 bg-slate-900/40 flex justify-end z-50">
          <div className="w-full max-w-2xl bg-white h-full overflow-y-auto p-6 shadow-2xl space-y-5">
            <div className="flex items-center justify-between border-b border-slate-200 pb-4">
              <div>
                <h2 className="text-lg font-bold font-mono text-slate-900">
                  {selected.ticket.ticket_id}
                </h2>
                <p className="text-xs text-slate-500">
                  订单 {selected.ticket.order_id} · 用户 {selected.ticket.owner_user_id} · 状态{" "}
                  <strong>{selected.ticket.status}</strong>
                </p>
              </div>
              <button
                onClick={() => setSelected(null)}
                className="p-1.5 rounded-lg hover:bg-slate-100 cursor-pointer"
              >
                <X className="w-5 h-5" />
              </button>
            </div>

            {feedback && (
              <div className="p-3 rounded-lg bg-blue-50 border border-blue-200 text-blue-800 text-xs">
                {feedback}
              </div>
            )}

            {selected.ticket.handoff_summary && (
              <div className="bg-rose-50 border border-rose-200 rounded-xl p-4">
                <h3 className="text-xs font-bold text-rose-800 mb-2">
                  结构化转人工交接摘要 (handoff_summary)
                </h3>
                <pre className="text-[11px] bg-white p-3 rounded-lg border border-rose-100 overflow-x-auto">
                  {JSON.stringify(selected.ticket.handoff_summary, null, 2)}
                </pre>
              </div>
            )}

            {selected.ticket.status === "ESCALATED" && canCloseEscalated && (
              <div className="bg-slate-50 border border-slate-200 rounded-xl p-4 space-y-3">
                <h3 className="text-xs font-bold text-slate-800">人工客服结单</h3>
                <div className="flex gap-2">
                  <select
                    value={closeTarget}
                    onChange={(e) =>
                      setCloseTarget(e.target.value as "CLOSED" | "RESOLVED" | "CANCELLED")
                    }
                    className="px-3 py-2 rounded-lg border border-slate-300 text-xs bg-white"
                  >
                    <option value="CLOSED">直接归档 (CLOSED)</option>
                    <option value="RESOLVED">处理完成待用户确认 (RESOLVED)</option>
                    <option value="CANCELLED">确认撤单作废 (CANCELLED)</option>
                  </select>
                  <input
                    type="text"
                    value={closeNote}
                    onChange={(e) => setCloseNote(e.target.value)}
                    className="flex-1 px-3 py-2 rounded-lg border border-slate-300 text-xs"
                  />
                  <button
                    onClick={handleClose}
                    className="px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 text-white text-xs font-semibold cursor-pointer"
                  >
                    提交结单
                  </button>
                </div>
              </div>
            )}

            <div>
              <h3 className="text-xs font-bold text-slate-700 mb-2">工单消息记录</h3>
              <div className="space-y-2 max-h-72 overflow-y-auto border border-slate-200 rounded-xl p-3 bg-slate-50">
                {selected.messages.map((m) => (
                  <div key={m.message_id} className="bg-white p-2.5 rounded-lg border border-slate-200 text-xs">
                    <div className="flex justify-between text-[11px] text-slate-400 mb-1">
                      <span className="font-semibold text-slate-700">
                        {m.sender_type} ({m.sender_id})
                      </span>
                      <span>{m.created_at}</span>
                    </div>
                    <div className="whitespace-pre-wrap text-slate-800">{m.content}</div>
                  </div>
                ))}
                {selected.messages.length === 0 && (
                  <div className="text-xs text-slate-400 text-center py-4">暂无消息记录</div>
                )}
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
