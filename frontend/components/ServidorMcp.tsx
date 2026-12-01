"use client";

import React, { useState, useEffect, useCallback } from "react";
import { api } from "@/lib/api";
import { toast } from "@/components/Toast";
import ConfirmDeleteModal from "./ConfirmDeleteModal";

interface McpToolSummary {
  name: string;
  description: string;
  category: "read" | "write" | "batch" | string;
}

interface McpInfoResponse {
  mcp_url: string;
  server_name: string;
  server_version: string;
  protocol_version: string;
  has_env_api_key: boolean;
  rate_limits: {
    global_per_min: number;
    read_per_min: number;
    write_per_min: number;
    batch_per_min: number;
  };
  tools: McpToolSummary[];
}

interface McpTokenItem {
  id: string;
  name: string;
  token_prefix: string;
  is_active: boolean;
  created_at: string | null;
  last_used_at: string | null;
}

interface McpTokensListResponse {
  items: McpTokenItem[];
  total: number;
  page: number;
  limit: number;
  total_pages: number;
}

interface CreateMcpTokenResponse {
  success: boolean;
  message: string;
  token: string;
  item: McpTokenItem;
}

function formatDateBr(iso: string | null): string {
  if (!iso) return "Nunca usado";
  try {
    return new Date(iso).toLocaleString("pt-BR", { timeZone: "America/Sao_Paulo" });
  } catch {
    return iso;
  }
}

export default function ServidorMcp() {
  const [activeSubTab, setActiveSubTab] = useState<"conexao" | "tokens" | "tools">("conexao");
  const [loading, setLoading] = useState(true);
  const [info, setInfo] = useState<McpInfoResponse | null>(null);
  const [tokens, setTokens] = useState<McpTokenItem[]>([]);

  const [newTokenName, setNewTokenName] = useState("");
  const [creating, setCreating] = useState(false);
  const [freshToken, setFreshToken] = useState<string | null>(null);
  const [togglingId, setTogglingId] = useState<string | null>(null);

  const [tokenToDelete, setTokenToDelete] = useState<McpTokenItem | null>(null);
  const [deleting, setDeleting] = useState(false);

  const loadAll = useCallback(async () => {
    setLoading(true);
    try {
      const [infoRes, tokensRes] = await Promise.all([
        api.get<McpInfoResponse>("/admin/mcp/info"),
        api.get<McpTokensListResponse>("/admin/mcp/tokens?page=1&limit=50"),
      ]);
      setInfo(infoRes);
      setTokens(tokensRes.items || []);
    } catch (err: any) {
      toast.error(err?.message || "Erro ao carregar dados do Servidor MCP.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  const copyText = async (value: string, label: string) => {
    try {
      await navigator.clipboard.writeText(value);
      toast.success(`${label} copiado para a área de transferência!`);
    } catch {
      toast.error(`Não foi possível copiar o ${label.toLowerCase()}.`);
    }
  };

  const handleCreateToken = async (e: React.FormEvent) => {
    e.preventDefault();
    const clean = newTokenName.trim();
    if (clean.length < 2) {
      toast.error("Informe um nome com pelo menos 2 caracteres (ex.: Claude Desktop).");
      return;
    }

    setCreating(true);
    try {
      const res = await api.post<CreateMcpTokenResponse>("/admin/mcp/tokens", { name: clean });
      setFreshToken(res.token);
      setNewTokenName("");
      setTokens((prev) => [res.item, ...prev]);
      toast.success("Token MCP gerado! Copie-o agora, pois não será exibido novamente.");
    } catch (err: any) {
      toast.error(err?.message || "Erro ao gerar token MCP.");
    } finally {
      setCreating(false);
    }
  };

  const handleToggleToken = async (item: McpTokenItem) => {
    setTogglingId(item.id);
    try {
      const res = await api.patch<{ success: boolean; message: string; item: McpTokenItem }>(
        `/admin/mcp/tokens/${item.id}/toggle`,
        {}
      );
      setTokens((prev) => prev.map((t) => (t.id === item.id ? res.item : t)));
      toast.success(res.message);
    } catch (err: any) {
      toast.error(err?.message || "Erro ao atualizar status do token.");
    } finally {
      setTogglingId(null);
    }
  };

  const handleConfirmDelete = async () => {
    if (!tokenToDelete) return;
    setDeleting(true);
    try {
      await api.delete(`/admin/mcp/tokens/${tokenToDelete.id}`);
      setTokens((prev) => prev.filter((t) => t.id !== tokenToDelete.id));
      toast.success("Token MCP excluído com sucesso.");
      setTokenToDelete(null);
    } catch (err: any) {
      toast.error(err?.message || "Erro ao excluir token MCP.");
    } finally {
      setDeleting(false);
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center py-16 gap-2 text-sm text-[#8b87b8]">
        <span className="inline-block w-4 h-4 border-2 border-[#AFA9EC] border-t-transparent rounded-full animate-spin" />
        Carregando configurações do Servidor MCP...
      </div>
    );
  }

  const mcpUrl = info?.mcp_url || "";
  const snippetToken = freshToken || "SEU_TOKEN_MCP_AQUI";
  const mcpConfigJson = JSON.stringify(
    {
      mcpServers: {
        "bussola-astrologica": {
          url: mcpUrl,
          headers: {
            Authorization: `Bearer ${snippetToken}`,
          },
        },
      },
    },
    null,
    2
  );

  const categoryBadge = (cat: string) => {
    if (cat === "write") return "bg-amber-500/15 text-amber-300 border-amber-500/30";
    if (cat === "batch") return "bg-rose-500/15 text-rose-300 border-rose-500/30";
    return "bg-emerald-500/15 text-emerald-300 border-emerald-500/30";
  };

  return (
    <div className="max-w-5xl space-y-5">
      {/* Barra de Abas */}
      <div
        role="tablist"
        aria-label="Seções do Servidor MCP"
        className="flex flex-wrap gap-2 p-1.5 rounded-2xl border w-fit"
        style={{
          background: "rgba(15, 12, 30, 0.85)",
          borderColor: "rgba(127, 119, 221, 0.22)",
        }}
      >
        <button
          type="button"
          role="tab"
          aria-selected={activeSubTab === "conexao"}
          onClick={() => setActiveSubTab("conexao")}
          className={`px-4 py-2 rounded-xl text-xs sm:text-sm font-semibold transition-all cursor-pointer ${
            activeSubTab === "conexao"
              ? "bg-[#7f77dd] text-white shadow-lg shadow-[#7f77dd]/25"
              : "text-[#8b87b8] hover:text-[#f0eeff] hover:bg-white/5"
          }`}
        >
          Conexão
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeSubTab === "tokens"}
          onClick={() => setActiveSubTab("tokens")}
          className={`px-4 py-2 rounded-xl text-xs sm:text-sm font-semibold transition-all cursor-pointer flex items-center gap-2 ${
            activeSubTab === "tokens"
              ? "bg-[#7f77dd] text-white shadow-lg shadow-[#7f77dd]/25"
              : "text-[#8b87b8] hover:text-[#f0eeff] hover:bg-white/5"
          }`}
        >
          <span>Tokens de Acesso</span>
          <span className="text-[11px] px-1.5 py-0.5 rounded-full bg-black/30">
            {tokens.length}
          </span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeSubTab === "tools"}
          onClick={() => setActiveSubTab("tools")}
          className={`px-4 py-2 rounded-xl text-xs sm:text-sm font-semibold transition-all cursor-pointer flex items-center gap-2 ${
            activeSubTab === "tools"
              ? "bg-[#7f77dd] text-white shadow-lg shadow-[#7f77dd]/25"
              : "text-[#8b87b8] hover:text-[#f0eeff] hover:bg-white/5"
          }`}
        >
          <span>Tools Disponíveis</span>
          <span className="text-[11px] px-1.5 py-0.5 rounded-full bg-black/30">
            {info?.tools?.length || 0}
          </span>
        </button>
      </div>

      {/* Aba 1: Endpoint MCP & Configuração */}
      {activeSubTab === "conexao" && (
      <section
        className="rounded-2xl border p-5 sm:p-6 space-y-4"
        style={{
          background: "linear-gradient(145deg, rgba(26,21,48,0.88), rgba(15,12,30,0.94))",
          borderColor: "rgba(127,119,221,0.22)",
        }}
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-base sm:text-lg font-bold text-[#f0eeff]">
              Conexão do Servidor MCP
            </h2>
            <p className="text-xs text-[#8b87b8] mt-0.5">
              Protocolo {info?.protocol_version} · Use este endpoint para conectar agentes, Claude, Cursor, n8n ou outras interfaces.
            </p>
          </div>
          {info?.has_env_api_key && (
            <span className="text-[11px] px-2.5 py-1 rounded-full border border-indigo-400/30 bg-indigo-500/15 text-indigo-200 font-medium">
              MCP_API_KEY (.env) ativa
            </span>
          )}
        </div>

        <div className="flex flex-col sm:flex-row gap-2">
          <input
            type="text"
            readOnly
            aria-label="Link do servidor MCP"
            value={mcpUrl}
            className="flex-1 px-3.5 py-2.5 rounded-xl text-xs sm:text-sm font-mono bg-black/40 border border-white/10 text-[#f0eeff]"
          />
          <button
            type="button"
            onClick={() => copyText(mcpUrl, "Link do MCP")}
            className="px-4 py-2.5 rounded-xl text-xs font-semibold bg-[#7f77dd] hover:bg-[#6e66cc] text-white transition-colors cursor-pointer shrink-0"
          >
            Copiar link
          </button>
        </div>

        {info?.rate_limits && (
          <div className="flex flex-wrap gap-2 text-[11px]">
            <span className="px-2.5 py-1 rounded-lg bg-white/5 border border-white/10 text-[#c8c4eb]">
              Global: {info.rate_limits.global_per_min}/min
            </span>
            <span className="px-2.5 py-1 rounded-lg bg-emerald-500/10 border border-emerald-500/20 text-emerald-300">
              Leitura: {info.rate_limits.read_per_min}/min
            </span>
            <span className="px-2.5 py-1 rounded-lg bg-amber-500/10 border border-amber-500/20 text-amber-300">
              Escrita: {info.rate_limits.write_per_min}/min
            </span>
            <span className="px-2.5 py-1 rounded-lg bg-rose-500/10 border border-rose-500/20 text-rose-300">
              Lote: {info.rate_limits.batch_per_min}/min
            </span>
          </div>
        )}

        <div className="space-y-2 pt-1">
          <div className="flex items-center justify-between">
            <span className="text-xs font-medium text-[#b5b0e0]">
              Snippet JSON para conectar em outra interface
            </span>
            <button
              type="button"
              onClick={() => copyText(mcpConfigJson, "JSON de configuração")}
              className="text-xs px-3 py-1.5 rounded-lg bg-white/5 hover:bg-white/10 border border-white/10 text-[#e0ddf8] transition-colors cursor-pointer"
            >
              Copiar JSON
            </button>
          </div>
          <pre className="p-3.5 rounded-xl bg-black/50 border border-white/10 text-[11px] sm:text-xs font-mono text-indigo-200 overflow-x-auto">
            {mcpConfigJson}
          </pre>
        </div>
      </section>
      )}

      {/* Aba 2: Tokens de Acesso */}
      {activeSubTab === "tokens" && (
      <section
        className="rounded-2xl border p-5 sm:p-6 space-y-5"
        style={{
          background: "linear-gradient(145deg, rgba(26,21,48,0.88), rgba(15,12,30,0.94))",
          borderColor: "rgba(127,119,221,0.22)",
        }}
      >
        <div>
          <h2 className="text-base sm:text-lg font-bold text-[#f0eeff]">
            Tokens de Acesso
          </h2>
          <p className="text-xs text-[#8b87b8] mt-0.5">
            Gere tokens exclusivos para autenticar outras interfaces no MCP. Você pode desativar ou revogar qualquer token a qualquer momento.
          </p>
        </div>

        <form onSubmit={handleCreateToken} className="flex flex-col sm:flex-row gap-2.5">
          <input
            type="text"
            value={newTokenName}
            onChange={(e) => setNewTokenName(e.target.value)}
            placeholder="Nome da interface (ex.: Claude Desktop, n8n, Agente Comercial)"
            maxLength={120}
            className="flex-1 px-3.5 py-2.5 rounded-xl text-xs sm:text-sm bg-black/40 border border-white/10 text-[#f0eeff] placeholder-[#6b6796] focus:outline-none focus:border-[#7f77dd]"
          />
          <button
            type="submit"
            disabled={creating}
            className="px-5 py-2.5 rounded-xl text-xs sm:text-sm font-semibold bg-emerald-500 hover:bg-emerald-600 text-slate-950 transition-colors cursor-pointer disabled:opacity-50 shrink-0"
          >
            {creating ? "Gerando..." : "Gerar Token"}
          </button>
        </form>

        {freshToken && (
          <div className="p-4 rounded-xl border border-emerald-500/40 bg-emerald-500/10 space-y-2.5">
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs font-semibold text-emerald-300">
                🔑 Token gerado! Copie agora — ele não será exibido novamente.
              </span>
              <button
                type="button"
                onClick={() => setFreshToken(null)}
                className="text-[11px] text-emerald-200/80 hover:text-white cursor-pointer"
              >
                Ocultar
              </button>
            </div>
            <div className="flex flex-col sm:flex-row gap-2">
              <input
                type="text"
                readOnly
                aria-label="Token recém-gerado"
                value={freshToken}
                className="flex-1 px-3 py-2 rounded-lg text-xs font-mono bg-black/50 border border-emerald-500/30 text-emerald-200"
              />
              <button
                type="button"
                onClick={() => copyText(freshToken, "Token MCP")}
                className="px-4 py-2 rounded-lg text-xs font-semibold bg-emerald-500 hover:bg-emerald-600 text-slate-950 cursor-pointer shrink-0"
              >
                Copiar token
              </button>
            </div>
          </div>
        )}

        {tokens.length === 0 ? (
          <div className="p-6 rounded-xl border border-dashed border-white/10 text-center text-xs text-[#8b87b8]">
            Nenhum token criado pelo painel ainda. Gere um acima para autenticar outra interface.
          </div>
        ) : (
          <div className="space-y-2.5">
            {tokens.map((t) => (
              <div
                key={t.id}
                className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 p-3.5 rounded-xl bg-black/30 border border-white/10"
              >
                <div className="space-y-1 min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-semibold text-[#f0eeff] truncate">{t.name}</span>
                    <span
                      className={`text-[10px] px-2 py-0.5 rounded-full border font-semibold ${
                        t.is_active
                          ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/30"
                          : "bg-zinc-500/15 text-zinc-400 border-zinc-500/30"
                      }`}
                    >
                      {t.is_active ? "Ativo" : "Inativo"}
                    </span>
                  </div>
                  <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-[#8b87b8]">
                    <span className="font-mono text-indigo-300">{t.token_prefix}</span>
                    <span>Criado: {formatDateBr(t.created_at)}</span>
                    <span>Último uso: {formatDateBr(t.last_used_at)}</span>
                  </div>
                </div>

                <div className="flex items-center gap-2 shrink-0">
                  <button
                    type="button"
                    disabled={togglingId === t.id}
                    onClick={() => handleToggleToken(t)}
                    className="px-3 py-1.5 rounded-lg text-xs font-medium bg-white/5 hover:bg-white/10 border border-white/10 text-[#e0ddf8] cursor-pointer disabled:opacity-50"
                  >
                    {togglingId === t.id ? "..." : t.is_active ? "Desativar" : "Ativar"}
                  </button>
                  <button
                    type="button"
                    onClick={() => setTokenToDelete(t)}
                    className="px-3 py-1.5 rounded-lg text-xs font-medium bg-rose-500/10 hover:bg-rose-500/20 border border-rose-500/30 text-rose-300 cursor-pointer"
                  >
                    Excluir
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>
      )}

      {/* Aba 3: Tools Disponíveis */}
      {activeSubTab === "tools" && (
      <section
        className="rounded-2xl border p-5 sm:p-6 space-y-4"
        style={{
          background: "linear-gradient(145deg, rgba(26,21,48,0.88), rgba(15,12,30,0.94))",
          borderColor: "rgba(127,119,221,0.22)",
        }}
      >
        <div className="flex items-center justify-between">
          <h2 className="text-base sm:text-lg font-bold text-[#f0eeff]">
            Tools Disponíveis ({info?.tools?.length || 0})
          </h2>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          {(info?.tools || []).map((tool) => (
            <div
              key={tool.name}
              className="p-3.5 rounded-xl bg-black/30 border border-white/10 space-y-1.5"
            >
              <div className="flex items-center justify-between gap-2">
                <code className="text-xs font-semibold text-indigo-200">{tool.name}</code>
                <span className={`text-[10px] px-2 py-0.5 rounded-full border ${categoryBadge(tool.category)}`}>
                  {tool.category}
                </span>
              </div>
              <p className="text-[11px] text-[#8b87b8] leading-relaxed">{tool.description}</p>
            </div>
          ))}
        </div>
      </section>
      )}

      <ConfirmDeleteModal
        isOpen={Boolean(tokenToDelete)}
        title="Excluir Token MCP"
        message={`Tem certeza que deseja excluir o token "${tokenToDelete?.name || ""}"? Qualquer interface usando esse token perderá o acesso imediatamente.`}
        count={1}
        loading={deleting}
        confirmText="Excluir Token"
        onClose={() => !deleting && setTokenToDelete(null)}
        onConfirm={handleConfirmDelete}
      />
    </div>
  );
}
