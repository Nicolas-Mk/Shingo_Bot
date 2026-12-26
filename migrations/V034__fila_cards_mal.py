"""
V034 — Fila de cards do MAL Tracker (mal_cards_pendentes).

Cada linha é uma atualização detectada que ainda não foi enviada a uma guild. Entra
na fila antes de o snapshot ser atualizado e sai só depois do envio confirmado, então
falha no envio ou queda do bot não perde o card.
"""
import sqlite3


def upgrade(conn: sqlite3.Connection):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mal_cards_pendentes (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id  INTEGER NOT NULL,
            username  TEXT    NOT NULL,
            item      TEXT    NOT NULL,   -- JSON da entrada (ver _montar_entrada)
            criado_em TEXT    NOT NULL
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mal_cards_pendentes_guild "
        "ON mal_cards_pendentes (guild_id)"
    )
    conn.commit()
