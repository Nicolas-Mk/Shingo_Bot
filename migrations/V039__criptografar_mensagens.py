"""
V039 — Mensagens sem autor nem canal, e com o texto criptografado (utils/cripto.py).

O Markov só usa o texto. No fim, compacta o arquivo: o SQLite não apaga o conteúdo das páginas
livres, e nelas ainda haveria texto aberto, inclusive o de mensagens que já foram apagadas.
"""
import sqlite3

from utils.cripto import conferir_chave, criptografar


def _colunas(conn: sqlite3.Connection) -> set[str]:
    return {r[1] for r in conn.execute("PRAGMA table_info(mensagens)")}


def _converter(conn: sqlite3.Connection) -> None:
    linhas = conn.execute("SELECT id, guild_id, mensagem, data_envio FROM mensagens ORDER BY id").fetchall()
    if linhas:
        conferir_chave()   # antes de mudar qualquer coisa
    conn.execute("""
        CREATE TABLE mensagens_nova (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id   INTEGER,
            mensagem   TEXT    NOT NULL,   -- criptografada
            data_envio TEXT
        )
    """)
    conn.executemany(
        "INSERT INTO mensagens_nova (id, guild_id, mensagem, data_envio) VALUES (?, ?, ?, ?)",
        ((i, guild, criptografar(texto), data) for i, guild, texto, data in linhas),
    )
    conn.execute("DROP TABLE mensagens")
    conn.execute("ALTER TABLE mensagens_nova RENAME TO mensagens")
    conn.execute("CREATE INDEX idx_mensagens_guild ON mensagens (guild_id)")


def upgrade(conn: sqlite3.Connection):
    # Se a compactação falhar, a migration roda de novo: a conversão não pode se repetir.
    if "usuario_id" in _colunas(conn):
        conn.execute("BEGIN IMMEDIATE")
        try:
            _converter(conn)
        except BaseException:
            conn.rollback()
            raise
        conn.commit()
    conn.execute("VACUUM")
    # O -wal também guarda páginas antigas; esvazia para o texto aberto não sobrar nele.
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
