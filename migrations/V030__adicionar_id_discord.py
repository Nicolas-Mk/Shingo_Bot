"""
V011 — Campo discord em mal_usuarios.

Renomeie este arquivo para o próximo número da sua sequência de migrations.

Adiciona:
  - mal_usuarios.discord: ID numérico do Discord (snowflake) da pessoa dona
    da conta do MAL. Nullable de propósito, pois os registros existentes
    serão preenchidos manualmente.
  - índice em mal_usuarios.discord para facilitar o lookup
    "de quem é esta conta do MAL?" e o inverso.
"""
import sqlite3


def upgrade(conn: sqlite3.Connection):
    colunas = {row[1] for row in conn.execute("PRAGMA table_info(mal_usuarios)").fetchall()}
    if "discord" not in colunas:
        conn.execute("ALTER TABLE mal_usuarios ADD COLUMN discord INTEGER")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mal_usuarios_discord "
        "ON mal_usuarios (discord)"
    )

    conn.commit()