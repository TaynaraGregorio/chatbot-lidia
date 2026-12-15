import base64
import os
import re
import time
from datetime import datetime
from urllib.parse import urlparse

from selenium.common.exceptions import (
    InvalidSessionIdException,
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait

import config
from panels.base import PainelBase, UsuarioInfo
from utils.captcha import resolver_captcha_numerico


class SessaoPerdidaError(Exception):
    """O painel derrubou a sessão (token expirado/inválido)."""


class PontosInsuficientesError(Exception):
    """A conta de revenda não tem pontos suficientes pra renovar."""

    def __init__(self, pontos: int, necessarios: int):
        super().__init__(f"Pontos insuficientes: {pontos} disponível(is), {necessarios} necessário(s).")
        self.pontos = pontos
        self.necessarios = necessarios


# Mensagens do tipo "login has been lost / expired" que o painel mostra em
# toasts (ant-message / ant-notification) quando o token deixa de valer.
PADRAO_SESSAO_PERDIDA = re.compile(
    r"(login|session|sess[aã]o).{0,30}(lost|expired|invalid|expir)", re.IGNORECASE
)


class PainelUniTV(PainelBase):

    URL_BASE = "https://panel-web.revenda.site/#/login"

    # Ao reaproveitar uma sessão salva no perfil, o header do painel aparece
    # ANTES do app validar o token no servidor. Se o token expirou, o erro
    # ("login has been lost") + redirecionamento chegam segundos depois.
    # Por isso, na primeira checagem esperamos esta janela antes de confiar.
    JANELA_VALIDACAO_SESSAO = 5
    # Ao relogar, remove o token salvo (senão o app pode "pular" a tela de login).
    LIMPAR_TOKEN_AO_RELOGAR = True

    _sessao_confirmada = False

    # --- captcha / OCR ------------------------------------------------------
    # Como o OCR erra bastante, muitas leituras são descartadas ANTES de enviar
    # o formulário (tamanho errado). Por isso o limite de tentativas é maior.
    MAX_TENTATIVAS_CAPTCHA = 12
    CAPTCHA_TAMANHO = 4            # nº de dígitos do captcha (confira no debug_captcha.png)
    SALVAR_AMOSTRAS_CAPTCHA = False  # grava imagens rotuladas pra calibrar o OCR
    DIR_AMOSTRAS_CAPTCHA = "captchas_amostras"

    TIMEOUT_CHECAGEM_LOGIN = 10
    # Se o formulário de login ficar visível por este tempo (s), não há
    # sessão: desiste na hora em vez de esperar o TIMEOUT inteiro.
    GRACA_FORM_LOGIN = 3.0

    TIMEOUT_BUSCA = 15          # tempo máximo esperando a tabela responder
    ESTABILIDADE_BUSCA = 1.5    # tempo que o resultado precisa ficar parado

    # --- sessão / login ---------------------------------------------------

    def _aguardar_header_ou_login(self) -> bool:
        """True se o header logado apareceu. False se o formulário de login
        ficou à vista (= sem sessão, desiste rápido) ou se estourou o tempo.
        Também imprime o aviso que o painel mostrar (ex.: 'login has been
        lost'), que some da tela em poucos segundos."""
        limite = time.monotonic() + self.TIMEOUT_CHECAGEM_LOGIN
        form_desde = None
        avisos: list[str] = []
        achou = False
        try:
            while time.monotonic() < limite:
                try:
                    if self.driver.find_elements(By.CLASS_NAME, "xxl-header-user-dropdown__header"):
                        achou = True
                        return True

                    for a in self.driver.find_elements(
                        By.CSS_SELECTOR, ".ant-message, .ant-notification, .ant-modal"
                    ):
                        texto = (a.text or "").strip()
                        if texto and texto not in avisos:
                            avisos.append(texto)

                    campos = self.driver.find_elements(By.ID, "form_item_account")
                    if any(c.is_displayed() for c in campos):
                        if form_desde is None:
                            form_desde = time.monotonic()
                        elif time.monotonic() - form_desde >= self.GRACA_FORM_LOGIN:
                            return False
                    else:
                        form_desde = None
                except StaleElementReferenceException:
                    pass
                time.sleep(0.25)
            return False
        finally:
            if not achou and avisos:
                print(f"[UniTV] Aviso mostrado pelo painel: {avisos}")

    def sessao_ativa(self) -> bool:
        if not self._aguardar_header_ou_login():
            return False

        if self._sessao_confirmada:
            # Já validada nesta execução: checagem barata, sem esperar.
            return not self._sessao_perdida()

        # Primeira checagem: o header sozinho não prova nada. Espera o app
        # validar o token e só confia se a sessão continuar de pé.
        limite = time.monotonic() + self.JANELA_VALIDACAO_SESSAO
        while time.monotonic() < limite:
            if self._sessao_perdida():
                print("[UniTV] Sessão salva está expirada (painel derrubou o login).")
                return False
            time.sleep(0.5)

        self._sessao_confirmada = True
        return True

    def _sessao_perdida(self) -> bool:
        """True se o painel derrubou a sessão: voltou pra tela de login, o
        formulário de login está visível, ou apareceu o aviso de login perdido."""
        try:
            fragmento = urlparse(self.driver.current_url).fragment
            if fragmento.startswith("/login"):
                return True

            campos = self.driver.find_elements(By.ID, "form_item_account")
            if any(c.is_displayed() for c in campos):
                return True

            # Só olha os avisos (toasts/modais), não a página inteira, pra
            # não confundir com texto de uma linha da tabela.
            for aviso in self.driver.find_elements(
                By.CSS_SELECTOR, ".ant-message, .ant-notification, .ant-modal"
            ):
                if PADRAO_SESSAO_PERDIDA.search(aviso.text or ""):
                    return True
            return False
        except (WebDriverException, StaleElementReferenceException):
            return False

    def _relogar(self) -> None:
        """Refaz o login completo depois que a sessão caiu com a API rodando."""
        self._sessao_confirmada = False
        if self.LIMPAR_TOKEN_AO_RELOGAR:
            try:
                self.driver.execute_script(
                    "Object.keys(window.localStorage)"
                    ".filter(k => k.endsWith('COMMON__LOCAL__KEY__'))"
                    ".forEach(k => window.localStorage.removeItem(k));"
                )
            except WebDriverException:
                pass
        # Carga completa (não só mudança de hash) pra o app esquecer o estado antigo.
        self.driver.get("about:blank")
        self.login()
        self._salvar_sessao()

    def _com_relogin(self, acao, *args, **kwargs):
        """Roda a ação; se falhar porque a sessão caiu, faz login de novo e
        tenta UMA vez mais."""
        try:
            return acao(*args, **kwargs)
        except (SessaoPerdidaError, TimeoutException, NoSuchElementException) as e:
            # Depois do clique em Confirm, repetir a ação poderia renovar duas
            # vezes e gastar dois pontos. Melhor parar e avisar o admin.
            if getattr(self, "_nao_repetir_renovacao", False):
                print("[UniTV] Sessão caiu durante/logo após a renovação — NÃO vou "
                      "repetir para não renovar duas vezes.")
                raise
            if not isinstance(e, SessaoPerdidaError) and not self._sessao_perdida():
                raise  # falha por outro motivo, não é sessão
            print("[UniTV] Sessão perdida durante o uso — refazendo login e tentando de novo...")
            self._relogar()
            return acao(*args, **kwargs)

    def login(self) -> None:
        self.driver.get(config.UNITV_URL)

        campo_usuario = self.wait.until(
            EC.presence_of_element_located((By.ID, "form_item_account"))
        )
        campo_usuario.clear()
        campo_usuario.send_keys(config.UNITV_USER)

        time.sleep(0.5)

        campo_senha = self.driver.find_element(
            By.XPATH,
            '//*[@id="app"]/div/div[2]/div/div[2]/div/div/form/div[2]/div/div[1]/div/span/input',
        )
        campo_senha.clear()
        campo_senha.send_keys(config.UNITV_PASSWORD)

        estatisticas = {"enviados": 0, "descartados": 0}

        for tentativa in range(1, self.MAX_TENTATIVAS_CAPTCHA + 1):
            print(f"[UniTV] Tentativa {tentativa} de {self.MAX_TENTATIVAS_CAPTCHA}...")
            try:
                self._preencher_captcha()
                estatisticas["enviados"] += 1

                botao_entrar = self.driver.find_element(
                    By.CSS_SELECTOR, ".ant-btn.ant-btn-primary.ant-btn-lg.ant-btn-block"
                )
                botao_entrar.click()

                if self._login_deu_certo():
                    print("[UniTV] Login confirmado com sucesso.")
                    self._sessao_confirmada = True
                    self._salvar_amostra("ok")
                    print(f"[UniTV] Resumo: {estatisticas['enviados']} envio(s), "
                          f"{estatisticas['descartados']} leitura(s) descartada(s).")
                    return

                print(f"[UniTV] Tentativa {tentativa} falhou (captcha errado ou outro erro).")
                self._salvar_amostra("erro")

                if tentativa < self.MAX_TENTATIVAS_CAPTCHA:
                    self._gerar_novo_captcha()

            except InvalidSessionIdException:
                print("[UniTV] O Chrome foi fechado/travou. Abortando sem novas tentativas.")
                raise
            except (WebDriverException, ValueError) as e:
                if isinstance(e, ValueError):
                    estatisticas["descartados"] += 1
                print(f"[UniTV] Erro na tentativa {tentativa}: {type(e).__name__} — {e}")
                if tentativa < self.MAX_TENTATIVAS_CAPTCHA:
                    try:
                        self._gerar_novo_captcha()
                    except WebDriverException as e2:
                        print(f"[UniTV] Não consegui gerar novo captcha: {type(e2).__name__}")

            time.sleep(1.0)

        raise RuntimeError(
            f"Login falhou após {self.MAX_TENTATIVAS_CAPTCHA} tentativas. "
            f"({estatisticas['enviados']} envio(s), {estatisticas['descartados']} leitura(s) descartada(s)). "
            "Verifique se usuário/senha estão certos no .env, ou se o OCR "
            "está lendo o captcha de forma consistente errada (nesse caso "
            "pode ser necessário ajustar o pré-processamento em utils/captcha.py)."
        )

    # --- captcha ------------------------------------------------------------

    def _src_captcha_atual(self) -> str | None:
        try:
            imgs = self.driver.find_elements(By.CSS_SELECTOR, "img[class*='h-40px']")
            return imgs[0].get_attribute("src") if imgs else None
        except StaleElementReferenceException:
            return None

    def _gerar_novo_captcha(self) -> None:
        src_antigo = self._src_captcha_atual()
        botao_novo_captcha = self.driver.find_element(
            By.CSS_SELECTOR, "button.ant-btn-link[class*='p-3px']"
        )
        botao_novo_captcha.click()
        print("[UniTV] Cliquei para gerar novo captcha.")

        # Espera a imagem TROCAR de verdade. Antes só havia um sleep, e a
        # checagem de "imagem carregada" passava com a imagem ANTIGA ainda
        # na tela, então o mesmo captcha era lido de novo.
        try:
            WebDriverWait(self.driver, 6).until(
                lambda d: self._src_captcha_atual() not in (None, "", src_antigo)
            )
        except TimeoutException:
            print("[UniTV] Aviso: o captcha não mudou após o clique.")
        time.sleep(0.3)

    def _obter_png_captcha(self, imagem) -> bytes:
        """Pega os bytes da imagem direto do navegador. O screenshot do
        elemento saía em branco, então ele fica só como último recurso.
        Não rebaixar a URL: isso poderia gerar OUTRO captcha no servidor."""
        src = imagem.get_attribute("src") or ""
        print(f"[UniTV] src do captcha: {src[:50]}... (tamanho={len(src)})")

        # 1) src já é data URI: só decodificar
        if src.startswith("data:image"):
            return base64.b64decode(src.split(",", 1)[1])

        # 2) Desenha num canvas com fundo branco e extrai o PNG
        try:
            b64 = self.driver.execute_script(
                """
                const i = arguments[0];
                const c = document.createElement('canvas');
                c.width = i.naturalWidth; c.height = i.naturalHeight;
                const ctx = c.getContext('2d');
                ctx.fillStyle = '#fff';
                ctx.fillRect(0, 0, c.width, c.height);
                ctx.drawImage(i, 0, 0);
                return c.toDataURL('image/png').split(',')[1];
                """,
                imagem,
            )
            return base64.b64decode(b64)
        except WebDriverException as e:
            print(f"[UniTV] Canvas bloqueado ({type(e).__name__}), usando screenshot.")

        # 3) Último recurso: screenshot do elemento
        self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", imagem)
        time.sleep(1.0)
        return imagem.screenshot_as_png

    def _salvar_amostra(self, rotulo: str) -> None:
        """Guarda a última imagem do captcha numa subpasta (ok/erro/descartado),
        com a leitura do OCR no nome do arquivo. Serve pra calibrar o OCR
        com dados reais: a pasta 'ok' tem as leituras comprovadamente certas."""
        if not self.SALVAR_AMOSTRAS_CAPTCHA:
            return
        ultimo = getattr(self, "_ultimo_captcha", None)
        if not ultimo:
            return
        png, texto = ultimo
        try:
            pasta = os.path.join(self.DIR_AMOSTRAS_CAPTCHA, rotulo)
            os.makedirs(pasta, exist_ok=True)
            nome = f"{int(time.time() * 1000)}_{texto or 'vazio'}.png"
            with open(os.path.join(pasta, nome), "wb") as f:
                f.write(png)
        except OSError as e:
            print(f"[UniTV] Não consegui salvar amostra do captcha: {e}")
        finally:
            self._ultimo_captcha = None

    def _preencher_captcha(self) -> None:
        imagem_captcha = self.wait.until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "img[class*='h-40px']"))
        )

        # Espera a imagem realmente carregar (src preenchido e pixels reais).
        WebDriverWait(self.driver, 10).until(
            lambda d: d.execute_script(
                "const i = arguments[0];"
                "return i.complete && i.naturalWidth > 0 && !!i.src;",
                imagem_captcha,
            )
        )
        time.sleep(0.3)

        png = self._obter_png_captcha(imagem_captcha)

        tamanho = self.driver.execute_script(
            "const i = arguments[0]; return [i.naturalWidth, i.naturalHeight];",
            imagem_captcha,
        )
        print(f"[UniTV] Captcha: {tamanho[0]}x{tamanho[1]}px, {len(png)} bytes.")

        captcha_texto = resolver_captcha_numerico(png, tamanho_esperado=self.CAPTCHA_TAMANHO)
        print(f"[UniTV] Captcha lido pelo OCR: '{captcha_texto}'")

        self._ultimo_captcha = (png, captcha_texto)

        # Leitura com tamanho errado é erro certo: não gasta envio no servidor,
        # só gera outro captcha.
        if len(captcha_texto) != self.CAPTCHA_TAMANHO:
            self._salvar_amostra("descartado")
            raise ValueError(
                f"OCR leu '{captcha_texto}' ({len(captcha_texto)} dígitos, "
                f"esperado {self.CAPTCHA_TAMANHO})"
            )

        campo_captcha = self.driver.find_element(By.ID, "form_item_validateCode")
        campo_captcha.clear()
        campo_captcha.send_keys(captcha_texto)

    def _login_deu_certo(self) -> bool:
        try:
            WebDriverWait(self.driver, self.TIMEOUT_CHECAGEM_LOGIN).until(
                EC.presence_of_element_located((By.CLASS_NAME, "xxl-header-user-dropdown__header"))
            )
            return True
        except TimeoutException:
            return False

    # --- navegação até a Account List ------------------------------------

    def _na_tela_de_busca(self) -> bool:
        """True se o campo de busca da Account List já está visível."""
        try:
            campos = self.driver.find_elements(By.ID, "form_item_keyword")
            return bool(campos) and campos[0].is_displayed()
        except StaleElementReferenceException:
            return False

    def _abrir_account_list(self) -> None:
        LETRAS_MAIUSCULAS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        LETRAS_MINUSCULAS = "abcdefghijklmnopqrstuvwxyz"
        xpath_account_list = (
            f"//span[contains(translate(., '{LETRAS_MAIUSCULAS}', '{LETRAS_MINUSCULAS}'), 'account list')]"
        )

        itens = self.driver.find_elements(By.XPATH, xpath_account_list)
        if not any(i.is_displayed() for i in itens):
            sales_management = self.wait.until(
                EC.presence_of_element_located(
                    (By.XPATH, "//*[contains(@class, 'xxl-menu-submenu-title') and contains(., 'Sales Management')]")
                )
            )
            sales_management.click()
            print("[UniTV] Cliquei em Sales Management.")
            time.sleep(0.6)

        try:
            account_list = self.wait.until(EC.element_to_be_clickable((By.XPATH, xpath_account_list)))
            account_list.click()
            print("[UniTV] Cliquei em Account List.")
        except TimeoutException:
            self.driver.save_screenshot("debug_account_list.png")
            with open("debug_account_list.html", "w", encoding="utf-8") as f:
                f.write(self.driver.page_source)
            print("[UniTV] Não consegui clicar em Account List. Screenshot e HTML salvos "
                  "(debug_account_list.png / debug_account_list.html).")
            raise
        except Exception as e:
            print(f"[UniTV] Clique normal falhou ({type(e).__name__}), tentando via JavaScript...")
            elemento = self.driver.find_element(By.XPATH, xpath_account_list)
            self.driver.execute_script("arguments[0].click();", elemento)
            print("[UniTV] Cliquei em Account List via JavaScript.")

    # --- consulta ----------------------------------------------------------

    def verificar_usuario(self, usuario: str) -> UsuarioInfo:
        return self._com_relogin(self._verificar_usuario_uma_vez, usuario)

    def _verificar_usuario_uma_vez(self, usuario: str) -> UsuarioInfo:
        """Pesquisa primeiro em minúsculas (padrão do painel); se não achar e
        a grafia digitada for diferente, tenta de novo com ela (a busca do
        painel pode diferenciar maiúsculas de minúsculas)."""
        termos = [usuario.lower()]
        if usuario != usuario.lower():
            termos.append(usuario)

        info = UsuarioInfo(existe=False)
        for termo in termos:
            info = self._pesquisar_e_ler_usuario(usuario, termo)
            if info.existe:
                break
        return info

    def _resumo_linhas(self, limite: int = 3) -> str:
        """Pra diagnóstico: o que a tabela mostrava quando o usuário não foi achado."""
        try:
            linhas = self.driver.find_elements(By.CSS_SELECTOR, "tr.ant-table-row")
            resumo = [
                [c.text.strip()[:25] for c in l.find_elements(By.CSS_SELECTOR, "td")][:9]
                for l in linhas[:limite]
            ]
            return f"{len(linhas)} linha(s) na tabela; primeiras: {resumo}"
        except WebDriverException:
            return "(não consegui ler a tabela)"

    def _pesquisar_e_ler_usuario(self, usuario: str, termo: str) -> UsuarioInfo:
        if self._na_tela_de_busca():
            print("[UniTV] Já estou na Account List, pulando o menu.")
        else:
            self._abrir_account_list()

        campo_busca = self.wait.until(
            EC.presence_of_element_located((By.ID, "form_item_keyword"))
        )
        print("[UniTV] Campo de busca encontrado.")

        campo_busca.send_keys(Keys.CONTROL, "a")
        campo_busca.send_keys(Keys.BACKSPACE)
        campo_busca.send_keys(termo)
        campo_busca.send_keys(Keys.RETURN)

        buscar_usuario = self.wait.until(
            EC.presence_of_element_located((By.CSS_SELECTOR, ".ant-btn.ant-btn-primary.mr-2"))
        )
        buscar_usuario.click()
        print("[UniTV] Busca disparada, aguardando resultado da tabela...")

        try:
            textos_da_linha = self._aguardar_resultado_busca(usuario)
        except TimeoutException:
            self.driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            self.driver.save_screenshot("debug_busca_usuario.png")
            with open("debug_busca_usuario.html", "w", encoding="utf-8") as f:
                f.write(self.driver.page_source)
            print("[UniTV] spinners:", len(self.driver.find_elements(By.CSS_SELECTOR, ".ant-spin-spinning")),
                  "| tabela vazia:", len(self.driver.find_elements(By.CSS_SELECTOR, ".ant-table-empty")),
                  "| linhas:", len(self.driver.find_elements(By.CSS_SELECTOR, "tr.ant-table-row")))
            print("[UniTV] A tabela não estabilizou a tempo. Screenshot e HTML salvos "
                  "(debug_busca_usuario.png / debug_busca_usuario.html).")
            raise

        if textos_da_linha is None:
            # Sessão caída também devolve tabela vazia: sem esta checagem o
            # bot diria ao cliente que o usuário não existe.
            if self._sessao_perdida():
                raise SessaoPerdidaError("Painel derrubou a sessão durante a busca.")
            print(f"[UniTV] Usuário não encontrado pesquisando {termo!r} "
                  f"(resultado da busca não contém o usuário). {self._resumo_linhas()}")
            return UsuarioInfo(existe=False)

        nome_cliente = None
        if len(textos_da_linha) > self.IDX_NOME_CLIENTE:
            nome_cliente = textos_da_linha[self.IDX_NOME_CLIENTE] or None
        print(f"[UniTV] Nome do cliente: {nome_cliente!r}")

        if len(textos_da_linha) > self.IDX_DATA_EXPIRACAO:
            data_texto = textos_da_linha[self.IDX_DATA_EXPIRACAO]
        else:
            data_texto = ""

        if not data_texto:
            print(f"[UniTV] Aviso: A coluna de data está vazia. Conteúdo da linha: {textos_da_linha}")
            return UsuarioInfo(existe=True, data_expiracao=None, nome_cliente=nome_cliente)

        try:
            data_expiracao = datetime.strptime(data_texto, "%m/%d/%Y %H:%M:%S")
            print(f"[UniTV] Usuário encontrado, expira em {data_expiracao}.")
        except ValueError:
            print(f"[UniTV] Erro ao ler a data '{data_texto}'. Conteúdo da linha: {textos_da_linha}")
            data_expiracao = None

        return UsuarioInfo(
            existe=True,
            data_expiracao=data_expiracao,
            nome_cliente=nome_cliente,
        )

    # Posição das colunas na linha da Account List (a coluna 0 é o checkbox).
    IDX_NOME_CLIENTE = 6      # "Buyer name"
    IDX_DATA_EXPIRACAO = 8    # "Account expiration date"

    def _textos_da_linha_do_usuario(self, usuario: str) -> list[str] | None:
        try:
            for linha in self.driver.find_elements(By.CSS_SELECTOR, "tr.ant-table-row"):
                textos = []
                for i, c in enumerate(linha.find_elements(By.CSS_SELECTOR, "td")):
                    if i == self.IDX_NOME_CLIENTE:
                        # O painel corta nomes longos com "..." na tela; o
                        # textContent traz o nome inteiro.
                        bruto = c.get_attribute("textContent") or c.text
                        textos.append(" ".join(bruto.split()))
                    else:
                        textos.append(c.text.strip())
                # A busca do painel ignora maiúsculas/minúsculas; a conferência
                # da linha também precisa ignorar.
                if usuario.lower() in (t.lower() for t in textos):
                    return textos
        except StaleElementReferenceException:
            return None
        return None

    def _aguardar_resultado_busca(self, usuario: str) -> list[str] | None:
        limite = time.monotonic() + self.TIMEOUT_BUSCA
        assentada_desde = None

        while time.monotonic() < limite:
            textos = self._textos_da_linha_do_usuario(usuario)
            if textos is not None:
                return textos

            carregando = self.driver.find_elements(By.CSS_SELECTOR, ".ant-table-wrapper .ant-spin-spinning")
            vazia = self.driver.find_elements(By.CSS_SELECTOR, ".ant-table-empty, .ant-table-placeholder .ant-empty")
            com_linhas = self.driver.find_elements(By.CSS_SELECTOR, "tr.ant-table-row")

            if not carregando and (vazia or com_linhas):
                if assentada_desde is None:
                    assentada_desde = time.monotonic()
                elif time.monotonic() - assentada_desde >= self.ESTABILIDADE_BUSCA:
                    return None
            else:
                assentada_desde = None

            time.sleep(0.3)

        raise TimeoutException(f"Resultado da busca por '{usuario}' não estabilizou em {self.TIMEOUT_BUSCA}s.")

    # --- pontos --------------------------------------------------------------
    # Renovar por 1/3/6 meses gasta 1/3/6 pontos da conta de revenda.

    MESES_PERMITIDOS = (1, 3, 6)

    XPATH_PONTOS = '//*[@id="app"]/section/section/section/div[3]/div[2]/div[2]/div/div[2]/div/div/div[1]/span[2]'
    # Fallback caso o XPath absoluto quebre numa atualização do painel.
    CSS_PONTOS = "span.font-bold.text-base.text-primary"

    def ler_pontos(self) -> int:
        """Lê quantos pontos a conta de revenda tem agora (fica na Account List)."""
        return self._com_relogin(self._ler_pontos_uma_vez)

    def _ler_pontos_uma_vez(self) -> int:
        if not self._na_tela_de_busca():
            self._abrir_account_list()

        def _achar(_driver):
            for by, seletor in ((By.XPATH, self.XPATH_PONTOS), (By.CSS_SELECTOR, self.CSS_PONTOS)):
                for el in self.driver.find_elements(by, seletor):
                    texto = (el.get_attribute("textContent") or "").strip()
                    if el.is_displayed() and texto.isdigit():
                        return int(texto)
            return False

        try:
            pontos = WebDriverWait(self.driver, self.TIMEOUT).until(_achar)
        except TimeoutException:
            self.driver.save_screenshot("debug_pontos.png")
            print("[UniTV] Não achei o contador de pontos. Screenshot salvo (debug_pontos.png).")
            raise
        print(f"[UniTV] Pontos disponíveis: {pontos}")
        return pontos

    def tem_pontos_para(self, meses: int) -> tuple[bool, int]:
        """(ok, pontos_atuais). Use ANTES de cobrar o cliente."""
        if meses not in self.MESES_PERMITIDOS:
            raise ValueError(f"Meses inválido: {meses}. Use {self.MESES_PERMITIDOS}.")
        pontos = self.ler_pontos()
        return pontos >= meses, pontos

    # --- renovação ---------------------------------------------------------

    # Chave geral da renovação de verdade.
    #   True  = clica em "Confirm" no modal e renova de fato (gasta pontos).
    #   False = só preenche o formulário e fecha o modal, sem renovar —
    #           útil para ensaiar a navegação sem gastar pontos.
    CONFIRMAR_RENOVACAO = True

    # Select "Account allocation of package duration" (quantidade de meses),
    # localizado pelo rótulo do campo dentro do modal.
    XPATH_SELETOR_MESES_POR_ROTULO = (
        ".//div[contains(concat(' ', normalize-space(@class), ' '), ' ant-form-item ')]"
        "[.//label[contains(normalize-space(.), 'Account allocation')]]"
        "//div[contains(@class, 'ant-select-selector')]"
    )
    # Último recurso: XPath absoluto capturado do painel (span do valor "1Month").
    XPATH_SELETOR_MESES_ABSOLUTO = (
        '//*[@id="htmlRoot"]/body/div[5]/div/div[2]/div/div[2]/div[2]/div/div[1]/div/div/div[3]'
        '/form/div/div[4]/div/div[2]/div/div/div/div/div/div/span[2]'
    )

    XPATH_MENU_RENEW = "//li[contains(@class,'ant-dropdown-menu-item')][.//span[normalize-space()='Renew service']]"

    # Botão "Confirm" do modal de renovação (<button class="ant-btn
    # ant-btn-primary mr-2"><span>Confirm</span></button>).
    #
    # A busca principal é pelo TEXTO, dentro do modal. O XPath absoluto
    # capturado no painel fica só como último recurso: ele depende da posição
    # (body/div[5], button[2]) e quebra se qualquer div for adicionada.
    XPATH_BOTAO_CONFIRMAR = ".//button[.//span[normalize-space()='Confirm']]"
    # Reserva: botão primário habilitado dentro do modal (o "Cancel" padrão
    # não é primário). A classe é a mesma do botão de busca da listagem, por
    # isso só é usada DENTRO do modal.
    XPATH_BOTAO_CONFIRMAR_PRIMARIO = (
        ".//button[contains(concat(' ', normalize-space(@class), ' '), ' ant-btn-primary ')"
        " and not(@disabled) and not(contains(@class, 'ant-btn-dangerous'))]"
    )
    XPATH_BOTAO_CONFIRMAR_ABSOLUTO = (
        '//*[@id="htmlRoot"]/body/div[5]/div/div[2]/div/div[2]/div[2]/div/div[1]/div/div/div[3]'
        '/form/div/div[6]/div/div/div/div/div/button[2]'
    )

    # Depois do "Confirm" o painel abre um SEGUNDO diálogo (Modal.confirm do
    # Ant Design) com "OK" — é ESSE clique que efetiva a renovação.
    XPATH_BOTAO_OK = ".//button[.//span[normalize-space()='OK']]"
    XPATH_BOTAO_OK_CONFIRM = (
        ".//div[contains(@class,'ant-modal-confirm-btns')]"
        "//button[contains(@class,'ant-btn-primary') and not(@disabled)]"
    )
    XPATH_BOTAO_OK_ABSOLUTO = (
        '//*[@id="htmlRoot"]/body/div[5]/div/div/div/div[2]/div/div[2]/button[2]'
    )

    # Depois do OK aparece o aviso "Operation Tips" ("submission is
    # successful... entrará em vigor em 5 minutos"), com o botão "got it".
    # É a prova de que o painel ACEITOU a renovação, mesmo que a data só
    # atualize alguns minutos depois.
    XPATH_BOTAO_GOT_IT = (
        ".//button[contains(translate(normalize-space(.), "
        "'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'got it')]"
    )
    XPATH_BOTAO_GOT_IT_ABSOLUTO = (
        '//*[@id="htmlRoot"]/body/div[4]/div/div[2]/div/div[2]/div/div/div[2]/button'
    )

    def renovar(self, usuario: str, dias: int = 30) -> bool:
        meses = round(dias / 30)
        if meses not in self.MESES_PERMITIDOS:
            raise ValueError(f"Renovação de {dias} dias não corresponde a {self.MESES_PERMITIDOS} meses.")
        try:
            return self._com_relogin(self._renovar_uma_vez, usuario, meses)
        finally:
            # Some com a trava de "não repetir" assim que a renovação termina
            # (com sucesso ou erro), pra não afetar as próximas operações.
            self._nao_repetir_renovacao = False

    def _renovar_uma_vez(self, usuario: str, meses: int) -> bool:
        self._nao_repetir_renovacao = False
        # O painel às vezes só atualiza o vencimento alguns minutos depois,
        # mas mostra o aviso "Operation Tips" na hora. Guardamos se ele
        # confirmou explicitamente, para não reportar falha nesse caso.
        self._renovacao_aceita_pelo_painel = False

        # Confere os pontos de novo: entre o cliente pagar e a renovação, os
        # pontos podem ter acabado (outra renovação, uso manual no painel).
        pontos = self._ler_pontos_uma_vez()
        if pontos < meses:
            raise PontosInsuficientesError(pontos, meses)

        # Busca o usuário (deixa a linha dele na tabela) e confirma que existe.
        info = self._verificar_usuario_uma_vez(usuario)
        if not info.existe:
            raise RuntimeError(f"Usuário '{usuario}' não encontrado ao tentar renovar.")
        data_antiga = info.data_expiracao

        self._abrir_menu_renovar(usuario)
        self._escolher_meses(meses)

        if not self.CONFIRMAR_RENOVACAO:
            print(f"[UniTV] Modo seguro: formulário preenchido com {meses} mês(es), "
                  "mas NÃO vou clicar em renovar. Fechando o modal.")
            try:
                # Confere que o botão Confirm é encontrável (valida o seletor)
                # sem clicar e sem gastar ponto.
                modal = self._modal_renovacao()
                self._localizar_botao_confirmar(modal)
                print("[UniTV] Botão Confirm localizado — modo seguro, não cliquei.")
            finally:
                self._fechar_modal()
            raise NotImplementedError("Clique final de renovação desativado (CONFIRMAR_RENOVACAO=False).")

        # Clique final: é o que renova de fato. A partir daqui, uma queda de
        # sessão não pode mais provocar uma segunda tentativa (ver _com_relogin).
        self._nao_repetir_renovacao = True
        self._confirmar_renovacao()

        # Prova de que renovou: a data de vencimento tem que ter avançado.
        # Sem essa conferência, um clique que "não pegou" passaria como sucesso
        # e o cliente pagaria por nada.
        #
        # A tabela pode demorar alguns segundos pra refletir a renovação, então
        # releio até 3 vezes antes de considerar que não renovou (evita alarme
        # falso e pagamento pendente à toa).
        info_nova = None
        for tentativa in range(1, 4):
            try:
                info_nova = self._verificar_usuario_uma_vez(usuario)
            except (TimeoutException, NoSuchElementException) as e:
                if tentativa == 3:
                    raise
                print(f"[UniTV] Não consegui reler o painel ({type(e).__name__}); "
                      "tentando de novo em 2s...")
                time.sleep(2)
                continue
            if not info_nova.existe:
                if tentativa < 3:
                    print("[UniTV] Usuário não apareceu na busca; tentando de novo...")
                    time.sleep(2)
                    continue
                raise RuntimeError(
                    f"Renovação enviada, mas o usuário '{usuario}' não apareceu na busca "
                    "para conferir a nova data. Verifique no painel."
                )

            if not data_antiga or not info_nova.data_expiracao:
                break
            if info_nova.data_expiracao > data_antiga:
                break
            if tentativa < 3:
                print(f"[UniTV] Vencimento ainda é {info_nova.data_expiracao:%d/%m/%Y}; "
                      "o painel pode estar atualizando, relendo em 2s...")
                time.sleep(2)

        if data_antiga and info_nova.data_expiracao:
            if info_nova.data_expiracao <= data_antiga:
                if getattr(self, "_renovacao_aceita_pelo_painel", False):
                    # O painel já disse "submission is successful... entrará
                    # em vigor em 5 minutos". A tabela pode demorar a refletir
                    # isso, então não é falha: é só o atraso do painel.
                    print(f"[UniTV] Painel aceitou a renovação, mas o vencimento "
                          f"ainda mostra {info_nova.data_expiracao:%d/%m/%Y} "
                          "(pode levar até 5 minutos para atualizar). "
                          "Considerando renovado.")
                    return True
                print(f"[UniTV] Renovação NÃO confirmada: vencimento continua "
                      f"{data_antiga:%d/%m/%Y} (esperado algo depois desta data).")
                return False
            print(f"[UniTV] Renovação confirmada: vencimento "
                  f"{data_antiga:%d/%m/%Y} -> {info_nova.data_expiracao:%d/%m/%Y}.")
        else:
            print("[UniTV] Painel confirmou a renovação, mas não consegui comparar "
                  "as datas (vencimento ilegível antes ou depois).")

        return True

    def _linha_do_usuario(self, usuario: str):
        for linha in self.driver.find_elements(By.CSS_SELECTOR, "tr.ant-table-row"):
            textos = [c.text.strip() for c in linha.find_elements(By.CSS_SELECTOR, "td")]
            if usuario.lower() in (t.lower() for t in textos):
                return linha
        raise NoSuchElementException(f"Linha do usuário '{usuario}' não está na tabela.")

    def _abrir_menu_renovar(self, usuario: str) -> None:
        """Passa o mouse nos 3 pontinhos da linha do usuário e clica em 'Renew service'."""
        linha = self._linha_do_usuario(usuario)
        # Último <td> da linha = coluna de ações (td[13] no painel atual).
        # Pega o botão dentro da linha em vez do XPath absoluto (tr[2]), que
        # só vale se o usuário for a segunda linha.
        botoes = linha.find_elements(By.CSS_SELECTOR, "td:last-child button.ant-btn-link")
        if not botoes:
            raise NoSuchElementException("Botão dos 3 pontinhos não encontrado na linha.")
        # A coluna "Operate" tem 2 ícones (detalhes do usuário e "···"); os
        # 3 pontinhos são o ÚLTIMO botão.
        botao = botoes[-1]

        # A tabela tem rolagem horizontal e a coluna "Operate" fica escondida
        # à direita: rola todos os contêineres roláveis até o fim e traz o
        # botão pro centro da tela antes de passar o mouse.
        self.driver.execute_script(
            """
            const b = arguments[0];
            let el = b.parentElement;
            while (el) {
                if (el.scrollWidth > el.clientWidth + 1 &&
                    getComputedStyle(el).overflowX !== 'visible') {
                    el.scrollLeft = el.scrollWidth;
                }
                el = el.parentElement;
            }
            b.scrollIntoView({block: 'center', inline: 'center'});
            """,
            botao,
        )
        time.sleep(0.4)

        def _passar_mouse():
            ActionChains(self.driver).move_to_element(botao).perform()
            print("[UniTV] Mouse sobre os 3 pontinhos.")

        _passar_mouse()
        try:
            item = WebDriverWait(self.driver, 5).until(
                EC.visibility_of_element_located((By.XPATH, self.XPATH_MENU_RENEW))
            )
        except TimeoutException:
            # Segunda tentativa: tira o mouse e volta (alguns hovers só
            # disparam na entrada), e como último recurso clica no botão.
            print("[UniTV] Menu não abriu no hover, tentando de novo...")
            ActionChains(self.driver).move_by_offset(0, -60).perform()
            time.sleep(0.3)
            _passar_mouse()
            try:
                item = WebDriverWait(self.driver, 4).until(
                    EC.visibility_of_element_located((By.XPATH, self.XPATH_MENU_RENEW))
                )
            except TimeoutException:
                try:
                    botao.click()
                except WebDriverException:
                    self.driver.execute_script("arguments[0].click();", botao)
                try:
                    item = WebDriverWait(self.driver, 4).until(
                        EC.visibility_of_element_located((By.XPATH, self.XPATH_MENU_RENEW))
                    )
                except TimeoutException:
                    self.driver.save_screenshot("debug_menu_renovar.png")
                    with open("debug_menu_renovar.html", "w", encoding="utf-8") as f:
                        f.write(self.driver.page_source)
                    print("[UniTV] O menu 'Renew service' não apareceu. Screenshot e HTML salvos "
                          "(debug_menu_renovar.png / debug_menu_renovar.html).")
                    raise
        try:
            # Vai até o item com o mouse (o menu fecha se o mouse sair dele).
            ActionChains(self.driver).move_to_element(item).click().perform()
        except WebDriverException:
            self.driver.execute_script("arguments[0].click();", item)
        print("[UniTV] Cliquei em Renew service.")

    def _debug_modal(self, nome: str) -> None:
        """Guarda screenshot + HTML dos modais abertos pra diagnosticar."""
        try:
            self.driver.save_screenshot(f"{nome}.png")
            html = self.driver.execute_script(
                "return Array.from(document.querySelectorAll('.ant-modal-wrap, .ant-select-dropdown'))"
                ".map(e => e.outerHTML).join('\n\n<!-- ======== -->\n\n');"
            )
            with open(f"{nome}.html", "w", encoding="utf-8") as f:
                f.write(html or self.driver.page_source)
            print(f"[UniTV] Debug salvo ({nome}.png / {nome}.html).")
        except WebDriverException as e:
            print(f"[UniTV] Não consegui salvar o debug do modal: {type(e).__name__}")

    def _modal_renovacao(self):
        """Modal de renovação aberto (o mais recente visível), já parado:
        o Ant Design abre o modal com animação de zoom/fade e, durante ela,
        os elementos de dentro ainda não são clicáveis."""
        def _achar(_d):
            modais = [m for m in self.driver.find_elements(By.CSS_SELECTOR, ".ant-modal") if m.is_displayed()]
            return modais[-1] if modais else False

        modal = WebDriverWait(self.driver, self.TIMEOUT).until(_achar)

        anterior = None
        limite = time.monotonic() + 3
        while time.monotonic() < limite:
            try:
                r = modal.rect
                atual = (round(r["x"]), round(r["y"]), round(r["width"]), round(r["height"]))
            except StaleElementReferenceException:
                modal = WebDriverWait(self.driver, self.TIMEOUT).until(_achar)
                anterior = None
                continue
            if atual[2] > 0 and atual == anterior:
                break  # mesma posição/tamanho em duas leituras seguidas
            anterior = atual
            time.sleep(0.15)
        return modal

    def _dropdown_aberto(self) -> bool:
        for d in self.driver.find_elements(By.CSS_SELECTOR, ".ant-select-dropdown"):
            if d.is_displayed() and "ant-select-dropdown-hidden" not in (d.get_attribute("class") or ""):
                return True
        return False

    def _abrir_seletor(self, seletor) -> None:
        """Abre o select do Ant Design. Ele abre no MOUSEDOWN, por isso o
        último recurso dispara os eventos na mão (um .click() via JS não abre)."""
        js_mouse = (
            "const el = arguments[0];"
            "for (const t of ['mousedown','mouseup','click'])"
            "  el.dispatchEvent(new MouseEvent(t, {bubbles:true, cancelable:true, view:window}));"
        )
        self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", seletor)
        time.sleep(0.2)

        formas = (
            ("click normal", lambda: seletor.click()),
            ("ActionChains", lambda: ActionChains(self.driver).move_to_element(seletor).click().perform()),
            ("eventos via JS", lambda: self.driver.execute_script(js_mouse, seletor)),
        )
        for nome, acao in formas:
            try:
                acao()
            except WebDriverException as e:
                print(f"[UniTV] Abrir seletor ({nome}) falhou: {type(e).__name__}")
                continue
            try:
                WebDriverWait(self.driver, 1.5).until(lambda _d: self._dropdown_aberto())
                print(f"[UniTV] Abri o seletor de meses ({nome}).")
                return
            except TimeoutException:
                print(f"[UniTV] Seletor não abriu com {nome}, tentando outra forma...")
        raise TimeoutException("Não consegui abrir o seletor de meses.")

    def _escolher_meses(self, meses: int) -> None:
        try:
            self._escolher_meses_interno(meses)
        except Exception:
            self._debug_modal("debug_modal_renovacao")
            raise

    def _escolher_meses_interno(self, meses: int) -> None:
        modal = self._modal_renovacao()
        padrao = re.compile(rf"^\s*{meses}\s*month", re.IGNORECASE)

        # O modal tem VÁRIOS selects com a mesma classe (Package name, Point
        # type = "Monthly points" e o de meses = "1Month"), então classe e "contém
        # month" não bastam. Acha o campo certo de 3 formas, da mais estável
        # pra mais frágil. Só vale o que está visível.
        def _achar_seletor(_d):
            # 1) Pelo rótulo do campo ("Account allocation of package duration").
            for s in modal.find_elements(By.XPATH, self.XPATH_SELETOR_MESES_POR_ROTULO):
                if s.is_displayed():
                    return s
            # 2) Pelo texto: começa com número ("1Month", "3Months"). "Monthly
            #    points" não casa porque não começa com número.
            for s in modal.find_elements(By.CSS_SELECTOR, ".ant-select-selector"):
                texto = s.get_attribute("textContent") or ""
                if s.is_displayed() and re.match(r"^\s*\d+\s*months?", texto, re.IGNORECASE):
                    return s
            # 3) XPath absoluto (quebra se o painel mudar a estrutura da página).
            for el in self.driver.find_elements(By.XPATH, self.XPATH_SELETOR_MESES_ABSOLUTO):
                if el.is_displayed():
                    return el
            return False

        seletor = WebDriverWait(self.driver, self.TIMEOUT).until(_achar_seletor)
        self._abrir_seletor(seletor)

        def _opcao(_d):
            for o in self.driver.find_elements(By.CSS_SELECTOR, ".ant-select-dropdown .ant-select-item-option"):
                titulo = o.get_attribute("title") or o.get_attribute("textContent") or ""
                if o.is_displayed() and padrao.match(titulo):
                    return o
            return False

        opcao = WebDriverWait(self.driver, self.TIMEOUT).until(_opcao)
        try:
            opcao.click()
        except WebDriverException:
            self.driver.execute_script("arguments[0].click();", opcao)

        # Confirma que o campo mostra mesmo o valor escolhido.
        def _selecionado(_d):
            itens = modal.find_elements(By.CSS_SELECTOR, ".ant-select-selection-item")
            return any(padrao.match(i.get_attribute("title") or i.text or "") for i in itens)

        WebDriverWait(self.driver, 5).until(_selecionado)
        print(f"[UniTV] Selecionei {meses} mês(es).")

        # O dropdown precisa fechar antes do clique em Confirm: enquanto estiver
        # aberto, a lista flutua por cima e pode interceptar o clique. O ESC é
        # capturado pelo Select (fecha só a lista, não o modal).
        try:
            WebDriverWait(self.driver, 3).until(lambda _d: not self._dropdown_aberto())
        except TimeoutException:
            print("[UniTV] Dropdown de meses continuou aberto; fechando com ESC.")
            ActionChains(self.driver).send_keys(Keys.ESCAPE).perform()
            WebDriverWait(self.driver, 3).until(lambda _d: not self._dropdown_aberto())

    # --- clique final da renovação ------------------------------------------

    def _localizar_botao_confirmar(self, modal):
        """Acha o botão 'Confirm' do modal de renovação.

        Ordem: pelo texto (estável), pelo botão primário do modal e, por
        último, o XPath absoluto capturado do painel (quebradiço).
        """
        tentativas = (
            ("texto 'Confirm'", self.XPATH_BOTAO_CONFIRMAR),
            ("botão primário do modal", self.XPATH_BOTAO_CONFIRMAR_PRIMARIO),
        )
        for nome, xpath in tentativas:
            for el in modal.find_elements(By.XPATH, xpath):
                if el.is_displayed() and el.is_enabled():
                    print(f"[UniTV] Botão de confirmar encontrado por {nome}.")
                    return el

        for el in self.driver.find_elements(By.XPATH, self.XPATH_BOTAO_CONFIRMAR_ABSOLUTO):
            if el.is_displayed() and el.is_enabled():
                print("[UniTV] Botão de confirmar encontrado pelo XPath absoluto "
                      "(último recurso — confira se o painel não mudou de layout).")
                return el

        self._debug_modal("debug_confirmar_renovacao")
        raise NoSuchElementException(
            "Botão 'Confirm' da renovação não encontrado (debug salvo em "
            "debug_confirmar_renovacao.png/.html)."
        )

    def _clicar_botao(self, botao, descricao: str) -> None:
        """Clica num botão com as 3 formas usuais (normal, mouse, JS)."""
        # O modal pode ter rolagem; garante o botão na área visível antes.
        self.driver.execute_script(
            "arguments[0].scrollIntoView({block:'center', inline:'center'});", botao
        )
        time.sleep(0.2)

        formas = (
            ("click normal", lambda: botao.click()),
            ("ActionChains",
             lambda: ActionChains(self.driver).move_to_element(botao).click().perform()),
            ("via JavaScript",
             lambda: self.driver.execute_script("arguments[0].click();", botao)),
        )
        for nome, acao in formas:
            try:
                acao()
                print(f"[UniTV] Cliquei em {descricao} ({nome}).")
                return
            except WebDriverException as e:
                print(f"[UniTV] Clique em {descricao} ({nome}) falhou: {type(e).__name__}")
        self._debug_modal("debug_confirmar_renovacao")
        raise RuntimeError(f"Não consegui clicar no botão {descricao} da renovação.")

    def _localizar_botao_ok(self):
        """Acha o 'OK' do segundo diálogo, se ele estiver na tela."""
        # 1) Diálogo de confirmação do Ant Design (o caso normal).
        for modal in self.driver.find_elements(By.CSS_SELECTOR, ".ant-modal-confirm"):
            if not modal.is_displayed():
                continue
            for xpath in (self.XPATH_BOTAO_OK, self.XPATH_BOTAO_OK_CONFIRM):
                for el in modal.find_elements(By.XPATH, xpath):
                    if el.is_displayed() and el.is_enabled():
                        return el

        # 2) Qualquer modal visível com um botão "OK" (variação do painel).
        for modal in self.driver.find_elements(By.CSS_SELECTOR, ".ant-modal"):
            if not modal.is_displayed():
                continue
            for el in modal.find_elements(By.XPATH, self.XPATH_BOTAO_OK):
                if el.is_displayed() and el.is_enabled():
                    return el

        # 3) XPath absoluto capturado no painel (quebradiço, último recurso).
        for el in self.driver.find_elements(By.XPATH, self.XPATH_BOTAO_OK_ABSOLUTO):
            if el.is_displayed() and el.is_enabled():
                return el
        return False

    def _localizar_botao_got_it(self):
        """Acha o "got it" do aviso "Operation Tips", se ele estiver na tela."""
        # 1) Botão com texto "got it" dentro de um modal visível.
        for modal in self.driver.find_elements(By.CSS_SELECTOR, ".ant-modal"):
            if not modal.is_displayed():
                continue
            for el in modal.find_elements(By.XPATH, self.XPATH_BOTAO_GOT_IT):
                if el.is_displayed() and el.is_enabled():
                    return el

        # 2) Qualquer botão "got it" visível na página.
        for el in self.driver.find_elements(By.XPATH, self.XPATH_BOTAO_GOT_IT):
            if el.is_displayed() and el.is_enabled():
                return el

        # 3) XPath absoluto capturado no painel (quebradiço, último recurso).
        for el in self.driver.find_elements(By.XPATH, self.XPATH_BOTAO_GOT_IT_ABSOLUTO):
            if el.is_displayed() and el.is_enabled():
                return el
        return False

    def _aviso_operacao_visivel(self) -> bool:
        """True se o modal "Operation Tips" (confirmação final) está aberto.

        O texto "entrará em vigor em 5 minutos" só aparece quando o painel
        JÁ ACEITOU a renovação — é a prova de sucesso mesmo que a data da
        tabela demore alguns minutos para mudar.
        """
        marcadores = ("operation tips", "entrará em vigor", "entrara em vigor")
        for modal in self.driver.find_elements(By.CSS_SELECTOR, ".ant-modal"):
            if not modal.is_displayed():
                continue
            texto = (modal.text or "").lower()
            if any(m in texto for m in marcadores):
                return True
        return False

    def _esperar_modais_fecharem(self, segundos: int = 5) -> None:
        try:
            WebDriverWait(self.driver, segundos).until(
                lambda _d: not any(
                    m.is_displayed()
                    for m in self.driver.find_elements(By.CSS_SELECTOR, ".ant-modal")
                )
            )
        except TimeoutException:
            print("[UniTV] Modal ainda aberto depois do clique; seguindo mesmo assim.")

    def _confirmar_ok_se_aparecer(self) -> None:
        """O Confirm abre um segundo diálogo com OK; se aparecer, clica.

        Alguns painéis/versões confirmam direto, então a ausência do OK não
        é erro — quem decide se renovou é a checagem da data no final.
        """
        def _ok_ou_sucesso(_d):
            botao = self._localizar_botao_ok()
            if botao:
                return botao
            # Sem segundo diálogo, o painel pode já ter mostrado o sucesso.
            if any(e.is_displayed() for e in self.driver.find_elements(
                    By.CSS_SELECTOR, ".ant-message-success, .ant-notification-notice-success")):
                return "sucesso"
            return False

        try:
            resultado = WebDriverWait(self.driver, self.TIMEOUT).until(_ok_ou_sucesso)
        except TimeoutException:
            print("[UniTV] Nenhum diálogo de OK apareceu depois do Confirm; seguindo.")
            return
        if resultado == "sucesso":
            print("[UniTV] Painel confirmou direto, sem segundo diálogo.")
            return
        print("[UniTV] Segundo diálogo de confirmação apareceu; clicando em OK.")
        self._clicar_botao(resultado, "OK")

    def _confirmar_renovacao(self) -> None:
        """Clica em Confirm, no OK do segundo diálogo e no "got it" final.

        Levanta erro se o painel recusar.
        """
        modal = self._modal_renovacao()
        botao = self._localizar_botao_confirmar(modal)
        self._clicar_botao(botao, "Confirm")

        # Só depois do OK a renovação é efetivada de fato.
        self._confirmar_ok_se_aparecer()

        self._aguardar_resultado_renovacao()

    def _aguardar_resultado_renovacao(self) -> None:
        """Espera o painel responder ao Confirm/OK.

        Retorna quando o painel confirma a renovação, nesta ordem:
        (a) aparece o aviso "Operation Tips" com o botão "got it"
            (é a confirmação final; clicamos nele para fechar),
        (b) aparece um toast de sucesso,
        (c) o modal fecha sem erro.
        Levanta RuntimeError se o painel mostrar erro.
        """
        limite = time.monotonic() + self.TIMEOUT
        seletores_erro = (
            ".ant-message-error, .ant-notification-notice-error, "
            ".ant-form-item-explain-error, .ant-modal .ant-alert-error"
        )

        while time.monotonic() < limite:
            # (a) "Operation Tips" + "got it": o painel aceitou a renovação.
            # Clicar no got it fecha o aviso, mas mesmo que o clique falhe a
            # renovação já foi aceita — não podemos reportar falha por causa
            # de um modal que ficou aberto.
            botao_got_it = self._localizar_botao_got_it()
            if botao_got_it or self._aviso_operacao_visivel():
                print("[UniTV] Aviso 'Operation Tips' apareceu — painel aceitou a renovação.")
                self._renovacao_aceita_pelo_painel = True
                if botao_got_it:
                    try:
                        self._clicar_botao(botao_got_it, "got it")
                    except (WebDriverException, RuntimeError) as e:
                        print(f"[UniTV] Não consegui clicar em got it "
                              f"({type(e).__name__}); a renovação já foi aceita, seguindo.")
                        try:
                            ActionChains(self.driver).send_keys(Keys.ESCAPE).perform()
                        except WebDriverException:
                            pass
                self._esperar_modais_fecharem()
                return

            # (b) Toast de sucesso (alguns painéis confirmam sem o got it).
            for seletor in (".ant-message-success", ".ant-notification-notice-success"):
                if any(e.is_displayed() for e in self.driver.find_elements(By.CSS_SELECTOR, seletor)):
                    print("[UniTV] Painel confirmou a renovação (mensagem de sucesso).")
                    self._renovacao_aceita_pelo_painel = True
                    self._esperar_modais_fecharem()
                    return

            erros = [
                e.text.strip()
                for e in self.driver.find_elements(By.CSS_SELECTOR, seletores_erro)
                if e.is_displayed() and e.text.strip()
            ]
            if erros:
                self._debug_modal("debug_confirmar_renovacao")
                raise RuntimeError(f"O painel recusou a renovação: {erros[0]}")

            # (c) Nenhum modal aberto: o painel já processou.
            if not any(m.is_displayed() for m in self.driver.find_elements(By.CSS_SELECTOR, ".ant-modal")):
                print("[UniTV] Modal fechou após o Confirm; conferindo a data no painel.")
                return

            time.sleep(0.25)

        self._debug_modal("debug_confirmar_renovacao")
        raise TimeoutException(
            "Não vi confirmação nem erro do painel depois de clicar em Confirm "
            "(debug salvo em debug_confirmar_renovacao.png/.html)."
        )

    def _fechar_modal(self) -> None:
        try:
            ActionChains(self.driver).send_keys(Keys.ESCAPE).perform()
            time.sleep(0.3)
        except WebDriverException:
            pass