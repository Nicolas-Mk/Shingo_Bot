"""
V042 — Badges do perfil e prêmios do relatório mensal.

  - perfil_badges:      uma linha por badge recebida. `tipo` é uma chave de BADGES
                        (cogs/utils/badges_utils.py) e `referencia`, a ocasião ("YYYY-MM" nas
                        mensais): a mesma badge pode ser ganha de novo em outra ocasião.
  - mal_mensal_premios: meses já premiados em cada servidor, para nunca pagar duas vezes.
"""
import sqlite3


def upgrade(conn: sqlite3.Connection):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS perfil_badges (
            discord_id  INTEGER NOT NULL,
            guild_id    INTEGER NOT NULL,
            tipo        TEXT    NOT NULL,
            referencia  TEXT    NOT NULL,
            recebida_em TEXT    NOT NULL,
            PRIMARY KEY (discord_id, guild_id, tipo, referencia)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mal_mensal_premios (
            guild_id INTEGER NOT NULL,
            mes      TEXT    NOT NULL,   -- "YYYY-MM"
            pago_em  TEXT    NOT NULL,
            PRIMARY KEY (guild_id, mes)
        )
    """)
    conn.commit()
