"""
Carrega as variáveis do .env e expõe como constantes.
Todo o resto do projeto importa daqui, nunca lê o .env diretamente.
"""
import os
from dotenv import load_dotenv

load_dotenv()


def _get(key: str, required: bool = True, default: str | None = None) -> str:
    value = os.getenv(key, default)
    if required and not value:
        raise RuntimeError(
            f"Variável de ambiente '{key}' não definida. "
            f"Confira se o arquivo .env existe e foi preenchido (veja .env.example)."
        )
    return value


# Painel UniTV
UNITV_URL = _get("UNITV_URL")
UNITV_USER = _get("UNITV_USER")
UNITV_PASSWORD = _get("UNITV_PASSWORD")

# Selenium
HEADLESS = _get("HEADLESS", required=False, default="true").lower() == "true"

# PicPay Empresas — API de LINK DE PAGAMENTO. Credenciais geradas em
# Painel do Lojista > Integrações > card "Link de Pagamento" > Gerar token
# (o client_secret só aparece uma vez!).
PICPAY_CLIENT_ID = _get("PICPAY_CLIENT_ID", required=False)
PICPAY_CLIENT_SECRET = _get("PICPAY_CLIENT_SECRET", required=False)
# "producao" ou "homologacao" (sandbox, sem dinheiro real). O sandbox usa
# credenciais PRÓPRIAS ("Credenciais Sandbox" no painel) — as de produção
# não funcionam nele e vice-versa.
PICPAY_AMBIENTE = _get("PICPAY_AMBIENTE", required=False, default="producao")
# Opcionais: só preencha se o PicPay mudar os endereços e você quiser
# apontar pra eles sem mexer no código (vazio = usa o padrão do ambiente).
PICPAY_TOKEN_URL = _get("PICPAY_TOKEN_URL", required=False) or None
PICPAY_API_URL = _get("PICPAY_API_URL", required=False) or None

# Regras da renovação (definidas no servidor — o bot nunca decide o valor)
PRECO_RENOVACAO = float(_get("PRECO_RENOVACAO", required=False, default="30.00"))
DIAS_RENOVACAO = int(_get("DIAS_RENOVACAO", required=False, default="30"))
# Validade do link/PIX em minutos. Obs.: a documentação do PicPay só mostra
# datas "cheias" (meia-noite) em expirationDate — confira na primeira
# cobrança real se ele respeita o horário.
PAGAMENTO_VALIDADE_MIN = int(_get("PAGAMENTO_VALIDADE_MIN", required=False, default="30"))

# WhatsApp (só exigido quando o módulo do bot for usado)
WHATSAPP_TOKEN = _get("WHATSAPP_TOKEN", required=False)
WHATSAPP_PHONE_NUMBER_ID = _get("WHATSAPP_PHONE_NUMBER_ID", required=False)
WHATSAPP_VERIFY_TOKEN = _get("WHATSAPP_VERIFY_TOKEN", required=False)