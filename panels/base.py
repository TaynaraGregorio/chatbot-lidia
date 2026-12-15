"""
Classe base para automação de painel via Selenium.

Cada painel real (hoje só o UniTV) herda desta classe e implementa os
métodos abaixo com os seletores específicos daquele site. O resto do
sistema (o bot, o orquestrador) só conversa com esta interface — não
precisa saber os detalhes de como o painel funciona por dentro.
"""
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
import os
import shutil
import time

from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from webdriver_manager.chrome import ChromeDriverManager

import config

DIR_PERFIS_CHROME = Path(
    os.environ.get("PERFIS_DIR")
    or os.environ.get("LOCALAPPDATA")
    or os.path.expanduser("~/.local/share")
) / "PainelBot" / "perfis_chrome"

# Navegador e driver. No Windows, sem estas variáveis, usa o Chrome instalado
# e baixa o driver automaticamente (comportamento original). Em VM/container
# Linux (ex.: Oracle Cloud), apontamos para o Chromium do sistema — não existe
# Chrome oficial para ARM64, então o Chromium do apt é o caminho.
CHROME_BIN = os.environ.get("CHROME_BIN") or None
CHROMEDRIVER_PATH = os.environ.get("CHROMEDRIVER_PATH") or None


@dataclass
class UsuarioInfo:
    """O que o sistema precisa saber sobre um usuário do painel."""
    existe: bool
    data_expiracao: datetime | None = None
    nome_cliente: str | None = None  # "Buyer name" da tabela do painel

    @property
    def dias_restantes(self) -> int | None:
        """Calculado a partir de data_expiracao, não do texto do painel —
        assim controlamos a precisão em vez de depender do arredondamento
        que o painel usa internamente."""
        if self.data_expiracao is None:
            return None
        return (self.data_expiracao - datetime.now()).days


class PainelBase(ABC):
    """
    Uso pensado pra rodar continuamente (não abrir/fechar a cada ação):

        painel = PainelUniTV()
        painel.iniciar()
        painel.garantir_login()  # loga só se precisar
        info = painel.verificar_usuario("u5mjdj")
        if info.existe:
            painel.renovar("u5mjdj", dias=30)
        # ... o processo continua rodando, navegador continua aberto ...
        # painel.fechar() só quando o serviço for encerrado de verdade

    Também funciona com "with" pra scripts pontuais de teste:

        with PainelUniTV() as painel:
            painel.login()
            ...
    """

    # Tempo máximo de espera por um elemento aparecer na tela (segundos).
    TIMEOUT = 15

    #: URL base do painel. Cada painel concreto define a sua.
    URL_BASE: str = ""

    def __init__(self):
        self.driver: webdriver.Chrome | None = None
        self.wait: WebDriverWait | None = None
        self._ultimo_salvamento = 0.0  # monotonic() do último _salvar_sessao

    # --- ciclo de vida do navegador -------------------------------------

    def __enter__(self) -> "PainelBase":
        self.iniciar()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.fechar()

    def iniciar(self) -> None:
        """Abre o navegador (sem logar ainda)."""
        if self.driver is not None:
            return  # já está rodando, não abre outro

        options = Options()
        if CHROME_BIN:
            options.binary_location = CHROME_BIN
        if config.HEADLESS:
            options.add_argument("--headless=new")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--window-size=1366,900")
        if os.name != "nt":
            # VM/container normalmente não tem GPU: evita falhas de renderização.
            options.add_argument("--disable-gpu")

        # Perfil salvo fora do projeto (fora de qualquer pasta sincronizada
        # por nuvem — ver comentário em DIR_PERFIS_CHROME acima).
        caminho_perfil = DIR_PERFIS_CHROME / f"perfil_chrome_{self.__class__.__name__}"
        caminho_perfil.mkdir(parents=True, exist_ok=True)
        # Se o container/VM foi encerrado sem o Chrome fechar direito, os
        # arquivos Singleton* (lock/socket/cookie) ficam no perfil e impedem
        # uma nova abertura. Remove antes de iniciar o navegador.
        for singleton in caminho_perfil.glob("Singleton*"):
            try:
                if singleton.is_dir() and not singleton.is_symlink():
                    shutil.rmtree(singleton)
                else:
                    singleton.unlink()
            except OSError as e:
                print(f"[{self.__class__.__name__}] Aviso ao remover {singleton.name}: {e}")
        options.add_argument(f"--user-data-dir={caminho_perfil}")
        print(f"[{self.__class__.__name__}] Usando perfil do Chrome em: {caminho_perfil}")

        service = Service(CHROMEDRIVER_PATH or ChromeDriverManager().install())
        self.driver = webdriver.Chrome(service=service, options=options)
        self.wait = WebDriverWait(self.driver, self.TIMEOUT)

    def fechar(self) -> None:
        """Fecha o navegador de vez. Só chame ao encerrar o serviço
        inteiro, não entre uma ação e outra."""
        if self.driver:
            try:
                self.driver.quit()
            except Exception as e:
                print(f"[{self.__class__.__name__}] Aviso ao fechar o Chrome: {type(e).__name__}")
            finally:
                self.driver = None

    # --- sessão ---------------------------------------------------------

    def garantir_login(self) -> None:
        """
        Garante que a sessão está ativa. Se o navegador já está dentro do
        painel (uso contínuo), só confere o que está na tela, sem navegar:
        abrir de novo a URL de login só muda o hash e faz o app esquecer
        a sessão válida.
        """
        if self.driver is None:
            self.iniciar()

        if self._ja_esta_no_painel() and self.sessao_ativa():
            print(f"[{self.__class__.__name__}] Sessão já ativa, nada a fazer.")
            # Se o painel renovar o token com o uso, o arquivo acompanha.
            if time.monotonic() - self._ultimo_salvamento > 60:
                self._salvar_sessao()
            return

        # Primeira abertura (ou sessão perdida): carrega o site pra o
        # Chrome aplicar o que estiver salvo no perfil.
        self.driver.get(self.URL_BASE)
        self._diagnostico_sessao("ao abrir")

        # 1) O próprio perfil do Chrome ainda tem a sessão?
        if self.sessao_ativa():
            print(f"[{self.__class__.__name__}] Sessão reaproveitada pelo perfil do Chrome.")
            self._salvar_sessao()
            return

        # 2) Senão, tenta a cópia que nós mesmos gravamos em disco
        #    (cookies + local/sessionStorage).
        if self._restaurar_sessao():
            self._diagnostico_sessao("após restaurar")
            if self.sessao_ativa():
                print(f"[{self.__class__.__name__}] Sessão reaproveitada pela cópia salva.")
                self._salvar_sessao()
                return
            self._diagnostico_tela("após restaurar")

        print(f"[{self.__class__.__name__}] Sem sessão válida — fazendo login completo.")
        self.login()
        self._salvar_sessao()
        self._diagnostico_sessao("após login")

    # --- persistência própria da sessão ----------------------------------
    # Cookies de sessão e sessionStorage morrem quando o Chrome fecha, mesmo
    # com --user-data-dir. Por isso gravamos nós mesmos o estado logado num
    # JSON ao lado do perfil (fora do projeto; contém o token — não versionar).

    @property
    def _arquivo_sessao(self) -> Path:
        return DIR_PERFIS_CHROME / f"sessao_{self.__class__.__name__}.json"

    def _salvar_sessao(self) -> None:
        try:
            dados = {
                "cookies": self.driver.get_cookies(),
                "local": self.driver.execute_script("return Object.assign({}, window.localStorage);"),
                "session": self.driver.execute_script("return Object.assign({}, window.sessionStorage);"),
            }
            self._arquivo_sessao.parent.mkdir(parents=True, exist_ok=True)
            self._arquivo_sessao.write_text(json.dumps(dados), encoding="utf-8")
            self._ultimo_salvamento = time.monotonic()
            print(f"[{self.__class__.__name__}] Sessão salva em {self._arquivo_sessao}")
        except (WebDriverException, OSError) as e:
            print(f"[{self.__class__.__name__}] Não consegui salvar a sessão: {e}")

    def _restaurar_sessao(self) -> bool:
        if not self._arquivo_sessao.exists():
            return False
        try:
            dados = json.loads(self._arquivo_sessao.read_text(encoding="utf-8"))
            self.driver.get(self.URL_BASE)  # precisa estar no domínio pra gravar
            for c in dados.get("cookies", []):
                try:
                    self.driver.add_cookie(c)
                except WebDriverException:
                    pass
            for k, v in dados.get("local", {}).items():
                self.driver.execute_script("localStorage.setItem(arguments[0], arguments[1]);", k, v)
            for k, v in dados.get("session", {}).items():
                self.driver.execute_script("sessionStorage.setItem(arguments[0], arguments[1]);", k, v)
            # Vai pra raiz do app (e não fica em #/login) e recarrega de
            # verdade: assim o app lê o token restaurado e decide sozinho
            # pra onde ir, sem depender de redirecionar a partir do /login.
            self.driver.get(self.URL_BASE.split("#")[0] + "#/")
            self.driver.refresh()
            print(f"[{self.__class__.__name__}] Sessão restaurada do arquivo.")
            return True
        except (WebDriverException, OSError, ValueError) as e:
            print(f"[{self.__class__.__name__}] Não consegui restaurar a sessão: {e}")
            return False

    def _diagnostico_tela(self, momento: str) -> None:
        """Mostra o que o painel exibe DE VERDADE depois de restaurar a
        sessão (URL e formulário de login) e salva um screenshot."""
        try:
            url = self.driver.current_url
            form = any(e.is_displayed() for e in self.driver.find_elements(By.ID, "form_item_account"))
            arquivo = f"debug_{momento.replace(' ', '_')}.png"
            self.driver.save_screenshot(arquivo)
            print(f"[diag tela {momento}] url={url}")
            print(f"[diag tela {momento}] formulário de login visível: {form}")
            print(f"[diag tela {momento}] screenshot: {arquivo}")
        except WebDriverException as e:
            print(f"[diag tela {momento}] não foi possível coletar: {type(e).__name__}")

    def _ja_esta_no_painel(self) -> bool:
        """True se o navegador já está no site do painel e fora da tela de login."""
        try:
            atual = urlparse(self.driver.current_url)
        except WebDriverException:
            return False
        base = urlparse(self.URL_BASE)
        return atual.netloc == base.netloc and not atual.fragment.startswith("/login")

    def _diagnostico_sessao(self, momento: str) -> None:
        """Mostra ONDE o site guarda a sessão (só os NOMES, nunca os
        valores, pra não vazar token no log)."""
        try:
            cookies = self.driver.get_cookies()
            print(f"[diag {momento}] {len(cookies)} cookie(s):")
            for c in cookies:
                exp = c.get("expiry")
                validade = (datetime.fromtimestamp(exp).strftime("%d/%m/%Y %H:%M")
                            if exp else "SEM expiração (cookie de sessão)")
                print(f"    - {c['name']} | {c.get('domain')} | {validade}")
            local = self.driver.execute_script("return Object.keys(window.localStorage);")
            sessao = self.driver.execute_script("return Object.keys(window.sessionStorage);")
            print(f"[diag {momento}] localStorage: {local}")
            print(f"[diag {momento}] sessionStorage: {sessao}")
        except WebDriverException as e:
            print(f"[diag {momento}] não foi possível coletar: {type(e).__name__}")

    # --- interface que cada painel concreto implementa ------------------

    @abstractmethod
    def login(self) -> None:
        """Faz login completo no painel (com captcha) usando as
        credenciais do .env. Prefira garantir_login() no dia a dia —
        login() é o "caminho difícil", chamado só quando necessário."""
        raise NotImplementedError

    @abstractmethod
    def sessao_ativa(self) -> bool:
        """Checagem rápida: a sessão atual ainda está logada? Deve ser
        barata (ex: procurar um elemento que só existe logado), sem
        navegar pra lugar nenhum."""
        raise NotImplementedError

    @abstractmethod
    def verificar_usuario(self, usuario: str) -> UsuarioInfo:
        """Busca o usuário no painel e retorna o que foi encontrado."""
        raise NotImplementedError

    @abstractmethod
    def renovar(self, usuario: str, dias: int = 30) -> bool:
        """Renova o usuário por `dias` dias. Retorna True se deu certo."""
        raise NotImplementedError