"""
Regra única de XP e nível, usada por mensagem e por call.

`usuarios` guarda `nivel`, `xp` (o que sobrou dentro do nível) e `xp_total` (tudo que já ganhou,
só aumenta).

Ritmo pensado para (XP/mês medido nas mensagens de 2026): nível 20 em 1 a 2 meses para quem
participa; 50 em uns 6 meses para os mais ativos; 70 em mais de 2 anos.
"""
import sqlite3
from datetime import datetime


def xp_necessario(nivel: int) -> int:
    """XP para passar de `nivel` ao seguinte."""
    if nivel < 20:
        return 15 + 4 * nivel
    if nivel < 50:
        return 95 + 37 * (nivel - 20)
    if nivel < 70:
        return 1200 + 300 * (nivel - 50)
    return 7200 + 500 * (nivel - 70)


def recompensa(nivel: int) -> int:
    """Flingers por alcançar `nivel`: 0,4 × nível², em dezenas (160 no 20, 1000 no 50)."""
    return max(10, nivel * nivel * 2 // 50 * 10)


def somar_xp(conn: sqlite3.Connection, usuario_id: int, guild_id: int, nome: str,
             discriminator: str, ganho: int) -> list[int]:
    """
    Soma o XP, sobe os níveis e paga por cada um. Retorna os níveis alcançados agora.
    Quem não tem registro no servidor é registrado. Quem chama abre a transação e confirma.
    """
    conn.execute(
        "INSERT OR IGNORE INTO usuarios (id, guild_id, nome, discriminator, data_registro) "
        "VALUES (?, ?, ?, ?, ?)",
        (usuario_id, guild_id, nome, discriminator, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    xp, nivel = conn.execute(
        "SELECT xp, nivel FROM usuarios WHERE id = ? AND guild_id = ?",
        (usuario_id, guild_id),
    ).fetchone()

    xp += ganho
    alcancados = []
    while xp >= xp_necessario(nivel):
        xp -= xp_necessario(nivel)
        nivel += 1
        alcancados.append(nivel)

    premio = sum(recompensa(n) for n in alcancados)
    conn.execute(
        "UPDATE usuarios SET xp = ?, nivel = ?, xp_total = xp_total + ?, flingers = flingers + ? "
        "WHERE id = ? AND guild_id = ?",
        (xp, nivel, ganho, premio, usuario_id, guild_id),
    )
    return alcancados
