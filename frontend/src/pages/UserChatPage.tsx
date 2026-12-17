import React, { useCallback, useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import {
  LogOut,
  Send,
  PlusCircle,
  ShieldCheck,
  MessageSquare,
  Trash2,
  RefreshCw,
  MapPin,
  Pencil,
  X,
} from "lucide-react";
import { apiRequest, ApiError, STATUS_COLORS } from "../api/client";
import { useAuth } from "../contexts/AuthContext";

interface TraceStep {
  tool_name: string;
  args: Record<string, unknown>;
  ok: boolean;
  error_code?: string | null;
  risk_level?: string;
  execution_status?: string | null;
  message: string;
  data?: unknown;
}

interface ChatSessionItem {
  thread_id: string;
  title: string;
  active_ticket_id: string | null;
  active_ticket_status: string | null;
  message_count: number;
  created_at: string;
  updated_at: string;
}

interface SessionTicketItem {
  ticket_id: string;
  order_id: string;
  action_type: string;
  status: string;
  summary: string;
  created_at: string;
  updated_at: string;
}

interface ChatItem {
  id: string;
  role: "user" | "agent" | "operator" | "system";
  text: string;
  trace?: TraceStep[];
}

interface ShippingAddressForm {
  recipient_name: string;
  phone: string;
  province: string;
  city: string;
  district: string;
  detail_address: string;
}

const WELCOME_MSG: ChatItem = {
  id: "welcome",
  role: "agent",
  text: "您好！欢迎使用行动闭环型售后客服助手。所有对话记录与审批进度都会自动保存在您的账户下，切换页面或刷新不会丢失。",
};

const QUICK_PROMPTS = [
  { label: "L0 查看我的所有订单", msg: "查看我的所有订单" },
  { label: "L0 商品关键词查单（羽绒服）", msg: "我买的羽绒服现在什么情况，发货了吗？" },
  { label: "L1 小额退款 30 元", msg: "给订单 ORD-U01-01 退款 30 元" },
  { label: "L2 大额退款 150 元 (HITL)", msg: "给订单 ORD-U01-02 退款 150 元" },
  { label: "越权防枚举验证", msg: "查询订单 ORD-U02-01 详情" },
  { label: "高危客诉转人工", msg: "不解决我要打 12315 市场监管举报" },
];

export const UserChatPage: React.FC = () => {
  const { userSession, logout } = useAuth();
  const navigate = useNavigate();
  const [sessions, setSessions] = useState<ChatSessionItem[]>([]);
  const [threadId, setThreadId] = useState<string | null>(null);
  const [sessionTickets, setSessionTickets] = useState<SessionTicketItem[]>([]);
  const [activeTicketId, setActiveTicketId] = useState<string | null>(null);
  const [activeStatus, setActiveStatus] = useState<string | null>(null);
  const [llmMode, setLlmMode] = useState<string>("已连接");
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [loadingHistory, setLoadingHistory] = useState(true);
  const [messages, setMessages] = useState<ChatItem[]>([WELCOME_MSG]);
  const [defaultAddress, setDefaultAddress] = useState<ShippingAddressForm | null>(null);
  const [editingAddr, setEditingAddr] = useState(false);
  const [addrDraft, setAddrDraft] = useState<ShippingAddressForm>({
    recipient_name: "",
    phone: "",
    province: "",
    city: "",
    district: "",
    detail_address: "",
  });
  const [addrNotice, setAddrNotice] = useState<string | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);

  const storageKey = userSession
    ? `support_agent_last_thread:${userSession.tenant_id}:${userSession.actor_id}`
    : "";

  const loadSessionMessages = useCallback(
    async (targetThreadId: string) => {
      setLoadingHistory(true);
      try {
        const res = await apiRequest<{
          session: ChatSessionItem;
          session_tickets?: SessionTicketItem[];
          messages: Array<{
            message_id: string;
            role: "user" | "agent" | "operator" | "system";
            content: string;
            tool_trace?: TraceStep[];
            llm_mode?: string | null;
          }>;
        }>(`/api/v1/chat/sessions/${encodeURIComponent(targetThreadId)}/messages`, {
          channel: "USER",
        });

        setThreadId(res.session.thread_id);
        if (storageKey) {
          localStorage.setItem(storageKey, res.session.thread_id);
        }
        const tkts = res.session_tickets || [];
        setSessionTickets(tkts);
        if (res.session.active_ticket_id) {
          setActiveTicketId(res.session.active_ticket_id);
          setActiveStatus(res.session.active_ticket_status);
        } else if (tkts.length > 0) {
          setActiveTicketId(tkts[0].ticket_id);
          setActiveStatus(tkts[0].status);
        } else {
          setActiveTicketId(null);
          setActiveStatus(null);
        }

        const lastMode = [...res.messages].reverse().find((m) => m.llm_mode)?.llm_mode;
        if (lastMode) setLlmMode(lastMode);

        if (res.messages.length === 0) {
          setMessages([WELCOME_MSG]);
        } else {
          setMessages(
            res.messages.map((m) => ({
              id: m.message_id,
              role: m.role,
              text: m.content,
              trace: m.tool_trace || [],
            })),
          );
        }
      } finally {
        setLoadingHistory(false);
      }
    },
    [storageKey],
  );

  const refreshSessions = useCallback(
    async (selectThreadId?: string) => {
      const res = await apiRequest<{ items: ChatSessionItem[] }>("/api/v1/chat/sessions", {
        channel: "USER",
      });
      setSessions(res.items);

      if (selectThreadId) {
        await loadSessionMessages(selectThreadId);
        return;
      }

      const remembered = storageKey ? localStorage.getItem(storageKey) : null;
      const validRemembered = res.items.find((s) => s.thread_id === remembered);
      if (validRemembered) {
        await loadSessionMessages(validRemembered.thread_id);
      } else if (res.items.length > 0) {
        await loadSessionMessages(res.items[0].thread_id);
      } else {
        const created = await apiRequest<ChatSessionItem>("/api/v1/chat/sessions", {
          method: "POST",
          channel: "USER",
          body: {},
        });
        setSessions([created]);
        await loadSessionMessages(created.thread_id);
      }
    },
    [loadSessionMessages, storageKey],
  );

  const loadDefaultAddress = useCallback(async () => {
    try {
      const res = await apiRequest<{ shipping_address: Partial<ShippingAddressForm> }>(
        "/api/v1/profile/shipping-address",
        { channel: "USER" },
      );
      const a = res.shipping_address || {};
      const normalized: ShippingAddressForm = {
        recipient_name: a.recipient_name || "",
        phone: a.phone || "",
        province: a.province || "",
        city: a.city || "",
        district: a.district || "",
        detail_address: a.detail_address || "",
      };
      setDefaultAddress(normalized);
      setAddrDraft(normalized);
    } catch {
      // Ignore profile load failure on initial render.
    }
  }, []);

  useEffect(() => {
    if (!userSession) return;
    void refreshSessions();
    void loadDefaultAddress();
  }, [userSession, refreshSessions, loadDefaultAddress]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  if (!userSession) return null;

  const canCancel =
    activeStatus !== null &&
    ["OPEN", "IN_PROGRESS", "WAITING_USER", "PENDING_APPROVAL"].includes(activeStatus);
  const canConfirm = activeStatus === "RESOLVED";

  const handleNewSession = async () => {
    const created = await apiRequest<ChatSessionItem>("/api/v1/chat/sessions", {
      method: "POST",
      channel: "USER",
      body: {},
    });
    setSessions((prev) => [created, ...prev]);
    await loadSessionMessages(created.thread_id);
  };

  const handleDeleteSession = async (e: React.MouseEvent, targetId: string) => {
    e.stopPropagation();
    await apiRequest(`/api/v1/chat/sessions/${encodeURIComponent(targetId)}`, {
      method: "DELETE",
      channel: "USER",
    });
    const remaining = sessions.filter((s) => s.thread_id !== targetId);
    setSessions(remaining);
    if (threadId === targetId) {
      if (remaining.length > 0) {
        await loadSessionMessages(remaining[0].thread_id);
      } else {
        await handleNewSession();
      }
    }
  };

  const sendMessage = async (text: string) => {
    const trimmed = text.trim();
    if (!trimmed || sending || !threadId) return;

    setMessages((prev) => [
      ...prev.filter((m) => m.id !== "welcome"),
      { id: `u-${Date.now()}`, role: "user", text: trimmed },
    ]);
    setSending(true);
    try {
      const res = await apiRequest<{
        reply: string;
        ticket_id: string | null;
        status: string | null;
        tool_trace?: TraceStep[];
        llm_mode?: string;
        session_tickets?: SessionTicketItem[];
      }>("/api/v1/chat/messages", {
        method: "POST",
        channel: "USER",
        body: {
          thread_id: threadId,
          message: trimmed,
        },
      });
      if (res.llm_mode) setLlmMode(res.llm_mode);
      if (res.session_tickets) {
        setSessionTickets(res.session_tickets);
      }
      if (res.ticket_id) {
        setActiveTicketId(res.ticket_id);
        setActiveStatus(res.status);
      } else if (res.session_tickets && res.session_tickets.length > 0) {
        const currentStillExists = res.session_tickets.find(
          (t) => t.ticket_id === activeTicketId,
        );
        const picked = currentStillExists || res.session_tickets[0];
        setActiveTicketId(picked.ticket_id);
        setActiveStatus(picked.status);
      }
      setMessages((prev) => [
        ...prev,
        {
          id: `a-${Date.now()}`,
          role: "agent",
          text: res.reply,
          trace: res.tool_trace || [],
        },
      ]);
      // Refresh sidebar titles & live ticket badges without resetting scroll.
      const listRes = await apiRequest<{ items: ChatSessionItem[] }>("/api/v1/chat/sessions", {
        channel: "USER",
      });
      setSessions(listRes.items);
    } catch (err) {
      const detail = err instanceof ApiError ? err.detail : "请求失败";
      setMessages((prev) => [
        ...prev,
        { id: `e-${Date.now()}`, role: "agent", text: `请求异常：${detail}` },
      ]);
    } finally {
      setSending(false);
    }
  };

  const handleCancel = async () => {
    if (!activeTicketId || !threadId) return;
    const res = await apiRequest<{ ok: boolean; message: string; data?: { status: string } }>(
      `/api/v1/tickets/${activeTicketId}/cancel`,
      { method: "POST", channel: "USER", body: { reason: "用户界面主动撤单" } },
    );
    if (res.ok && res.data?.status) setActiveStatus(res.data.status);
    await refreshSessions(threadId);
  };

  const handleConfirm = async (satisfied: boolean) => {
    if (!activeTicketId || !threadId) return;
    const res = await apiRequest<{ ok: boolean; message: string; data?: { status: string } }>(
      `/api/v1/tickets/${activeTicketId}/confirm`,
      {
        method: "POST",
        channel: "USER",
        body: { satisfied, feedback: satisfied ? "确认已解决" : "问题未解决需继续处理" },
      },
    );
    if (res.ok && res.data?.status) setActiveStatus(res.data.status);
    await refreshSessions(threadId);
  };

  const handleSaveAddress = async (e: React.FormEvent) => {
    e.preventDefault();
    setAddrNotice(null);
    try {
      const res = await apiRequest<{ shipping_address: ShippingAddressForm }>(
        "/api/v1/profile/shipping-address",
        {
          method: "PUT",
          channel: "USER",
          body: addrDraft,
        },
      );
      setDefaultAddress(res.shipping_address);
      setEditingAddr(false);
      setAddrNotice("默认收货信息已保存");
    } catch (err) {
      setAddrNotice(err instanceof ApiError ? err.detail : "保存失败");
    }
  };

  const handleLogout = async () => {
    await logout("USER");
    navigate("/chat/login", { replace: true });
  };

  return (
    <div className="min-h-screen bg-slate-100 flex flex-col">
      <header className="bg-slate-900 text-white px-5 py-3 flex items-center justify-between flex-wrap gap-3">
        <div>
          <h1 className="text-base font-bold">终端用户售后客服端</h1>
          <p className="text-xs text-slate-400">
            登录用户：{userSession.display_name}（{userSession.actor_id}） · 引擎：{llmMode}
          </p>
        </div>
        <div className="flex items-center gap-2.5 text-xs flex-wrap">
          {sessionTickets.length > 0 ? (
            <div className="flex items-center gap-1.5 flex-wrap">
              {sessionTickets.map((t) => {
                const selected = t.ticket_id === activeTicketId;
                return (
                  <button
                    key={t.ticket_id}
                    type="button"
                    onClick={() => {
                      setActiveTicketId(t.ticket_id);
                      setActiveStatus(t.status);
                    }}
                    title={`点击选中以操作工单：${t.summary}`}
                    className={`px-2.5 py-1 rounded-full font-mono font-semibold border cursor-pointer transition ${
                      STATUS_COLORS[t.status] || "bg-slate-200 text-slate-800"
                    } ${selected ? "ring-2 ring-blue-400 ring-offset-1 ring-offset-slate-900" : "opacity-80 hover:opacity-100"}`}
                  >
                    {t.ticket_id} ({t.order_id}) · {t.status}
                  </button>
                );
              })}
            </div>
          ) : activeTicketId ? (
            <span
              className={`px-2.5 py-1 rounded-full font-mono font-semibold border ${
                STATUS_COLORS[activeStatus || ""] || "bg-slate-200 text-slate-800"
              }`}
            >
              {activeTicketId} · {activeStatus}
            </span>
          ) : null}
          <button
            onClick={() => threadId && void refreshSessions(threadId)}
            title="从服务端同步最新审批结果与人工客服留言"
            className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 cursor-pointer"
          >
            <RefreshCw className="w-3.5 h-3.5" /> 同步状态
          </button>
          <Link
            to="/admin/overview"
            className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-blue-600 hover:bg-blue-700 text-white"
          >
            <ShieldCheck className="w-3.5 h-3.5" /> 运营后台
          </Link>
          <button
            onClick={handleLogout}
            className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-slate-800 hover:bg-rose-700 cursor-pointer"
          >
            <LogOut className="w-3.5 h-3.5" /> 登出
          </button>
        </div>
      </header>

      <div className="flex-1 flex min-h-0 max-w-7xl w-full mx-auto">
        {/* Left Sidebar: Profile Default Address + Persistent Multi-Session History */}
        <aside className="w-72 bg-white border-r border-slate-200 p-3 flex flex-col gap-3 shrink-0 hidden md:flex">
          <div className="rounded-xl border border-slate-200 bg-slate-50 p-3 text-xs space-y-1.5">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-1 font-bold text-slate-700">
                <MapPin className="w-3.5 h-3.5 text-blue-600" />
                <span>个人默认收货信息</span>
              </div>
              <button
                onClick={() => {
                  if (defaultAddress) setAddrDraft(defaultAddress);
                  setAddrNotice(null);
                  setEditingAddr(true);
                }}
                className="inline-flex items-center gap-0.5 text-[11px] text-blue-600 hover:underline cursor-pointer"
              >
                <Pencil className="w-3 h-3" /> 编辑
              </button>
            </div>
            {defaultAddress && defaultAddress.recipient_name ? (
              <div className="text-slate-600 space-y-0.5 leading-relaxed">
                <div className="font-medium text-slate-800">
                  {defaultAddress.recipient_name} · {defaultAddress.phone}
                </div>
                <div className="text-[11px] text-slate-500">
                  {defaultAddress.province}
                  {defaultAddress.city}
                  {defaultAddress.district}
                  {defaultAddress.detail_address}
                </div>
              </div>
            ) : (
              <div className="text-slate-400 text-[11px]">尚未设置默认收货地址</div>
            )}
            {addrNotice && <div className="text-[11px] text-emerald-700">{addrNotice}</div>}
          </div>

          <button
            onClick={() => void handleNewSession()}
            className="w-full inline-flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 text-white text-xs font-semibold cursor-pointer"
          >
            <PlusCircle className="w-4 h-4" />
            <span>新建会话</span>
          </button>

          <div className="text-[11px] font-semibold text-slate-400 px-1">
            历史会话（自动云端持久化）
          </div>

          <div className="flex-1 overflow-y-auto space-y-1.5">
            {sessions.map((s) => {
              const active = s.thread_id === threadId;
              return (
                <div
                  key={s.thread_id}
                  onClick={() => void loadSessionMessages(s.thread_id)}
                  className={`group p-2.5 rounded-lg border cursor-pointer transition text-xs ${
                    active
                      ? "bg-blue-50 border-blue-300 text-blue-950"
                      : "bg-slate-50/60 border-transparent hover:bg-slate-100 text-slate-700"
                  }`}
                >
                  <div className="flex items-start justify-between gap-1.5">
                    <div className="flex items-center gap-1.5 min-w-0">
                      <MessageSquare className="w-3.5 h-3.5 shrink-0 text-slate-400" />
                      <span className="font-medium truncate">{s.title}</span>
                    </div>
                    <button
                      onClick={(e) => void handleDeleteSession(e, s.thread_id)}
                      title="删除会话（不影响工单与审计记录）"
                      className="opacity-0 group-hover:opacity-100 p-0.5 text-slate-400 hover:text-rose-600 cursor-pointer"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>
                  <div className="mt-1.5 flex items-center justify-between text-[10px] text-slate-400">
                    <span>{s.message_count} 条消息</span>
                    {s.active_ticket_status && (
                      <span
                        className={`px-1.5 py-0.5 rounded font-mono font-semibold border ${
                          STATUS_COLORS[s.active_ticket_status] || "bg-slate-100"
                        }`}
                      >
                        {s.active_ticket_status}
                      </span>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </aside>

        {/* Main Chat Area */}
        <main className="flex-1 p-4 flex flex-col gap-3 min-w-0">
          <div className="flex flex-wrap gap-1.5">
            {QUICK_PROMPTS.map((q) => (
              <button
                key={q.label}
                onClick={() => void sendMessage(q.msg)}
                disabled={sending || loadingHistory}
                className="px-3 py-1 rounded-full text-xs bg-white border border-blue-200 text-blue-700 hover:bg-blue-50 cursor-pointer disabled:opacity-50"
              >
                {q.label}
              </button>
            ))}
          </div>

          <div className="flex-1 bg-white rounded-xl border border-slate-200 p-4 overflow-y-auto space-y-3 min-h-[420px] max-h-[62vh]">
            {loadingHistory ? (
              <div className="text-center text-xs text-slate-400 py-10">正在恢复会话记录...</div>
            ) : (
              messages.map((m) => (
                <div
                  key={m.id}
                  className={`flex flex-col ${m.role === "user" ? "items-end" : "items-start"}`}
                >
                  <div
                    className={`max-w-[85%] rounded-xl px-4 py-3 text-sm whitespace-pre-wrap ${
                      m.role === "user"
                        ? "bg-blue-600 text-white"
                        : m.role === "operator"
                          ? "bg-emerald-50 border border-emerald-200 text-emerald-950"
                          : "bg-slate-50 border border-slate-200 text-slate-800"
                    }`}
                  >
                    {m.trace && m.trace.length > 0 && (
                      <div className="mb-2.5 p-2.5 rounded-lg bg-slate-100 border border-slate-200 text-xs space-y-1.5">
                        <div className="font-semibold text-slate-600">Agent 工具调用与策略轨迹</div>
                        {m.trace.map((step, i) => (
                          <div
                            key={`${m.id}-${i}`}
                            className="bg-white rounded p-2 border-l-3 border-blue-500"
                          >
                            <div className="flex items-center gap-2 flex-wrap">
                              <span className="font-mono font-bold text-slate-900">
                                #{i + 1} {step.tool_name}
                              </span>
                              <span className="px-1.5 py-0.5 rounded bg-slate-200 text-[10px] font-semibold">
                                {step.risk_level || "L0"}
                              </span>
                              <span className="text-slate-600">
                                {step.ok
                                  ? step.execution_status || "执行成功"
                                  : `拦截 (${step.error_code})`}
                              </span>
                            </div>
                            <details className="mt-1">
                              <summary className="cursor-pointer text-[11px] text-slate-500">
                                查看入参（不含鉴权）与落库返回
                              </summary>
                              <pre className="mt-1 p-2 rounded bg-slate-900 text-slate-100 text-[10px] overflow-x-auto">
                                {JSON.stringify(
                                  { args: step.args, result: step.data ?? step.message },
                                  null,
                                  2,
                                )}
                              </pre>
                            </details>
                          </div>
                        ))}
                      </div>
                    )}
                    <div>{m.text}</div>
                  </div>
                </div>
              ))
            )}
            <div ref={bottomRef} />
          </div>

          <div className="flex items-center gap-2 flex-wrap">
            {activeTicketId && (
              <span className="text-[11px] text-slate-500 font-mono">
                当前操作工单：{activeTicketId}
              </span>
            )}
            <button
              onClick={() => void handleCancel()}
              disabled={!canCancel}
              title="仅 OPEN / IN_PROGRESS / WAITING_USER / PENDING_APPROVAL 状态可主动撤单"
              className="px-3 py-1.5 rounded-lg text-xs font-semibold bg-amber-500 text-white disabled:bg-slate-300 disabled:text-slate-500 cursor-pointer disabled:cursor-not-allowed"
            >
              主动撤单
            </button>
            <button
              onClick={() => void handleConfirm(true)}
              disabled={!canConfirm}
              className="px-3 py-1.5 rounded-lg text-xs font-semibold bg-emerald-600 text-white disabled:bg-slate-300 disabled:text-slate-500 cursor-pointer disabled:cursor-not-allowed"
            >
              确认已解决 (CLOSED)
            </button>
            <button
              onClick={() => void handleConfirm(false)}
              disabled={!canConfirm}
              className="px-3 py-1.5 rounded-lg text-xs font-semibold bg-slate-700 text-white disabled:bg-slate-300 disabled:text-slate-500 cursor-pointer disabled:cursor-not-allowed"
            >
              提出异议 (退回处理)
            </button>
          </div>

          <form
            onSubmit={(e) => {
              e.preventDefault();
              const val = input;
              setInput("");
              void sendMessage(val);
            }}
            className="flex gap-2"
          >
            <input
              type="text"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder="输入售后诉求，例如：查看我的所有订单 或 我买的羽绒服发货了吗？"
              className="flex-1 px-4 py-2.5 rounded-xl bg-white border border-slate-300 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
            <button
              type="submit"
              disabled={sending || loadingHistory}
              className="inline-flex items-center gap-1.5 px-5 py-2.5 rounded-xl bg-blue-600 hover:bg-blue-700 text-white text-sm font-semibold disabled:opacity-50 cursor-pointer"
            >
              <Send className="w-4 h-4" />
              <span>{sending ? "执行中..." : "发送"}</span>
            </button>
          </form>
        </main>
      </div>

      {editingAddr && (
        <div className="fixed inset-0 bg-slate-900/45 flex items-center justify-center p-4 z-50">
          <div className="w-full max-w-md bg-white rounded-2xl shadow-2xl border border-slate-200 p-6 space-y-4">
            <div className="flex items-center justify-between border-b border-slate-100 pb-3">
              <h2 className="text-base font-bold text-slate-900">编辑个人默认收货信息</h2>
              <button
                onClick={() => setEditingAddr(false)}
                className="p-1 rounded-lg hover:bg-slate-100 cursor-pointer"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <form onSubmit={handleSaveAddress} className="space-y-3 text-xs">
              <div className="grid grid-cols-2 gap-3">
                <label className="block">
                  <span className="font-semibold text-slate-600">收货人</span>
                  <input
                    type="text"
                    required
                    value={addrDraft.recipient_name}
                    onChange={(e) => setAddrDraft({ ...addrDraft, recipient_name: e.target.value })}
                    className="mt-1 w-full px-3 py-2 rounded-lg border border-slate-300"
                  />
                </label>
                <label className="block">
                  <span className="font-semibold text-slate-600">联系电话</span>
                  <input
                    type="text"
                    required
                    value={addrDraft.phone}
                    onChange={(e) => setAddrDraft({ ...addrDraft, phone: e.target.value })}
                    className="mt-1 w-full px-3 py-2 rounded-lg border border-slate-300"
                  />
                </label>
              </div>
              <div className="grid grid-cols-3 gap-2">
                <label className="block">
                  <span className="font-semibold text-slate-600">省</span>
                  <input
                    type="text"
                    required
                    value={addrDraft.province}
                    onChange={(e) => setAddrDraft({ ...addrDraft, province: e.target.value })}
                    className="mt-1 w-full px-2.5 py-2 rounded-lg border border-slate-300"
                  />
                </label>
                <label className="block">
                  <span className="font-semibold text-slate-600">市</span>
                  <input
                    type="text"
                    required
                    value={addrDraft.city}
                    onChange={(e) => setAddrDraft({ ...addrDraft, city: e.target.value })}
                    className="mt-1 w-full px-2.5 py-2 rounded-lg border border-slate-300"
                  />
                </label>
                <label className="block">
                  <span className="font-semibold text-slate-600">区/县</span>
                  <input
                    type="text"
                    required
                    value={addrDraft.district}
                    onChange={(e) => setAddrDraft({ ...addrDraft, district: e.target.value })}
                    className="mt-1 w-full px-2.5 py-2 rounded-lg border border-slate-300"
                  />
                </label>
              </div>
              <label className="block">
                <span className="font-semibold text-slate-600">详细地址</span>
                <input
                  type="text"
                  required
                  value={addrDraft.detail_address}
                  onChange={(e) => setAddrDraft({ ...addrDraft, detail_address: e.target.value })}
                  className="mt-1 w-full px-3 py-2 rounded-lg border border-slate-300"
                />
              </label>
              <div className="flex justify-end gap-2 pt-2">
                <button
                  type="button"
                  onClick={() => setEditingAddr(false)}
                  className="px-4 py-2 rounded-lg bg-slate-100 hover:bg-slate-200 text-slate-700 font-medium cursor-pointer"
                >
                  取消
                </button>
                <button
                  type="submit"
                  className="px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-700 text-white font-semibold cursor-pointer"
                >
                  保存地址
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
};
