"""
V035 — Cache de títulos (mal_titulos), usado pelos rankings do servidor.

fonte: 'mal' = título definitivo; 'anilist' = provisório, trocado pelo do MAL em segundo plano.
"""
import sqlite3


def upgrade(conn: sqlite3.Connection):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mal_titulos (
            tipo    TEXT NOT NULL,   -- 'anime' ou 'manga'
            item_id TEXT NOT NULL,
            titulo  TEXT NOT NULL,
            fonte   TEXT NOT NULL,
            PRIMARY KEY (tipo, item_id)
        )
    """)
    conn.commit()
