"""
V037 — Tempo de call em andamento (call_sessoes), para não se perder quando o bot reinicia.

A linha existe enquanto a pessoa está em call e sai na mesma transação que credita o XP.
"""
import sqlite3


def upgrade(conn: sqlite3.Connection):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS call_sessoes (
            usuario_id    INTEGER NOT NULL,
            guild_id      INTEGER NOT NULL,
            nome          TEXT    NOT NULL,
            discriminator TEXT    NOT NULL,
            segundos      REAL    NOT NULL,   -- tempo desmutado já contado
            PRIMARY KEY (usuario_id, guild_id)
        )
    """)
    conn.commit()
