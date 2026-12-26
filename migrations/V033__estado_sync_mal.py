"""
V033 — Estado de sincronização por usuário e tipo (mal_sync_estado).

Antes, "já sincronizado" significava apenas ter algum snapshot, então um sync
inicial interrompido no meio nunca era retomado.

  - existir uma linha (username, tipo) = sync inicial daquela lista terminou;
  - verificado_em: início da última verificação bem-sucedida (ISO, UTC). NULL =
    ainda não verificado depois desta migration.

Listas que já têm snapshots entram como concluídas, para não ressincronizar
todo mundo. Um sync parcial antigo não tem como ser distinguido de um completo.
"""
import sqlite3


def upgrade(conn: sqlite3.Connection):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mal_sync_estado (
            username      TEXT NOT NULL,
            tipo          TEXT NOT NULL,   -- 'anime' ou 'manga'
            verificado_em TEXT,
            PRIMARY KEY (username, tipo)
        )
    """)
    conn.execute("""
        INSERT OR IGNORE INTO mal_sync_estado (username, tipo)
        SELECT DISTINCT s.username, s.tipo
        FROM mal_snapshots s
        WHERE s.username IN (SELECT username FROM mal_usuarios)
    """)
    conn.commit()
