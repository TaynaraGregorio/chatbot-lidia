"""
Testes do pagamento (PicPay, API de Link de Pagamento, PIX) e dos endpoints da API.

Três modos:

  1) OFFLINE (padrão) — sem internet, sem credenciais, sem abrir navegador.
     Valida o módulo do PicPay, o registro SQLite e os
     endpoints /pagamento/criar, /pagamento/<id> e /renovar com respostas
     simuladas:

         python -m tests.test_pagamento

  2) LIVE — cria um link/PIX de verdade no PicPay, salva o QR em qr_teste.png
     (se o pacote segno estiver instalado), imprime o "copia e cola" e espera
     você pagar. Roda o modo offline antes. O valor padrão é R$ 0,01:

         python -m tests.test_pagamento --live
         python -m tests.test_pagamento --live --valor 1.00 --espera 600

     Dica: com PICPAY_AMBIENTE=homologacao (e as credenciais SANDBOX) dá pra
     validar a criação do link e a consulta no sandbox do PicPay, sem dinheiro
     real — mas lá não existe como pagar de verdade, então o status fica pendente.

  3) STATUS — consulta um pagamento já criado (use o id impresso no --live):

         python -m tests.test_pagamento --status <id>
"""
import argparse
import base64
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from unittest.mock import patch

import config
from payments import gateway, picpay, registro
from payments.base import ErroPagamento, Pagamento

# PNG 1x1 válido, só pra simular o campo qr_code_base64.
_PNG_1X1 = base64.b64encode(bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
)).decode()


class _RespostaFalsa:
    """Imita o objeto de resposta do `requests`."""

    def __init__(self, status_code: int, corpo: dict):
        self.status_code = status_code
        self._corpo = corpo
        self.text = json.dumps(corpo)

    def json(self):
        return self._corpo


class _PainelFalso:
    """Substitui o PainelUniTV nos testes da API (sem Selenium)."""

    MESES_PERMITIDOS = (1, 3, 6)

    def __init__(self, renovar_impl=None):
        self.chamadas_renovar = []
        self._renovar_impl = renovar_impl

    def garantir_login(self):
        pass

    def ler_pontos(self):
        return 99

    def renovar(self, usuario, dias=30):
        self.chamadas_renovar.append((usuario, dias))
        if self._renovar_impl:
            return self._renovar_impl(usuario, dias)
        return True

    def verificar_usuario(self, usuario):
        from panels.base import UsuarioInfo
        return UsuarioInfo(existe=True, data_expiracao=datetime(2026, 12, 14, 12, 0, 0))


class _BaseTeste(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._env_antigo = os.environ.get("PAGAMENTOS_DB")
        os.environ["PAGAMENTOS_DB"] = str(Path(self._tmp.name) / "teste.db")

    def tearDown(self):
        if self._env_antigo is None:
            os.environ.pop("PAGAMENTOS_DB", None)
        else:
            os.environ["PAGAMENTOS_DB"] = self._env_antigo
        self._tmp.cleanup()


class TestRegistro(_BaseTeste):

    def _novo(self, id_="1"):
        registro.registrar(id_, "unitv", "abc12345", "unitv:abc12345", 30.0, 30, "5531@s.whatsapp.net")

    def test_registrar_e_obter(self):
        self._novo()
        reg = registro.obter("1")
        self.assertEqual(reg["usuario"], "abc12345")
        self.assertEqual(reg["status"], "pending")
        self.assertEqual(reg["renovado"], 0)
        self.assertIsNone(registro.obter("999"))

    def test_pagos_sem_renovacao(self):
        self._novo("1")
        self._novo("2")
        self._novo("3")
        registro.atualizar_status("1", "approved")
        registro.atualizar_status("2", "approved")
        registro.marcar_renovado("2")
        pendentes = registro.listar_pagos_sem_renovacao()
        self.assertEqual([p["id"] for p in pendentes], ["1"])


class TestApi(_BaseTeste):
    """Testa os endpoints com Flask test client, sem Selenium e sem rede."""

    def setUp(self):
        super().setUp()
        import api  # import tardio: só precisa de selenium/flask se chegar aqui
        self.api = api
        self.cliente = api.app.test_client()
        # Nunca desativar link de verdade nos testes (iria pra rede se houver credenciais).
        p = patch.object(api.gateway, "desativar")
        self.desativar = p.start()
        self.addCleanup(p.stop)

    def _painel(self, **kw):
        painel = _PainelFalso(**kw)
        p = patch.dict(self.api._PAINEIS, {"unitv": (painel, Lock())})
        p.start()
        self.addCleanup(p.stop)
        return painel

    def _registrar_pagamento(self, id_="123456"):
        registro.registrar(id_, "unitv", "abc12345", "unitv:abc12345", 30.0, 30)

    def _gateway_consultar(self, **kw):
        base = dict(id="123456", status="approved", valor=30.0, external_reference="unitv:abc12345")
        base.update(kw)
        return patch.object(self.api.gateway, "consultar", return_value=Pagamento(**base))

    # -- criar --------------------------------------------------------

    def test_criar_pagamento(self):
        self._painel()
        pix = Pagamento(id="123456", status="pending", valor=config.PRECO_RENOVACAO,
                        qr_code="0002...", qr_code_base64=_PNG_1X1)
        with patch.object(self.api.gateway, "criar_pix", return_value=pix) as criar:
            r = self.cliente.post("/pagamento/criar",
                                  json={"painel": "unitv", "usuario": "abc12345", "meses": 1,
                                        "contato": "5531@s.whatsapp.net"})
        self.assertEqual(r.status_code, 200)
        dados = r.get_json()
        self.assertEqual(dados["pagamento_id"], "123456")
        self.assertEqual(dados["qr_code"], "0002...")
        self.assertEqual(criar.call_args.kwargs["referencia"], "unitv:abc12345")
        self.assertEqual(criar.call_args.kwargs["valor"], config.PRECO_RENOVACAO)
        reg = registro.obter("123456")
        self.assertEqual(reg["usuario"], "abc12345")
        self.assertEqual(reg["contato"], "5531@s.whatsapp.net")

    def test_criar_ignora_valor_enviado_pelo_cliente(self):
        self._painel()
        pix = Pagamento(id="1", status="pending", valor=config.PRECO_RENOVACAO, qr_code="0002")
        with patch.object(self.api.gateway, "criar_pix", return_value=pix) as criar:
            self.cliente.post("/pagamento/criar", json={"painel": "unitv", "usuario": "abc12345", "meses": 1, "valor": 0.01})
        self.assertEqual(criar.call_args.kwargs["valor"], config.PRECO_RENOVACAO)

    def test_criar_rejeita_usuario_curto_ou_invalido(self):
        for usuario in ["abc", "abc 12345", "", "a" * 41]:
            r = self.cliente.post("/pagamento/criar", json={"painel": "unitv", "usuario": usuario})
            self.assertEqual(r.status_code, 400, usuario)

    def test_criar_erro_do_provedor(self):
        self._painel()
        with patch.object(self.api.gateway, "criar_pix", side_effect=ErroPagamento("boom")):
            r = self.cliente.post("/pagamento/criar", json={"painel": "unitv", "usuario": "abc12345", "meses": 1})
        self.assertEqual(r.status_code, 502)

    # -- status -------------------------------------------------------

    def test_status_pagamento(self):
        self._registrar_pagamento()
        with self._gateway_consultar(status="approved"):
            r = self.cliente.get("/pagamento/123456")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["aprovado"])
        self.assertEqual(registro.obter("123456")["status"], "approved")

    def test_status_de_pagamento_desconhecido(self):
        self.assertEqual(self.cliente.get("/pagamento/999").status_code, 404)

    # -- link fecha depois de pago -----------------------------------------

    def test_status_aprovado_desativa_o_link(self):
        self._registrar_pagamento()
        with self._gateway_consultar(status="approved"):
            self.cliente.get("/pagamento/123456")
        self.desativar.assert_called_once_with("123456")

    def test_status_pendente_nao_desativa_o_link(self):
        self._registrar_pagamento()
        with self._gateway_consultar(status="pending"):
            self.cliente.get("/pagamento/123456")
        self.desativar.assert_not_called()

    def test_renovar_desativa_o_link(self):
        self._painel()
        self._registrar_pagamento()
        with self._gateway_consultar():
            self.cliente.post("/renovar", json={"pagamento_id": "123456"})
        self.desativar.assert_called_with("123456")

    def test_renovar_pendente_nao_desativa_o_link(self):
        self._painel()
        self._registrar_pagamento()
        with self._gateway_consultar(status="pending"):
            self.cliente.post("/renovar", json={"pagamento_id": "123456"})
        self.desativar.assert_not_called()

    def test_renovar_segue_mesmo_se_nao_conseguir_desativar_o_link(self):
        painel = self._painel()
        self.desativar.side_effect = ErroPagamento("PicPay fora do ar")
        self._registrar_pagamento()
        with self._gateway_consultar():
            r = self.cliente.post("/renovar", json={"pagamento_id": "123456"})
        self.assertTrue(r.get_json()["renovado"])
        self.assertEqual(painel.chamadas_renovar, [("abc12345", 30)])

    def test_pagamento_em_dobro_gera_alerta_no_log(self):
        self._registrar_pagamento()
        saida = io.StringIO()
        with self._gateway_consultar(status_detail="multiple_paid"), contextlib.redirect_stdout(saida):
            self.cliente.get("/pagamento/123456")
        self.assertIn("MAIS DE UM pagamento", saida.getvalue())

    # -- renovar ------------------------------------------------------

    def test_renovar_com_sucesso_e_idempotente(self):
        painel = self._painel()
        self._registrar_pagamento()
        with self._gateway_consultar():
            r1 = self.cliente.post("/renovar", json={"pagamento_id": "123456"})
            r2 = self.cliente.post("/renovar", json={"pagamento_id": "123456"})
        self.assertEqual(r1.status_code, 200)
        self.assertTrue(r1.get_json()["renovado"])
        self.assertEqual(r1.get_json()["data_expiracao"], "2026-12-14T12:00:00")
        self.assertTrue(r2.get_json()["ja_renovado"])
        self.assertEqual(painel.chamadas_renovar, [("abc12345", 30)])  # só UMA vez
        self.assertEqual(registro.obter("123456")["renovado"], 1)

    def test_renovar_ja_renovado_nao_reconsulta_o_picpay(self):
        # O link já pago é apagado pelo PicPay; a segunda chamada não pode
        # depender dele para responder.
        self._registrar_pagamento()
        registro.marcar_renovado("123456")
        with patch.object(self.api.gateway, "consultar") as consultar:
            r = self.cliente.post("/renovar", json={"pagamento_id": "123456"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ja_renovado"])
        consultar.assert_not_called()

    def test_renovar_com_erro_no_painel_nao_perde_o_pagamento(self):
        def falha(usuario, dias):
            raise NotImplementedError("clique final desativado")
        self._painel(renovar_impl=falha)
        self._registrar_pagamento()
        with self._gateway_consultar():
            r = self.cliente.post("/renovar", json={"pagamento_id": "123456"})
        self.assertEqual(r.status_code, 500)
        # continua na lista de "pagou e falta renovar"
        self.assertEqual([p["id"] for p in registro.listar_pagos_sem_renovacao()], ["123456"])

    def test_renovar_nao_renova_pagamento_pendente(self):
        painel = self._painel()
        self._registrar_pagamento()
        with self._gateway_consultar(status="pending"):
            r = self.cliente.post("/renovar", json={"pagamento_id": "123456"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(painel.chamadas_renovar, [])

    def test_renovar_nao_renova_se_valor_nao_bate(self):
        painel = self._painel()
        self._registrar_pagamento()
        with self._gateway_consultar(valor=1.0):
            r = self.cliente.post("/renovar", json={"pagamento_id": "123456"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(painel.chamadas_renovar, [])

    def test_renovar_aceita_provedor_que_nao_devolve_referencia(self):
        """PicPay não devolve external_reference: não pode bloquear a renovação."""
        painel = self._painel()
        self._registrar_pagamento()
        with self._gateway_consultar(external_reference=None):
            r = self.cliente.post("/renovar", json={"pagamento_id": "123456"})
        self.assertTrue(r.get_json()["renovado"])
        self.assertEqual(painel.chamadas_renovar, [("abc12345", 30)])

    def test_renovar_nao_renova_se_referencia_nao_bate(self):
        painel = self._painel()
        self._registrar_pagamento()
        with self._gateway_consultar(external_reference="unitv:outrousuario"):
            r = self.cliente.post("/renovar", json={"pagamento_id": "123456"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(painel.chamadas_renovar, [])

    def test_renovar_pagamento_desconhecido(self):
        self._painel()
        r = self.cliente.post("/renovar", json={"pagamento_id": "999"})
        self.assertEqual(r.status_code, 404)

    def test_painel_falha_ao_renovar_permite_nova_tentativa(self):
        def falha(usuario, dias):
            raise RuntimeError("painel fora do ar")
        painel = self._painel(renovar_impl=falha)
        self._registrar_pagamento()
        with self._gateway_consultar():
            r = self.cliente.post("/renovar", json={"pagamento_id": "123456"})
        self.assertEqual(r.status_code, 500)
        self.assertEqual(registro.obter("123456")["renovado"], 0)
        painel._renovar_impl = None  # painel "volta"
        with self._gateway_consultar():
            r = self.cliente.post("/renovar", json={"pagamento_id": "123456"})
        self.assertTrue(r.get_json()["renovado"])


# --- PicPay (API de Link de Pagamento) -----------------------------------

LINK_ID = "1688060808649dc38881cdc"
BRCODE = "00020126830014BR.GOV.BCB.PIX2561qr-code.picpay.com/xxxxxxxxxxxxxxxxxxxx5204000053039865802BR"


def _link_criado(link_id=LINK_ID, centavos=3000):
    """Resposta do POST /paymentlink/create."""
    return {
        "chargeName": "Renovacao de plano",
        "description": None,
        "amount": centavos,
        "status": "active",
        "paymentMethods": ["BRCODE"],
        "paymentBrcodeArrangements": ["PIX"],
        "expirationDate": "2026-11-15T22:00:00.000000Z",
        "brcode": BRCODE,
        "link": f"https://link.picpay.com/p/{link_id}",
        "deeplink": f"https://cobranca.picpay.com/p/{link_id}",
        "pixKey": None,
        "txid": None,
    }


def _transacoes(*status_e_valores):
    """Resposta do GET /paymentlink/{id}/transactions."""
    return {
        "originId": LINK_ID,
        "transactions": [
            {"id": f"tx-{i}", "status": s, "amount": a,
             "createdAt": "2026-11-15 18:00:00", "updatedAt": "2026-11-15 18:00:00"}
            for i, (s, a) in enumerate(status_e_valores)
        ],
        "perPage": 10, "currentPage": 1, "nextPage": None,
    }


def _detalhes(status="active", centavos=3000, total_sales=0):
    """Resposta do GET /paymentlink/{id}."""
    return {"details": {"channel": "API", "charge": {
        "name": "Renovacao de plano", "status": status, "amount": centavos,
        "totalSales": total_sales,
        "links": {"checkout": f"https://link.picpay.com/p/{LINK_ID}"}}}}


class _ServidorPicPay:
    """Imita a API de Link de Pagamento: token, criação, transações e detalhes."""

    def __init__(self, transacoes=None, detalhes=None, status_create=200,
                 corpo_erro=None, primeiro_pedido_401=False, resposta_create=None,
                 status_inactive=200, status_transacoes=200):
        self.chamadas = []
        self.transacoes = transacoes if transacoes is not None else _transacoes()
        self.detalhes = detalhes if detalhes is not None else _detalhes()
        self.status_create = status_create
        self.corpo_erro = corpo_erro
        self.primeiro_pedido_401 = primeiro_pedido_401
        self.resposta_create = resposta_create
        self.status_inactive = status_inactive
        self.status_transacoes = status_transacoes

    def __call__(self, metodo, url, **kw):
        self.chamadas.append((metodo, url, kw))
        if url.endswith("/oauth2/token"):
            return _RespostaFalsa(200, {"access_token": "tok-%d" % len(self.tokens()),
                                        "token_type": "Bearer", "expires_in": 300})
        if self.primeiro_pedido_401:
            self.primeiro_pedido_401 = False
            return _RespostaFalsa(401, {"message": "token expirado"})
        if metodo == "POST" and url.endswith("/paymentlink/create"):
            if self.status_create != 200:
                return _RespostaFalsa(self.status_create, self.corpo_erro or {})
            if self.resposta_create is not None:
                return _RespostaFalsa(201, self.resposta_create)
            return _RespostaFalsa(201, _link_criado(
                centavos=kw["json"]["charge"]["amounts"]["product"]))
        if metodo == "POST" and url.endswith("/inactive"):
            return _RespostaFalsa(self.status_inactive, {})
        if url.endswith("/transactions"):
            if self.status_transacoes != 200:
                return _RespostaFalsa(self.status_transacoes, {})
            return _RespostaFalsa(200, self.transacoes)
        return _RespostaFalsa(200, self.detalhes)

    def tokens(self):
        return [c for c in self.chamadas if c[1].endswith("/oauth2/token")]

    def gets(self):
        return [c for c in self.chamadas if c[0] == "GET"]


class _BasePicPay(unittest.TestCase):
    def setUp(self):
        patcher = patch.multiple(
            config,
            PICPAY_CLIENT_ID="cid", PICPAY_CLIENT_SECRET="sec", PICPAY_AMBIENTE="producao",
            PICPAY_TOKEN_URL=None, PICPAY_API_URL=None, PAGAMENTO_VALIDADE_MIN=30,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        picpay._limpar_cache_token()
        self.addCleanup(picpay._limpar_cache_token)

    def _com(self, servidor):
        p = patch.object(picpay.requests, "request", side_effect=servidor)
        p.start()
        self.addCleanup(p.stop)
        return servidor


class TestPicPayCriar(_BasePicPay):

    def test_criar_pix_monta_requisicao_e_le_resposta(self):
        srv = self._com(_ServidorPicPay())
        antes = datetime.now(timezone.utc)
        pag = picpay.criar_pix(30.0, "Renovação de plano (30 dias)", "unitv:abc12345")

        # 1ª chamada: token (JSON, client_credentials)
        metodo, url, kw = srv.chamadas[0]
        self.assertEqual((metodo, url), ("POST", "https://ecommerce-api.svc.picpay.com/oauth2/token"))
        self.assertEqual(kw["json"], {"grant_type": "client_credentials", "client_id": "cid", "client_secret": "sec"})

        # 2ª chamada: criação do link
        metodo, url, kw = srv.chamadas[1]
        self.assertEqual((metodo, url), ("POST", "https://api.picpay.com/v1/paymentlink/create"))
        self.assertEqual(kw["headers"]["Authorization"], "Bearer tok-1")
        corpo = kw["json"]
        self.assertEqual(corpo["charge"]["amounts"]["product"], 3000)                 # centavos
        self.assertEqual(corpo["charge"]["payment"]["methods"], ["BRCODE"])
        self.assertEqual(corpo["charge"]["payment"]["brcode_arrangements"], ["PIX"])  # só PIX, sem PICPAY
        self.assertTrue(corpo["options"]["allow_create_pix_key"])
        self.assertLessEqual(len(corpo["charge"]["order_number"]), 15)
        expira = datetime.strptime(corpo["options"]["expiration_date"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        self.assertAlmostEqual((expira - antes).total_seconds(), 1800, delta=10)  # 30 min

        # resultado: o id é o do FINAL DA URL do link
        self.assertEqual(pag.id, LINK_ID)
        self.assertEqual(pag.status, "pending")
        self.assertEqual(pag.valor, 30.0)
        self.assertEqual(pag.qr_code, BRCODE)
        self.assertEqual(pag.ticket_url, f"https://link.picpay.com/p/{LINK_ID}")
        self.assertIsNone(pag.external_reference)
        self.assertTrue(pag.expira_em)

    @unittest.skipUnless(importlib.util.find_spec("segno"), "pacote segno não instalado")
    def test_qr_png_e_gerado_localmente(self):
        self._com(_ServidorPicPay())
        pag = picpay.criar_pix(30.0, "x", "ref")
        self.assertTrue(pag.qr_code_base64)
        self.assertTrue(base64.b64decode(pag.qr_code_base64).startswith(b"\x89PNG"))

    def test_sem_segno_segue_so_com_copia_e_cola(self):
        self._com(_ServidorPicPay())
        with patch.dict(sys.modules, {"segno": None}):  # força ImportError
            pag = picpay.criar_pix(30.0, "x", "ref")
        self.assertIsNone(pag.qr_code_base64)
        self.assertEqual(pag.qr_code, BRCODE)

    def test_token_fica_em_cache_entre_chamadas(self):
        srv = self._com(_ServidorPicPay())
        pag = picpay.criar_pix(30.0, "x", "ref")
        picpay.consultar(pag.id)
        picpay.consultar(pag.id)
        self.assertEqual(len(srv.tokens()), 1)

    def test_token_recusado_renova_e_tenta_de_novo(self):
        srv = self._com(_ServidorPicPay(primeiro_pedido_401=True))
        pag = picpay.criar_pix(30.0, "x", "ref")
        self.assertTrue(pag.qr_code)
        self.assertEqual(len(srv.tokens()), 2)

    def test_erro_422_mostra_a_mensagem_da_api(self):
        self._com(_ServidorPicPay(status_create=422, corpo_erro={
            "error": {"message": "options.expiration_date inválido"}}))
        with self.assertRaises(ErroPagamento) as ctx:
            picpay.criar_pix(30.0, "x", "ref")
        self.assertIn("422", str(ctx.exception))
        self.assertIn("expiration_date", str(ctx.exception))

    def test_erro_sem_formato_conhecido_mostra_o_corpo_bruto(self):
        self._com(_ServidorPicPay(status_create=503, corpo_erro={"foo": "bar"}))
        with self.assertRaises(ErroPagamento) as ctx:
            picpay.criar_pix(30.0, "x", "ref")
        self.assertIn("503", str(ctx.exception))
        self.assertIn("bar", str(ctx.exception))

    def test_falha_de_rede(self):
        with patch.object(picpay.requests, "request",
                          side_effect=picpay.requests.ConnectionError("sem rede")):
            with self.assertRaises(ErroPagamento):
                picpay.consultar(LINK_ID)

    def test_sem_credenciais(self):
        with patch.object(config, "PICPAY_CLIENT_SECRET", None):
            with self.assertRaises(ErroPagamento):
                picpay.consultar(LINK_ID)

    def test_homologacao_usa_o_sandbox(self):
        srv = self._com(_ServidorPicPay())
        with patch.object(config, "PICPAY_AMBIENTE", "homologacao"):
            picpay.criar_pix(30.0, "x", "ref")
        self.assertEqual(srv.chamadas[0][1], "https://api.ms.qa.limbo.work/oauth2/token")
        self.assertEqual(srv.chamadas[1][1], "https://api.ms.qa.limbo.work/sandbox/v1/paymentlink/create")

    def test_urls_podem_ser_trocadas_pelo_env(self):
        srv = self._com(_ServidorPicPay())
        with patch.object(config, "PICPAY_TOKEN_URL", "https://token.exemplo/oauth2/token"), \
             patch.object(config, "PICPAY_API_URL", "https://api.exemplo/v9/"):
            picpay.criar_pix(30.0, "x", "ref")
        self.assertEqual(srv.chamadas[0][1], "https://token.exemplo/oauth2/token")
        self.assertEqual(srv.chamadas[1][1], "https://api.exemplo/v9/paymentlink/create")

    def test_valor_invalido(self):
        with self.assertRaises(ErroPagamento):
            picpay.criar_pix(0, "x", "ref")

    def test_resposta_sem_brcode(self):
        resp = _link_criado()
        resp.pop("brcode")
        self._com(_ServidorPicPay(resposta_create=resp))
        with self.assertRaises(ErroPagamento):
            picpay.criar_pix(30.0, "x", "ref")

    def test_resposta_sem_link(self):
        resp = _link_criado()
        resp["link"] = None
        self._com(_ServidorPicPay(resposta_create=resp))
        with self.assertRaises(ErroPagamento):
            picpay.criar_pix(30.0, "x", "ref")

    def test_centavo_simbolico(self):
        srv = self._com(_ServidorPicPay())
        pag = picpay.criar_pix(0.01, "x", "ref")
        self.assertEqual(srv.chamadas[1][2]["json"]["charge"]["amounts"]["product"], 1)
        self.assertEqual(pag.valor, 0.01)

    def test_id_do_link(self):
        for link, esperado in [
            ("https://link.picpay.com/p/abc123", "abc123"),
            ("https://link.picpay.com/p/abc123/", "abc123"),
            ("https://link.picpay.com/p/abc123?x=1", "abc123"),
            ("", None), (None, None),
        ]:
            self.assertEqual(picpay._id_do_link(link), esperado, link)


class TestPicPayConsultar(_BasePicPay):

    def test_pago_le_as_transacoes_e_nao_precisa_dos_detalhes(self):
        srv = self._com(_ServidorPicPay(transacoes=_transacoes(("PAYED", 3000))))
        pag = picpay.consultar(LINK_ID)
        self.assertTrue(pag.aprovado)
        self.assertEqual(pag.valor, 30.0)
        self.assertEqual(pag.id, LINK_ID)
        self.assertEqual([c[1] for c in srv.gets()],
                         [f"https://api.picpay.com/v1/paymentlink/{LINK_ID}/transactions"])

    def test_sem_transacoes_consulta_os_detalhes_e_fica_pendente(self):
        srv = self._com(_ServidorPicPay(transacoes=_transacoes(), detalhes=_detalhes("active", 3000)))
        pag = picpay.consultar(LINK_ID)
        self.assertEqual(pag.status, "pending")
        self.assertEqual(pag.valor, 30.0)
        self.assertEqual(srv.gets()[1][1], f"https://api.picpay.com/v1/paymentlink/{LINK_ID}")

    def test_traducao_de_status(self):
        casos = [
            # (transações, status do link) -> (status, detalhe, valor)
            ([("PAYED", 3000)], "active", "approved", None, 30.0),
            ([("PAID", 3000)], "active", "approved", None, 30.0),
            ([("PAYED", 3000)], "expired", "approved", None, 30.0),   # pagou antes de expirar
            ([], "active", "pending", None, 30.0),
            ([], "expired", "cancelled", "expired", 30.0),
            ([], "deleted", "cancelled", "deleted", 30.0),
            ([("PAYED", 3000), ("REFUNDED", 3000)], "active", "refunded", None, 0.0),
            ([("PARTIALLY_REFUNDED", 100)], "active", "refunded", None, 0.0),
            ([("PAYED", 3000), ("CHARGEBACK", 3000)], "active", "charged_back", None, 0.0),
            ([("ALGO_NOVO", 3000)], "active", "pending", None, 30.0),  # na dúvida, não aprova
            ([("PENDING", 3000)], "active", "pending", None, 30.0),
        ]
        for txs, estado, esperado, detalhe, valor in casos:
            with self.subTest(txs=txs, estado=estado):
                self._com(_ServidorPicPay(transacoes=_transacoes(*txs), detalhes=_detalhes(estado)))
                pag = picpay.consultar(LINK_ID)
                self.assertEqual(pag.status, esperado)
                self.assertEqual(pag.status_detail, detalhe)
                self.assertEqual(pag.valor, valor)

    def test_link_expirado_conta_como_encerrado(self):
        self._com(_ServidorPicPay(transacoes=_transacoes(), detalhes=_detalhes("expired")))
        pag = picpay.consultar(LINK_ID)
        self.assertTrue(pag.encerrado)
        self.assertFalse(pag.aprovado)

    def test_link_nao_encontrado(self):
        def servidor(metodo, url, **kw):
            if url.endswith("/oauth2/token"):
                return _RespostaFalsa(200, {"access_token": "t", "expires_in": 300})
            return _RespostaFalsa(404, {})
        with patch.object(picpay.requests, "request", side_effect=servidor):
            with self.assertRaises(ErroPagamento) as ctx:
                picpay.consultar("naoexiste")
        self.assertIn("404", str(ctx.exception))

    def test_pagamento_em_dobro_e_sinalizado(self):
        self._com(_ServidorPicPay(transacoes=_transacoes(("PAYED", 3000), ("PAYED", 3000))))
        pag = picpay.consultar(LINK_ID)
        self.assertTrue(pag.aprovado)
        self.assertEqual(pag.status_detail, "multiple_paid")

    def test_pagamento_unico_nao_e_sinalizado(self):
        self._com(_ServidorPicPay(transacoes=_transacoes(("PAYED", 3000))))
        self.assertIsNone(picpay.consultar(LINK_ID).status_detail)

    def test_link_pago_e_ja_desativado_ainda_conta_como_pago(self):
        # É o que acontece no fluxo real: o link é desativado assim que o
        # pagamento é detectado, então /transactions passa a responder 404.
        self._com(_ServidorPicPay(status_transacoes=404,
                                  detalhes=_detalhes("deleted", 3000, total_sales=1)))
        pag = picpay.consultar(LINK_ID)
        self.assertTrue(pag.aprovado)
        self.assertIsNone(pag.status_detail)
        self.assertEqual(pag.valor, 30.0)

    def test_link_desativado_sem_venda_fica_cancelado(self):
        self._com(_ServidorPicPay(status_transacoes=404,
                                  detalhes=_detalhes("deleted", 3000, total_sales=0)))
        pag = picpay.consultar(LINK_ID)
        self.assertEqual(pag.status, "cancelled")
        self.assertEqual(pag.status_detail, "deleted")
        self.assertFalse(pag.aprovado)


class TestPicPayDesativar(_BasePicPay):

    def test_desativar_chama_o_endpoint_inactive(self):
        srv = self._com(_ServidorPicPay())
        picpay.desativar(LINK_ID)
        metodo, url, kw = srv.chamadas[-1]
        self.assertEqual((metodo, url), ("POST", f"https://api.picpay.com/v1/paymentlink/{LINK_ID}/inactive"))
        self.assertEqual(kw["headers"]["Authorization"], "Bearer tok-1")

    def test_desativar_aceita_resposta_204(self):
        self._com(_ServidorPicPay(status_inactive=204))
        picpay.desativar(LINK_ID)  # não levanta

    def test_desativar_usa_o_sandbox_em_homologacao(self):
        srv = self._com(_ServidorPicPay())
        with patch.object(config, "PICPAY_AMBIENTE", "homologacao"):
            picpay.desativar(LINK_ID)
        self.assertEqual(srv.chamadas[-1][1],
                         f"https://api.ms.qa.limbo.work/sandbox/v1/paymentlink/{LINK_ID}/inactive")

    def test_desativar_recusado_levanta_erro(self):
        self._com(_ServidorPicPay(status_inactive=404))
        with self.assertRaises(ErroPagamento) as ctx:
            picpay.desativar(LINK_ID)
        self.assertIn("404", str(ctx.exception))


# --- modos manuais (rede de verdade) ------------------------------------

def _rodar_offline() -> bool:
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


def _mostrar_pagamento(pag: Pagamento) -> None:
    print(f"  id: {pag.id} | status: {pag.status} ({pag.status_detail}) | valor: R$ {pag.valor:.2f}")


def _teste_live(valor: float, espera: int) -> None:
    print(f"\n=== LIVE: criando PIX de R$ {valor:.2f} via PicPay ===")
    pag = gateway.criar_pix(valor, "Teste PainelBot", referencia=f"teste:{int(time.time())}")
    _mostrar_pagamento(pag)

    if not pag.qr_code_base64:
        print("  (sem PNG do QR: instale o pacote segno — pip install segno — ou use o copia e cola)")
    if pag.qr_code_base64:
        Path("qr_teste.png").write_bytes(base64.b64decode(pag.qr_code_base64))
        print("  QR code salvo em qr_teste.png (abra e pague pelo app do banco)")
    print("\n  PIX copia e cola:\n  " + pag.qr_code + "\n")
    if pag.ticket_url:
        print("  Link de pagamento: " + pag.ticket_url + "\n")
    print(f"  Aguardando pagamento por até {espera}s (Ctrl+C cancela)...")

    limite = time.monotonic() + espera
    while time.monotonic() < limite:
        time.sleep(5)
        atual = gateway.consultar(pag.id)
        print(f"  [{datetime.now():%H:%M:%S}] status: {atual.status}")
        if atual.aprovado:
            print("\n  ✅ PAGAMENTO APROVADO — o módulo está funcionando de ponta a ponta.")
            return
        if atual.encerrado:
            print(f"\n  ❌ Pagamento encerrado sem pagar ({atual.status_detail}).")
            return
    print("\n  ⏱ Tempo esgotado sem pagamento (o PIX segue válido até expirar).")


def main() -> int:
    ap = argparse.ArgumentParser(description="Testes do pagamento (PicPay)")
    ap.add_argument("--live", action="store_true", help="cria um PIX real e espera o pagamento")
    ap.add_argument("--valor", type=float, default=0.01, help="valor do PIX no modo --live (padrão 0.01)")
    ap.add_argument("--espera", type=int, default=300, help="segundos esperando pagamento no --live")
    ap.add_argument("--status", metavar="ID", help="consulta um pagamento existente")
    args = ap.parse_args()

    if args.status:
        _mostrar_pagamento(gateway.consultar(args.status))
        return 0

    if not _rodar_offline():
        print("\nTestes offline falharam — não vou seguir para o modo live.")
        return 1

    if args.live:
        try:
            _teste_live(args.valor, args.espera)
        except ErroPagamento as e:
            print(f"\n❌ Erro do provedor de pagamento: {e}")
            return 1
        except KeyboardInterrupt:
            print("\nInterrompido.")
    return 0


if __name__ == "__main__":
    sys.exit(main())