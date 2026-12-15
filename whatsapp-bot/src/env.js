/**
 * Carrega o .env da RAIZ do projeto — o mesmo arquivo que a API Python usa.
 *
 * Por que isso existe: o Node não lê .env sozinho. Sem este módulo, o bot só
 * enxerga variáveis exportadas no terminal, e valores como ADMIN_NUMERO e
 * PYTHON_API_URL ficariam vazios mesmo estando escritos no .env.
 *
 * Importe este módulo ANTES de qualquer outro que leia process.env: em ESM os
 * imports são executados na ordem em que aparecem.
 *
 * No Docker o .env não vai para a imagem (as variáveis vêm do env_file do
 * docker-compose). Nesse caso o arquivo simplesmente não existe e o dotenv
 * segue em silêncio.
 */
import path from "node:path";
import { fileURLToPath } from "node:url";
import dotenv from "dotenv";

const pastaAtual = path.dirname(fileURLToPath(import.meta.url));
const raizProjeto = path.resolve(pastaAtual, "..", "..");

export const caminhoEnv = path.join(raizProjeto, ".env");

const resultado = dotenv.config({ path: caminhoEnv, quiet: true });

/** true quando o .env da raiz foi encontrado e lido. */
export const envCarregado = Boolean(resultado.parsed);
