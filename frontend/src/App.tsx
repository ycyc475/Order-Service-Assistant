import React from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { AuthProvider, useAuth } from "./contexts/AuthContext";
import { AdminLoginPage } from "./pages/AdminLoginPage";
import { UserLoginPage } from "./pages/UserLoginPage";
import { UserChatPage } from "./pages/UserChatPage";
import { AdminLayout } from "./pages/admin/AdminLayout";
import { OverviewPage } from "./pages/admin/OverviewPage";
import { ApprovalsPage } from "./pages/admin/ApprovalsPage";
import { TicketsPage } from "./pages/admin/TicketsPage";
import { OrdersLedgerPage } from "./pages/admin/OrdersLedgerPage";
import { PolicyConfigPage } from "./pages/admin/PolicyConfigPage";
import { AuditLogsPage } from "./pages/admin/AuditLogsPage";

const RequireOperator: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const { operatorSession } = useAuth();
  if (!operatorSession) return <Navigate to="/admin/login" replace />;
  return <>{children}</>;
};

const RequireUser: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const { userSession } = useAuth();
  if (!userSession) return <Navigate to="/chat/login" replace />;
  return <>{children}</>;
};

export const App: React.FC = () => {
  return (
    <AuthProvider>
      <BrowserRouter>
        <Routes>
          <Route path="/admin/login" element={<AdminLoginPage />} />
          <Route
            path="/admin"
            element={
              <RequireOperator>
                <AdminLayout />
              </RequireOperator>
            }
          >
            <Route index element={<Navigate to="/admin/overview" replace />} />
            <Route path="overview" element={<OverviewPage />} />
            <Route path="approvals" element={<ApprovalsPage />} />
            <Route path="tickets" element={<TicketsPage />} />
            <Route path="orders" element={<OrdersLedgerPage />} />
            <Route path="policy" element={<PolicyConfigPage />} />
            <Route path="audit" element={<AuditLogsPage />} />
          </Route>

          <Route path="/chat/login" element={<UserLoginPage />} />
          <Route
            path="/chat"
            element={
              <RequireUser>
                <UserChatPage />
              </RequireUser>
            }
          />

          <Route path="/" element={<Navigate to="/admin/overview" replace />} />
          <Route path="*" element={<Navigate to="/admin/overview" replace />} />
        </Routes>
      </BrowserRouter>
    </AuthProvider>
  );
};

export default App;
