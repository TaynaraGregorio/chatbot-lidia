"""
Resolve captchas numéricos simples usando OCR local com Tesseract.

Requer o executável do Tesseract instalado no sistema (não é só o pip
install). Ver instruções em README.md.

Estratégia: em vez de UMA leitura com UM pré-processamento (frágil), gera
várias versões da imagem, lê cada uma com o Tesseract e VOTA na leitura mais
frequente, preferindo as que têm o número de dígitos esperado.
"""
import io
import os
import re
import shutil
from collections import Counter

import pytesseract
from PIL import Image, ImageChops, ImageFilter, ImageOps


def _achar_tesseract() -> str | None:
    """Localiza o executável do Tesseract de forma portátil.

    Ordem de preferência:
      1. variável de ambiente TESSERACT_CMD (caminho completo)
      2. "tesseract" no PATH (Linux/Docker/macOS e Windows configurado)
      3. caminhos padrão do instalador no Windows

    Assim o mesmo código roda no Windows local e numa VM/container Linux.
    """
    candidatos: list[str] = []
    if os.environ.get("TESSERACT_CMD"):
        candidatos.append(os.environ["TESSERACT_CMD"])
    no_path = shutil.which("tesseract")
    if no_path:
        candidatos.append(no_path)
    if os.name == "nt":
        candidatos += [
            r"C:\Program Files\Tesseract-OCR\tesseract.exe",
            r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        ]

    for caminho in candidatos:
        if caminho and os.path.isfile(caminho):
            return caminho
    return None


TESSERACT_BIN = _achar_tesseract()
if TESSERACT_BIN:
    pytesseract.pytesseract.tesseract_cmd = TESSERACT_BIN
else:
    print("[OCR] AVISO: Tesseract não encontrado. Instale o programa "
          "(veja README.md) ou defina a variável TESSERACT_CMD com o "
          "caminho do executável.")

FATOR_ESCALA = 3        # aumenta a imagem (Tesseract lê melhor imagens maiores)
MARGEM = 20             # borda branca em volta (Tesseract erra com texto colado na borda)
PSMS = (7, 8)           # 7 = linha de texto, 8 = uma palavra
VOTOS_PARA_PARAR = 3    # se uma leitura de tamanho certo se repetir tantas vezes, para cedo
LOG = True              # mostra os candidatos e votos no console


def _abrir_sobre_fundo_branco(imagem_bytes: bytes) -> Image.Image:
    """Abre a imagem e achata a transparência sobre fundo BRANCO.
    Sem isso, convert('L') descarta o canal alpha e pixels transparentes
    viram preto, apagando o captcha."""
    img = Image.open(io.BytesIO(imagem_bytes))
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        img = img.convert("RGBA")
        fundo = Image.new("RGBA", img.size, (255, 255, 255, 255))
        fundo.alpha_composite(img)
        img = fundo
    return img.convert("RGB")


def _limiar_otsu(cinza: Image.Image) -> int:
    """Calcula o limiar de binarização ideal pro histograma da imagem
    (em vez de um valor fixo, que quebra quando as cores mudam)."""
    hist = cinza.histogram()
    total = sum(hist)
    soma = sum(i * h for i, h in enumerate(hist))
    soma_b = 0
    peso_b = 0
    melhor = 0.0
    limiar = 127
    for t in range(256):
        peso_b += hist[t]
        if peso_b == 0:
            continue
        peso_f = total - peso_b
        if peso_f == 0:
            break
        soma_b += t * hist[t]
        media_b = soma_b / peso_b
        media_f = (soma - soma_b) / peso_f
        variancia = peso_b * peso_f * (media_b - media_f) ** 2
        if variancia > melhor:
            melhor = variancia
            limiar = t
    return limiar


def _binarizar(cinza: Image.Image, limiar: int) -> Image.Image:
    """Preto/branco puro, garantindo texto escuro em fundo claro
    (o texto deve ser a minoria dos pixels; se não for, inverte)."""
    bin_ = cinza.point(lambda p: 255 if p > limiar else 0)
    hist = bin_.histogram()
    if hist[0] > hist[255]:
        bin_ = ImageOps.invert(bin_)
    return bin_


def _preparar(img: Image.Image) -> Image.Image:
    img = ImageOps.autocontrast(img)
    img = img.resize((img.width * FATOR_ESCALA, img.height * FATOR_ESCALA), Image.LANCZOS)
    return img


def _variantes(rgb: Image.Image):
    """Gera (nome, imagem) em ordem da mais promissora pra menos.
    É um gerador: se a votação fechar cedo, as últimas nem são calculadas."""
    r, g, b = rgb.split()
    cinza = rgb.convert("L")
    # Menor valor entre R, G e B: dígitos coloridos ficam escuros e o
    # fundo claro continua claro (ajuda quando há cor no ruído/dígitos).
    canal_min = ImageChops.darker(ImageChops.darker(r, g), b)

    for nome, base in (("cinza", cinza), ("canal_min", canal_min)):
        grande = _preparar(base)
        suave = grande.filter(ImageFilter.MedianFilter(3))  # tira pontinhos de ruído

        if nome == "cinza":
            # Deixa o Tesseract fazer a própria binarização
            yield "cinza-tons", ImageOps.expand(grande, border=MARGEM, fill=255)

        yield f"{nome}-otsu", ImageOps.expand(
            _binarizar(grande, _limiar_otsu(grande)), border=MARGEM, fill=255)
        yield f"{nome}-otsu-mediana", ImageOps.expand(
            _binarizar(suave, _limiar_otsu(suave)), border=MARGEM, fill=255)


def _ler(img: Image.Image, psm: int) -> str:
    if not TESSERACT_BIN:
        raise RuntimeError(
            "Tesseract não encontrado: instale o tesseract-ocr no sistema ou "
            "defina TESSERACT_CMD apontando para o executável."
        )
    cfg = f"--psm {psm} -c tessedit_char_whitelist=0123456789"
    texto = pytesseract.image_to_string(img, config=cfg)
    return re.sub(r"\D", "", texto)


def resolver_captcha_numerico(imagem_bytes: bytes, tamanho_esperado: int | None = None) -> str:
    """
    Recebe os bytes de uma imagem de captcha e retorna a string de dígitos lida.

    tamanho_esperado: nº de dígitos do captcha. Se informado, leituras com
    outro tamanho perdem a preferência na votação. Pode retornar string vazia
    se não conseguir ler nada — quem chama deve tratar esse caso.
    """
    rgb = _abrir_sobre_fundo_branco(imagem_bytes)
    votos: Counter = Counter()

    for nome, img in _variantes(rgb):
        for psm in PSMS:
            leitura = _ler(img, psm)
            if not leitura:
                continue
            votos[leitura] += 1
            if (tamanho_esperado
                    and len(leitura) == tamanho_esperado
                    and votos[leitura] >= VOTOS_PARA_PARAR):
                if LOG:
                    print(f"[OCR] votos: {dict(votos)}")
                return leitura

    if LOG:
        print(f"[OCR] votos: {dict(votos)}")

    if not votos:
        return ""

    if tamanho_esperado:
        validos = Counter({k: v for k, v in votos.items() if len(k) == tamanho_esperado})
        if validos:
            return validos.most_common(1)[0][0]

    return votos.most_common(1)[0][0]