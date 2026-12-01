"""
Tipos comuns aos provedores de pagamento (hoje só o PicPay).

O resto do sistema (api.py, bot, registro) só conhece estes tipos e o
vocabulário de status abaixo — nunca os detalhes de cada provedor. Cada
provedor traduz o que a sua API devolve para este formato.

Status usados:
    pending      aguardando pagamento
    approved     pago
    cancelled    cancelado ou expirado (status_detail='expired' se expirou)
    rejected     negado / erro
    refunded     estornado
    charged_back contestado (chargeback)
"""
from dataclasses import dataclass


class ErroPagamento(Exception):
    """Qualquer falha ao falar com o provedor de pagamento."""


@dataclass
class Pagamento:
    id: str
    status: str
    valor: float
    # Alguns provedores devolvem a referência de volta; o PicPay não.
    # Quando for None, a API não compara.
    external_reference: str | None = None
    status_detail: str | None = None
    qr_code: str | None = None          # PIX copia e cola
    qr_code_base64: str | None = None   # PNG do QR em base64 (sem prefixo data:)
    ticket_url: str | None = None
    expira_em: str | None = None

    @property
    def aprovado(self) -> bool:
        return self.status == "approved"

    @property
    def encerrado(self) -> bool:
        """Terminou sem ser pago e não vai mais mudar."""
        return self.status in ("cancelled", "rejected", "refunded", "charged_back")