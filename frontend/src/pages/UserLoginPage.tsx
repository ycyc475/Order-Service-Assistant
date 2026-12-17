import React, { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { MessageSquareHeart, AlertCircle, Lock } from "lucide-react";
import { useAuth } from "../contexts/AuthContext";
import { ApiError } from "../api/client";

export const UserLoginPage: React.FC = () => {
  const { login } = useAuth();
  const navigate = useNavigate();
  const [tenantId, setTenantId] = useState("tenant-demo");
  const [username, setUsername] = useState("user-demo-1");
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
        channel: "USER",
      });
      navigate("/chat", { replace: true });
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "登录失败，请检查账号密码");
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="min-h-screen bg-gradient-to-br from-blue-50 to-slate-100 flex items-center justify-center p-4">
      <div className="w-full max-w-md bg-white rounded-2xl shadow-xl border border-slate-200 p-8">
        <div className="flex items-center gap-3 mb-6">
          <div className="w-11 h-11 rounded-xl bg-emerald-600 text-white flex items-center justify-center">
            <MessageSquareHeart className="w-6 h-6" />
          </div>
          <div>
            <h1 className="text-xl font-bold text-slate-900">终端用户售后客服登录</h1>
            <p className="text-xs text-slate-500">USER 独立通道 · 仅访问本人名下订单与工单</p>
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
              className="w-full px-3.5 py-2.5 rounded-lg border border-slate-300 text-sm focus:outline-none focus:ring-2 focus:ring-emerald-500"
            />
          </div>
          <div>
            <label className="block text-xs font-semibold text-slate-600 mb-1">用户账号</label>
            <input
              type="text"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              required
              placeholder="如 user-demo-1 / user-demo-2"
              className="w-full px-3.5 py-2.5 rounded-lg border border-slate-300 text-sm focus:outline-none focus:ring-2 focus:ring-emerald-500"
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
                className="w-full pl-9 pr-3.5 py-2.5 rounded-lg border border-slate-300 text-sm focus:outline-none focus:ring-2 focus:ring-emerald-500"
              />
            </div>
          </div>

          <button
            type="submit"
            disabled={loading}
            className="w-full py-2.5 rounded-lg bg-emerald-600 hover:bg-emerald-700 text-white font-semibold text-sm transition disabled:opacity-50 cursor-pointer"
          >
            {loading ? "登录中..." : "进入售后客服"}
          </button>
        </form>

        <div className="mt-6 pt-4 border-t border-slate-100 text-xs text-slate-500 space-y-1">
          <p className="font-medium text-slate-700">预置演示用户（密码 demo-password-123）：</p>
          <p>• <code className="bg-slate-100 px-1 rounded">user-demo-1</code>（名下含 L1/L2/已发货订单）</p>
          <p>• <code className="bg-slate-100 px-1 rounded">user-demo-2</code>（名下含 ORD-DEMO-OTHER）</p>
          <div className="pt-2">
            <Link to="/admin/login" className="text-blue-600 hover:underline font-medium">
              前往运营管理后台登录 →
            </Link>
          </div>
        </div>
      </div>
    </div>
  );
};
