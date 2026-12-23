"""
V012 — Adiciona coluna `fonte` na tabela mal_usuarios.

A coluna indica onde a lista do usuário está hospedada: 'mal' (MyAnimeList)
ou 'anilist' (AniList). O MalTrackerCog usa esse valor em _buscar_lista para
decidir qual API consultar. Todos os usuários já cadastrados viram 'mal'
automaticamente via DEFAULT.

SQLite não suporta ADD COLUMN NOT NULL sem default, então usamos DEFAULT 'mal'.
"""
import sqlite3


def upgrade(conn: sqlite3.Connection):
    cur = conn.execute("PRAGMA table_info(mal_usuarios)")
    colunas = {row[1] for row in cur.fetchall()}

    if "fonte" in colunas:
        print("[Migrations] Coluna fonte já existe em mal_usuarios, nada a fazer.")
        return

    conn.execute("""
        ALTER TABLE mal_usuarios
        ADD COLUMN fonte TEXT NOT NULL DEFAULT 'mal'
    """)
    conn.commit()
    print("[Migrations] Coluna fonte adicionada a mal_usuarios.")