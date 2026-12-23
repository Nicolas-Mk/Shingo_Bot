"""
V015 — Raid por votação (pool de animes e de mangás).

Mudanças (as mesmas tabelas para anime e para mangá, com o prefixo anime_ / manga_):
  <tipo>_raid_pool        — NOVA. Uma pool por servidor por ciclo (mes = 'AAAA-MM').
                            fim_em = fim da votação; ultima_msg_* = mensagem diária da pool.
  <tipo>_raid_pool_itens  — NOVA. Títulos da pool (origem 'usuario' ou 'bot').
                            anime guarda `episodios`; mangá guarda `volumes`.
  <tipo>_raid_pool_votos  — NOVA. Uma linha por voto (o custo cobrado fica registrado).

As tabelas anime_raids / manga_raids e as de participantes não mudam.

Ajuste o número (V015) para o próximo livre da sua sequência.
"""
import sqlite3

# (prefixo, coluna de tamanho do título)
_TIPOS = (
    ("anime", "episodios"),
    ("manga", "volumes"),
)


def upgrade(conn: sqlite3.Connection):
    for p, medida in _TIPOS:
        # ── 1. Pool do ciclo ───────────────────────────────────
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {p}_raid_pool (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id       INTEGER NOT NULL,
                canal_id       INTEGER NOT NULL,
                mes            TEXT    NOT NULL,
                status         TEXT    NOT NULL DEFAULT 'aberta',
                criada_em      TEXT    NOT NULL,
                fim_em         TEXT    NOT NULL,
                ultima_msg_dia TEXT    DEFAULT NULL,
                ultima_msg_id  INTEGER DEFAULT NULL,
                UNIQUE (guild_id, mes)
            )
        """)

        # ── 2. Itens da pool ───────────────────────────────────
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {p}_raid_pool_itens (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                pool_id        INTEGER NOT NULL,
                mal_id         INTEGER NOT NULL,
                titulo         TEXT    NOT NULL,
                formato        TEXT    DEFAULT NULL,
                {medida:<14} INTEGER DEFAULT NULL,
                nota           INTEGER DEFAULT NULL,
                popularidade   INTEGER DEFAULT NULL,
                origem         TEXT    NOT NULL,
                adicionado_por INTEGER DEFAULT NULL,
                adicionado_em  TEXT    NOT NULL,
                UNIQUE (pool_id, mal_id),
                FOREIGN KEY (pool_id) REFERENCES {p}_raid_pool(id)
            )
        """)

        # ── 3. Votos ───────────────────────────────────────────
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {p}_raid_pool_votos (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                pool_id    INTEGER NOT NULL,
                item_id    INTEGER NOT NULL,
                discord_id INTEGER NOT NULL,
                custo      INTEGER NOT NULL DEFAULT 0,
                votado_em  TEXT    NOT NULL,
                FOREIGN KEY (pool_id) REFERENCES {p}_raid_pool(id),
                FOREIGN KEY (item_id) REFERENCES {p}_raid_pool_itens(id)
            )
        """)

        # ── 4. Índices ─────────────────────────────────────────
        # votos de um usuário na pool (custo do próximo voto) e contagem de votos por item
        conn.execute(f"""
            CREATE INDEX IF NOT EXISTS idx_{p}_raid_pool_votos_usuario
            ON {p}_raid_pool_votos (pool_id, discord_id)
        """)
        conn.execute(f"""
            CREATE INDEX IF NOT EXISTS idx_{p}_raid_pool_votos_item
            ON {p}_raid_pool_votos (item_id)
        """)
        conn.execute(f"""
            CREATE INDEX IF NOT EXISTS idx_{p}_raid_pool_itens_pool
            ON {p}_raid_pool_itens (pool_id)
        """)
        conn.execute(f"""
            CREATE INDEX IF NOT EXISTS idx_{p}_raid_pool_status
            ON {p}_raid_pool (status, fim_em)
        """)

    conn.commit()