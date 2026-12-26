"""
V036 — Nova conta de XP: cria xp_total e reposiciona os jogadores.

- Abaixo do nível 10: mesmo nível; o XP atual é limitado ao novo custo, para ninguém subir de graça.
- Do 10 em diante: volta ao começo da dezena (25 vira 20), sem XP dentro do nível.
- Recuperar níveis paga flingers de novo, de propósito: o prêmio antigo era bem menor.

A conta está copiada aqui de propósito: a migration não pode mudar se utils/niveis.py mudar.
Sem commit: o runner confirma tudo junto com o registro, então nunca roda pela metade nem duas vezes.
"""
import sqlite3


def _custo(nivel: int) -> int:
    if nivel < 20:
        return 15 + 4 * nivel
    if nivel < 50:
        return 95 + 37 * (nivel - 20)
    if nivel < 70:
        return 1200 + 300 * (nivel - 50)
    return 7200 + 500 * (nivel - 70)


def upgrade(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("ALTER TABLE usuarios ADD COLUMN xp_total INTEGER NOT NULL DEFAULT 0")
    for uid, guild_id, xp, antigo in conn.execute(
        "SELECT id, guild_id, COALESCE(xp, 0), COALESCE(nivel, 1) FROM usuarios"
    ).fetchall():
        if antigo < 10:
            nivel, xp = antigo, min(xp, _custo(antigo) - 1)
        else:
            nivel, xp = antigo // 10 * 10, 0
        conn.execute(
            "UPDATE usuarios SET nivel = ?, xp = ?, xp_total = ? "
            "WHERE id = ? AND guild_id = ?",
            (nivel, xp, sum(map(_custo, range(1, nivel))) + xp, uid, guild_id),
        )
