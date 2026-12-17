import React from "react";
import { NavLink, Outlet, useNavigate, Link } from "react-router-dom";
import {
  LayoutDashboard,
  ShieldAlert,
  Ticket as TicketIcon,
  ReceiptText,
  SlidersHorizontal,
  ScrollText,
  LogOut,
  MessageSquare,
} from "lucide-react";
import { useAuth } from "../../contexts/AuthContext";

const NAV_ITEMS = [
  { to: "/admin/overview", label: "总览仪表盘", icon: LayoutDashboard, roles: ["APPROVER", "HUMAN_AGENT", "SUPERVISOR"] },
  { to: "/admin/approvals", label: "L2 审批工作台", icon: ShieldAlert, roles: ["APPROVER", "SUPERVISOR"] },
  { to: "/admin/tickets", label: "工单与人工接管", icon: TicketIcon, roles: ["APPROVER", "HUMAN_AGENT", "SUPERVISOR"] },
  { to: "/admin/orders", label: "订单与退款台账", icon: ReceiptText, roles: ["APPROVER", "HUMAN_AGENT", "SUPERVISOR"] },
  { to: "/admin/policy", label: "风控与超时策略", icon: SlidersHorizontal, roles: ["APPROVER", "HUMAN_AGENT", "SUPERVISOR"] },
  { to: "/admin/audit", label: "全链路审计日志", icon: ScrollText, roles: ["APPROVER", "HUMAN_AGENT", "SUPERVISOR"] },
];

export const AdminLayout: React.FC = () => {
  const { operatorSession, logout } = useAuth();
  const navigate = useNavigate();

  if (!operatorSession) return null;

  const visibleNav = NAV_ITEMS.filter((item) => item.roles.includes(operatorSession.role));

  const handleLogout = async () => {
    await logout("OPERATOR");
    navigate("/admin/login", { replace: true });
  };

  return (
    <div className="min-h-screen flex bg-slate-50">
      <aside className="w-64 bg-slate-900 text-slate-200 flex flex-col shrink-0">
        <div className="p-5 border-b border-slate-800">
          <div className="font-bold text-white text-base tracking-tight">客服 Agent 运营中台</div>
          <div className="text-xs text-slate-400 mt-1">
            租户：<span className="text-slate-200 font-mono">{operatorSession.tenant_id}</span>
          </div>
        </div>

        <nav className="flex-1 p-3 space-y-1">
          {visibleNav.map((item) => {
            const Icon = item.icon;
            return (
              <NavLink
                key={item.to}
                to={item.to}
                className={({ isActive }) =>
                  `flex items-center gap-3 px-3 py-2.5 rounded-lg text-sm font-medium transition ${
                    isActive
                      ? "bg-blue-600 text-white shadow-sm"
                      : "text-slate-300 hover:bg-slate-800 hover:text-white"
                  }`
                }
              >
                <Icon className="w-4 h-4 shrink-0" />
                <span>{item.label}</span>
              </NavLink>
            );
          })}
        </nav>

        <div className="p-4 border-t border-slate-800 space-y-3">
          <Link
            to="/chat"
            className="flex items-center gap-2 text-xs text-emerald-400 hover:text-emerald-300"
          >
            <MessageSquare className="w-3.5 h-3.5" />
            <span>打开终端用户客服端</span>
          </Link>
          <div className="flex items-center justify-between">
            <div className="min-w-0">
              <div className="text-xs font-semibold text-white truncate">
                {operatorSession.display_name}
              </div>
              <div className="text-[11px] text-slate-400 font-mono">{operatorSession.role}</div>
            </div>
            <button
              onClick={handleLogout}
              title="安全登出并撤销令牌"
              className="p-2 rounded-lg text-slate-400 hover:text-white hover:bg-slate-800 cursor-pointer"
            >
              <LogOut className="w-4 h-4" />
            </button>
          </div>
        </div>
      </aside>

      <main className="flex-1 min-w-0 overflow-y-auto p-6">
        <Outlet />
      </main>
    </div>
  );
};
