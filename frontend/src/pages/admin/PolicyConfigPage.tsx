import React, { useEffect, useState } from "react";
import { Save } from "lucide-react";
import { apiRequest, ApiError } from "../../api/client";
import { useAuth } from "../../contexts/AuthContext";

interface PolicyForm {
  tenant_id: string;
  l1_refund_amount_limit: string;
  l1_refund_count_30d_limit: number;
  waiting_user_timeout_hours: number;
  approval_timeout_hours: number;
  resolved_auto_close_hours: number;
  max_stalled_turns: number;
}

export const PolicyConfigPage: React.FC = () => {
  const { operatorSession } = useAuth();
  const isSupervisor = operatorSession?.role === "SUPERVISOR";
  const [form, setForm] = useState<PolicyForm | null>(null);
  const [message, setMessage] = useState<{ type: "ok" | "err"; text: string } | null>(null);

  useEffect(() => {
    void apiRequest<PolicyForm>("/api/v1/operator/policy", { channel: "OPERATOR" }).then(setForm);
  }, []);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!form) return;
    setMessage(null);
    try {
      const updated = await apiRequest<PolicyForm>("/api/v1/operator/policy", {
        method: "PUT",
        channel: "OPERATOR",
        body: {
          l1_refund_amount_limit: Number(form.l1_refund_amount_limit),
          l1_refund_count_30d_limit: Number(form.l1_refund_count_30d_limit),
          waiting_user_timeout_hours: Number(form.waiting_user_timeout_hours),
          approval_timeout_hours: Number(form.approval_timeout_hours),
          resolved_auto_close_hours: Number(form.resolved_auto_close_hours),
          max_stalled_turns: Number(form.max_stalled_turns),
        },
      });
      setForm(updated);
      setMessage({ type: "ok", text: "租户风控与超时策略已落库更新，并写入审计日志。" });
    } catch (err) {
      setMessage({
        type: "err",
        text: err instanceof ApiError ? err.detail : "保存失败",
      });
    }
  };

  if (!form) return <div className="text-sm text-slate-500">正在加载策略配置...</div>;

  return (
    <div className="max-w-2xl space-y-5">
      <div>
        <h1 className="text-2xl font-bold text-slate-900">租户风控与超时策略配置</h1>
        <p className="text-xs text-slate-500 mt-0.5">
          仅 SUPERVISOR 角色可修改阈值，所有变更实时生效并同步记入审计日志（REQ-OPS-05）
        </p>
      </div>

      {!isSupervisor && (
        <div className="p-3 rounded-lg bg-amber-50 border border-amber-200 text-amber-800 text-xs">
          您当前角色为 <strong>{operatorSession?.role}</strong>，仅支持只读查看（修改需 SUPERVISOR 权限）。
        </div>
      )}

      {message && (
        <div
          className={`p-3 rounded-lg text-xs border ${
            message.type === "ok"
              ? "bg-emerald-50 border-emerald-200 text-emerald-800"
              : "bg-rose-50 border-rose-200 text-rose-700"
          }`}
        >
          {message.text}
        </div>
      )}

      <form
        onSubmit={handleSubmit}
        className="bg-white rounded-xl border border-slate-200 p-6 shadow-xs space-y-4 text-sm"
      >
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
          <label className="block">
            <span className="text-xs font-semibold text-slate-600">L1 单笔自动退款上限（元）</span>
            <input
              type="number"
              step="0.01"
              min="0"
              disabled={!isSupervisor}
              value={form.l1_refund_amount_limit}
              onChange={(e) => setForm({ ...form, l1_refund_amount_limit: e.target.value })}
              className="mt-1 w-full px-3 py-2 rounded-lg border border-slate-300 disabled:bg-slate-100"
            />
          </label>
          <label className="block">
            <span className="text-xs font-semibold text-slate-600">近 30 天 L1 自动退频次上限</span>
            <input
              type="number"
              min="0"
              disabled={!isSupervisor}
              value={form.l1_refund_count_30d_limit}
              onChange={(e) =>
                setForm({ ...form, l1_refund_count_30d_limit: Number(e.target.value) })
              }
              className="mt-1 w-full px-3 py-2 rounded-lg border border-slate-300 disabled:bg-slate-100"
            />
          </label>
          <label className="block">
            <span className="text-xs font-semibold text-slate-600">WAITING_USER 超时撤单（小时）</span>
            <input
              type="number"
              min="1"
              disabled={!isSupervisor}
              value={form.waiting_user_timeout_hours}
              onChange={(e) =>
                setForm({ ...form, waiting_user_timeout_hours: Number(e.target.value) })
              }
              className="mt-1 w-full px-3 py-2 rounded-lg border border-slate-300 disabled:bg-slate-100"
            />
          </label>
          <label className="block">
            <span className="text-xs font-semibold text-slate-600">PENDING_APPROVAL 超时升级（小时）</span>
            <input
              type="number"
              min="1"
              disabled={!isSupervisor}
              value={form.approval_timeout_hours}
              onChange={(e) =>
                setForm({ ...form, approval_timeout_hours: Number(e.target.value) })
              }
              className="mt-1 w-full px-3 py-2 rounded-lg border border-slate-300 disabled:bg-slate-100"
            />
          </label>
          <label className="block">
            <span className="text-xs font-semibold text-slate-600">RESOLVED 自动归档（小时）</span>
            <input
              type="number"
              min="1"
              disabled={!isSupervisor}
              value={form.resolved_auto_close_hours}
              onChange={(e) =>
                setForm({ ...form, resolved_auto_close_hours: Number(e.target.value) })
              }
              className="mt-1 w-full px-3 py-2 rounded-lg border border-slate-300 disabled:bg-slate-100"
            />
          </label>
          <label className="block">
            <span className="text-xs font-semibold text-slate-600">连续无进展转人工轮次上限</span>
            <input
              type="number"
              min="1"
              disabled={!isSupervisor}
              value={form.max_stalled_turns}
              onChange={(e) => setForm({ ...form, max_stalled_turns: Number(e.target.value) })}
              className="mt-1 w-full px-3 py-2 rounded-lg border border-slate-300 disabled:bg-slate-100"
            />
          </label>
        </div>

        {isSupervisor && (
          <button
            type="submit"
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 text-white text-xs font-semibold cursor-pointer"
          >
            <Save className="w-3.5 h-3.5" />
            <span>保存策略配置</span>
          </button>
        )}
      </form>
    </div>
  );
};
