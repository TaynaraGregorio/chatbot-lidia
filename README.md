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
3. Se o Tesseract não for achado automaticamente, defina a variável de
   ambiente `TESSERACT_CMD` no `.env` com o caminho do executável:

   ```
   TESSERACT_CMD=C:\Program Files\Tesseract-OCR\tesseract.exe
   ```

   O código procura nesta ordem: `TESSERACT_CMD` → `tesseract` no `PATH` →
   caminhos padrão do Windows. No Linux/Docker o pacote `tesseract-ocr` já
   deixa no `PATH` e nada precisa ser configurado.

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

- [x] Renovação no painel (`PainelUniTV.renovar()`): clica em "Confirm", no
      "OK" do segundo diálogo e no "got it" do aviso final, e confere que a
      data de vencimento avançou (ela pode levar alguns minutos para atualizar)
- [ ] Replicar `panels/unitv.py` como `panels/uniplay.py` para o segundo painel
- [ ] Módulo de pagamento (Mercado Pago)
- [ ] Webhook do WhatsApp Cloud API
- [ ] Orquestrador que liga tudo

## 5. Hospedagem (VM Linux / Docker)

O bot **não pode** rodar em hospedagem serverless (Vercel, Netlify, Cloudflare
Workers): ele precisa de um Chrome de verdade, do Tesseract instalado, de uma
conexão WebSocket permanente com o WhatsApp e de **disco que não apaga**.

Como ele só faz chamadas de saída, **não é necessário domínio, túnel nem URL
pública**.

### 5.1 O que precisa persistir

| Caminho | Conteúdo | Se perder |
|---|---|---|
| `data/api/perfis/` | login do painel UniTV | precisa logar de novo (e refazer captcha) |
| `data/api/pagamentos/pagamentos.db` | histórico de pagamentos | perde o controle de "já renovado" |
| `data/auth_info/` | sessão do WhatsApp (Baileys) | **precisa escanear o QR Code de novo** |

### 5.2 Opção A — Docker Compose (recomendado)

```bash
# na VM, dentro do projeto
cp .env.example .env      # e preencha os valores reais
docker compose up -d --build
docker compose logs -f bot    # o QR Code do WhatsApp aparece aqui
```

A primeira vez pede o QR Code. Escaneie com o **número de testes** (não use o
número de atendimento). Depois disso a sessão fica em `data/auth_info/` e não
pede mais.

Para atualizar o código: `git pull && docker compose up -d --build`.

> Guia detalhado, do zero (compra da VPS até o bot no ar): `deploy/GUIA_HOSPEDAGEM.md`.

### 5.3 Opção B — direto na VM com systemd

```bash
sudo apt update
sudo apt install -y chromium chromium-driver tesseract-ocr tesseract-ocr-por \
                    python3-venv nodejs npm git

sudo useradd -r -m -d /opt/chatbot painelbot
sudo git clone https://github.com/TaynaraGregorio/chatbot-lidia.git /opt/chatbot
cd /opt/chatbot

sudo -u painelbot python3 -m venv .venv
sudo -u painelbot .venv/bin/pip install -r requirements.txt

# build do bot Node
cd whatsapp-bot && sudo -u painelbot npm ci --omit=dev && cd ..

# .env e pastas de dados
sudo -u painelbot cp .env.example .env      # edite depois com seus valores
sudo -u painelbot mkdir -p data/perfis data/auth_info

sudo cp deploy/painelbot-api.service deploy/painelbot-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now painelbot-api painelbot-bot

journalctl -u painelbot-bot -f    # acompanhar (QR Code aparece aqui)
```

### 5.4 Variáveis de ambiente usadas só na hospedagem

| Variável | Padrão | Para quê |
|---|---|---|
| `API_HOST` / `API_PORT` | `127.0.0.1` / `5000` | onde a API escuta |
| `TESSERACT_CMD` | auto | caminho do Tesseract |
| `CHROME_BIN` | auto | binário do navegador (Linux: `/usr/bin/chromium`) |
| `CHROMEDRIVER_PATH` | auto | driver (Linux: `/usr/bin/chromedriver`) |
| `PERFIS_DIR` | `%LOCALAPPDATA%` ou `~/.local/share` | perfil do Chrome |
| `PAGAMENTOS_DB` | idem | banco SQLite |
| `PYTHON_API_URL` | `http://127.0.0.1:5000` | bot Node → API |
| `ADMIN_NUMERO` | vazio | WhatsApp que recebe alertas (só dígitos, com DDI) |

Com `ADMIN_NUMERO` preenchido, o bot verifica a cada 5 minutos se há pagamento
aprovado sem renovação (`/pagamentos/pendentes`) e manda **um** aviso por
pagamento — nenhum outro serviço é necessário e não há custo por mensagem.

### 5.5 Antes de testar com clientes reais

- `PICPAY_AMBIENTE=homologacao` até a renovação automática estar validada com
  um pagamento de teste — em `producao` o bot **cobra de verdade**.
- Valide primeiro a renovação sozinha, sem cobrar:
  `python -m tests.test_renovar_unitv fuqshf 1` (não clica em Confirm) e só
  depois `python -m tests.test_renovar_unitv fuqshf 1 --confirmar` (gasta 1
  ponto do painel).
- Use um **número de WhatsApp separado** para os testes (Baileys é não
  oficial; o número principal corre risco de banimento).
- Confira `PRECO_RENOVACAO` e `DIAS_RENOVACAO` antes de liberar.

### 5.6 VPS pequena (2 GB de RAM)

Planos de entrada com 2 GB (RoxyCloud, MagnoHost etc.) funcionam, mas crie
**swap antes de qualquer build**:

```bash
fallocate -l 2G /swapfile && chmod 600 /swapfile
mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
sysctl -w vm.swappiness=10
```

O `docker-compose.yml` já está ajustado para esse tamanho: `shm_size: 256m`
(o Chrome usa `--disable-dev-shm-usage`) e rotação de logs do Docker (3
arquivos de 10 MB por serviço, para não encher o disco de 20 GB rodando 24/7).

Depois de cada build, limpe as camadas antigas:

```bash
docker system prune -f
```

Acompanhe com `free -h` e `docker stats`. Se a API for morta por falta de
memória mesmo com swap, o plano de 4 GB é o próximo passo.
