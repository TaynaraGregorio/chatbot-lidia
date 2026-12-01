"""
Teste manual (não é pytest) — valida SÓ a parte de renovação do painel UniTV:

  1. lê os pontos da conta de revenda
  2. confere se há pontos para N meses
  3. navega até "Renew service" do usuário e seleciona N meses
     (NÃO clica em renovar: PainelUniTV.CONFIRMAR_RENOVACAO fica False)

Uso (da raiz do projeto):

    python -m tests.test_renovar_unitv                   # usuário e meses padrão
    python -m tests.test_renovar_unitv fuqshf 3        # usuário + meses (1, 3 ou 6)
    python -m tests.test_renovar_unitv --so-pontos       # só testa a leitura de pontos
"""
import argparse

from panels.unitv import PainelUniTV, PontosInsuficientesError

USUARIO_PADRAO = "fuqshf"


def main() -> None:
    parser = argparse.ArgumentParser(description="Teste da renovação no painel UniTV")
    parser.add_argument("usuario", nargs="?", default=USUARIO_PADRAO)
    parser.add_argument("meses", nargs="?", type=int, default=1, choices=PainelUniTV.MESES_PERMITIDOS)
    parser.add_argument("--so-pontos", action="store_true", help="só lê e confere os pontos")
    args = parser.parse_args()

    # Trava de segurança: este teste nunca deve renovar de verdade.
    PainelUniTV.CONFIRMAR_RENOVACAO = False

    painel = PainelUniTV()
    painel.iniciar()

    print("\n=== Login ===")
    painel.garantir_login()
    print("Login OK!")

    print("\n=== Pontos ===")
    pontos = painel.ler_pontos()
    print(f"Pontos atuais: {pontos}")

    ok, _ = painel.tem_pontos_para(args.meses)
    print(f"Pontos suficientes para {args.meses} mês(es)? {'SIM' if ok else 'NÃO'}")

    if args.so_pontos:
        print("\n--so-pontos: parando aqui.")
        return

    print(f"\n=== Renovação (simulada) de '{args.usuario}' por {args.meses} mês(es) ===")
    try:
        painel.renovar(args.usuario, dias=args.meses * 30)
        print("ATENÇÃO: renovar() retornou sem erro — verifique CONFIRMAR_RENOVACAO!")
    except NotImplementedError as e:
        print(f"OK — chegou até a seleção de meses e parou antes de renovar ({e}).")
    except PontosInsuficientesError as e:
        print(f"Parou: {e}")
    except Exception as e:
        print(f"FALHOU: {type(e).__name__} — {e}")
        print("Veja os debug_*.png / debug_*.html gerados na pasta atual.")
        _manter_aberto("O Chrome continua aberto no ponto em que falhou. ")
        raise

    _manter_aberto("")


def _manter_aberto(prefixo: str) -> None:
    """Quando o script termina (ou quebra), o Python encerra e o Selenium
    fecha o Chrome junto. Esta pausa mantém a janela aberta pra você ver o
    estado do modal."""
    input(f"\n{prefixo}Pressione ENTER para fechar o navegador e encerrar...")


if __name__ == "__main__":
    main()