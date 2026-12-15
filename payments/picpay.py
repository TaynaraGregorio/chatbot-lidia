"""
Pagamento via PIX no PicPay Empresas usando a API de LINK DE PAGAMENTO
(docs: developers-business.picpay.com/payment-link).

Uso:
    pag = criar_pix(30.00, "Renovação", referencia="unitv:abc123")
    pag = consultar(pag.id)

Como a API de Link de Pagamento funciona:
  - Autenticação OAuth2 `client_credentials`; o token vale só 5 minutos,
    então é guardado em cache e renovado sozinho (com lock, porque a API
    Flask atende várias requisições em threads).
  - POST /paymentlink/create cria a cobrança e devolve o "copia e cola"
    (`brcode`), o `link` de checkout e o `deeplink`. NÃO devolve imagem do
    QR code: o PNG é gerado aqui, localmente (pacote `segno`, opcional).
  - O id da cobrança é gerado PELO PICPAY: é o último trecho da URL do
    `link` (ex.: https://link.picpay.com/p/1688060808649dc38881cdc →
    1688060808649dc38881cdc). Esse é o `Pagamento.id` daqui pra frente.
  - GET /paymentlink/{id}              detalhes e status do link
    (active / expired / deleted).
  - GET /paymentlink/{id}/transactions pagamentos recebidos pelo link
    (status "PAYED" = pago). É daqui que sai o "aprovado".
  - Valores trafegam em CENTAVOS.

ATENÇÃO — um link de pagamento pode, em tese, ser pago mais de uma vez.
Quem garante que o plano só renova UMA vez é o registro local
(payments/registro.py, coluna `renovado`), não o PicPay.
"""
import base64
import io
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests

import config
from payments.base import ErroPagamento, Pagamento

# Produção. O token e a API ficam em hosts diferentes. Podem ser trocados
# pelo .env (PICPAY_TOKEN_URL / PICPAY_API_URL) sem mexer no código.
TOKEN_URL_PRODUCAO = "https://ecommerce-api.svc.picpay.com/oauth2/token"
API_URL_PRODUCAO = "https://api.picpay.com/v1"
# Sandbox do Link de Pagamento (credenciais próprias, geradas em
# "Credenciais Sandbox" no painel — NÃO servem em produção).
TOKEN_URL_SANDBOX = "https://api.ms.qa.limbo.work/oauth2/token"
API_URL_SANDBOX = "https://api.ms.qa.limbo.work/sandbox/v1"

FUSO_BR = timezone(timedelta(hours=-3))
TIMEOUT_HTTP = 20

# Renova o token um pouco antes de vencer, pra nunca mandar um token
# que expira no meio da requisição.
MARGEM_TOKEN_S = 30

_lock_token = threading.Lock()
_token: str | None = None
_token_expira: float = 0.0


def _sandbox() -> bool:
    return (config.PICPAY_AMBIENTE or "producao").strip().lower().startswith("homolog")


def _token_url() -> str:
    return config.PICPAY_TOKEN_URL or (TOKEN_URL_SANDBOX if _sandbox() else TOKEN_URL_PRODUCAO)


def _api_url() -> str:
    base = config.PICPAY_API_URL or (API_URL_SANDBOX if _sandbox() else API_URL_PRODUCAO)
    return base.rstrip("/")


def _limpar_cache_token() -> None:
    global _token, _token_expira
    with _lock_token:
        _token = None
        _token_expira = 0.0


def _mensagem_erro(corpo) -> str:
    """Junta o que a API disser sobre o erro. O formato varia (422 de
    validação, 503...), então tenta os campos comuns e, se não achar
    nenhum, devolve o corpo bruto — melhor ver o JSON do que nada."""
    if not isinstance(corpo, dict):
        return ""
    partes = []
    erro = corpo.get("error")
    if isinstance(erro, dict) and erro.get("message"):
        partes.append(str(erro["message"]))
    if corpo.get("message"):
        partes.append(str(corpo["message"]))
    if corpo.get("businessCode"):
        partes.append(f"código {corpo['businessCode']}")
    for e in corpo.get("errors") or []:
        if isinstance(e, dict) and e.get("message"):
            campo = f" ({e['field']})" if e.get("field") else ""
            partes.append(f"{e['message']}{campo}")
        elif isinstance(e, str):
            partes.append(e)
    return " | ".join(partes)


def _parece_html(resp) -> bool:
    tipo = str((getattr(resp, "headers", None) or {}).get("Content-Type") or "").lower()
    inicio = (resp.text or "").lstrip()[:15].lower()
    return "html" in tipo or inicio.startswith(("<!doctype", "<html"))


def _texto_de_html(texto: str, limite: int = 120) -> str:
    """Tira CSS/JS/tags de uma página HTML de erro e devolve só o texto."""
    texto = re.sub(r"(?is)<(style|script).*?</\1>", " ", texto)
    texto = re.sub(r"(?s)<[^>]+>", " ", texto)
    return re.sub(r"\s+", " ", texto).strip()[:limite]


def _chamar(metodo: str, url: str, json: dict | None = None,
            autenticar: bool = True, _tentativa: int = 1) -> dict:
    headers = {"Content-Type": "application/json", "accept": "application/json"}
    if autenticar:
        headers["Authorization"] = f"Bearer {_obter_token()}"

    try:
        resp = requests.request(metodo, url, headers=headers, json=json, timeout=TIMEOUT_HTTP)
    except requests.RequestException as e:
        raise ErroPagamento(f"Falha de rede falando com o PicPay: {type(e).__name__}") from e

    # Token recusado (revogado, ou venceu antes do esperado): pega outro
    # e tenta uma única vez de novo.
    if resp.status_code == 401 and autenticar and _tentativa == 1:
        _limpar_cache_token()
        return _chamar(metodo, url, json=json, autenticar=True, _tentativa=2)

    try:
        corpo = resp.json()
    except ValueError:
        corpo = {}

    if resp.status_code not in (200, 201, 204):
        if _parece_html(resp):
            # Página HTML ("Server Error") em vez de JSON: não é uma resposta
            # normal da API, é falha interna do servidor do PicPay.
            detalhe = (f"resposta em HTML, falha interna do servidor do PicPay "
                       f"({metodo} {urlparse(url).path}): {_texto_de_html(resp.text or '')}")
        else:
            detalhe = _mensagem_erro(corpo) or (resp.text or "")[:300]
        erro = ErroPagamento(f"PicPay respondeu {resp.status_code}: {detalhe}")
        # Guardado à parte pra quem chama distinguir, por exemplo, um link
        # que não existe mais (404) de uma falha de rede/servidor.
        erro.status_code = resp.status_code
        raise erro

    return corpo if isinstance(corpo, dict) else {}


def _obter_token() -> str:
    global _token, _token_expira
    with _lock_token:
        if _token and time.monotonic() < _token_expira - MARGEM_TOKEN_S:
            return _token

        if not config.PICPAY_CLIENT_ID or not config.PICPAY_CLIENT_SECRET:
            raise ErroPagamento("PICPAY_CLIENT_ID / PICPAY_CLIENT_SECRET não estão definidos no .env.")

        corpo = _chamar("POST", _token_url(), autenticar=False, json={
            "grant_type": "client_credentials",
            "client_id": config.PICPAY_CLIENT_ID,
            "client_secret": config.PICPAY_CLIENT_SECRET,
        })
        token = corpo.get("access_token")
        if not token:
            raise ErroPagamento("O PicPay não devolveu o token de acesso.")

        _token = token
        _token_expira = time.monotonic() + float(corpo.get("expires_in") or 300)
        return _token


# --- tradução das respostas ---------------------------------------------

def _id_do_link(link: str | None) -> str | None:
    """https://link.picpay.com/p/1688060808649dc38881cdc → 1688060808649dc38881cdc"""
    if not link:
        return None
    return link.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1] or None


def _gerar_qr_png_base64(codigo: str) -> str | None:
    """PNG do QR code em base64, gerado localmente com `segno` (puro
    Python, sem outras dependências). Se o pacote não estiver instalado
    devolve None — o bot então manda só o 'copia e cola', que já funciona."""
    try:
        import segno
    except ImportError:
        return None
    buf = io.BytesIO()
    segno.make(codigo, error="m").save(buf, kind="png", scale=8, border=4)
    return base64.b64encode(buf.getvalue()).decode()


def _status_da_transacao(status: str) -> str | None:
    """Status de UMA transação do link → vocabulário de payments.base.
    Status desconhecido devolve None (ignorado): só vira 'approved' com
    PAYED/PAID explícito."""
    s = str(status or "").upper()
    if "CHARGEBACK" in s:
        return "charged_back"
    if "REFUND" in s:
        return "refunded"
    if s in ("PAYED", "PAID"):
        return "approved"
    return None


def _resumir_transacoes(transacoes: list) -> tuple[str | None, float | None]:
    """Olha as transações do link e devolve (status, valor). Pago só conta
    se não houver estorno/chargeback junto; o valor é o da transação paga."""
    traduzidas = [(_status_da_transacao(t.get("status")), t.get("amount")) for t in transacoes]
    status = {s for s, _ in traduzidas if s}

    if "charged_back" in status:
        return "charged_back", None
    if "refunded" in status:
        return "refunded", None
    for s, centavos in traduzidas:
        if s == "approved":
            return "approved", round((centavos or 0) / 100, 2)
    return None, None


def _detalhes_do_link(dados: dict) -> dict:
    """A consulta devolve os dados da cobrança dentro de `details.charge`."""
    return (dados.get("details") or dados).get("charge") or {}


# --- API pública do módulo ----------------------------------------------

def criar_pix(valor: float, descricao: str, referencia: str,
              email: str | None = None, minutos_validade: int | None = None) -> Pagamento:
    """Cria um link de pagamento só com PIX e devolve o 'copia e cola'.

    `referencia` e `email` não são enviados ao PicPay (a API de link não
    tem esses campos); ficam só pra manter a interface genérica do
    gateway. A ligação pagamento ↔ usuário é feita pelo registro local
    (payments/registro.py), que guarda o id do link gerado aqui."""
    valor = round(float(valor), 2)
    if valor <= 0:
        raise ErroPagamento("O valor do pagamento deve ser maior que zero.")

    minutos = int(minutos_validade or config.PAGAMENTO_VALIDADE_MIN)
    expira = datetime.now(timezone.utc) + timedelta(minutes=minutos)

    corpo = {
        "charge": {
            "name": "Renovacao de plano",
            "description": (descricao or "Renovacao de plano")[:100],
            "order_number": uuid.uuid4().hex[:12],
            "payment": {
                "methods": ["BRCODE"],
                # Só PIX: com "PICPAY" junto o código gerado é um link do app
                # PicPay (COM.PICPAY.LINK) e não funciona no app de outros bancos.
                "brcode_arrangements": ["PIX"],
            },
            "amounts": {"product": int(round(valor * 100))},
        },
        "options": {
            "allow_create_pix_key": not _sandbox(),
            "expiration_date": expira.strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }

    dados = _chamar("POST", f"{_api_url()}/paymentlink/create", json=corpo)

    codigo = dados.get("brcode")
    if not codigo:
        raise ErroPagamento("O PicPay criou o link mas não devolveu o código PIX (brcode).")
    link_id = _id_do_link(dados.get("link"))
    if not link_id:
        raise ErroPagamento("O PicPay criou o link mas não devolveu a URL do link (campo 'link').")

    centavos = dados.get("amount")
    return Pagamento(
        id=link_id,
        status="pending",
        valor=round((centavos if centavos is not None else corpo["charge"]["amounts"]["product"]) / 100, 2),
        qr_code=codigo,
        qr_code_base64=_gerar_qr_png_base64(codigo),
        ticket_url=dados.get("link"),
        expira_em=expira.astimezone(FUSO_BR).isoformat(timespec="seconds"),
    )


def consultar(pagamento_id: str) -> Pagamento:
    """Estado atual de um link: pago (via transações), expirado/apagado
    (via detalhes do link) ou ainda pendente."""
    base = f"{_api_url()}/paymentlink/{pagamento_id}"

    try:
        transacoes = _chamar("GET", f"{base}/transactions").get("transactions") or []
    except ErroPagamento as e:
        # Quando o link é desativado (é o que fazemos logo depois de detectar
        # o pagamento), o PicPay apaga as transações e o endpoint passa a
        # responder 404. Os detalhes do link continuam acessíveis e trazem
        # totalSales, que usamos pra não perder a prova do pagamento.
        if getattr(e, "status_code", None) != 404:
            raise
        cobranca = _detalhes_do_link(_chamar("GET", base))
        total = int(cobranca.get("totalSales") or 0)
        valor = round((cobranca.get("amount") or 0) / 100, 2)
        if total >= 1:
            return Pagamento(
                id=str(pagamento_id),
                status="approved",
                status_detail="multiple_paid" if total > 1 else None,
                valor=valor,
            )
        return Pagamento(id=str(pagamento_id), status="cancelled",
                         status_detail="deleted", valor=valor)

    status, valor_pago = _resumir_transacoes(transacoes)

    # Pago/estornado já decide; só consulta os detalhes quando falta
    # saber se o link segue ativo ou expirou.
    if status in ("approved", "refunded", "charged_back"):
        # Mais de uma transação paga no mesmo link = cliente pagou em dobro
        # (ou o link foi pago de novo antes de ser desativado).
        pagas = sum(1 for t in transacoes if _status_da_transacao(t.get("status")) == "approved")
        detalhe = "multiple_paid" if status == "approved" and pagas > 1 else None
        return Pagamento(id=str(pagamento_id), status=status, status_detail=detalhe,
                         valor=valor_pago or 0.0)

    cobranca = _detalhes_do_link(_chamar("GET", base))
    estado = str(cobranca.get("status") or "").lower()
    centavos = cobranca.get("amount") or 0
    valor = round(centavos / 100, 2)

    if estado == "expired":
        return Pagamento(id=str(pagamento_id), status="cancelled", status_detail="expired", valor=valor)
    if estado == "deleted":
        return Pagamento(id=str(pagamento_id), status="cancelled", status_detail="deleted", valor=valor)
    return Pagamento(id=str(pagamento_id), status="pending", valor=valor)


def desativar(pagamento_id: str) -> None:
    """Desativa o link (POST /paymentlink/{id}/inactive) pra ele não poder
    mais ser pago. Chamado assim que o pagamento é aprovado: o link vale
    para UM pagamento só. Levanta ErroPagamento se o PicPay recusar — quem
    chama decide se isso é grave (em api.py é só um aviso no log)."""
    _chamar("POST", f"{_api_url()}/paymentlink/{pagamento_id}/inactive")