"""
Registro local dos pagamentos (SQLite, biblioteca padrão do Python).
"""
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

_SQL_CRIAR = """
CREATE TABLE IF NOT EXISTS pagamentos (
    id            TEXT PRIMARY KEY,
    painel        TEXT NOT NULL,
    usuario       TEXT NOT NULL,
    referencia    TEXT NOT NULL,
    valor         REAL NOT NULL,
    dias          INTEGER NOT NULL,
    contato       TEXT,
    status        TEXT NOT NULL,
    renovado      INTEGER NOT NULL DEFAULT 0,
    criado_em     TEXT NOT NULL,
    atualizado_em TEXT NOT NULL,
    renovado_em   TEXT,
    alertado_em   TEXT
)
"""

# Marca que o admin já foi avisado sobre um pagamento sem renovação.
# Fica fora do status de propósito: /renovar reescreve o status com o que o
# PicPay devolve, então o aviso precisa de um campo próprio.
_COLUNA_ALERTADO = "alertado_em"
_colunas_ok = False


def _garantir_colunas(con) -> None:
    """Migração leve: adiciona a coluna em bancos criados antes dela existir."""
    global _colunas_ok
    if _colunas_ok:
        return
    existentes = {linha[1] for linha in con.execute("PRAGMA table_info(pagamentos)")}
    if _COLUNA_ALERTADO not in existentes:
        con.execute(f"ALTER TABLE pagamentos ADD COLUMN {_COLUNA_ALERTADO} TEXT")
    _colunas_ok = True


def _caminho_db() -> Path:
    personalizado = os.environ.get("PAGAMENTOS_DB")
    if personalizado:
        return Path(personalizado)
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.local/share")
    return Path(base) / "PainelBot" / "pagamentos.db"


@contextmanager
def _conexao():
    caminho = _caminho_db()
    caminho.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(caminho, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        con.execute(_SQL_CRIAR)
        _garantir_colunas(con)
        yield con
        con.commit()
    finally:
        con.close()


def _agora() -> str:
    return datetime.now().isoformat(timespec="seconds")


def registrar(pagamento_id: str, painel: str, usuario: str, referencia: str,
              valor: float, dias: int, contato: str | None = None,
              status: str = "pending") -> None:
    agora = _agora()
    with _conexao() as con:
        con.execute(
            "INSERT INTO pagamentos (id, painel, usuario, referencia, valor, dias, "
            "contato, status, criado_em, atualizado_em) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (str(pagamento_id), painel, usuario, referencia, float(valor), int(dias),
             contato, status, agora, agora),
        )


def obter(pagamento_id: str) -> dict | None:
    with _conexao() as con:
        linha = con.execute("SELECT * FROM pagamentos WHERE id = ?", (str(pagamento_id),)).fetchone()
    return dict(linha) if linha else None


def atualizar_status(pagamento_id: str, status: str) -> None:
    with _conexao() as con:
        con.execute(
            "UPDATE pagamentos SET status = ?, atualizado_em = ? WHERE id = ?",
            (status, _agora(), str(pagamento_id)),
        )


def marcar_renovado(pagamento_id: str) -> None:
    agora = _agora()
    with _conexao() as con:
        con.execute(
            "UPDATE pagamentos SET renovado = 1, renovado_em = ?, atualizado_em = ? WHERE id = ?",
            (agora, agora, str(pagamento_id)),
        )


def listar_pagos_sem_renovacao() -> list[dict]:
    """Clientes que pagaram (approved) e ainda não tiveram o plano renovado.

    Não inclui os que o admin já foi avisado (alertado_em preenchido): o aviso
    sai uma vez só e o pagamento sai da fila, sem apagar o registro.
    """
    with _conexao() as con:
        linhas = con.execute(
            "SELECT * FROM pagamentos WHERE status = 'approved' AND renovado = 0 "
            "AND alertado_em IS NULL ORDER BY criado_em"
        ).fetchall()
    return [dict(l) for l in linhas]


def marcar_alertado(pagamento_id: str) -> None:
    """Registra que o admin já foi avisado. Idempotente: só grava a 1ª vez."""
    agora = _agora()
    with _conexao() as con:
        con.execute(
            "UPDATE pagamentos SET alertado_em = ?, atualizado_em = ? "
            "WHERE id = ? AND alertado_em IS NULL",
            (agora, agora, str(pagamento_id)),
        )