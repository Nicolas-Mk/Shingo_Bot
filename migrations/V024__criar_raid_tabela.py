"""
V011 — Raid mensal (evento aberto a todo o servidor, sem ocupar vaga de quest).

Renomeie este arquivo para o próximo número da sua sequência de migrations.

Cria:
  - anime_raids: a raid publicada em cada mês por servidor
    (status: aberta -> encerrada). A coluna expira_em marca o fim das INSCRIÇÕES
    (primeiros dias do mês), não o prazo para concluir o anime.
  - anime_raid_participantes: quem entrou em cada raid, com prazo individual para
    concluir (status: aceita -> completa | vencida). UNIQUE (raid_id, discord_id)
    impede inscrição duplicada.

Tabelas próprias: a raid não aparece em anime_quests, então não conta no limite de
MAX_QUESTS_ATIVAS nem no cooldown de 12h.
"""
import sqlite3


def upgrade(conn: sqlite3.Connection):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS anime_raids (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id    INTEGER NOT NULL,
            canal_id    INTEGER NOT NULL,
            message_id  INTEGER NOT NULL,
            mes         TEXT    NOT NULL,
            mal_id      INTEGER NOT NULL,
            titulo      TEXT    NOT NULL,
            formato     TEXT,
            minutos     INTEGER,
            recompensa  INTEGER,
            prazo_dias  INTEGER,
            status      TEXT    NOT NULL DEFAULT 'aberta',
            criada_em   TEXT    NOT NULL,
            expira_em   TEXT    NOT NULL
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_anime_raids_guild_mes "
        "ON anime_raids (guild_id, mes)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_anime_raids_message "
        "ON anime_raids (message_id)"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS anime_raid_participantes (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            raid_id      INTEGER NOT NULL REFERENCES anime_raids (id),
            discord_id   INTEGER NOT NULL,
            guild_id     INTEGER NOT NULL,
            mal_username TEXT    NOT NULL,
            status       TEXT    NOT NULL DEFAULT 'aceita',
            entrou_em    TEXT    NOT NULL,
            expira_em    TEXT    NOT NULL,
            concluida_em TEXT,
            UNIQUE (raid_id, discord_id)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_anime_raid_part_status "
        "ON anime_raid_participantes (status)"
    )

    conn.commit()