"""
Teste manual (não é pytest) — valida o fluxo de sessão persistente:
primeira vez faz login completo (com captcha) e salva a sessão; se você
rodar de novo, deve reaproveitar a sessão salva sem pedir captcha de novo
(a não ser que ela já tenha expirado no servidor).

    python -m tests.test_login_unitv
"""
from panels.unitv import PainelUniTV

if __name__ == "__main__":
    painel = PainelUniTV()
    painel.iniciar()

    print("Garantindo login (reaproveita sessão salva se possível)...")
    painel.garantir_login()
    print("Login OK!")

    usuario_teste = "bcpqtwe3"
    info = painel.verificar_usuario(usuario_teste)
    print(info)

    # Não fechamos o navegador aqui de propósito — é assim que o sistema
    # real vai se comportar (fica aberto rodando). Feche manualmente a
    # janela do Chrome quando terminar de testar.