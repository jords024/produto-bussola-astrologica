"""
email_service.py — Bússola Astrológica
Envio de e-mails transacionais (boas-vindas e recuperação de senha) via API REST do Brevo.
"""
import logging
import os

from dotenv import load_dotenv

from services.brevo_service import _send_brevo_email

load_dotenv()

logger = logging.getLogger(__name__)


def _get_dashboard_url() -> str:
    return os.getenv("DASHBOARD_URL", "https://bussolaastrologica.com.br/login").strip()


def _html_boas_vindas(name: str, email: str, password: str, sun_sign: str) -> str:
    first = name.split()[0] if name and name.strip() else "Cliente"
    dashboard_url = _get_dashboard_url()
    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Sua Bússola Astrológica está pronta 🧭</title>
</head>
<body style="margin:0;padding:0;background-color:#09090b;font-family:'Segoe UI',Roboto,Helvetica,Arial,sans-serif;">

  <!-- Wrapper -->
  <table width="100%" cellpadding="0" cellspacing="0" style="background-color:#09090b;padding:40px 20px;">
    <tr>
      <td align="center">
        <table width="560" cellpadding="0" cellspacing="0" style="max-width:560px;width:100%;background-color:#18181b;border:1px solid rgba(255,255,255,0.1);border-radius:16px;overflow:hidden;">

          <!-- Header -->
          <tr>
            <td style="background-color:#18181b;padding:36px 40px 24px;text-align:center;border-bottom:1px solid rgba(255,255,255,0.08);">
              <p style="margin:0 0 6px;font-size:11px;letter-spacing:3px;color:#d4af37;text-transform:uppercase;font-weight:600;">Bússola Astrológica</p>
              <h1 style="margin:0;font-size:26px;color:#f4f4f5;font-weight:700;">Leitura & Navegação Tática</h1>
              <p style="margin:8px 0 0;font-size:13px;color:#71717a;">por Crassus Gobbi</p>
            </td>
          </tr>

          <!-- Corpo principal -->
          <tr>
            <td style="padding:32px 40px;">

              <p style="margin:0 0 20px;font-size:18px;color:#f4f4f5;">
                Olá, <strong style="color:#d4af37;">{first}</strong> 🧭
              </p>

              <p style="margin:0 0 16px;font-size:15px;color:#a1a1aa;line-height:1.7;">
                Sua <strong>Bússola Astrológica</strong> foi mapeada com sucesso.
                Sua leitura personalizada está disponível para consulta e navegação das forças ativas.
              </p>

              <!-- Signo Solar -->
              <div style="background:rgba(212,175,55,0.06);border:1px solid rgba(212,175,55,0.25);border-radius:12px;padding:16px 20px;margin:0 0 24px;text-align:center;">
                <p style="margin:0 0 4px;font-size:11px;letter-spacing:2px;color:#d4af37;text-transform:uppercase;font-weight:600;">Seu Signo Solar</p>
                <p style="margin:0;font-size:22px;font-weight:bold;color:#f4f4f5;">☀️ {sun_sign}</p>
              </div>

              <p style="margin:0 0 8px;font-size:14px;font-weight:bold;color:#f4f4f5;">
                🔐 Seus dados de acesso:
              </p>
              <p style="margin:0 0 16px;font-size:13px;color:#71717a;line-height:1.5;">
                Guarde essas informações para acessar sua plataforma:
              </p>

              <!-- Credenciais -->
              <table width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 24px;">
                <tr>
                  <td style="background:#09090b;border:1px solid rgba(255,255,255,0.1);border-radius:10px;padding:16px 20px;">
                    <p style="margin:0 0 8px;font-size:12px;color:#71717a;">E-mail de acesso:</p>
                    <p style="margin:0 0 16px;font-size:15px;font-weight:bold;color:#f4f4f5;font-family:monospace;">{email}</p>
                    <p style="margin:0 0 8px;font-size:12px;color:#71717a;">Sua senha de acesso:</p>
                    <p style="margin:0;font-size:18px;font-weight:bold;color:#d4af37;font-family:monospace;letter-spacing:2px;">{password}</p>
                  </td>
                </tr>
              </table>

              <!-- CTA -->
              <div style="text-align:center;margin:0 0 28px;">
                <a href="{dashboard_url}"
                   style="display:inline-block;background:#d4af37;color:#09090b;text-decoration:none;padding:14px 36px;border-radius:8px;font-size:14px;font-weight:bold;letter-spacing:0.5px;">
                  🧭 Acessar Minha Bússola
                </a>
              </div>

            </td>
          </tr>

          <!-- Footer -->
          <tr>
            <td style="background-color:#121215;padding:20px 40px;text-align:center;border-top:1px solid rgba(255,255,255,0.05);">
              <p style="margin:0 0 6px;font-size:11px;color:#71717a;">Bússola Astrológica · Crassus Gobbi</p>
            </td>
          </tr>

        </table>
      </td>
    </tr>
  </table>

</body>
</html>"""


def send_boas_vindas(
    to_email: str,
    name: str,
    password: str,
    sun_sign: str,
) -> bool:
    """
    Envia o e-mail de boas-vindas com as credenciais de acesso via API REST do Brevo.
    Retorna True se enviou com sucesso, False se falhou.
    """
    first = name.split()[0] if name and name.strip() else "Cliente"
    return _send_brevo_email(
        to_email=to_email,
        name=name or "Cliente",
        subject=f"🧭 {first}, sua Bússola Astrológica está pronta!",
        html_content=_html_boas_vindas(name, to_email, password, sun_sign),
        log_hint=f"E-mail de boas-vindas para {to_email}",
    )


def _html_reset_senha_link(name: str, reset_url: str) -> str:
    first = name.split()[0] if name and name.strip() else "Cliente"
    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Redefinição de Senha 🧭</title>
</head>
<body style="margin:0;padding:0;background-color:#09090b;font-family:'Segoe UI',Roboto,Helvetica,Arial,sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0" style="background-color:#09090b;padding:40px 20px;">
    <tr>
      <td align="center">
        <table width="560" cellpadding="0" cellspacing="0" style="max-width:560px;width:100%;background-color:#18181b;border:1px solid rgba(255,255,255,0.1);border-radius:16px;overflow:hidden;">
          <tr>
            <td style="padding:36px 40px 24px;text-align:center;border-bottom:1px solid rgba(255,255,255,0.08);">
              <p style="margin:0 0 6px;font-size:11px;letter-spacing:3px;color:#d4af37;text-transform:uppercase;font-weight:600;">Bússola Astrológica</p>
              <h1 style="margin:0;font-size:24px;color:#f4f4f5;font-weight:700;">Redefinição de Senha</h1>
            </td>
          </tr>
          <tr>
            <td style="padding:32px 40px;">
              <p style="margin:0 0 20px;font-size:18px;color:#f4f4f5;">Olá, <strong style="color:#d4af37;">{first}</strong> 🧭</p>
              <p style="margin:0 0 16px;font-size:15px;color:#a1a1aa;line-height:1.7;">
                Recebemos uma solicitação para redefinir a senha da sua conta na Bússola Astrológica.
                Clique no botão abaixo para escolher sua nova senha:
              </p>
              <div style="text-align:center;margin:28px 0;">
                <a href="{reset_url}" style="display:inline-block;background:#d4af37;color:#09090b;text-decoration:none;padding:14px 36px;border-radius:8px;font-size:14px;font-weight:bold;">
                  🔑 Redefinir Minha Senha
                </a>
              </div>
              <p style="margin:0 0 12px;font-size:13px;color:#71717a;line-height:1.6;">
                Este link é válido por <strong>24 horas</strong>. Se você não solicitou a redefinição, pode ignorar este e-mail com segurança — sua senha atual permanece inalterada.
              </p>
              <p style="margin:16px 0 0;font-size:12px;color:#52525b;word-break:break-all;line-height:1.5;">
                Caso o botão não funcione, copie e cole este link no navegador:<br>
                <a href="{reset_url}" style="color:#d4af37;">{reset_url}</a>
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def send_password_reset(to_email: str, name: str, reset_url: str) -> bool:
    """
    Envia o e-mail com botão/link para redefinição de senha via API REST do Brevo.
    Retorna True se enviou com sucesso, False se falhou.
    """
    return _send_brevo_email(
        to_email=to_email,
        name=name or "Cliente",
        subject="🔑 Redefina sua senha — Bússola Astrológica",
        html_content=_html_reset_senha_link(name, reset_url),
        log_hint=f"E-mail de redefinição de senha para {to_email}",
    )
