import React from "react";

export interface FinanceiroUserItem {
  user_id: string | null;
  name: string;
  email: string;
  role: string;
  maps_count: number;
  readings_count: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cost_usd: number;
  cost_brl: number;
  last_activity_at?: string | null;
  limit_phase?: "max_limit" | "daily_limit" | "unlimited";
  limit_mode?: string;
  active_ai_model?: string;
  total_used?: number;
  max_total_requests?: number | null;
  daily_used?: number;
  daily_request_limit?: number | null;
}

export interface FinanceiroResponse {
  exchange_rate: number;
  period: string;
  summary: {
    total_cost_usd: number;
    total_cost_brl: number;
    month_cost_usd: number;
    month_cost_brl: number;
    total_prompt_tokens: number;
    total_completion_tokens: number;
    total_tokens: number;
    avg_cost_per_user_usd: number;
    avg_cost_per_user_brl: number;
    users_count: number;
    maps_count: number;
    readings_count: number;
  };
  users: FinanceiroUserItem[];
}

export const PERIOD_OPTIONS = [
  { id: "all", label: "Todo o período" },
  { id: "today", label: "Hoje" },
  { id: "7d", label: "Últimos 7 dias" },
  { id: "month", label: "Este mês" },
  { id: "last_month", label: "Mês passado" },
  { id: "custom", label: "Personalizado" },
];

export const ROLE_OPTIONS = [
  { id: "all", label: "Todos" },
  { id: "client", label: "Alunos" },
  { id: "internal_client", label: "Alunos Internos" },
  { id: "admin", label: "Admins" },
  { id: "lead", label: "Leads" },
];

export const SORT_OPTIONS = [
  { id: "newest", label: "Mais recente" },
  { id: "highest_cost", label: "Maior gasto" },
  { id: "lowest_cost", label: "Menor gasto" },
  { id: "oldest", label: "Mais antiga" },
];

export const formatUsd = (val: number) => `$${(val || 0).toFixed(4)}`;
export const formatBrl = (val: number) => `R$ ${(val || 0).toFixed(2).replace(".", ",")}`;
export const formatTokens = (val: number) => (val || 0).toLocaleString("pt-BR");

export function getRoleBadge(role: string) {
  if (role === "admin") {
    return (
      <span
        className="text-[11px] px-2 py-0.5 rounded-full font-medium"
        style={{ background: "rgba(239, 159, 39, 0.15)", color: "#EF9F27", border: "1px solid rgba(239, 159, 39, 0.35)" }}
      >
        🛡️ Admin
      </span>
    );
  }
  if (role === "client") {
    return (
      <span
        className="text-[11px] px-2 py-0.5 rounded-full font-medium"
        style={{ background: "rgba(52, 211, 153, 0.12)", color: "#34d399", border: "1px solid rgba(52, 211, 153, 0.35)" }}
      >
        🎓 Aluno
      </span>
    );
  }
  if (role === "internal_client") {
    return (
      <span
        className="text-[11px] px-2 py-0.5 rounded-full font-medium"
        style={{ background: "rgba(56, 189, 248, 0.14)", color: "#38bdf8", border: "1px solid rgba(56, 189, 248, 0.35)" }}
      >
        🧪 Aluno Interno
      </span>
    );
  }
  return (
    <span
      className="text-[11px] px-2 py-0.5 rounded-full font-medium"
      style={{ background: "rgba(175, 169, 236, 0.12)", color: "#AFA9EC", border: "1px solid rgba(175, 169, 236, 0.3)" }}
    >
      ✨ Lead
    </span>
  );
}
