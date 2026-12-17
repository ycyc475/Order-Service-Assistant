import React, { createContext, useCallback, useContext, useState } from "react";
import {
  apiRequest,
  AuthSession,
  Channel,
  clearSession,
  loadSession,
  saveSession,
} from "../api/client";

interface AuthContextValue {
  userSession: AuthSession | null;
  operatorSession: AuthSession | null;
  login: (params: {
    tenant_id: string;
    username: string;
    password: string;
    channel: Channel;
  }) => Promise<AuthSession>;
  logout: (channel: Channel) => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export const AuthProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [userSession, setUserSession] = useState<AuthSession | null>(() => loadSession("USER"));
  const [operatorSession, setOperatorSession] = useState<AuthSession | null>(() =>
    loadSession("OPERATOR"),
  );

  const login = useCallback(
    async (params: {
      tenant_id: string;
      username: string;
      password: string;
      channel: Channel;
    }): Promise<AuthSession> => {
      const session = await apiRequest<AuthSession>("/api/v1/auth/login", {
        method: "POST",
        body: params,
      });
      saveSession(session);
      if (session.channel === "USER") {
        setUserSession(session);
      } else {
        setOperatorSession(session);
      }
      return session;
    },
    [],
  );

  const logout = useCallback(async (channel: Channel): Promise<void> => {
    const current = loadSession(channel);
    if (current?.token) {
      try {
        await apiRequest("/api/v1/auth/logout", {
          method: "POST",
          tokenOverride: current.token,
        });
      } catch {
        // Ignore already-revoked token errors on logout.
      }
    }
    clearSession(channel);
    if (channel === "USER") {
      setUserSession(null);
    } else {
      setOperatorSession(null);
    }
  }, []);

  return (
    <AuthContext.Provider value={{ userSession, operatorSession, login, logout }}>
      {children}
    </AuthContext.Provider>
  );
};

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside AuthProvider");
  return ctx;
}
