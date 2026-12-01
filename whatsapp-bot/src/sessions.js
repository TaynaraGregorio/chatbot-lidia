/**
 * Sessões de conversa do bot, em memória, uma por cliente (remoteJid).
 *
 * Cada sessão guarda em que ponto do fluxo o cliente está (`estado`) e os
 * dados soltos do fluxo (usuario, tentativas, fluxo, pagamentoId...).
 * Reiniciar o bot zera todas as sessões.
 * rodar cd C:\ChatBot\whatsapp-bot
    npm start
 */

const sessoes = new Map();

const SESSAO_INICIAL = { estado: "inicial" };

/**
 * Devolve a sessão do cliente. Se ainda não existe, devolve uma nova
 * (estado "inicial") sem guardá-la — ela só passa a existir quando
 * setSession for chamado.
 */
export function getSession(remoteJid) {
  return sessoes.get(remoteJid) || { ...SESSAO_INICIAL };
}

/**
 * Atualiza a sessão misturando `dados` com o que já existia
 * (campos não citados são mantidos). Devolve a sessão atualizada.
 */
export function setSession(remoteJid, dados) {
  const atual = getSession(remoteJid);
  const nova = { ...atual, ...dados };
  sessoes.set(remoteJid, nova);
  return nova;
}

/** Apaga a sessão: a próxima mensagem do cliente começa do zero. */
export function resetSession(remoteJid) {
  sessoes.delete(remoteJid);
}