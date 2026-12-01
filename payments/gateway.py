"""
Ponto único de acesso ao provedor de pagamento (hoje: PicPay Empresas).

    from payments import gateway
    pag = gateway.criar_pix(valor, descricao, referencia)
    pag = gateway.consultar(pag.id)
    gateway.desativar(pag.id)      # depois de pago: o link não aceita mais pagamento

O resto do sistema (api.py) só conversa com este módulo e com os tipos de
payments.base. Se um dia for preciso trocar de provedor, é só escrever um
módulo novo com as funções criar_pix() e consultar() — como payments/picpay.py —
e apontar o gateway pra ele; nada mais precisa mudar.
"""
from payments import picpay
from payments.base import ErroPagamento, Pagamento  # noqa: F401  (reexportados)


def criar_pix(*args, **kwargs) -> Pagamento:
    return picpay.criar_pix(*args, **kwargs)


def consultar(pagamento_id: str) -> Pagamento:
    return picpay.consultar(pagamento_id)

def desativar(pagamento_id: str) -> None:
    """Impede novos pagamentos na cobrança (já paga, ou que não vale mais)."""
    picpay.desativar(pagamento_id)