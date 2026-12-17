# Guia completo — hospedar o chatbot numa VPS (MagnoHost / RoxyCloud)

Guia passo a passo para quem nunca hospedou nada. Plano de referência:
**Dual Xeon 2 vCPU / 2 GB RAM / 20 GB NVMe (R$ 30,90 na MagnoHost)**,
sistema **Ubuntu 22.04** (ou 24.04 / Debian 12+).

Você só precisa de duas coisas:
- um programa de terminal no Windows (o **PowerShell** ou o **Terminal** já servem);
- o **IP** e a **senha de root** que a MagnoHost envia por e-mail depois do pagamento.

Não precisa de domínio, não precisa abrir porta nenhuma (o bot só faz
conexões de saída).

---

## 1. Comprar o servidor

1. No site da MagnoHost, escolha **Dual Xeon 2680v4 → 2 vCPU / 2 GB / 20 GB NVMe (R$ 30,90)**.
2. Clique em **Personalizar** e escolha o sistema operacional:
   **Ubuntu 22.04** (se não houver, 24.04 ou Debian 12/13).
3. Pague (PIX). A ativação é automática em poucos minutos.
4. Guarde o e-mail com **IP**, **usuário (root)** e **senha**.

> Você tem 7 dias de garantia. Use esse período para testar (checklist no
> final).

---

## 2. Conectar no servidor (SSH)

No Windows, abra o **PowerShell** (menu Iniciar → digite "PowerShell") e rode:

```powershell
ssh root@SEU_IP_AQUI
```

- Se for a primeira vez, ele pergunta `Are you sure you want to continue connecting (yes/no)?` → digite `yes` e Enter.
- Digite a senha enviada por e-mail. **Nada aparece na tela enquanto você digita** — é normal. Cole com botão direito ou `Ctrl+Shift+V` e dê Enter.

Se aparecer que `ssh` não é reconhecido: Configurações do Windows → Aplicativos → Recursos opcionais → adicionar **Cliente OpenSSH**.

Dentro do servidor, o terminal mostra algo como `root@srv:~#`. Todos os
comandos a seguir são digitados ali.

### Trocar a senha do root (recomendado)

```bash
passwd
```

Digite a senha nova duas vezes.

---

## 3. Preparar o servidor

### 3.1 Atualizar o sistema

```bash
apt update && apt upgrade -y
timedatectl set-timezone America/Sao_Paulo
```

### 3.2 Criar swap de 2 GB (obrigatório em VPS de 2 GB)

Sem swap, o build do Docker pode ser morto por falta de memória.

```bash
fallocate -l 2G /swapfile && chmod 600 /swapfile
mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
sysctl -w vm.swappiness=10
```

Se `fallocate` der erro, use:

```bash
dd if=/dev/zero of=/swapfile bs=1M count=2048
chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
sysctl -w vm.swappiness=10
```

Confirme com `free -h` (deve aparecer uma linha `Swap: 2.0Gi`).

### 3.3 Instalar Docker + Docker Compose

```bash
curl -fsSL https://get.docker.com | sh
```

Verifique:

```bash
docker --version
docker compose version
```

---

## 4. Baixar o projeto no servidor

```bash
git clone https://github.com/TaynaraGregorio/chatbot-lidia.git /opt/chatbot
cd /opt/chatbot
```

**Se o repositório for privado**, o `git clone` vai pedir usuário e senha.
No GitHub a senha normal não funciona em SSH; use um **Personal Access Token**:
GitHub → foto do perfil → Settings → Developer settings → Personal access
tokens → Tokens (classic) → Generate new token → marque `repo` → copie o
token (aparece só uma vez). Então clone com:

```bash
git clone https://SEU_USUARIO_GITHUB:SEU_TOKEN@github.com/TaynaraGregorio/chatbot-lidia.git /opt/chatbot
```

> Alternativa sem Git: se preferir, dá para enviar a pasta do projeto do
> Windows com `scp -r` (excluindo `.venv`, `data`, `__pycache__` e o `.env`).

---

## 5. Configurar o `.env` no servidor

```bash
cd /opt/chatbot
cp .env.example .env
chmod 600 .env
nano .env
```

**Como usar o nano:** setas para andar, digite/cole os valores, `Ctrl+O` +
Enter para salvar, `Ctrl+X` para sair. Para colar do Windows: clique com o
botão direito no terminal (ou `Ctrl+Shift+V`).

Preencha conforme o seu `.env` local:

```dotenv
UNITV_URL=https://panel-web.revenda.site/#/login
UNITV_USER=seu_usuario
UNITV_PASSWORD=sua_senha

PICPAY_CLIENT_ID=...
PICPAY_CLIENT_SECRET=...
PICPAY_AMBIENTE=homologacao     # troque para producao só quando validar

PRECO_RENOVACAO=30.00
DIAS_RENOVACAO=30
PAGAMENTO_VALIDADE_MIN=30

ADMIN_NUMERO=5511999999999      # só dígitos, com DDI 55 — recebe os avisos
```

Não precisa preencher `API_HOST`, `HEADLESS`, `CHROME_BIN` etc.: o
`docker-compose.yml` já define tudo isso para o container (o `.env` local
pode ter `HEADLESS=false`, no servidor o compose força `true`).

Crie as pastas de dados persistentes:

```bash
mkdir -p data/api/perfis data/api/pagamentos data/auth_info
```

---

## 6. Subir o bot (primeira vez)

```bash
docker compose up -d --build
```

- A primeira execução **demora alguns minutos** (baixa imagens e instala
  Chromium, Tesseract, Python e Node). Não feche o terminal.
- Quando terminar, acompanhe os logs:

```bash
docker compose logs -f
```

O que você deve ver:
1. `[API] Iniciando e logando no painel unitv...`
2. `[API] Painel unitv pronto.` (pode levar alguns segundos pelo captcha)
3. O bot do WhatsApp inicia e imprime um **QR Code** em blocos no terminal.

**Escaneie o QR Code** com o WhatsApp do **número de testes** (não use o
número de atendimento): WhatsApp → Dispositivos conectados → Conectar
dispositivo. Se o QR rolar demais, saia dos logs (`Ctrl+C`) e rode
`docker compose logs -f bot` de novo — ele geralmente reimprime.

Para sair dos logs sem parar os containers: `Ctrl+C`.

---

## 7. Conferir se está tudo rodando

```bash
docker compose ps
free -h
df -h
```

- `docker compose ps` deve mostrar `api` e `bot` como `Up` / `running`.
- `free -h` mostra RAM e swap em uso (esperado: ~1–1,8 GB de RAM + um pouco de swap).
- `df -h` mostra o disco (esperado: ~8–10 GB usados dos 20 GB).

Ver o uso em tempo real:

```bash
docker stats
```

(`Ctrl+C` para sair.)

Testar que o bot responde: mande uma mensagem do seu WhatsApp para o número
do bot (ex.: "oi" ou o comando de consulta de vencimento).

---

## 8. Testar reinício do servidor

```bash
reboot
```

Espere ~1 minuto, reconecte com `ssh root@SEU_IP` e rode `docker compose ps`
(dentro de `/opt/chatbot`). Os containers sobem sozinhos e o WhatsApp **não
deve pedir QR Code de novo** — a sessão fica em `data/auth_info/`.

---

## 9. Atualizar o código depois

Quando você alterar algo no projeto e enviar pro GitHub (`git push`):

```bash
cd /opt/chatbot
git pull
docker compose up -d --build
docker system prune -f
```

`docker system prune -f` apaga imagens antigas e libera disco.

---

## 10. Backup dos dados importantes

Estes arquivos não podem se perder:

| Pasta | O que é | Se perder |
|---|---|---|
| `data/api/perfis/` | login salvo do painel UniTV | precisa logar de novo (refazer captcha) |
| `data/api/pagamentos/` | banco SQLite de pagamentos | perde o histórico / controle de renovação |
| `data/auth_info/` | sessão do WhatsApp | **precisa escanear o QR Code de novo** |

Backup manual (gera um `.tar.gz` na pasta home do root):

```bash
cd /opt/chatbot
tar czf ~/backup-chatbot-$(date +%F).tar.gz data/
```

Para copiar para o seu Windows (rode no **PowerShell local**, fora do SSH):

```powershell
scp root@SEU_IP:~/backup-chatbot-*.tar.gz C:\Users\tayna\Downloads\
```

---

## 11. Segurança básica

- `chmod 600 /opt/chatbot/.env` já foi feito; nunca suba o `.env` pro Git.
- Firewall: a aplicação não expõe porta nenhuma. Se quiser ativar:

```bash
ufw allow OpenSSH
ufw enable
```

**Sempre** rode `ufw allow OpenSSH` antes do `ufw enable`, senão você perde
o acesso SSH.

---

## 12. Problemas comuns

| Sintoma | Causa provável | Solução |
|---|---|---|
| Build morre com "Killed" / "Exit code 137" | Sem swap | Refaça o passo 3.2 e rode o build de novo |
| `[API]` fica reiniciando ou dá erro de login | Credenciais UniTV erradas | Confira `UNITV_USER`/`UNITV_PASSWORD` no `.env`, `docker compose logs api` |
| Bot pede QR toda vez que reinicia | `data/auth_info` não está sendo montado ou foi apagado | Confira `docker compose config` e se a pasta existe |
| Logs não aparecem / container parado | Erro no bot | `docker compose logs bot` |
| Disco enchendo | Imagens antigas / logs | `docker system prune -f`; o compose já limita logs em 3×10 MB |
| Mensagens de erro por falta de memória | 2 GB é pouco pro pico | Veja `free -h`; se persistir, migre para o plano de 4 GB |
| `APP` não responde no navegador | Normal | A porta 5000 é interna; não há site pra acessar |

---

## Checklist dos 7 dias de garantia

- [ ] `docker compose up -d --build` concluiu sem OOM
- [ ] `[API] Painel unitv pronto.` aparece nos logs
- [ ] QR Code escaneado e bot responde a uma mensagem
- [ ] `free -h` e `docker stats` estáveis após algumas horas
- [ ] `reboot` → containers voltam e WhatsApp continua conectado sem QR novo
- [ ] Um pagamento de teste em homologação gera PIX e renova (quando for validar)
