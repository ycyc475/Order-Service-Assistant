import React, { useCallback, useEffect, useState } from "react";
import { RefreshCw, Truck, PackageCheck, ShieldAlert, MapPin, X } from "lucide-react";
import { apiRequest, ApiError } from "../../api/client";

interface OrderItem {
  sku?: string;
  name: string;
  category?: string;
  spec?: string;
  quantity?: number;
  unit_price?: string;
}

interface ShippingAddress {
  recipient_name?: string;
  phone?: string;
  province?: string;
  city?: string;
  district?: string;
  detail_address?: string;
  detail?: string;
}

interface OrderRow {
  order_id: string;
  owner_user_id: string;
  order_status: string;
  paid_amount: string;
  refunded_amount: string;
  pending_refund_amount: string;
  refundable_balance: string;
  risk_flagged: boolean;
  risk_flag_reason: string | null;
  items?: OrderItem[];
  shipping_address?: ShippingAddress;
  logistics_info?: {
    carrier?: string;
    tracking_no?: string;
    events?: Array<{ time?: string; desc?: string }>;
  };
  version: number;
}

interface RefundRow {
  refund_id: string;
  order_id: string;
  ticket_id: string;
  owner_user_id: string;
  amount: string;
  execution_mode: string;
  status: string;
  created_at: string;
}

function formatAddress(addr?: ShippingAddress): string {
  if (!addr) return "暂无收货地址";
  const loc = [addr.province, addr.city, addr.district, addr.detail_address || addr.detail]
    .filter(Boolean)
    .join("");
  const person = [addr.recipient_name, addr.phone].filter(Boolean).join(" · ");
  return [person, loc].filter(Boolean).join(" | ") || "暂无收货地址";
}

export const OrdersLedgerPage: React.FC = () => {
  const [devMode, setDevMode] = useState(false);
  const [orders, setOrders] = useState<OrderRow[]>([]);
  const [ledgers, setLedgers] = useState<RefundRow[]>([]);
  const [notice, setNotice] = useState<string | null>(null);
  const [shipModalOrder, setShipModalOrder] = useState<OrderRow | null>(null);
  const [shipCarrier, setShipCarrier] = useState("顺丰速运");
  const [shipTrackingNo, setShipTrackingNo] = useState("");
  const [submittingShip, setSubmittingShip] = useState(false);

  const load = useCallback(async () => {
    const res = await apiRequest<{
      dev_mode: boolean;
      orders: OrderRow[];
      refund_ledger: RefundRow[];
    }>("/api/v1/operator/orders", { channel: "OPERATOR" });
    setDevMode(res.dev_mode);
    setOrders(res.orders);
    setLedgers(res.refund_ledger);
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const openShipModal = (order: OrderRow) => {
    setShipModalOrder(order);
    setShipCarrier(order.logistics_info?.carrier || "顺丰速运");
    setShipTrackingNo(order.logistics_info?.tracking_no || `SF-${order.order_id}`);
  };

  const simulate = async (
    orderId: string,
    action: "SHIP" | "DELIVER" | "TOGGLE_RISK",
    extra?: { carrier?: string; tracking_no?: string },
  ) => {
    setNotice(null);
    try {
      const res = await apiRequest<{
        order_id: string;
        order_status: string;
        risk_flagged: boolean;
        version: number;
        notified_thread_id?: string | null;
        resolved_ticket_ids?: string[];
      }>(`/api/v1/dev/orders/${orderId}/simulate`, {
        method: "POST",
        channel: "OPERATOR",
        body: { action, ...extra },
      });
      const pushHint = res.notified_thread_id
        ? `，已主动推送消息至用户会话 (${res.notified_thread_id})`
        : "";
      const resolvedHint =
        res.resolved_ticket_ids && res.resolved_ticket_ids.length > 0
          ? `，并自动完结关联催货工单 (${res.resolved_ticket_ids.join(", ")})`
          : "";
      setNotice(
        `已完成 ${res.order_id}：状态=${res.order_status}，风控=${res.risk_flagged ? "是" : "否"}，版本=v${res.version}${pushHint}${resolvedHint}（已记入审计日志）`,
      );
      await load();
    } catch (err) {
      setNotice(err instanceof ApiError ? err.detail : "模拟变更失败");
    }
  };

  const handleConfirmShip = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!shipModalOrder) return;
    setSubmittingShip(true);
    try {
      await simulate(shipModalOrder.order_id, "SHIP", {
        carrier: shipCarrier.trim(),
        tracking_no: shipTrackingNo.trim(),
      });
      setShipModalOrder(null);
    } finally {
      setSubmittingShip(false);
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between flex-wrap gap-3">
        <div>
          <h1 className="text-2xl font-bold text-slate-900">订单与退款流水台账</h1>
          <p className="text-xs text-slate-500 mt-0.5">
            实时监控资金守恒（已退 + 审批冻结 ≤ 实付）；带“风控拦截”标记的订单所有写操作强制走 L2 人工审批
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

      {notice && (
        <div className="p-3 rounded-lg bg-blue-50 border border-blue-200 text-blue-800 text-xs">
          {notice}
        </div>
      )}

      <div className="bg-white rounded-xl border border-slate-200 overflow-x-auto shadow-xs">
        <table className="w-full text-left text-xs">
          <thead className="bg-slate-50 border-b border-slate-200 text-slate-600">
            <tr>
              <th className="px-4 py-3 font-semibold">订单号</th>
              <th className="px-4 py-3 font-semibold">商品明细</th>
              <th className="px-4 py-3 font-semibold">归属用户与收货信息</th>
              <th className="px-4 py-3 font-semibold">状态 / 版本</th>
              <th className="px-4 py-3 font-semibold">实付 / 已退 / 冻结 / 可退余额</th>
              <th className="px-4 py-3 font-semibold">风控标记</th>
              {devMode && <th className="px-4 py-3 font-semibold">开发态状态模拟</th>}
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {orders.map((o) => (
              <tr key={o.order_id} className="hover:bg-slate-50">
                <td className="px-4 py-3 font-mono font-bold text-slate-900">{o.order_id}</td>
                <td className="px-4 py-3 text-slate-700 max-w-xs">
                  {o.items && o.items.length > 0 ? (
                    <div className="space-y-0.5">
                      {o.items.map((it, idx) => (
                        <div key={`${o.order_id}-item-${idx}`}>
                          <span className="font-medium">{it.name}</span>
                          {it.spec && <span className="text-slate-400 ml-1">({it.spec})</span>}
                          <span className="text-slate-500 ml-1">×{it.quantity ?? 1}</span>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <span className="text-slate-400">-</span>
                  )}
                </td>
                <td className="px-4 py-3 text-slate-600 max-w-xs">
                  <div className="font-mono text-[11px] font-semibold text-slate-700">
                    {o.owner_user_id}
                  </div>
                  <div className="text-[11px] text-slate-500 truncate" title={formatAddress(o.shipping_address)}>
                    {formatAddress(o.shipping_address)}
                  </div>
                </td>
                <td className="px-4 py-3 font-mono">
                  <span className="px-2 py-0.5 rounded bg-slate-100 text-slate-800 font-semibold">
                    {o.order_status}
                  </span>
                  <span className="ml-1.5 text-slate-400">v{o.version}</span>
                </td>
                <td className="px-4 py-3 font-mono whitespace-nowrap">
                  ¥{o.paid_amount} / <span className="text-emerald-700">¥{o.refunded_amount}</span>{" "}
                  / <span className="text-orange-600">¥{o.pending_refund_amount}</span> /{" "}
                  <strong className="text-blue-700">¥{o.refundable_balance}</strong>
                </td>
                <td className="px-4 py-3">
                  {o.risk_flagged ? (
                    <div className="space-y-0.5">
                      <span className="px-2 py-0.5 rounded bg-rose-100 text-rose-700 font-semibold inline-block">
                        风控拦截 (强制L2)
                      </span>
                      {o.risk_flag_reason && (
                        <div className="text-[10px] text-rose-600">{o.risk_flag_reason}</div>
                      )}
                    </div>
                  ) : (
                    <span className="text-slate-400">正常</span>
                  )}
                </td>
                {devMode && (
                  <td className="px-4 py-3">
                    <div className="flex items-center gap-1.5 flex-wrap">
                      <button
                        onClick={() => openShipModal(o)}
                        className="inline-flex items-center gap-1 px-2 py-1 rounded bg-sky-50 hover:bg-sky-100 text-sky-700 border border-sky-200 cursor-pointer"
                      >
                        <Truck className="w-3 h-3" /> 模拟发货
                      </button>
                      <button
                        onClick={() => void simulate(o.order_id, "DELIVER")}
                        className="inline-flex items-center gap-1 px-2 py-1 rounded bg-emerald-50 hover:bg-emerald-100 text-emerald-700 border border-emerald-200 cursor-pointer"
                      >
                        <PackageCheck className="w-3 h-3" /> 模拟签收
                      </button>
                      <button
                        onClick={() => void simulate(o.order_id, "TOGGLE_RISK")}
                        className="inline-flex items-center gap-1 px-2 py-1 rounded bg-rose-50 hover:bg-rose-100 text-rose-700 border border-rose-200 cursor-pointer"
                      >
                        <ShieldAlert className="w-3 h-3" /> 切换风控
                      </button>
                    </div>
                  </td>
                )}
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* Shipping Confirmation Modal */}
      {shipModalOrder && (
        <div className="fixed inset-0 bg-slate-900/45 flex items-center justify-center p-4 z-50">
          <div className="w-full max-w-lg bg-white rounded-2xl shadow-2xl border border-slate-200 p-6 space-y-4">
            <div className="flex items-center justify-between border-b border-slate-100 pb-3">
              <div>
                <h2 className="text-base font-bold text-slate-900">确认模拟发货并推送通知</h2>
                <p className="text-xs text-slate-500 mt-0.5">
                  订单号：<span className="font-mono font-semibold">{shipModalOrder.order_id}</span>
                </p>
              </div>
              <button
                onClick={() => setShipModalOrder(null)}
                className="p-1 rounded-lg hover:bg-slate-100 cursor-pointer"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="bg-slate-50 border border-slate-200 rounded-xl p-3.5 text-xs space-y-2">
              <div className="font-semibold text-slate-700">发货商品</div>
              <div className="text-slate-800">
                {shipModalOrder.items && shipModalOrder.items.length > 0
                  ? shipModalOrder.items
                      .map((it) => `${it.name}${it.spec ? `（${it.spec}）` : ""} ×${it.quantity ?? 1}`)
                      .join("、")
                  : "默认商品"}
              </div>
              <div className="font-semibold text-slate-700 pt-1 flex items-center gap-1">
                <MapPin className="w-3.5 h-3.5 text-blue-600" />
                <span>用户收货信息（自动带出）</span>
              </div>
              <div className="bg-white rounded-lg border border-slate-200 p-2.5 text-slate-700 space-y-1">
                <div>
                  收货人：
                  <strong>{shipModalOrder.shipping_address?.recipient_name || "未登记"}</strong>
                  <span className="ml-3">
                    电话：<strong>{shipModalOrder.shipping_address?.phone || "未登记"}</strong>
                  </span>
                </div>
                <div>
                  地址：
                  {[
                    shipModalOrder.shipping_address?.province,
                    shipModalOrder.shipping_address?.city,
                    shipModalOrder.shipping_address?.district,
                    shipModalOrder.shipping_address?.detail_address ||
                      shipModalOrder.shipping_address?.detail,
                  ]
                    .filter(Boolean)
                    .join("") || "暂无地址"}
                </div>
              </div>
            </div>

            <form onSubmit={handleConfirmShip} className="space-y-3 text-xs">
              <div className="grid grid-cols-2 gap-3">
                <label className="block">
                  <span className="font-semibold text-slate-600">承运商</span>
                  <input
                    type="text"
                    required
                    value={shipCarrier}
                    onChange={(e) => setShipCarrier(e.target.value)}
                    className="mt-1 w-full px-3 py-2 rounded-lg border border-slate-300"
                  />
                </label>
                <label className="block">
                  <span className="font-semibold text-slate-600">运单号</span>
                  <input
                    type="text"
                    required
                    value={shipTrackingNo}
                    onChange={(e) => setShipTrackingNo(e.target.value)}
                    className="mt-1 w-full px-3 py-2 rounded-lg border border-slate-300 font-mono"
                  />
                </label>
              </div>
              <div className="flex justify-end gap-2 pt-2">
                <button
                  type="button"
                  onClick={() => setShipModalOrder(null)}
                  className="px-4 py-2 rounded-lg bg-slate-100 hover:bg-slate-200 text-slate-700 font-medium cursor-pointer"
                >
                  取消
                </button>
                <button
                  type="submit"
                  disabled={submittingShip}
                  className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 text-white font-semibold disabled:opacity-50 cursor-pointer"
                >
                  <Truck className="w-3.5 h-3.5" />
                  <span>{submittingShip ? "发货中..." : "确认发货并推送给用户"}</span>
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      <div className="bg-white rounded-xl border border-slate-200 p-5 shadow-xs">
        <h2 className="text-sm font-bold text-slate-800 mb-3">退款流水台账 (refund_ledger)</h2>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="bg-slate-50 border-b border-slate-200 text-slate-600">
              <tr>
                <th className="px-3 py-2">时间</th>
                <th className="px-3 py-2">订单号</th>
                <th className="px-3 py-2">工单号</th>
                <th className="px-3 py-2">退款额</th>
                <th className="px-3 py-2">执行模式</th>
                <th className="px-3 py-2">状态</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {ledgers.map((r) => (
                <tr key={r.refund_id}>
                  <td className="px-3 py-2 text-slate-500">{r.created_at}</td>
                  <td className="px-3 py-2 font-mono">{r.order_id}</td>
                  <td className="px-3 py-2 font-mono">{r.ticket_id}</td>
                  <td className="px-3 py-2 font-mono font-semibold text-emerald-700">
                    ¥{r.amount}
                  </td>
                  <td className="px-3 py-2 font-mono">{r.execution_mode}</td>
                  <td className="px-3 py-2 font-mono">{r.status}</td>
                </tr>
              ))}
              {ledgers.length === 0 && (
                <tr>
                  <td colSpan={6} className="px-3 py-6 text-center text-slate-400">
                    暂无退款流水记录
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
};
