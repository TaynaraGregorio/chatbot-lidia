import { envCarregado, caminhoEnv } from "./env.js";
import makeWASocket, {
  useMultiFileAuthState,
  DisconnectReason,
  fetchLatestBaileysVersion,
} from "@whiskeysockets/baileys";
import pino from "pino";
import qrcode from "qrcode-terminal";

import { getSession, setSession, resetSession } from "./sessions.js";
import {
  consultarUsuario,
  criarPagamento,
  consultarPagamento,
  renovarPlano,
  listarPlanos,
  expirarPagamento,
  listarPagamentosPendentes,
  marcarPagamentoAlertado,
} from "./pythonApi.js";

// "silent" pra não poluir o console com o log interno do Baileys —
// os prints explícitos abaixo já cobrem o que importa acompanhar.
const logger = pino({ level: "silent" });

// Único painel atendido hoje.
const PAINEL = "unitv";

// Usuário de painel: 6 a 40 caracteres, sem espaços. Só depois de passar
// por aqui é que vale gastar uma consulta no navegador do painel.
// (A API Python valida a mesma regra — se mudar aqui, mude em api.py.)
const USUARIO_REGEX = /^[A-Za-z0-9_.-]{6,40}$/;
const MAX_TENTATIVAS_USUARIO = 3;

// Acompanhamento do PIX: consulta a cada 10s durante o prazo de pagamento.
// Passado o prazo, a API desativa o link e libera os pontos reservados.
// (Mantenha igual a VALIDADE_PIX_SEG em api.py.)
const INTERVALO_POLLING_MS = 10_000;
const VALIDADE_PAGAMENTO_MIN = 5;
const VALIDADE_PAGAMENTO_MS = VALIDADE_PAGAMENTO_MIN * 60 * 1000;

// Número (com DDI, só dígitos, ex.: 5531999999999) que recebe aviso quando
// alguém pagou mas a renovação não pôde ser concluída. Opcional.
const ADMIN_NUMERO = (process.env.ADMIN_NUMERO || "").replace(/\D/g, "");

const MENU_PRINCIPAL = `Olá! 👋 Sou o assistente automático.

Escolha uma opção respondendo com o número:

1 - Consultar vencimento do meu plano
2 - Renovar meu plano`;

// Renovação: o cliente escolhe o período (a API Python só aceita 1, 3 ou 6
// meses — mantenha igual a PainelUniTV.MESES_PERMITIDOS).
const OPCOES_MESES = { "1": 1, "2": 3, "3": 6 };

function textoMeses(meses) {
  return meses === 1 ? "1 mês" : `${meses} meses`;
}

/**
 * Menu de períodos com o preço de cada um. Os preços vêm da API Python;
 * se ela não responder, o menu aparece sem preços (a renovação segue normal).
 */
async function montarMenuMeses() {
  let precos = {};
  try {
    for (const p of await listarPlanos()) precos[p.meses] = p.valor;
  } catch (erro) {
    console.error("[Bot] Não consegui buscar os preços:", erro?.message || erro);
  }

  const linha = (n, meses) =>
    `${n} - ${textoMeses(meses)}` + (precos[meses] != null ? ` — ${formatarValor(precos[meses])}` : "");

  return (
    "Por quanto tempo você quer renovar?\n\n" +
    [linha(1, OPCOES_MESES["1"]), linha(2, OPCOES_MESES["2"]), linha(3, OPCOES_MESES["3"])].join("\n") +
    "\n0 - Cancelar"
  );
}

// Conexão atual do WhatsApp. As tarefas em segundo plano (acompanhar o
// PIX) usam sempre a conexão *atual*, porque se o WhatsApp cair e
// reconectar, o `sock` antigo deixa de funcionar.
let sockAtual = null;

// Pagamentos que já têm uma tarefa acompanhando (evita duplicar).
const pagamentosEmMonitoramento = new Set();

// Alerta de "pagou mas não renovou": de quanto em quanto tempo a API é
// consultada. 5 min é suficiente — não é uma emergência de segundos.
const INTERVALO_ALERTA_PENDENTES_MS = 5 * 60 * 1000;

// IDs já avisados, para não repetir a mesma mensagem a cada checagem.
const pendentesJaAvisados = new Set();

// Timer do alerta (null = desligado). Guard contra timers duplicados quando
// o WhatsApp reconecta e "connection.update" dispara de novo.
let timerAlertaPendentes = null;

async function iniciarBot() {
  console.log(
    envCarregado
      ? `[Bot] Variáveis carregadas de ${caminhoEnv}`
      : "[Bot] Nenhum .env encontrado — usando variáveis do ambiente."
  );

  // Guarda a sessão do WhatsApp (chaves de criptografia, etc.) em disco,
  // na pasta auth_info — é isso que permite não escanear o QR de novo
  // toda vez que o processo reinicia.
  const { state, saveCreds } = await useMultiFileAuthState("auth_info");
  const { version } = await fetchLatestBaileysVersion();

  const sock = makeWASocket({
    version,
    auth: state,
    logger,
  });
  sockAtual = sock;

  sock.ev.on("creds.update", saveCreds);

  sock.ev.on("connection.update", (update) => {
    const { connection, lastDisconnect, qr } = update;

    if (qr) {
      console.log("\nEscaneie o QR code abaixo com o WhatsApp do número dedicado ao bot:\n");
      qrcode.generate(qr, { small: true });
    }

    if (connection === "close") {
      const motivo = lastDisconnect?.error?.output?.statusCode;
      const foiDeslogado = motivo === DisconnectReason.loggedOut;

      console.log("[Bot] Conexão encerrada. Motivo:", motivo);

      if (foiDeslogado) {
        console.log(
          "[Bot] Sessão deslogada pelo próprio WhatsApp. Apague a pasta " +
            "'auth_info' e rode de novo para parear com um QR code novo."
        );
      } else {
        console.log("[Bot] Tentando reconectar...");
        // Pequena pausa pra não entrar em loop apertado se a conexão
        // estiver caindo repetidamente.
        setTimeout(iniciarBot, 3000);
      }
    } else if (connection === "open") {
      console.log("[Bot] Conectado ao WhatsApp com sucesso!");
      iniciarAlertaPendentes();
    }
  });

  sock.ev.on("messages.upsert", async ({ messages, type }) => {
    // "notify" = mensagem nova chegando agora (ignora o histórico
    // sincronizado na primeira conexão).
    // Quando várias mensagens chegam juntas, o Baileys pode entregar algumas
    // como "append" em vez de "notify". Ignorar o "append" fazia o bot
    // descartar mensagens reais de clientes. Então aceitamos os dois tipos,
    // mas no "append" só as RECENTES (o histórico antigo sincronizado na
    // conexão não pode virar resposta), e cada mensagem é tratada uma vez só.
    if (type !== "notify" && type !== "append") return;

    for (const msg of messages) {
      if (!msg.message) continue;
      if (msg.key.fromMe) continue;

      const remoteJid = msg.key.remoteJid;

      // O bot só atende conversa individual, não responde em grupos
      // (JIDs de grupo terminam em @g.us).
      if (!remoteJid || remoteJid.endsWith("@g.us")) continue;

      const texto = extrairTexto(msg).trim();
      if (!texto) continue;

      if (type === "append" && !mensagemRecente(msg)) continue;
      if (jaTratada(msg.key.id)) continue;

      // NÃO usar await aqui: se duas conversas chegarem no mesmo lote, uma
      // não pode esperar a outra (a consulta no painel pode demorar). Cada
      // conversa tem a sua fila, que mantém a ordem das mensagens do mesmo
      // cliente, mas não trava os demais.
      enfileirar(remoteJid, async () => {
        const inicio = Date.now();
        console.log(`[Bot] ${remoteJid}: mensagem recebida via ${type} (estado: ${getSession(remoteJid).estado}).`);
        try {
          await tratarMensagem(sock, remoteJid, texto);
        } catch (erro) {
          console.error(`[Bot] Erro tratando mensagem de ${remoteJid}:`, erro);
          await enviarSeguro(
            sock,
            remoteJid,
            "Tive um problema aqui do meu lado. Pode mandar sua mensagem de novo?"
          );
          resetSession(remoteJid);
        }
        console.log(`[Bot] ${remoteJid}: tratada em ${Date.now() - inicio} ms.`);
      });
    }
  });
}

// "append" só vale se a mensagem for de agora (até 2 min); o resto é histórico.
const IDADE_MAXIMA_APPEND_S = 120;

function mensagemRecente(msg) {
  const bruto = msg.messageTimestamp;
  const ts = typeof bruto?.toNumber === "function" ? bruto.toNumber() : Number(bruto);
  if (!ts) return false;
  return Date.now() / 1000 - ts <= IDADE_MAXIMA_APPEND_S;
}

// Evita tratar a mesma mensagem duas vezes (ela pode chegar como "notify" e
// de novo como "append"). Guarda só os últimos ids.
const idsTratados = new Set();

function jaTratada(id) {
  if (!id) return false;
  if (idsTratados.has(id)) return true;
  idsTratados.add(id);
  if (idsTratados.size > 2000) idsTratados.delete(idsTratados.values().next().value);
  return false;
}

// Uma fila por conversa (remoteJid): mensagens do MESMO cliente são tratadas
// em ordem; conversas diferentes andam em paralelo (a API Python é quem
// serializa o acesso ao painel, com o lock).
const filasPorConversa = new Map();

function enfileirar(remoteJid, tarefa) {
  const anterior = filasPorConversa.get(remoteJid) || Promise.resolve();
  const atual = anterior.then(tarefa);
  filasPorConversa.set(remoteJid, atual);
  atual.finally(() => {
    if (filasPorConversa.get(remoteJid) === atual) filasPorConversa.delete(remoteJid);
  });
}

function extrairTexto(msg) {
  return msg.message.conversation || msg.message.extendedTextMessage?.text || "";
}

async function enviarSeguro(sock, remoteJid, texto) {
  try {
    await sock.sendMessage(remoteJid, { text: texto });
  } catch (erro) {
    console.error(`[Bot] Falha ao enviar mensagem pra ${remoteJid}:`, erro);
  }
}

async function enviarImagemSegura(sock, remoteJid, imagem, legenda) {
  try {
    await sock.sendMessage(remoteJid, { image: imagem, caption: legenda });
  } catch (erro) {
    console.error(`[Bot] Falha ao enviar imagem pra ${remoteJid}:`, erro);
    // Sem a imagem, pelo menos a legenda (e depois o copia e cola) chega.
    await enviarSeguro(sock, remoteJid, legenda);
  }
}

const dormir = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * O painel atende uma pessoa por vez (fila na API). Se a operação demorar
 * porque há outras na frente, avisa o cliente em vez de deixá-lo no silêncio.
 */
async function comAvisoDeEspera(sock, remoteJid, promessa, aposMs = 15_000) {
  const timer = setTimeout(() => {
    enviarSeguro(
      sock,
      remoteJid,
      "Ainda estou processando — há outras pessoas na fila antes de você. Já já respondo! ⏳"
    );
  }, aposMs);
  try {
    return await promessa;
  } finally {
    clearTimeout(timer);
  }
}

function formatarData(iso) {
  return new Date(iso).toLocaleDateString("pt-BR");
}

function formatarDataHora(iso) {
  if (!iso) return "data desconhecida";
  const data = new Date(iso);
  if (Number.isNaN(data.getTime())) return String(iso);
  return data.toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" });
}

function formatarValor(valor) {
  return Number(valor).toLocaleString("pt-BR", { style: "currency", currency: "BRL" });
}

/**
 * Máquina de estados simples da conversa. Cada contato tem um "estado"
 * guardado em sessions.js, que define qual pergunta ele está respondendo.
 *
 * Fluxo de consulta:   aguardando_opcao -> aguardando_usuario -> (fim)
 * Fluxo de renovação:  aguardando_opcao -> aguardando_meses -> aguardando_usuario
 *                      -> aguardando_confirmacao -> aguardando_pagamento -> (fim)
 */
async function tratarMensagem(sock, remoteJid, texto) {
  const sessao = getSession(remoteJid);

  switch (sessao.estado) {
    case "inicial": {
      await enviarSeguro(sock, remoteJid, MENU_PRINCIPAL);
      setSession(remoteJid, { estado: "aguardando_opcao" });
      break;
    }

    case "aguardando_opcao": {
      const opcao = texto.trim();

      if (opcao === "1") {
        setSession(remoteJid, { estado: "aguardando_usuario", fluxo: "consulta", tentativas: 0 });
        await enviarSeguro(sock, remoteJid, "Certo! Me envie o seu usuário (código de acesso).");
      } else if (opcao === "2") {
        // Renovação: primeiro o cliente escolhe o período.
        setSession(remoteJid, {
          estado: "aguardando_meses",
          fluxo: "renovacao",
          meses: null,
          tentativas: 0,
        });
        await enviarSeguro(sock, remoteJid, "Vamos renovar! 🔄\n\n" + (await montarMenuMeses()));
      } else {
        await enviarSeguro(sock, remoteJid, "Não entendi essa opção.\n\n" + MENU_PRINCIPAL);
      }
      break;
    }

    case "aguardando_meses": {
      const opcao = texto.trim();

      if (opcao === "0") {
        resetSession(remoteJid);
        await enviarSeguro(
          sock,
          remoteJid,
          "Renovação cancelada. Quando quiser, é só me mandar mensagem. 👋"
        );
        break;
      }

      const meses = OPCOES_MESES[opcao];
      if (!meses) {
        await enviarSeguro(sock, remoteJid, "Não entendi essa opção.\n\n" + (await montarMenuMeses()));
        break;
      }

      setSession(remoteJid, { estado: "aguardando_usuario", meses, tentativas: 0 });
      await enviarSeguro(
        sock,
        remoteJid,
        `Ótimo, renovação de *${textoMeses(meses)}*. Agora me envie o seu usuário (código de acesso).`
      );
      break;
    }

    case "aguardando_usuario": {
      // Mantém a grafia digitada; a API/painel cuidam de maiúsculas e minúsculas.
      const usuario = texto.trim();

      // Só libera a busca no painel se o usuário tiver cara de usuário.
      if (!USUARIO_REGEX.test(usuario)) {
        const tentativas = (sessao.tentativas || 0) + 1;

        if (tentativas >= MAX_TENTATIVAS_USUARIO) {
          setSession(remoteJid, { estado: "aguardando_opcao", fluxo: null, tentativas: 0 });
          await enviarSeguro(
            sock,
            remoteJid,
            "Não consegui identificar o seu usuário. Vamos voltar ao início.\n\n" + MENU_PRINCIPAL
          );
        } else {
          setSession(remoteJid, { tentativas });
          await enviarSeguro(
            sock,
            remoteJid,
            "Isso não parece um usuário. O código de acesso tem no mínimo 6 caracteres, " +
              "sem espaços. Confira e me envie de novo."
          );
        }
        break; // mantém o estado, o cliente tenta de novo
      }

      await enviarSeguro(sock, remoteJid, "Consultando, um instante... ⏳");

      let resultado;
      try {
        resultado = await comAvisoDeEspera(sock, remoteJid, consultarUsuario(PAINEL, usuario));
      } catch (erro) {
        console.error("[Bot] Erro ao consultar usuário na API Python:", erro?.message || erro);
        await enviarSeguro(
          sock,
          remoteJid,
          "Não consegui consultar seu usuário agora. Tente novamente em alguns minutos, " +
            "ou fale com o suporte se o problema continuar."
        );
        resetSession(remoteJid);
        break;
      }

      if (sessao.fluxo === "renovacao") {
        await pedirConfirmacaoDoUsuario(sock, remoteJid, sessao, usuario, resultado);
      } else {
        // Fluxo de consulta: fim do fluxo — próxima mensagem do cliente
        // abre o menu de novo.
        await enviarSeguro(sock, remoteJid, formatarResposta(resultado));
        resetSession(remoteJid);
      }
      break;
    }

    case "aguardando_confirmacao": {
      const opcao = texto.trim();

      if (opcao === "1") {
        await iniciarCobranca(sock, remoteJid, sessao.usuario, sessao.meses);
      } else if (opcao === "2") {
        setSession(remoteJid, { estado: "aguardando_usuario", usuario: null, tentativas: 0 });
        await enviarSeguro(sock, remoteJid, "Sem problemas! Me envie o usuário correto.");
      } else if (opcao === "0") {
        resetSession(remoteJid);
        await enviarSeguro(
          sock,
          remoteJid,
          "Renovação cancelada. Quando quiser, é só me mandar mensagem. 👋"
        );
      } else {
        await enviarSeguro(
          sock,
          remoteJid,
          `Responda com:\n1 - Sim, é o usuário *${sessao.usuario}*\n2 - Não, quero digitar outro\n0 - Cancelar`
        );
      }
      break;
    }

    case "aguardando_pagamento": {
      if (texto.trim() === "0") {
        // O acompanhamento do PIX continua em segundo plano: se o cliente
        // pagar mesmo assim, a renovação acontece e ele é avisado.
        resetSession(remoteJid);
        await enviarSeguro(
          sock,
          remoteJid,
          "Ok, saí do atendimento. Se você pagar o PIX que enviei (ele vale por " +
            `${VALIDADE_PAGAMENTO_MIN} minutos), a renovação continua sendo feita automaticamente.`
        );
      } else {
        await enviarSeguro(
          sock,
          remoteJid,
          "Estou aguardando o pagamento do PIX. ⏳ Assim que for confirmado eu renovo " +
            "o seu plano automaticamente.\n\nSe quiser sair, digite 0."
        );
      }
      break;
    }

    default: {
      // Estado desconhecido (não deveria acontecer) — reseta e trata a
      // mensagem como se fosse a primeira.
      resetSession(remoteJid);
      await tratarMensagem(sock, remoteJid, texto);
    }
  }
}

/**
 * Renovação, passo 2: mostra o usuário encontrado e pede pro cliente
 * confirmar que é aquele mesmo antes de gerar qualquer cobrança.
 */
// Mostrar o nome completo pra quem só digitou um usuário permite descobrir
// o nome de outros clientes por tentativa e erro. Com true, mostra só o
// primeiro nome e as iniciais (ex: "Ana P. S.").
const MASCARAR_NOME_CLIENTE = false;

function formatarNomeCliente(nome) {
  if (!MASCARAR_NOME_CLIENTE) return nome;
  const [primeiro, ...resto] = nome.trim().split(/\s+/);
  const iniciais = resto
    .filter((p) => p.length > 2) // ignora "de", "da", "dos"
    .map((p) => `${p[0].toUpperCase()}.`);
  return [primeiro, ...iniciais].join(" ");
}

async function pedirConfirmacaoDoUsuario(sock, remoteJid, sessao, usuario, resultado) {
  if (resultado.erro) {
    await enviarSeguro(
      sock,
      remoteJid,
      "Não consegui consultar seu usuário agora. Tente novamente em alguns minutos."
    );
    resetSession(remoteJid);
    return;
  }

  if (!resultado.existe) {
    const tentativas = (sessao.tentativas || 0) + 1;

    if (tentativas >= MAX_TENTATIVAS_USUARIO) {
      setSession(remoteJid, { estado: "aguardando_opcao", fluxo: null, tentativas: 0 });
      await enviarSeguro(
        sock,
        remoteJid,
        "Não encontrei esse usuário no painel. Vamos voltar ao início.\n\n" + MENU_PRINCIPAL
      );
    } else {
      setSession(remoteJid, { tentativas });
      await enviarSeguro(
        sock,
        remoteJid,
        "Não encontrei esse usuário no painel. Confira se digitou certo e me manda de novo."
      );
    }
    return;
  }

  const vencimento = resultado.data_expiracao
    ? formatarData(resultado.data_expiracao)
    : "não consegui ler a data agora";

  setSession(remoteJid, { estado: "aguardando_confirmacao", usuario, tentativas: 0 });

  // Linha do nome só aparece se o painel tiver um nome cadastrado.
  const linhaCliente = resultado.nome_cliente
    ? `🙋 Cliente: *${formatarNomeCliente(resultado.nome_cliente)}*\n`
    : "";

  await enviarSeguro(
    sock,
    remoteJid,
    `Encontrei este usuário:\n\n` +
      `👤 Usuário: *${usuario}*\n` +
      linhaCliente +
      `📅 Vencimento atual: *${vencimento}*\n` +
      `🔄 Renovação: *${textoMeses(sessao.meses)}*\n\n` +
      `É este mesmo que você quer renovar?\n\n` +
      `1 - Sim, é este\n2 - Não, quero digitar outro\n0 - Cancelar`
  );
}

/**
 * Renovação, passo 3: a API confere os pontos do painel e, havendo pontos
 * pro período escolhido, gera o PIX; o bot manda o QR code + o "copia e
 * cola" e deixa uma tarefa em segundo plano acompanhando o pagamento.
 */
async function iniciarCobranca(sock, remoteJid, usuario, meses) {
  if (!meses) {
    // Não deveria acontecer (o estado só chega aqui com meses escolhidos).
    resetSession(remoteJid);
    await enviarSeguro(sock, remoteJid, "Perdi o período escolhido. Vamos recomeçar.\n\n" + MENU_PRINCIPAL);
    setSession(remoteJid, { estado: "aguardando_opcao" });
    return;
  }

  await enviarSeguro(sock, remoteJid, "Verificando disponibilidade e gerando seu PIX... ⏳");

  let pag;
  try {
    pag = await comAvisoDeEspera(sock, remoteJid, criarPagamento(PAINEL, usuario, remoteJid, meses));
  } catch (erro) {
    console.error("[Bot] Erro ao gerar PIX:", erro?.response?.data || erro?.message || erro);

    if (erro?.response?.data?.motivo === "sem_pontos") {
      // Nada foi cobrado: o PIX nem chegou a ser gerado.
      await enviarSeguro(
        sock,
        remoteJid,
        `No momento não consigo renovar *${textoMeses(meses)}* automaticamente. 😕 ` +
          (meses > 1 ? "Você pode tentar um período menor (opção 2 do menu) ou " : "Por favor, ") +
          "entre em contato com a provedora para renovar o seu plano. " +
          "Nenhuma cobrança foi gerada."
      );
      resetSession(remoteJid);
      return;
    }

    await enviarSeguro(
      sock,
      remoteJid,
      "Não consegui gerar o PIX agora. Tente novamente em alguns minutos, " +
        "ou fale com o suporte se o problema continuar."
    );
    resetSession(remoteJid);
    return;
  }

  setSession(remoteJid, { estado: "aguardando_pagamento", pagamentoId: pag.pagamento_id });
  iniciarMonitoramento(remoteJid, pag.pagamento_id, usuario);

  const legenda =
    `💳 *Renovação de plano*\n\n` +
    `👤 Usuário: *${usuario}*\n` +
    `🔄 Período: *${textoMeses(pag.meses || meses)}*\n` +
    `💰 Valor: *${formatarValor(pag.valor)}*\n\n` +
    `Pague pelo QR code acima ou copie o código PIX que vou enviar na próxima mensagem.\n\n` +
    `⏰ Você tem *${VALIDADE_PAGAMENTO_MIN} minutos* para realizar o pagamento. ` +
    `Depois disso o PIX expira.\n\n` +
    `Assim que o pagamento for confirmado eu renovo o seu plano automaticamente.`;

  if (pag.qr_code_base64) {
    await enviarImagemSegura(sock, remoteJid, Buffer.from(pag.qr_code_base64, "base64"), legenda);
  } else {
    await enviarSeguro(sock, remoteJid, legenda);
  }

  // Código sozinho numa mensagem: é o que o cliente copia no app do banco.
  await enviarSeguro(sock, remoteJid, pag.qr_code);
}

// --- acompanhamento do pagamento (segundo plano) -------------------------

function iniciarMonitoramento(remoteJid, pagamentoId, usuario) {
  if (pagamentosEmMonitoramento.has(pagamentoId)) return;
  pagamentosEmMonitoramento.add(pagamentoId);

  monitorarPagamento(remoteJid, pagamentoId, usuario)
    .catch((erro) => console.error(`[Bot] Erro acompanhando pagamento ${pagamentoId}:`, erro))
    .finally(() => pagamentosEmMonitoramento.delete(pagamentoId));
}

async function monitorarPagamento(remoteJid, pagamentoId, usuario) {
  const limite = Date.now() + VALIDADE_PAGAMENTO_MS;

  while (Date.now() < limite) {
    await dormir(INTERVALO_POLLING_MS);

    let pag;
    try {
      pag = await consultarPagamento(pagamentoId);
    } catch (erro) {
      // Falha momentânea (API fora, rede): tenta de novo no próximo ciclo.
      console.error(`[Bot] Falha consultando pagamento ${pagamentoId}:`, erro?.message || erro);
      continue;
    }

    if (pag.aprovado) {
      await concluirRenovacao(remoteJid, pagamentoId, usuario);
      return;
    }

    if (pag.encerrado) {
      await avisarSeAindaAguardando(
        remoteJid,
        pagamentoId,
        "O PIX expirou ou foi cancelado sem pagamento. Se ainda quiser renovar, " +
          "é só me mandar mensagem e escolher a opção 2 de novo."
      );
      return;
    }
  }

  // Fim do prazo: a API confere uma última vez (pode ter sido pago no último
  // instante), desativa o link e libera os pontos reservados.
  try {
    const fim = await expirarPagamento(pagamentoId);
    if (fim?.aprovado) {
      await concluirRenovacao(remoteJid, pagamentoId, usuario);
      return;
    }
  } catch (erro) {
    console.error(`[Bot] Erro ao expirar pagamento ${pagamentoId}:`, erro?.message || erro);
  }

  await avisarSeAindaAguardando(
    remoteJid,
    pagamentoId,
    `O tempo de ${VALIDADE_PAGAMENTO_MIN} minutos do PIX acabou sem pagamento. Se ainda quiser renovar, ` +
      "é só me mandar mensagem e escolher a opção 2 de novo."
  );
}

/** Só fala com o cliente se ele ainda estiver esperando ESTE pagamento
 *  (se ele já saiu do fluxo, não faz sentido mandar aviso solto). */
async function avisarSeAindaAguardando(remoteJid, pagamentoId, texto) {
  if (getSession(remoteJid).pagamentoId !== pagamentoId) return;
  resetSession(remoteJid);
  await enviarSeguro(sockAtual, remoteJid, texto);
}

/**
 * Pagamento aprovado: pede pra API renovar no painel e avisa o cliente.
 * Se a renovação não puder ser concluída, o cliente é avisado do
 * pagamento e o responsável recebe um alerta pra resolver manualmente —
 * o pagamento NUNCA some (fica registrado na API Python).
 */
async function concluirRenovacao(remoteJid, pagamentoId, usuario) {
  let resultado = null;
  let motivoFalha = "erro";

  try {
    resultado = await renovarPlano(pagamentoId);
  } catch (erro) {
    motivoFalha = erro?.response?.data?.erro || erro?.message || "erro";
    console.error(`[Bot] Erro renovando pagamento ${pagamentoId}:`, motivoFalha);
  }

  if (resultado?.renovado) {
    const novaData = resultado.data_expiracao
      ? ` Novo vencimento: *${formatarData(resultado.data_expiracao)}*.`
      : "";
    await enviarSeguro(
      sockAtual,
      remoteJid,
      `✅ Pagamento confirmado e plano renovado!${novaData}\n\nObrigado! 🙌`
    );
  } else {
    motivoFalha = resultado?.motivo || motivoFalha;
    await enviarSeguro(
      sockAtual,
      remoteJid,
      `✅ *Recebemos seu pagamento!*\n\n` +
        `⚠️ Não consegui concluir a renovação automática agora.\n\n` +
        `*Código do pagamento:* ${pagamentoId}\n` +
        `*Usuário:* ${usuario}\n\n` +
        `${instrucaoContatoAdmin()}\n\n` +
        `Seu pagamento está registrado — nada será perdido.`
    );
    const avisadoFalha = await notificarAdmin(
      `⚠️ Pagamento ${pagamentoId} APROVADO — usuário ${usuario} (${remoteJid}). ` +
        `Renovação NÃO concluída (${motivoFalha}). Renovar manualmente.`
    );
    // Evita que a checagem periódica avise o MESMO pagamento de novo.
    if (avisadoFalha) await registrarAvisoAdmin(pagamentoId);
  }

  if (getSession(remoteJid).pagamentoId === pagamentoId) {
    resetSession(remoteJid);
  }
}

async function notificarAdmin(texto) {
  console.warn("[Bot]", texto);
  if (!ADMIN_NUMERO || !sockAtual) return false;

  // Envio direto (em vez de enviarSeguro) para saber se deu certo: quem chama
  // o alerta periódico só marca como "já avisado" quando a mensagem saiu.
  try {
    await sockAtual.sendMessage(`${ADMIN_NUMERO}@s.whatsapp.net`, { text: texto });
    return true;
  } catch (erro) {
    console.error("[Bot] Falha ao avisar admin:", erro?.message || erro);
    return false;
  }
}

/**
 * Texto de "como falar com o atendimento" para quando a renovação automática
 * dá errado. Com ADMIN_NUMERO configurado, gera também o link direto do
 * WhatsApp — o cliente toca e já cai na conversa certa.
 */
function instrucaoContatoAdmin() {
  if (!ADMIN_NUMERO) {
    return "Fale com o atendimento informando o código do pagamento e seu usuário.";
  }

  const formatado = ADMIN_NUMERO.replace(
    /^55(\d{2})(\d{4,5})(\d{4})$/,
    "+55 ($1) $2-$3"
  );

  return (
    "Fale com o atendimento pelo WhatsApp informando o código do pagamento:\n" +
    `https://wa.me/${ADMIN_NUMERO}\n` +
    `Atendimento: ${formatado}`
  );
}

/**
 * Depois de avisar o admin, tira o pagamento da fila.
 *
 * O Set evita repetir dentro desta execução e a API torna isso permanente
 * (sobrevive a restart) sem apagar o registro de que o cliente pagou.
 */
async function registrarAvisoAdmin(pagamentoId) {
  pendentesJaAvisados.add(pagamentoId);
  try {
    await marcarPagamentoAlertado(pagamentoId);
  } catch (erro) {
    console.warn(
      `[Bot] Aviso enviado, mas não consegui marcar ${pagamentoId} como alertado:`,
      erro?.message || erro
    );
  }
}

/**
 * Liga a checagem periódica de "pagou mas não renovou".
 *
 * Chamada toda vez que a conexão abre. O guard evita criar um timer novo a
 * cada reconexão (senão os alertas se multiplicariam).
 */
function iniciarAlertaPendentes() {
  if (timerAlertaPendentes) return;

  if (!ADMIN_NUMERO) {
    console.log(
      "[Bot] ADMIN_NUMERO não definido — alerta de pagamento sem renovação desativado."
    );
    return;
  }

  // Primeira checagem logo depois de conectar: pega pendências que ficaram
  // de um restart (bot caiu no meio de uma renovação, por exemplo).
  setTimeout(verificarPendencias, 15_000);
  timerAlertaPendentes = setInterval(verificarPendencias, INTERVALO_ALERTA_PENDENTES_MS);
  console.log(
    "[Bot] Alerta de pagamento sem renovação ativo (a cada " +
      `${INTERVALO_ALERTA_PENDENTES_MS / 60_000} min, para ${ADMIN_NUMERO}).`
  );
}

/**
 * Consulta a API pelos pagamentos aprovados e ainda não renovados e avisa o
 * admin uma única vez por pagamento.
 *
 * Silencioso em caso de falha: se a API Python estiver reiniciando, só
 * registra no console e tenta de novo no próximo ciclo.
 */
async function verificarPendencias() {
  if (!ADMIN_NUMERO || !sockAtual) return;

  let pendentes;
  try {
    pendentes = await listarPagamentosPendentes();
  } catch (erro) {
    console.warn("[Bot] Não consegui checar pagamentos pendentes:", erro.message);
    return;
  }

  for (const pendente of pendentes || []) {
    if (!pendente?.id || pendentesJaAvisados.has(pendente.id)) continue;

    const enviado = await notificarAdmin(
      "🚨 *Pagamento sem renovação*\n\n" +
        `*Pagamento:* ${pendente.id}\n` +
        `*Usuário:* ${pendente.usuario} (painel ${pendente.painel})\n` +
        `*Valor:* ${formatarValor(pendente.valor)}\n` +
        `*Pago em:* ${formatarDataHora(pendente.criado_em)}\n\n` +
        "O cliente pagou, mas o plano não foi renovado. Confira no painel e renove manualmente."
    );

    // Só marca como avisado se a mensagem realmente saiu — assim uma falha
    // momentânea de rede é tentada de novo no próximo ciclo.
    if (enviado) await registrarAvisoAdmin(pendente.id);
  }
}

function formatarResposta(resultado) {
  if (resultado.erro) {
    return "Não consegui consultar seu usuário agora. Tente novamente em alguns minutos.";
  }

  if (!resultado.existe) {
    return "Não encontrei esse usuário no painel. Confira se digitou certo e me manda de novo.";
  }

  if (!resultado.data_expiracao) {
    return "Encontrei seu usuário, mas não consegui ler a data de vencimento agora. Fale com o suporte.";
  }

  const dataFormatada = formatarData(resultado.data_expiracao);
  const dias = resultado.dias_restantes;

  if (dias === null || dias === undefined) {
    return `Seu plano vence em ${dataFormatada}.`;
  }

  if (dias < 0) {
    return (
      `Seu plano venceu em ${dataFormatada} (${Math.abs(dias)} dia(s) atrás). ` +
      "Para renovar, escolha a opção 2 do menu."
    );
  }

  if (dias === 0) {
    return `Seu plano vence *hoje* (${dataFormatada}).`;
  }

  return `Seu plano vence em ${dataFormatada} (faltam ${dias} dia(s)).`;
}

iniciarBot();