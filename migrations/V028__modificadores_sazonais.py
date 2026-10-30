"""
V014 — Modificadores de sorteio (década sazonal definida pela staff).

Renomeie este arquivo para o próximo número da sua sequência de migrations.

Cria:
  - modificadores_sazonais: uma linha por servidor com a década em destaque
    (chave de DECADAS em cogs/utils/modificadores.py: '60', '70', ..., '2020').
    Sem linha = sem década sazonal. O gênero da semana não é guardado no banco.
"""
import sqlite3


def upgrade(conn: sqlite3.Connection):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS modificadores_sazonais (
            guild_id      INTEGER PRIMARY KEY,
            decada        TEXT    NOT NULL,
            atualizado_em TEXT
        )
    """)
    conn.commit()