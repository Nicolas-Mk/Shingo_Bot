"""
V012 — Módulo de mangá (quest pessoal, pedido da guilda e raid mensal).

Renomeie este arquivo para o próximo número da sua sequência de migrations.

Cria (espelhando as de anime, com `volumes` no lugar de `minutos`):
  - manga_quests: ofertas/quests de mangá
    (status: oferecida -> aceita -> completa | vencida | abandonada
                       -> recusada | expirada). `origem` é 'pessoal' (/manga_aleatorio)
    ou 'guilda' (pedido da guilda); só as 'pessoal' contam no cooldown de 12h.
    `cooldown_pago` = 1 quando o usuário compra o pulo da espera.
  - manga_quest_recusas: contador por servidor de quests recusadas desde a última aceita.
  - manga_pedidos_guilda: pedidos publicados no canal (status: aberto -> aceito | expirado).
  - manga_pedido_agenda: quando sai o próximo pedido de cada servidor.
  - manga_raids: a raid publicada em cada mês por servidor (status: aberta -> encerrada).
    A coluna expira_em marca o fim das INSCRIÇÕES, não o prazo para concluir.
  - manga_raid_participantes: quem entrou em cada raid, com prazo individual
    (status: aceita -> completa | vencida). UNIQUE (raid_id, discord_id) impede
    inscrição duplicada.

Tabelas próprias: o limite de quests ativas e o cooldown de mangá são independentes
dos de anime (os flingers continuam compartilhados, em `usuarios`).
"""
import sqlite3


def upgrade(conn: sqlite3.Connection):
    # ---- quests ----
    conn.execute("""
        CREATE TABLE IF NOT EXISTS manga_quests (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            discord_id    INTEGER NOT NULL,
            guild_id      INTEGER NOT NULL,
            mal_username  TEXT    NOT NULL,
            mal_id        INTEGER NOT NULL,
            titulo        TEXT    NOT NULL,
            formato       TEXT,
            volumes       INTEGER,
            recompensa    INTEGER,
            prazo_dias    INTEGER,
            status        TEXT    NOT NULL DEFAULT 'oferecida',
            criada_em     TEXT    NOT NULL,
            aceita_em     TEXT,
            expira_em     TEXT,
            concluida_em  TEXT,
            cooldown_pago INTEGER NOT NULL DEFAULT 0,
            origem        TEXT    NOT NULL DEFAULT 'pessoal'
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_manga_quests_user "
        "ON manga_quests (discord_id, guild_id, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_manga_quests_status "
        "ON manga_quests (status)"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS manga_quest_recusas (
            guild_id      INTEGER PRIMARY KEY,
            recusas       INTEGER NOT NULL DEFAULT 0,
            atualizado_em TEXT
        )
    """)

    # ---- pedido da guilda ----
    conn.execute("""
        CREATE TABLE IF NOT EXISTS manga_pedidos_guilda (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id    INTEGER NOT NULL,
            canal_id    INTEGER NOT NULL,
            message_id  INTEGER NOT NULL,
            mal_id      INTEGER NOT NULL,
            titulo      TEXT    NOT NULL,
            formato     TEXT,
            volumes     INTEGER,
            recompensa  INTEGER,
            prazo_dias  INTEGER,
            status      TEXT    NOT NULL DEFAULT 'aberto',
            criado_em   TEXT    NOT NULL,
            aceito_por  INTEGER,
            aceito_em   TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_manga_pedidos_guild "
        "ON manga_pedidos_guilda (guild_id, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_manga_pedidos_message "
        "ON manga_pedidos_guilda (message_id)"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS manga_pedido_agenda (
            guild_id    INTEGER PRIMARY KEY,
            proximo_em  TEXT    NOT NULL
        )
    """)

    # ---- raid mensal ----
    conn.execute("""
        CREATE TABLE IF NOT EXISTS manga_raids (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id    INTEGER NOT NULL,
            canal_id    INTEGER NOT NULL,
            message_id  INTEGER NOT NULL,
            mes         TEXT    NOT NULL,
            mal_id      INTEGER NOT NULL,
            titulo      TEXT    NOT NULL,
            formato     TEXT,
            volumes     INTEGER,
            recompensa  INTEGER,
            prazo_dias  INTEGER,
            status      TEXT    NOT NULL DEFAULT 'aberta',
            criada_em   TEXT    NOT NULL,
            expira_em   TEXT    NOT NULL
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_manga_raids_guild_mes "
        "ON manga_raids (guild_id, mes)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_manga_raids_message "
        "ON manga_raids (message_id)"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS manga_raid_participantes (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            raid_id      INTEGER NOT NULL REFERENCES manga_raids (id),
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
        "CREATE INDEX IF NOT EXISTS idx_manga_raid_part_status "
        "ON manga_raid_participantes (status)"
    )

    conn.commit()