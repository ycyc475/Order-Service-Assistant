import React, { useCallback, useEffect, useState } from "react";
import {
  BarChart,
  Bar,
  XAxis,
  YAxis,
  Tooltip,
  ResponsiveContainer,
  Cell,
} from "recharts";
import { RefreshCw, ShieldAlert, Headset, CheckCircle2, Clock, Database } from "lucide-react";
import { apiRequest, ApiError } from "../../api/client";

interface OverviewData {
  tenant_id: string;
  dev_mode: boolean;
  kpis: {
    total_tickets: number;
    pending_approvals: number;
    escalated_tickets: number;
    l1_auto_resolution_rate: number;
    timeout_warning_count: number;
  };
  status_distribution: Record<string, number>;
  funds: {
    total_paid: string;
    total_refunded: string;
    total_pending_refund: string;
    total_refundable_balance: string;
  };
}

const CHART_COLORS: Record<string, string> = {
  OPEN: "#0284c7",
  IN_PROGRESS: "#2563eb",
  WAITING_USER: "#d97706",
  PENDING_APPROVAL: "#ea580c",
  ESCALATED: "#e11d48",
  RESOLVED: "#059669",
  CLOSED: "#64748b",
  CANCELLED: "#94a3b8",
};

export const OverviewPage: React.FC = () => {
  const [data, setData] = useState<OverviewData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [seedMsg, setSeedMsg] = useState<string | null>(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      const res = await apiRequest<OverviewData>("/api/v1/operator/dashboard/overview", {
        channel: "OPERATOR",
      });
      setData(res);
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "加载总览数据失败");
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const handleSeed = async () => {
    try {
      const res = await apiRequest<{ seeded_orders: string[] }>("/api/v1/dev/seed", {
        method: "POST",
      });
      setSeedMsg(`已预置演示订单：${res.seeded_orders.join(", ")}`);
      await load();
    } catch (err) {
      setSeedMsg(err instanceof ApiError ? err.detail : "Dev Seed 未开启");
    }
  };

  if (error) {
    return <div className="p-4 rounded-lg bg-rose-50 text-rose-700 text-sm">{error}</div>;
  }
  if (!data) {
    return <div className="text-sm text-slate-500">正在加载总览数据...</div>;
  }

  const chartData = Object.entries(data.status_distribution).map(([status, count]) => ({
    status,
    count,
  }));

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between flex-wrap gap-3">
        <div>
          <h1 className="text-2xl font-bold text-slate-900">运营总览仪表盘</h1>
          <p className="text-xs text-slate-500 mt-0.5">
            租户 {data.tenant_id} 实时工单健康度、自动化闭环率与资金安全守恒视图
          </p>
        </div>
        <div className="flex items-center gap-2">
          {data.dev_mode && (
            <button
              onClick={handleSeed}
              className="flex items-center gap-1.5 px-3 py-2 rounded-lg bg-slate-800 hover:bg-slate-700 text-white text-xs font-medium cursor-pointer"
            >
              <Database className="w-3.5 h-3.5" />
              <span>预置演示数据 (Dev Seed)</span>
            </button>
          )}
          <button
            onClick={load}
            className="flex items-center gap-1.5 px-3 py-2 rounded-lg bg-white border border-slate-300 hover:bg-slate-50 text-slate-700 text-xs font-medium cursor-pointer"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            <span>刷新</span>
          </button>
        </div>
      </div>

      {seedMsg && (
        <div className="p-3 rounded-lg bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs">
          {seedMsg}
        </div>
      )}

      {/* KPI Cards */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        <div className="bg-white rounded-xl border border-slate-200 p-5 shadow-xs">
          <div className="flex items-center justify-between text-xs font-semibold text-slate-500">
            <span>待审批 L2 工单</span>
            <ShieldAlert className="w-4 h-4 text-orange-500" />
          </div>
          <div className="text-3xl font-bold text-orange-600 mt-2">
            {data.kpis.pending_approvals}
          </div>
          <div className="text-xs text-slate-400 mt-1">HITL 挂起等待人工裁决</div>
        </div>

        <div className="bg-white rounded-xl border border-slate-200 p-5 shadow-xs">
          <div className="flex items-center justify-between text-xs font-semibold text-slate-500">
            <span>人工接管队列</span>
            <Headset className="w-4 h-4 text-rose-500" />
          </div>
          <div className="text-3xl font-bold text-rose-600 mt-2">
            {data.kpis.escalated_tickets}
          </div>
          <div className="text-xs text-slate-400 mt-1">ESCALATED 严格隔离态</div>
        </div>

        <div className="bg-white rounded-xl border border-slate-200 p-5 shadow-xs">
          <div className="flex items-center justify-between text-xs font-semibold text-slate-500">
            <span>L1 自动闭环率</span>
            <CheckCircle2 className="w-4 h-4 text-emerald-500" />
          </div>
          <div className="text-3xl font-bold text-emerald-600 mt-2">
            {data.kpis.l1_auto_resolution_rate}%
          </div>
          <div className="text-xs text-slate-400 mt-1">
            总工单数：{data.kpis.total_tickets}
          </div>
        </div>

        <div className="bg-white rounded-xl border border-slate-200 p-5 shadow-xs">
          <div className="flex items-center justify-between text-xs font-semibold text-slate-500">
            <span>超时临期预警</span>
            <Clock className="w-4 h-4 text-amber-500" />
          </div>
          <div className="text-3xl font-bold text-amber-600 mt-2">
            {data.kpis.timeout_warning_count}
          </div>
          <div className="text-xs text-slate-400 mt-1">临近 24h 审批 / 72h 等待阈值</div>
        </div>
      </div>

      {/* 8-State Chart & Funds Summary */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div className="lg:col-span-2 bg-white rounded-xl border border-slate-200 p-5 shadow-xs">
          <h2 className="text-sm font-bold text-slate-800 mb-4">工单 8 态实时分布</h2>
          <div className="h-64">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={chartData}>
                <XAxis dataKey="status" tick={{ fontSize: 11 }} />
                <YAxis allowDecimals={false} tick={{ fontSize: 11 }} />
                <Tooltip />
                <Bar dataKey="count" radius={[6, 6, 0, 0]}>
                  {chartData.map((entry) => (
                    <Cell key={entry.status} fill={CHART_COLORS[entry.status] || "#2563eb"} />
                  ))}
                </Bar>
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>

        <div className="bg-white rounded-xl border border-slate-200 p-5 shadow-xs flex flex-col justify-between">
          <div>
            <h2 className="text-sm font-bold text-slate-800 mb-4">资金守恒总览 (INV-08)</h2>
            <div className="space-y-3 text-sm">
              <div className="flex justify-between py-2 border-b border-slate-100">
                <span className="text-slate-500">订单实付总额</span>
                <span className="font-mono font-semibold text-slate-900">
                  ¥{data.funds.total_paid}
                </span>
              </div>
              <div className="flex justify-between py-2 border-b border-slate-100">
                <span className="text-slate-500">已成功退款总额</span>
                <span className="font-mono font-semibold text-emerald-700">
                  ¥{data.funds.total_refunded}
                </span>
              </div>
              <div className="flex justify-between py-2 border-b border-slate-100">
                <span className="text-slate-500">审批在途冻结额</span>
                <span className="font-mono font-semibold text-orange-600">
                  ¥{data.funds.total_pending_refund}
                </span>
              </div>
              <div className="flex justify-between py-2">
                <span className="text-slate-500">剩余可退余额</span>
                <span className="font-mono font-bold text-blue-700">
                  ¥{data.funds.total_refundable_balance}
                </span>
              </div>
            </div>
          </div>
          <p className="text-[11px] text-slate-400 mt-4">
            数据库层 CHECK 约束强制保障：已退 + 在途冻结 ≤ 实付总额。
          </p>
        </div>
      </div>
    </div>
  );
};
