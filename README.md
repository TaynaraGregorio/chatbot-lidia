# ChatBot de renovação — setup inicial

## 1. Ambiente

```bash
python -m venv venv
venv\Scripts\activate        # Windows
# source venv/bin/activate   # Linux/Mac

pip install -r requirements.txt
```

## 1.1 Tesseract (motor de OCR, para ler o captcha)

O `pip install` só instala o conector Python — o programa em si precisa
ser instalado separadamente:

1. Baixe o instalador em: https://github.com/UB-Mannheim/tesseract/wiki
2. Instale com as opções padrão (caminho comum:
   `C:\Program Files\Tesseract-OCR\tesseract.exe`)
3. Se `utils/captcha.py` não achar o Tesseract automaticamente, adicione
   no topo do arquivo, logo após os imports:

   ```python
   pytesseract.pytesseract.tesseract_cmd = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
   ```

## 2. Credenciais

```bash
copy .env.example .env       # Windows
# cp .env.example .env       # Linux/Mac
```

Abra o `.env` e preencha `UNITV_USER` e `UNITV_PASSWORD` com as credenciais
que a Lidiane usa pra logar no painel manualmente. Deixe `HEADLESS=false`
por enquanto — assim você vê o navegador abrindo e consegue debugar visualmente.

## 3. Preencher os seletores do painel

Abra `panels/unitv.py`. Tem vários `TODO_...` — cada um precisa do seletor
real do elemento no painel (incluindo os 3 novos do captcha: a imagem, o
campo de texto, e o botão de entrar). Pra achar:

1. Abra `https://panel-web.revenda.site/#/login` no Chrome
2. `F12` → clique no ícone de seta no canto superior esquerdo do DevTools
   (ou `Ctrl+Shift+C`)
3. Clique no campo de usuário na página → o DevTools vai mostrar o HTML
   daquele elemento, com atributos como `id="..."` ou `class="..."`
4. Prefira `id` quando existir (mais estável). Se não tiver `id`, use uma
   combinação de `class` que pareça específica daquele campo.
5. Repita para: campo de senha, botão/elemento pós-login, campo de busca
   de conta, e as colunas "Days Remaining" e "Package name" da tabela de
   resultado.

## 4. Testar

```bash
python -m tests.test_login_unitv
```

Se o login falhar num `TODO_...` específico, o Selenium vai lançar um
`TimeoutException` dizendo qual seletor não foi encontrado — é o sinal
de qual `TODO` ainda está errado.

## Próximos passos (depois que o login e a busca estiverem validados)

- [ ] Capturar manualmente a ação de renovação no painel e implementar
      `PainelUniTV.renovar()`
- [ ] Replicar `panels/unitv.py` como `panels/uniplay.py` para o segundo painel
- [ ] Módulo de pagamento (Mercado Pago)
- [ ] Webhook do WhatsApp Cloud API
- [ ] Orquestrador que liga tudo
