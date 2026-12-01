import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import ServidorMcp from "@/components/ServidorMcp";
import { api } from "@/lib/api";
import { toast } from "@/components/Toast";

vi.mock("@/lib/api", () => ({
  api: {
    get: vi.fn(),
    post: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
}));

vi.mock("@/components/Toast", () => ({
  toast: {
    success: vi.fn(),
    error: vi.fn(),
  },
}));

const mockInfo = {
  mcp_url: "http://localhost:8349/mcp",
  server_name: "bussola-astrologica-mcp",
  server_version: "1.0.0",
  protocol_version: "2025-03-26",
  has_env_api_key: true,
  rate_limits: { global_per_min: 60, read_per_min: 60, write_per_min: 20, batch_per_min: 10 },
  tools: [
    { name: "criar_usuario", description: "Cria usuário automaticamente", category: "write" },
  ],
};

const initialTokens = [
  {
    id: "tok-1",
    name: "n8n Produção",
    token_prefix: "mcp_live_abc1234...",
    is_active: true,
    created_at: "2026-12-01T10:00:00Z",
    last_used_at: null,
  },
];

describe("ServidorMcp Component", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Object.assign(navigator, {
      clipboard: { writeText: vi.fn().mockResolvedValue(undefined) },
    });
    (api.get as any).mockImplementation((url: string) => {
      if (url.includes("/admin/mcp/info")) return Promise.resolve(mockInfo);
      if (url.includes("/admin/mcp/tokens")) {
        return Promise.resolve({ items: initialTokens, total: 1, page: 1, limit: 50, total_pages: 1 });
      }
      return Promise.resolve({});
    });
  });

  it("exibe o link do MCP na aba Conexão e permite copiá-lo", async () => {
    render(<ServidorMcp />);

    const linkInput = await screen.findByLabelText("Link do servidor MCP");
    expect((linkInput as HTMLInputElement).value).toBe("http://localhost:8349/mcp");
    expect(screen.queryByPlaceholderText(/nome da interface/i)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /copiar link/i }));
    await waitFor(() => {
      expect(navigator.clipboard.writeText).toHaveBeenCalledWith("http://localhost:8349/mcp");
      expect(toast.success).toHaveBeenCalled();
    });

    fireEvent.click(screen.getByRole("tab", { name: /tools disponíveis/i }));
    expect(screen.getByText("criar_usuario")).toBeDefined();
  });

  it("gera um novo token na aba Tokens de Acesso e exibe o valor completo na tela", async () => {
    (api.post as any).mockResolvedValueOnce({
      success: true,
      message: "Token gerado!",
      token: "mcp_live_novo_token_completo_xyz",
      item: {
        id: "tok-2",
        name: "Claude Desktop",
        token_prefix: "mcp_live_novo_to...",
        is_active: true,
        created_at: "2026-12-01T12:00:00Z",
        last_used_at: null,
      },
    });

    render(<ServidorMcp />);
    const tokensTab = await screen.findByRole("tab", { name: /tokens de acesso/i });
    fireEvent.click(tokensTab);

    const nameInput = await screen.findByPlaceholderText(/nome da interface/i);
    fireEvent.change(nameInput, { target: { value: "Claude Desktop" } });
    fireEvent.click(screen.getByRole("button", { name: /gerar token/i }));

    const freshInput = await screen.findByLabelText("Token recém-gerado");
    expect((freshInput as HTMLInputElement).value).toBe("mcp_live_novo_token_completo_xyz");
    expect(screen.getByText("Claude Desktop")).toBeDefined();
  });

  it("alterna status do token e exclui via modal de confirmação", async () => {
    (api.patch as any).mockResolvedValueOnce({
      success: true,
      message: "Token desativado com sucesso.",
      item: { ...initialTokens[0], is_active: false },
    });
    (api.delete as any).mockResolvedValueOnce({ success: true, message: "Excluído" });

    render(<ServidorMcp />);
    const tokensTab = await screen.findByRole("tab", { name: /tokens de acesso/i });
    fireEvent.click(tokensTab);
    await screen.findByText("n8n Produção");

    fireEvent.click(screen.getByRole("button", { name: /desativar/i }));
    await waitFor(() => {
      expect(api.patch).toHaveBeenCalledWith("/admin/mcp/tokens/tok-1/toggle", {});
      expect(screen.getByText("Inativo")).toBeDefined();
    });

    fireEvent.click(screen.getByRole("button", { name: /^excluir$/i }));
    expect(screen.getByTestId("confirm-delete-modal-backdrop")).toBeDefined();

    fireEvent.click(screen.getByRole("button", { name: /excluir token/i }));
    await waitFor(() => {
      expect(api.delete).toHaveBeenCalledWith("/admin/mcp/tokens/tok-1");
      expect(screen.queryByText("n8n Produção")).toBeNull();
    });
  });
});
