"""
Badges do perfil (tabela perfil_badges).

Para criar uma badge nova: uma entrada em BADGES e uma chamada a `conceder` onde ela é ganha.
O /perfil mostra todas sozinho, na ordem de BADGES.
"""
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True)
class Badge:
    nome: str
    cor: tuple[int, int, int]
    simbolo: str    # texto curto ("1") ou nome de um ícone de cogs/mal_visual.py ("note" = estrela)
    emoji: str      # usado nas mensagens


BADGES = {
    "mensal_1":   Badge("1º no mês",   (232, 184, 48),  "1",    "🥇"),
    "mensal_2":   Badge("2º no mês",   (176, 184, 198), "2",    "🥈"),
    "mensal_3":   Badge("3º no mês",   (196, 122, 62),  "3",    "🥉"),
    "quests_mes": Badge("Mais quests", (72, 176, 120),  "note", "🎖️"),
}

_MESES = ("Jan", "Fev", "Mar", "Abr", "Mai", "Jun", "Jul", "Ago", "Set", "Out", "Nov", "Dez")


@dataclass
class BadgeDoPerfil:
    badge: Badge
    vezes: int
    ultima: str     # referência mais recente, pronta para exibir


def _rotulo(referencia: str) -> str:
    """'2026-12' vira 'Dez/2026'; outras referências ficam como estão."""
    try:
        data = datetime.strptime(referencia, "%Y-%m")
    except ValueError:
        return referencia
    return f"{_MESES[data.month - 1]}/{data.year}"


def conceder(conn: sqlite3.Connection, discord_id: int, guild_id: int, tipo: str, referencia: str):
    """Dá a badge, na transação de quem chama. A mesma badge na mesma ocasião conta uma vez só."""
    if tipo not in BADGES:
        raise ValueError(f"badge desconhecida: {tipo}")
    conn.execute(
        "INSERT OR IGNORE INTO perfil_badges (discord_id, guild_id, tipo, referencia, recebida_em) "
        "VALUES (?, ?, ?, ?, ?)",
        (discord_id, guild_id, tipo, referencia, datetime.now(timezone.utc).isoformat()),
    )


def ler_badges(conn: sqlite3.Connection, discord_id: int, guild_id: int) -> list[BadgeDoPerfil]:
    linhas = {tipo: (vezes, ultima) for tipo, vezes, ultima in conn.execute(
        "SELECT tipo, COUNT(*), MAX(referencia) FROM perfil_badges "
        "WHERE discord_id = ? AND guild_id = ? GROUP BY tipo", (discord_id, guild_id))}
    return [BadgeDoPerfil(badge, linhas[tipo][0], _rotulo(linhas[tipo][1]))
            for tipo, badge in BADGES.items() if tipo in linhas]
