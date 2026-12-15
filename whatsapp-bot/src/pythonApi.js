import "./env.js";
import axios from "axios";

const PYTHON_API_URL = process.env.PYTHON_API_URL || "http://127.0.0.1:5000";

/**
 * Consulta um usuário no painel UniTV via API Python.
 *
 * Timeout de 90s porque a consulta de verdade envolve o Selenium
 * navegando no painel real e, se a sessão tiver caído, pode incluir um
 * login completo com captcha (até 4 tentativas). Além disso, consultas
 * simultâneas de clientes diferentes esperam na fila do lock da API.
 */
export async function consultarUsuario(painel = "unitv", usuario) {
  const resposta = await axios.post(
    `${PYTHON_API_URL}/consulta`,
    { painel, usuario },
    { timeout: 90_000 }
  );
  return resposta.data;
}

/**
 * Preços de tabela de cada período, pra mostrar no menu.
 * Retorna [{ meses, valor }, ...]. Só informativo: o valor cobrado é
 * sempre decidido pela API no momento de gerar o PIX.
 */
export async function listarPlanos() {
  const resposta = await axios.get(`${PYTHON_API_URL}/planos`, { timeout: 10_000 });
  return resposta.data.planos;
}

/**
 * Gera o PIX da renovação por `meses` (1, 3 ou 6). O valor NÃO é enviado:
 * quem decide o preço é a API Python (config), pra um cliente nunca
 * conseguir alterar o valor. Antes de gerar, a API confere os pontos do
 * painel; sem pontos ela responde 409 com { motivo: "sem_pontos" }
 * (o axios lança erro, e os dados ficam em erro.response.data).
 *
 * Retorna { pagamento_id, valor, meses, dias, qr_code, qr_code_base64, expira_em }.
 */
export async function criarPagamento(painel = "unitv", usuario, contato, meses) {
  const resposta = await axios.post(
    `${PYTHON_API_URL}/pagamento/criar`,
    { painel, usuario, contato, meses },
    { timeout: 30_000 }
  );
  return resposta.data;
}

/**
 * Estado do pagamento no Mercado Pago.
 * Retorna { status, aprovado, encerrado, renovado }.
 */
export async function consultarPagamento(pagamentoId) {
  const resposta = await axios.get(
    `${PYTHON_API_URL}/pagamento/${encodeURIComponent(pagamentoId)}`,
    { timeout: 30_000 }
  );
  return resposta.data;
}

/**
 * Fim do prazo do PIX: a API confere uma última vez. Se foi pago no último
 * instante, retorna { aprovado: true }; senão desativa o link, libera os
 * pontos reservados e retorna { aprovado: false, expirado: true }.
 */
export async function expirarPagamento(pagamentoId) {
  const resposta = await axios.post(
    `${PYTHON_API_URL}/pagamento/${encodeURIComponent(pagamentoId)}/expirar`,
    {},
    { timeout: 30_000 }
  );
  return resposta.data;
}

/**
 * Pede pra API Python renovar o plano de um pagamento aprovado.
 * Retorna { renovado: true, data_expiracao } (ou ja_renovado: true se o
 * pagamento já tinha sido renovado antes).
 *
 * Timeout alto porque o painel tem um lock: se dois clientes pagarem quase
 * juntos, a segunda renovação espera a primeira terminar (Selenium). Um
 * timeout curto aqui faria o bot avisar "falhou" enquanto a API ainda estaria
 * renovando de verdade.
 * É seguro chamar mais de uma vez: a API só renova uma vez por pagamento.
 */
export async function renovarPlano(pagamentoId) {
  const resposta = await axios.post(
    `${PYTHON_API_URL}/renovar`,
    { pagamento_id: pagamentoId },
    { timeout: 300_000 }
  );
  return resposta.data;
}

/**
 * Pagamentos aprovados que ainda não foram renovados no painel.
 * Usado pelo alerta periódico ao admin (ver verificarPendencias em index.js).
 *
 * Retorna [{ id, painel, usuario, valor, dias, contato, status,
 *            criado_em, atualizado_em, renovado, renovado_em }, ...].
 * Timeout curto: é uma leitura do SQLite, não envolve Selenium.
 */
export async function listarPagamentosPendentes() {
  const resposta = await axios.get(`${PYTHON_API_URL}/pagamentos/pendentes`, {
    timeout: 15_000,
  });
  return resposta.data.pendentes;
}

/**
 * Marca que o admin já foi avisado sobre um pagamento.
 * Faz o pagamento sair da lista de pendentes de vez (sobrevive a restart),
 * sem apagar o registro de que o cliente pagou. Idempotente.
 */
export async function marcarPagamentoAlertado(pagamentoId) {
  await axios.post(
    `${PYTHON_API_URL}/pagamentos/${encodeURIComponent(pagamentoId)}/alerta`,
    {},
    { timeout: 15_000 }
  );
}