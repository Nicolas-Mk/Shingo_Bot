"""
V00X — Junta o sync de estúdios em mal_anime_info e cria ano/gêneros (anime e mangá).

Renomeie para o próximo número da sua sequência de migrations.

  - mal_anime_info:     1 linha por anime (ano + controle dos syncs)
  - mal_manga_info:     1 linha por mangá
  - mal_generos:        gêneros do AniList
  - mal_anime_generos / mal_manga_generos: relações N:N

mal_anime_estudios (anime <-> estúdio) continua como está.

Idempotente.
"""
import sqlite3


def upgrade(conn: sqlite3.Connection):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mal_anime_info (
            anime_id         TEXT PRIMARY KEY,
            ano              INTEGER,
            estudios_sync_em TEXT,   -- NULL = estúdios ainda não consultados
            anilist_sync_em  TEXT    -- NULL = ano/gêneros ainda não consultados
        )
    """)

    # migra os dados da tabela antiga (aceita os dois nomes) e a remove
    for antiga in ("mal_anime_estudios_sync", "mal_anime_sync"):
        colunas = {r[1] for r in conn.execute(f"PRAGMA table_info({antiga})")}
        if {"anime_id", "sync_em"} <= colunas:
            conn.execute(f"""
                INSERT OR IGNORE INTO mal_anime_info (anime_id, estudios_sync_em)
                SELECT anime_id, sync_em FROM {antiga}
            """)
            conn.execute(f"DROP TABLE {antiga}")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS mal_manga_info (
            manga_id        TEXT PRIMARY KEY,
            ano             INTEGER,
            anilist_sync_em TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mal_generos (
            id   INTEGER PRIMARY KEY,
            nome TEXT NOT NULL UNIQUE
        )
    """)
    for tipo in ("anime", "manga"):
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS mal_{tipo}_generos (
                {tipo}_id TEXT    NOT NULL,
                genero_id INTEGER NOT NULL REFERENCES mal_generos(id),
                PRIMARY KEY ({tipo}_id, genero_id)
            )
        """)
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{tipo}_generos_genero "
            f"ON mal_{tipo}_generos (genero_id)"
        )
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{tipo}_info_ano ON mal_{tipo}_info (ano)"
        )
    conn.commit()