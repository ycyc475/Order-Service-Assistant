import React, { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ShieldCheck, AlertCircle, Lock } from "lucide-react";
import { useAuth } from "../contexts/AuthContext";
import { ApiError } from "../api/client";

export const AdminLoginPage: React.FC = () => {
  const { login } = useAuth();
  const navigate = useNavigate();
  const [tenantId, setTenantId] = useState("tenant-demo");
  const [username, setUsername] = useState("op-demo-1");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setLoading(true);
    try {
      await login({
        tenant_id: tenantId.trim(),
        username: username.trim(),
        password,
        channel: "OPERATOR",
      });
      navigate("/admin/overview", { replace: true });
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "登录失败，请检查账号密码");
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="min-h-screen bg-slate-950 flex items-center justify-center p-4">
      <div className="w-full max-w-md bg-white rounded-2xl shadow-2xl border border-slate-200 p-8">
        <div className="flex items-center gap-3 mb-6">
          <div className="w-11 h-11 rounded-xl bg-blue-600 text-white flex items-center justify-center">
            <ShieldCheck className="w-6 h-6" />
          </div>
          <div>
            <h1 className="text-xl font-bold text-slate-900">运营管理后台登录</h1>
            <p className="text-xs text-slate-500">OPERATOR 独立鉴权通道 · 严格角色隔离</p>
          </div>
        </div>

        {error && (
          <div className="mb-4 p-3 rounded-lg bg-rose-50 border border-rose-200 text-rose-700 text-sm flex items-center gap-2">
            <AlertCircle className="w-4 h-4 shrink-0" />
            <span>{error}</span>
          </div>
        )}

        <form onSubmit={handleSubmit} className="space-y-4">
          <div>
            <label className="block text-xs font-semibold text-slate-600 mb-1">租户 ID</label>
            <input
              type="text"
              value={tenantId}
              onChange={(e) => setTenantId(e.target.value)}
              required
              className="w-full px-3.5 py-2.5 rounded-lg border border-slate-300 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
          </div>
          <div>
            <label className="block text-xs font-semibold text-slate-600 mb-1">运营工号 / 用户名</label>
            <input
              type="text"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              required
              placeholder="如 op-demo-1 / op-demo-2 / agent-demo-1"
              className="w-full px-3.5 py-2.5 rounded-lg border border-slate-300 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
          </div>
          <div>
            <label className="block text-xs font-semibold text-slate-600 mb-1">登录密码</label>
            <div className="relative">
              <Lock className="w-4 h-4 text-slate-400 absolute left-3 top-3" />
              <input
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                required
                placeholder="请输入密码"
                className="w-full pl-9 pr-3.5 py-2.5 rounded-lg border border-slate-300 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
              />
            </div>
          </div>

          <button
            type="submit"
            disabled={loading}
            className="w-full py-2.5 rounded-lg bg-blue-600 hover:bg-blue-700 text-white font-semibold text-sm transition disabled:opacity-50 cursor-pointer"
          >
            {loading ? "正在验证身份..." : "登录运营后台"}
          </button>
        </form>

        <div className="mt-6 pt-4 border-t border-slate-100 text-xs text-slate-500 space-y-1">
          <p className="font-medium text-slate-700">预置演示账号（运行 Dev Seed 后生效，密码 demo-password-123）：</p>
          <p>• <code className="bg-slate-100 px-1 rounded">op-demo-1</code>（SUPERVISOR 全部权限）</p>
          <p>• <code className="bg-slate-100 px-1 rounded">op-demo-2</code>（APPROVER 审批权限）</p>
          <p>• <code className="bg-slate-100 px-1 rounded">agent-demo-1</code>（HUMAN_AGENT 人工接管结单）</p>
          <p>• <code className="bg-slate-100 px-1 rounded">self-approver</code>（验证自提自批 403 拦截）</p>
          <div className="pt-2">
            <Link to="/chat/login" className="text-blue-600 hover:underline font-medium">
              前往终端用户客服登录 →
            </Link>
          </div>
        </div>
      </div>
    </div>
  );
};
