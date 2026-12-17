import React, { useCallback, useEffect, useState } from "react";
import { RefreshCw } from "lucide-react";
import { apiRequest } from "../../api/client";

interface AuditRow {
  audit_id: string;
  timestamp: string;
  actor_type: string;
  actor_id: string;
  ticket_id: string | null;
  order_id: string | null;
  action_type: string;
  from_state: string | null;
  to_state: string | null;
  risk_level: string | null;
  decision_result: string;
  reason: string;
}

export const AuditLogsPage: React.FC = () => {
  const [ticketId, setTicketId] = useState("");
  const [orderId, setOrderId] = useState("");
  const [actorType, setActorType] = useState("ALL");
  const [decisionResult, setDecisionResult] = useState("ALL");
  const [items, setItems] = useState<AuditRow[]>([]);

  const load = useCallback(async () => {
    const params = new URLSearchParams();
    if (ticketId.trim()) params.set("ticket_id", ticketId.trim());
    if (orderId.trim()) params.set("order_id", orderId.trim());
    if (actorType !== "ALL") params.set("actor_type", actorType);
    if (decisionResult !== "ALL") params.set("decision_result", decisionResult);

    const res = await apiRequest<{ items: AuditRow[] }>(
      `/api/v1/operator/audit-logs?${params.toString()}`,
      { channel: "OPERATOR" },
    );
    setItems(res.items);
  }, [ticketId, orderId, actorType, decisionResult]);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <div className="space-y-5">
      <div className="flex items-center justify-between flex-wrap gap-3">
        <div>
          <h1 className="text-2xl font-bold text-slate-900">全链路脱敏审计日志中心</h1>
          <p className="text-xs text-slate-500 mt-0.5">
            Append-Only 不可篡改审计追踪（自动脱敏密钥、令牌与手机号）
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

      <div className="bg-white rounded-xl border border-slate-200 p-4 flex flex-wrap gap-3">
        <input
          type="text"
          value={ticketId}
          onChange={(e) => setTicketId(e.target.value)}
          placeholder="工单号 TKT-..."
          className="px-3 py-2 rounded-lg border border-slate-300 text-xs"
        />
        <input
          type="text"
          value={orderId}
          onChange={(e) => setOrderId(e.target.value)}
          placeholder="订单号 ORD-..."
          className="px-3 py-2 rounded-lg border border-slate-300 text-xs"
        />
        <select
          value={actorType}
          onChange={(e) => setActorType(e.target.value)}
          className="px-3 py-2 rounded-lg border border-slate-300 text-xs bg-white"
        >
          <option value="ALL">全部操作主体</option>
          <option value="USER">USER</option>
          <option value="AGENT">AGENT</option>
          <option value="SYSTEM">SYSTEM</option>
          <option value="HUMAN_OPERATOR">HUMAN_OPERATOR</option>
        </select>
        <select
          value={decisionResult}
          onChange={(e) => setDecisionResult(e.target.value)}
          className="px-3 py-2 rounded-lg border border-slate-300 text-xs bg-white"
        >
          <option value="ALL">全部裁决结果</option>
          <option value="EXECUTED">EXECUTED</option>
          <option value="ALLOWED">ALLOWED</option>
          <option value="PENDING_APPROVAL">PENDING_APPROVAL</option>
          <option value="DENIED">DENIED</option>
          <option value="DRIFT_ABORTED">DRIFT_ABORTED</option>
          <option value="ESCALATED">ESCALATED</option>
          <option value="REPLAYED">REPLAYED</option>
        </select>
      </div>

      <div className="bg-white rounded-xl border border-slate-200 overflow-x-auto shadow-xs">
        <table className="w-full text-left text-xs">
          <thead className="bg-slate-50 border-b border-slate-200 text-slate-600">
            <tr>
              <th className="px-3 py-2.5">时间</th>
              <th className="px-3 py-2.5">操作主体</th>
              <th className="px-3 py-2.5">动作 / 风险</th>
              <th className="px-3 py-2.5">工单 / 订单</th>
              <th className="px-3 py-2.5">状态迁移</th>
              <th className="px-3 py-2.5">结果</th>
              <th className="px-3 py-2.5">原因</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {items.map((row) => (
              <tr key={row.audit_id} className="hover:bg-slate-50">
                <td className="px-3 py-2 text-slate-500 whitespace-nowrap">{row.timestamp}</td>
                <td className="px-3 py-2 font-mono">
                  {row.actor_type}:{row.actor_id}
                </td>
                <td className="px-3 py-2 font-mono">
                  {row.action_type}{" "}
                  <span className="text-slate-400">[{row.risk_level || "NONE"}]</span>
                </td>
                <td className="px-3 py-2 font-mono text-slate-600">
                  {row.ticket_id || "-"} / {row.order_id || "-"}
                </td>
                <td className="px-3 py-2 font-mono">
                  {row.from_state || "-"} → {row.to_state || "-"}
                </td>
                <td className="px-3 py-2 font-mono font-semibold">{row.decision_result}</td>
                <td className="px-3 py-2 text-slate-700 max-w-md">{row.reason}</td>
              </tr>
            ))}
            {items.length === 0 && (
              <tr>
                <td colSpan={7} className="px-3 py-8 text-center text-slate-400">
                  暂无审计日志记录
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
};
