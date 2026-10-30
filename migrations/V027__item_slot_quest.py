"""
V013 — Item "Slot extra de quest" na loja (anime + mangá).

Renomeie este arquivo para o próximo número da sua sequência de migrations.

Cria / altera:
  - loja_itens.especial: marca itens "de sistema" (hoje só 'slot_quest'). Itens normais ficam NULL.
    O índice único (guild_id, especial) garante no máximo 1 item desse tipo por servidor.
  - quest_slots_extras: quem já comprou o slot extra (1 linha por usuário/servidor).
    A PRIMARY KEY (discord_id, guild_id) é o que impede a compra repetida: o slot vale
    para anime E mangá, e só pode ser comprado uma vez por usuário.
  - Semeia o item em todos os servidores que já aparecem em `usuarios`. Servidores novos
    (ou que não estejam em `usuarios`) são cobertos pela cog da loja (on_ready / on_guild_join).
"""
import sqlite3

ESPECIAL_SLOT = "slot_quest"
NOME = "Slot extra de quest"
DESCRICAO = (
    "Libera +1 slot de quest ativa, tanto para anime quanto para mangá "
    "(quests pessoais e pedidos da guilda). Compra única por usuário; "
    "o efeito é automático, não precisa usar."
)
PRECO = 10000
ICONE = "🎟️"


def upgrade(conn: sqlite3.Connection):
    colunas = {row[1] for row in conn.execute("PRAGMA table_info(loja_itens)").fetchall()}
    if "especial" not in colunas:
        conn.execute("ALTER TABLE loja_itens ADD COLUMN especial TEXT")

    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_loja_itens_especial "
        "ON loja_itens (guild_id, especial) WHERE especial IS NOT NULL"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS quest_slots_extras (
            discord_id   INTEGER NOT NULL,
            guild_id     INTEGER NOT NULL,
            comprado_em  TEXT    NOT NULL,
            PRIMARY KEY (discord_id, guild_id)
        )
    """)

    # Item em todos os servidores já conhecidos (INSERT OR IGNORE respeita o índice único).
    guilds = [r[0] for r in conn.execute("SELECT DISTINCT guild_id FROM usuarios").fetchall()]
    for gid in guilds:
        conn.execute(
            "INSERT OR IGNORE INTO loja_itens "
            "(guild_id, categoria_id, nome, descricao, preco, estoque, icone, ativo, especial) "
            "VALUES (?, NULL, ?, ?, ?, -1, ?, 1, ?)",
            (gid, NOME, DESCRICAO, PRECO, ICONE, ESPECIAL_SLOT),
        )

    conn.commit()