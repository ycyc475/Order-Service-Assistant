import React, { useCallback, useEffect, useState } from "react";
import { RefreshCw, Check, X, AlertTriangle } from "lucide-react";
import { apiRequest, ApiError } from "../../api/client";

interface ApprovalItem {
  approval_id: string;
  ticket_id: string;
  order_id: string;
  action_type: string;
  action_payload_snapshot: Record<string, unknown>;
  order_state_snapshot: Record<string, unknown>;
  risk_reasons: string[];
  status: string;
  approver_id: string | null;
  decision_reason: string | null;
  created_at: string;
  expires_at: string;
}

export const ApprovalsPage: React.FC = () => {
  const [filter, setFilter] = useState<"PENDING" | "ALL">("PENDING");
  const [items, setItems] = useState<ApprovalItem[]>([]);
  const [reasons, setReasons] = useState<Record<string, string>>({});
  const [feedback, setFeedback] = useState<{ type: "ok" | "err"; text: string } | null>(null);

  const load = useCallback(async () => {
    try {
      const res = await apiRequest<{ items: ApprovalItem[] }>(
        `/api/v1/operator/approvals?status=${filter}`,
        { channel: "OPERATOR" },
      );
      setItems(res.items);
    } catch (err) {
      setFeedback({
        type: "err",
        text: err instanceof ApiError ? err.detail : "加载审批队列失败",
      });
    }
  }, [filter]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleDecision = async (approvalId: string, decision: "APPROVED" | "REJECTED") => {
    setFeedback(null);
    const reason = (reasons[approvalId] || "").trim() || (decision === "APPROVED" ? "核验通过" : "风险不符合条件");
    try {
      const res = await apiRequest<{
        ticket_id: string;
        ticket_status: string;
        approval_status: string;
        notification: string;
      }>(`/api/v1/operator/approvals/${approvalId}/decision`, {
        method: "POST",
        channel: "OPERATOR",
        body: { decision, reason },
      });
      setFeedback({
        type: "ok",
        text: `审批完成：工单 ${res.ticket_id} → ${res.ticket_status}（审批态：${res.approval_status}）。通知：${res.notification}`,
      });
      await load();
    } catch (err) {
      setFeedback({
        type: "err",
        text: err instanceof ApiError ? `拦截 (${err.status})：${err.detail}` : "审批提交失败",
      });
    }
  };

  return (
    <div className="space-y-5">
      <div className="flex items-center justify-between flex-wrap gap-3">
        <div>
          <h1 className="text-2xl font-bold text-slate-900">L2 人工审批工作台</h1>
          <p className="text-xs text-slate-500 mt-0.5">
            批准后自动执行订单状态漂移复核（REQ-ACT-06）；严禁自提自批（403）与重复裁决（409）
          </p>
        </div>
        <div className="flex items-center gap-2">
          <div className="inline-flex rounded-lg border border-slate-300 bg-white p-0.5 text-xs">
            <button
              onClick={() => setFilter("PENDING")}
              className={`px-3 py-1.5 rounded-md font-medium cursor-pointer ${
                filter === "PENDING" ? "bg-blue-600 text-white" : "text-slate-600"
              }`}
            >
              待审批
            </button>
            <button
              onClick={() => setFilter("ALL")}
              className={`px-3 py-1.5 rounded-md font-medium cursor-pointer ${
                filter === "ALL" ? "bg-blue-600 text-white" : "text-slate-600"
              }`}
            >
              全部历史
            </button>
          </div>
          <button
            onClick={load}
            className="flex items-center gap-1.5 px-3 py-2 rounded-lg bg-white border border-slate-300 text-xs font-medium cursor-pointer"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            <span>刷新</span>
          </button>
        </div>
      </div>

      {feedback && (
        <div
          className={`p-3 rounded-lg text-sm border ${
            feedback.type === "ok"
              ? "bg-emerald-50 border-emerald-200 text-emerald-800"
              : "bg-rose-50 border-rose-200 text-rose-700"
          }`}
        >
          {feedback.text}
        </div>
      )}

      {items.length === 0 ? (
        <div className="bg-white rounded-xl border border-slate-200 p-10 text-center text-sm text-slate-400">
          当前没有匹配的审批单
        </div>
      ) : (
        <div className="space-y-4">
          {items.map((item) => (
            <div key={item.approval_id} className="bg-white rounded-xl border border-slate-200 p-5 shadow-xs space-y-4">
              <div className="flex items-center justify-between flex-wrap gap-2">
                <div className="flex items-center gap-2">
                  <span className="px-2.5 py-0.5 rounded-full text-xs font-semibold bg-orange-100 text-orange-800">
                    {item.action_type}
                  </span>
                  <span className="font-mono text-sm font-bold text-slate-900">
                    {item.ticket_id}
                  </span>
                  <span className="text-xs text-slate-500">订单：{item.order_id}</span>
                </div>
                <span className="px-2.5 py-0.5 rounded-full text-xs font-semibold bg-slate-100 text-slate-700">
                  {item.status}
                </span>
              </div>

              <div className="flex items-center gap-2 flex-wrap">
                <AlertTriangle className="w-4 h-4 text-amber-500 shrink-0" />
                <span className="text-xs font-semibold text-slate-600">触发风控规则：</span>
                {item.risk_reasons.map((r) => (
                  <span
                    key={r}
                    className="px-2 py-0.5 rounded bg-amber-50 border border-amber-200 text-amber-800 text-xs font-mono"
                  >
                    {r}
                  </span>
                ))}
              </div>

              <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-xs">
                <div className="bg-slate-50 rounded-lg p-3 border border-slate-200">
                  <div className="font-semibold text-slate-600 mb-1">冻结动作参数快照</div>
                  <pre className="overflow-x-auto text-[11px] text-slate-800">
                    {JSON.stringify(item.action_payload_snapshot, null, 2)}
                  </pre>
                </div>
                <div className="bg-slate-50 rounded-lg p-3 border border-slate-200">
                  <div className="font-semibold text-slate-600 mb-1">提交审批时订单状态快照</div>
                  <pre className="overflow-x-auto text-[11px] text-slate-800">
                    {JSON.stringify(item.order_state_snapshot, null, 2)}
                  </pre>
                </div>
              </div>

              {item.status === "PENDING" ? (
                <div className="flex items-center gap-2 flex-wrap pt-2 border-t border-slate-100">
                  <input
                    type="text"
                    value={reasons[item.approval_id] ?? ""}
                    onChange={(e) =>
                      setReasons((prev) => ({ ...prev, [item.approval_id]: e.target.value }))
                    }
                    placeholder="填写审批意见（批准或拒绝原因）"
                    className="flex-1 min-w-56 px-3 py-2 rounded-lg border border-slate-300 text-xs focus:outline-none focus:ring-2 focus:ring-blue-500"
                  />
                  <button
                    onClick={() => handleDecision(item.approval_id, "APPROVED")}
                    className="flex items-center gap-1 px-4 py-2 rounded-lg bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-semibold cursor-pointer"
                  >
                    <Check className="w-3.5 h-3.5" />
                    <span>批准并执行</span>
                  </button>
                  <button
                    onClick={() => handleDecision(item.approval_id, "REJECTED")}
                    className="flex items-center gap-1 px-4 py-2 rounded-lg bg-rose-600 hover:bg-rose-700 text-white text-xs font-semibold cursor-pointer"
                  >
                    <X className="w-3.5 h-3.5" />
                    <span>拒绝并回流</span>
                  </button>
                </div>
              ) : (
                <div className="text-xs text-slate-500 pt-2 border-t border-slate-100">
                  审批人：{item.approver_id || "-"} · 意见：{item.decision_reason || "-"}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
};
