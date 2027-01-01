"""
V041 — Background do perfil (item da loja).

Uma linha = a pessoa comprou o item naquele servidor. `imagem` (JPEG) fica NULL até ela
enviar a primeira. O item é criado na loja de cada servidor pelo cogs/loja.py, ao ligar.
"""
import sqlite3


def upgrade(conn: sqlite3.Connection):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS perfil_backgrounds (
            discord_id  INTEGER NOT NULL,
            guild_id    INTEGER NOT NULL,
            comprado_em TEXT    NOT NULL,
            imagem      BLOB,
            PRIMARY KEY (discord_id, guild_id)
        )
    """)
    conn.commit()
