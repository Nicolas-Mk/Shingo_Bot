"""
V006 — Loja em árvore (categorias e subcategorias infinitas).

Mudanças:
  loja_categorias — NOVA. Categorias com parent_id (NULL = raiz da loja).
  loja_itens      — ganha a coluna categoria_id (NULL = raiz da loja).
                    O UNIQUE(guild_id, nome) é removido, pois agora o mesmo
                    nome pode existir em categorias diferentes
                    (ex.: "Filme de anime" dentro do Jaré e dentro do Sky).
                    No lugar, um índice único parcial garante nomes únicos
                    apenas dentro da mesma categoria e apenas entre itens ativos.

Itens já existentes continuam funcionando: ficam na raiz da loja.
"""
import sqlite3


def upgrade(conn: sqlite3.Connection):
    # PRAGMA foreign_keys só tem efeito fora de transação
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")

    # ── 1. Categorias ──────────────────────────────────────────
    conn.execute("""
        CREATE TABLE IF NOT EXISTS loja_categorias (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id  INTEGER NOT NULL,
            parent_id INTEGER DEFAULT NULL,
            nome      TEXT    NOT NULL,
            descricao TEXT    DEFAULT NULL,
            icone     TEXT    DEFAULT NULL,
            ativo     INTEGER NOT NULL DEFAULT 1,
            FOREIGN KEY (parent_id) REFERENCES loja_categorias(id)
        )
    """)
    # UNIQUE normal não funciona com parent_id NULL (NULLs são sempre "diferentes"),
    # por isso o COALESCE. Só vale para categorias ativas (remoção é soft delete).
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS ux_loja_categorias_nome
        ON loja_categorias (guild_id, COALESCE(parent_id, 0), LOWER(nome))
        WHERE ativo = 1
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_loja_categorias_parent
        ON loja_categorias (guild_id, parent_id)
    """)

    # ── 2. Recria loja_itens com categoria_id e sem UNIQUE(guild_id, nome) ──
    colunas = [r[1] for r in conn.execute("PRAGMA table_info(loja_itens)").fetchall()]
    if "categoria_id" not in colunas:
        conn.execute("DROP TABLE IF EXISTS loja_itens_new")
        conn.execute("""
            CREATE TABLE loja_itens_new (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id     INTEGER NOT NULL,
                categoria_id INTEGER DEFAULT NULL,
                nome         TEXT    NOT NULL,
                descricao    TEXT    NOT NULL,
                preco        INTEGER NOT NULL,
                estoque      INTEGER NOT NULL DEFAULT -1,
                ativo        INTEGER NOT NULL DEFAULT 1,
                icone        TEXT    DEFAULT NULL,
                FOREIGN KEY (categoria_id) REFERENCES loja_categorias(id)
            )
        """)
        conn.execute("""
            INSERT INTO loja_itens_new (id, guild_id, nome, descricao, preco, estoque, ativo, icone)
            SELECT id, guild_id, nome, descricao, preco, estoque, ativo, icone
            FROM loja_itens
        """)
        conn.execute("DROP TABLE loja_itens")
        conn.execute("ALTER TABLE loja_itens_new RENAME TO loja_itens")

    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS ux_loja_itens_nome
        ON loja_itens (guild_id, COALESCE(categoria_id, 0), LOWER(nome))
        WHERE ativo = 1
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_loja_itens_categoria
        ON loja_itens (guild_id, categoria_id)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_loja_compras_item
        ON loja_compras (item_id)
    """)

    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")