"""
API HTTP simples que expõe os painel unitv pro bot do
WhatsApp (processo Node.js separado) consultar via HTTP — sem precisar
reimplementar a automação Selenium em outra linguagem.

Mantém os dois painéis abertos e logados o tempo todo, seguindo o mesmo
padrão descrito no docstring de PainelBase (não abre/fecha o navegador
a cada consulta, só ao encerrar o processo de vez).

Endpoints:
    POST /consulta            consulta vencimento de um usuário
    GET  /planos              preços de tabela por período (1/3/6 meses)
    POST /pagamento/criar     confere pontos livres, reserva e gera o PIX (body: painel, usuario, meses, contato)
    POST /pagamento/<id>/expirar  fim do prazo do PIX: desativa o link e libera a reserva
    GET  /pagamento/<id>      estado do pagamento (consulta o PicPay)
    POST /renovar             confere o pagamento e renova no painel
    GET  /pagamentos/pendentes  pagos que ainda não foram renovados
    GET  /saude

Rodar com:
    python -m api

Precisa do Flask instalado:
    pip install flask
"""
import atexit
import os
import re
import signal
import sys
import threading
import time
import uuid

from flask import Flask, jsonify, request

import config
from panels.unitv import PainelUniTV, PontosInsuficientesError
from payments import gateway, registro
from payments.base import ErroPagamento

app = Flask(__name__)

# Cada painel tem seu próprio lock: o Selenium não é thread-safe, então
# só pode haver uma consulta rodando por vez em cada painel. Com o
# volume esperado (~200 clientes, uso esporádico), uma fila simples via
# lock resolve sem precisar de infraestrutura extra (fila de verdade,
# workers, etc.).
_painel_unitv = PainelUniTV()
_lock_unitv = threading.Lock()


_PAINEIS = {
    "unitv": (_painel_unitv, _lock_unitv)
}

# Mesma regra do bot: 6 a 40 caracteres, sem espaços. A API valida de
# novo porque não deve confiar só na validação de quem chama.
_USUARIO_VALIDO = re.compile(r"^[A-Za-z0-9_.-]{6,40}$")


def _iniciar_paineis() -> None:
    for nome, (painel, _lock) in _PAINEIS.items():
        print(f"[API] Iniciando e logando no painel {nome}...")
        painel.iniciar()
        painel.garantir_login()
        print(f"[API] Painel {nome} pronto.")


def _encerrar_paineis() -> None:
    """Fecha o Chrome direito ao parar a API, pra o perfil ser gravado em disco."""
    for nome, (painel, _lock) in _PAINEIS.items():
        try:
            painel.fechar()
            print(f"[API] Painel {nome} fechado.")
        except Exception as e:
            print(f"[API] Erro ao fechar {nome}: {e}")


atexit.register(_encerrar_paineis)
# SIGTERM (docker stop / systemctl) e SIGBREAK (fechar o console no Windows)
# viram uma saída normal, pra o atexit acima rodar.
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
if hasattr(signal, "SIGBREAK"):
    signal.signal(signal.SIGBREAK, lambda *_: sys.exit(0))


def _ler_painel_e_usuario(dados: dict):
    """Devolve (nome_painel, usuario, None) ou (None, None, resposta_de_erro)."""
    nome_painel = (dados.get("painel") or "").strip().lower()
    # Mantém a grafia digitada: quem decide como pesquisar (minúsculo primeiro,
    # depois a grafia original) é o PainelUniTV.
    usuario = (dados.get("usuario") or "").strip()

    if nome_painel not in _PAINEIS:
        return None, None, (jsonify(erro=f"Painel inválido: '{nome_painel}'. Use 'unitv'."), 400)

    if not usuario:
        return None, None, (jsonify(erro="Campo 'usuario' é obrigatório."), 400)

    if not _USUARIO_VALIDO.match(usuario):
        return None, None, (jsonify(erro="Usuário inválido (mínimo 6 caracteres, sem espaços)."), 400)

    return nome_painel, usuario, None


@app.route("/consulta", methods=["POST"])
def consulta():
    dados = request.get_json(silent=True) or {}
    nome_painel, usuario, erro = _ler_painel_e_usuario(dados)
    if erro:
        return erro

    painel, lock = _PAINEIS[nome_painel]

    # Só uma consulta por vez nesse painel específico — evita duas
    # requisições mexendo no mesmo navegador Selenium ao mesmo tempo.
    # Se vier uma segunda requisição enquanto a primeira roda, ela
    # simplesmente espera aqui até o lock liberar.
    print(f"[API] Consulta de '{usuario}' aguardando a vez no painel {nome_painel}...")
    with lock:
        print(f"[API] Consulta de '{usuario}' começou.")
        try:
            # Checagem rápida antes de cada consulta — se a sessão caiu
            # por algum motivo (expirou, deslogou), refaz o login sozinho
            # em vez de a consulta simplesmente falhar.
            painel.garantir_login()
            info = painel.verificar_usuario(usuario)
        except Exception as e:
            print(f"[API] Erro ao consultar '{usuario}' no painel {nome_painel}: {e}")
            return jsonify(erro="Erro ao consultar o painel. Tente novamente em instantes."), 500

    return jsonify(
        existe=info.existe,
        dias_restantes=info.dias_restantes,
        data_expiracao=info.data_expiracao.isoformat() if info.data_expiracao else None,
        nome_cliente=info.nome_cliente,
    )


# --- pagamento ---------------------------------------------------------

# Preço de tabela, mostrado ao cliente no menu de renovação.
PRECOS_TABELA = {1: 30.00, 3: 80.00, 6: 140.00}

# MODO TESTE: enquanto não for None, TODO PIX sai com este valor (R$ 0,01),
# mas o cliente continua vendo o preço de tabela no menu.
# Pra produção, troque por None e o PIX passa a cobrar o preço de tabela.
VALOR_PIX_TESTE = None


def _preco_para(meses: int) -> float:
    """Valor que será COBRADO no PIX."""
    if VALOR_PIX_TESTE is not None:
        return VALOR_PIX_TESTE
    return PRECOS_TABELA[meses]


# --- reserva de pontos -----------------------------------------------------
# Enquanto um PIX está em aberto, os pontos dele ficam "reservados": entram
# na conta de pontos livres (pontos do painel - reservados), sem mexer no
# painel. A reserva vale o mesmo tempo do PIX e é liberada ao expirar,
# cancelar, ou quando a renovação é processada. Fica em memória: se a API
# reiniciar, as reservas se perdem (PIX em aberto deixa de contar).

VALIDADE_PIX_SEG = 5 * 60       # tempo que o cliente tem pra pagar
FOLGA_RESERVA_SEG = 20          # a reserva dura um pouco mais, pro bot expirar o PIX antes

_reservas: dict[str, dict] = {}
_lock_reservas = threading.Lock()


def _pontos_reservados(nome_painel: str) -> int:
    agora = time.monotonic()
    with _lock_reservas:
        for chave in [c for c, r in _reservas.items() if r["expira"] <= agora]:
            del _reservas[chave]
        return sum(r["meses"] for r in _reservas.values() if r["painel"] == nome_painel)


def _reservar(nome_painel: str, meses: int) -> str:
    chave = uuid.uuid4().hex
    with _lock_reservas:
        _reservas[chave] = {
            "painel": nome_painel,
            "meses": meses,
            "pagamento_id": None,
            "expira": time.monotonic() + VALIDADE_PIX_SEG + FOLGA_RESERVA_SEG,
        }
    return chave


def _vincular_reserva(chave: str, pagamento_id: str) -> None:
    with _lock_reservas:
        if chave in _reservas:
            _reservas[chave]["pagamento_id"] = str(pagamento_id)


def _cancelar_reserva(chave: str) -> None:
    with _lock_reservas:
        _reservas.pop(chave, None)


def _liberar_reserva(pagamento_id: str) -> None:
    pagamento_id = str(pagamento_id)
    with _lock_reservas:
        for chave in [c for c, r in _reservas.items() if r["pagamento_id"] == pagamento_id]:
            del _reservas[chave]


@app.route("/planos", methods=["GET"])
def planos():
    """Preços de tabela por período, pro bot mostrar no menu."""
    return jsonify(planos=[
        {"meses": m, "valor": PRECOS_TABELA[m]} for m in sorted(PRECOS_TABELA)
    ])



def _fechar_link(pagamento_id: str, pag) -> None:
    """Link já pago: desativa pra ninguém pagar de novo. Se falhar, só
    avisa no log — o plano já está pago e a renovação não pode travar por
    isso (a trava de 'renovar uma vez só' fica no registro)."""
    if pag.status_detail == "multiple_paid":
        print(f"[API] ALERTA: pagamento {pagamento_id} recebeu MAIS DE UM pagamento — "
              "conferir no painel do PicPay e estornar o excedente.")
    try:
        gateway.desativar(pagamento_id)
    except ErroPagamento as e:
        print(f"[API] AVISO: não consegui desativar o link {pagamento_id} após o pagamento: {e}")

@app.route("/pagamento/criar", methods=["POST"])
def pagamento_criar():
    """Gera o PIX. A quantidade de meses vem do cliente (validada aqui);
    o VALOR é sempre calculado no servidor, nunca vem do bot."""
    dados = request.get_json(silent=True) or {}
    nome_painel, usuario, erro = _ler_painel_e_usuario(dados)
    if erro:
        return erro

    painel, lock = _PAINEIS[nome_painel]

    try:
        meses = int(dados.get("meses"))
    except (TypeError, ValueError):
        meses = None
    if meses not in painel.MESES_PERMITIDOS:
        return jsonify(erro=f"Campo 'meses' inválido. Use um destes: {list(painel.MESES_PERMITIDOS)}."), 400

    contato = (dados.get("contato") or "").strip() or None
    referencia = f"{nome_painel}:{usuario}"
    valor = _preco_para(meses)
    dias = meses * 30

    # Antes de cobrar: confere se a conta de revenda tem pontos LIVRES pra essa
    # renovação (1 ponto por mês): pontos do painel menos os já reservados por
    # outros PIX em aberto. Sem pontos, nem gera o PIX. A reserva é feita
    # dentro do lock, então dois clientes não passam juntos pelo último ponto.
    with lock:
        try:
            painel.garantir_login()
            pontos = painel.ler_pontos()
        except Exception as e:
            print(f"[API] Erro ao conferir pontos no painel {nome_painel}: {e}")
            return jsonify(erro="Não consegui conferir a disponibilidade agora. Tente novamente em instantes."), 500

        reservados = _pontos_reservados(nome_painel)
        livres = pontos - reservados
        chave_reserva = _reservar(nome_painel, meses) if livres >= meses else None

    if chave_reserva is None:
        print(f"[API] Renovação de '{usuario}' bloqueada: {pontos} ponto(s) no painel, "
              f"{reservados} reservado(s), precisa de {meses}.")
        return jsonify(
            erro="Sem pontos suficientes no painel para renovar.",
            motivo="sem_pontos",
            meses=meses,
            pontos_disponiveis=max(livres, 0),
        ), 409

    try:
        pag = gateway.criar_pix(
            valor=valor,
            descricao=f"Renovação de plano ({meses} {'mês' if meses == 1 else 'meses'})",
            referencia=referencia,
            minutos_validade=VALIDADE_PIX_SEG // 60,
        )
    except ErroPagamento as e:
        _cancelar_reserva(chave_reserva)
        print(f"[API] Erro ao criar PIX para '{usuario}': {e}")
        return jsonify(erro="Não consegui gerar o PIX agora. Tente novamente em instantes."), 502

    _vincular_reserva(chave_reserva, pag.id)
    registro.registrar(
        pagamento_id=pag.id, painel=nome_painel, usuario=usuario,
        referencia=referencia, valor=pag.valor, dias=dias,
        contato=contato, status=pag.status,
    )
    print(f"[API] PIX {pag.id} criado: {usuario} / R$ {pag.valor:.2f}")

    return jsonify(
        pagamento_id=pag.id,
        valor=pag.valor,
        meses=meses,
        dias=dias,
        validade_min=VALIDADE_PIX_SEG // 60,
        qr_code=pag.qr_code,
        qr_code_base64=pag.qr_code_base64,
        expira_em=pag.expira_em,
    )


@app.route("/pagamento/<pagamento_id>", methods=["GET"])
def pagamento_status(pagamento_id):
    reg = registro.obter(pagamento_id)
    if reg is None:
        return jsonify(erro="Pagamento não encontrado."), 404

    try:
        pag = gateway.consultar(pagamento_id)
    except ErroPagamento as e:
        print(f"[API] Erro ao consultar pagamento {pagamento_id}: {e}")
        return jsonify(erro="Não consegui consultar o pagamento agora."), 502

    registro.atualizar_status(pagamento_id, pag.status)
    if pag.aprovado:
        _fechar_link(pagamento_id, pag)
    elif pag.encerrado:
        _liberar_reserva(pagamento_id)  # expirou/cancelou sem pagar
    return jsonify(
        pagamento_id=pagamento_id,
        status=pag.status,
        aprovado=pag.aprovado,
        encerrado=pag.encerrado,
        renovado=bool(reg["renovado"]),
    )


@app.route("/pagamento/<pagamento_id>/expirar", methods=["POST"])
def pagamento_expirar(pagamento_id):
    """Fim do prazo do PIX (5 min). Confere uma última vez: se foi pago no
    último instante, devolve aprovado=True (o bot segue pra renovação).
    Se não, desativa o link (pra ninguém pagar depois do prazo) e libera
    os pontos reservados."""
    reg = registro.obter(pagamento_id)
    if reg is None:
        return jsonify(erro="Pagamento não encontrado."), 404

    try:
        pag = gateway.consultar(pagamento_id)
    except ErroPagamento as e:
        print(f"[API] Erro ao consultar pagamento {pagamento_id} ao expirar: {e}")
        return jsonify(erro="Não consegui consultar o pagamento agora."), 502

    registro.atualizar_status(pagamento_id, pag.status)
    if pag.aprovado:
        return jsonify(aprovado=True)

    _liberar_reserva(pagamento_id)
    # Se o PicPay já expirou o link sozinho, não há o que desativar.
    if not pag.encerrado:
        try:
            gateway.desativar(pagamento_id)
        except ErroPagamento as e:
            print(f"[API] AVISO: não consegui desativar o link {pagamento_id} expirado: {e}")
    return jsonify(aprovado=False, expirado=True)


@app.route("/renovar", methods=["POST"])
def renovar():
    """
    Renova no painel o usuário de um pagamento APROVADO.

    Não confia no bot: re-consulta o PicPay, confere valor e
    referência contra o que foi registrado na criação e só renova uma
    vez por pagamento (idempotente — pode ser chamado de novo sem risco).
    """
    dados = request.get_json(silent=True) or {}
    pagamento_id = str(dados.get("pagamento_id") or "").strip()

    reg = registro.obter(pagamento_id) if pagamento_id else None
    if reg is None:
        return jsonify(erro="Pagamento não encontrado."), 404

    # Idempotência antes de qualquer chamada externa: depois de pago o link
    # pode ter sido desativado, então uma segunda chamada não pode depender
    # de reconsultá-lo no PicPay.
    if reg["renovado"]:
        return jsonify(renovado=True, ja_renovado=True)

    try:
        pag = gateway.consultar(pagamento_id)
    except ErroPagamento as e:
        print(f"[API] Erro ao confirmar pagamento {pagamento_id}: {e}")
        return jsonify(erro="Não consegui confirmar o pagamento agora."), 502

    registro.atualizar_status(pagamento_id, pag.status)

    if not pag.aprovado:
        return jsonify(erro="Pagamento ainda não aprovado.", status=pag.status), 409

    # Pago: o link não pode mais receber pagamento (de novo, caso o
    # acompanhamento em /pagamento/<id> não tenha chegado a fazer isso).
    _fechar_link(pagamento_id, pag)

    # Se o provedor devolver a referência (usuario) junto do pagamento, conferimos.
    # O PicPay não devolve (external_reference=None) — nele o vínculo é o próprio id
    # da cobrança, que só existe porque NÓS o geramos e registramos.
    ref_diverge = pag.external_reference is not None and pag.external_reference != reg["referencia"]
    if abs(pag.valor - reg["valor"]) > 0.001 or ref_diverge:
        print(f"[API] ALERTA: pagamento {pagamento_id} não bate com o registro "
              f"(valor {pag.valor} x {reg['valor']}, ref {pag.external_reference!r} x {reg['referencia']!r}).")
        return jsonify(erro="Pagamento não confere com o registro."), 409

    painel, lock = _PAINEIS[reg["painel"]]

    with lock:
        # Relê dentro do lock: se duas chamadas chegarem juntas, a segunda
        # espera aqui e já enxerga o `renovado` da primeira.
        reg = registro.obter(pagamento_id)
        if reg["renovado"]:
            return jsonify(renovado=True, ja_renovado=True)

        # Estamos dentro do lock do painel: ninguém lê os pontos até esta
        # renovação terminar, então já dá pra soltar a reserva.
        _liberar_reserva(pagamento_id)

        try:
            painel.garantir_login()
            ok = painel.renovar(reg["usuario"], dias=reg["dias"])
        except PontosInsuficientesError as e:
            print(f"[API] Pagamento {pagamento_id} APROVADO ({reg['usuario']}), "
                  f"mas sem pontos no painel ({e}) — repor pontos e renovar manualmente.")
            return jsonify(renovado=False, motivo="sem_pontos")
        except Exception as e:
            print(f"[API] Erro ao renovar '{reg['usuario']}' (pagamento {pagamento_id}): {e}")
            return jsonify(erro="Erro ao renovar no painel."), 500

        if not ok:
            print(f"[API] Painel recusou a renovação de '{reg['usuario']}' (pagamento {pagamento_id}).")
            return jsonify(erro="O painel não confirmou a renovação."), 500

        registro.marcar_renovado(pagamento_id)

        # Lê a nova data pra mostrar ao cliente (se falhar, a renovação
        # já valeu — só não mostramos a data).
        data_expiracao = None
        try:
            info = painel.verificar_usuario(reg["usuario"])
            if info.data_expiracao:
                data_expiracao = info.data_expiracao.isoformat()
        except Exception as e:
            print(f"[API] Renovou, mas não consegui reler a data: {e}")

    return jsonify(renovado=True, ja_renovado=False, data_expiracao=data_expiracao)


@app.route("/pagamentos/pendentes", methods=["GET"])
def pagamentos_pendentes():
    """Pagamentos aprovados que ainda não foram renovados (pra conferência
    manual ou pra uma rotina de recuperação)."""
    return jsonify(pendentes=registro.listar_pagos_sem_renovacao())


@app.route("/pagamentos/<pagamento_id>/alerta", methods=["POST"])
def marcar_pagamento_alertado(pagamento_id: str):
    """Marca que o admin já foi avisado sobre este pagamento.

    Tira o pagamento da lista de pendentes (inclusive depois de reiniciar o
    bot) sem apagar o registro de que o cliente pagou. Idempotente.
    """
    if registro.obter(pagamento_id) is None:
        return jsonify(erro="Pagamento não encontrado."), 404
    registro.marcar_alertado(pagamento_id)
    return jsonify(ok=True)


@app.route("/saude", methods=["GET"])
def saude():
    """Endpoint simples pra checar se a API está de pé (útil pro bot
    Node avisar no console se a API Python não estiver rodando)."""
    return jsonify(status="ok")


if __name__ == "__main__":
    if not (config.PICPAY_CLIENT_ID and config.PICPAY_CLIENT_SECRET):
        print("[API] AVISO: PICPAY_CLIENT_ID/PICPAY_CLIENT_SECRET não definidos — "
              "a renovação (pagamento) não vai funcionar.")
    _iniciar_paineis()
    host = os.environ.get("API_HOST", "127.0.0.1")
    porta = int(os.environ.get("API_PORT", "5000"))
    print(f"[API] Escutando em http://{host}:{porta}")
    app.run(host=host, port=porta, threaded=True)