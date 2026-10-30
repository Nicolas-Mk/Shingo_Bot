"""
Modificadores de sorteio (anime e mangá), por servidor:

  - SEMANAL: um gênero que muda toda segunda-feira (00:00, horário de Brasília). Títulos com
    esse gênero valem MULT_GENERO_SEMANA "bilhetes" no sorteio (3x o peso dos demais).
  - SAZONAL: uma década escolhida pela staff (/config_decada_sazonal). Títulos que estrearam
    nessa década valem MULT_DECADA_SAZONAL bilhetes (2x o peso dos demais).

Os dois se multiplicam se o título cumprir ambos (3 x 2 = 6x). Também se multiplicam com o
peso do "plan to watch" que já existe. Os modificadores NÃO mexem na recompensa.

O gênero da semana não é guardado no banco: sai de um embaralhamento determinístico por
(servidor, ciclo de 18 semanas), então cada gênero aparece uma vez por ciclo, sem repetir
na sequência, e a ordem é diferente em cada servidor. A década sazonal fica na tabela modificadores_sazonais (migration V014).
"""
import random
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from cogs.utils.anime_utils import DB_PATH, _agora

# ----------------------------- CONFIGURAÇÃO -----------------------------
MULT_GENERO_SEMANA = 3.0
MULT_DECADA_SAZONAL = 2.0

FUSO = timezone(timedelta(hours=-3))      # a semana vira na segunda 00:00 de Brasília
EPOCA = date(2024, 1, 1)                  # uma segunda-feira: base da contagem de semanas


# Gêneros do AniList: rótulo no Discord -> valor da API (máx. 25 opções no Discord).
GENEROS = {
    "Ação": "Action",
    "Aventura": "Adventure",
    "Comédia": "Comedy",
    "Drama": "Drama",
    "Ecchi": "Ecchi",
    "Fantasia": "Fantasy",
    "Terror": "Horror",
    "Garota mágica": "Mahou Shoujo",
    "Mecha": "Mecha",
    "Música": "Music",
    "Mistério": "Mystery",
    "Psicológico": "Psychological",
    "Romance": "Romance",
    "Ficção científica": "Sci-Fi",
    "Slice of Life": "Slice of Life",
    "Esportes": "Sports",
    "Sobrenatural": "Supernatural",
    "Suspense": "Thriller",
}
ROTULO_GENERO = {valor: rotulo for rotulo, valor in GENEROS.items()}

# Década -> (rótulo, estreia mínima, estreia máxima), datas FuzzyDateInt (YYYYMMDD) do AniList;
# None = sem limite. Os dois limites são exclusivos (1970s = 19691231 < data < 19800000).
# A chave "60" vale para 1969 ou antes.
DECADAS = {
    "60":   ("Anos 60 ou antes", None,     19700000),
    "70":   ("Anos 70",          19691231, 19800000),
    "80":   ("Anos 80",          19791231, 19900000),
    "90":   ("Anos 90",          19891231, 20000000),
    "2000": ("Anos 2000",        19991231, 20100000),
    "2010": ("Anos 2010",        20091231, 20200000),
    "2020": ("Anos 2020",        20191231, None),
}


# ------------------------------ SEMANAL --------------------------------
def _indice_semana() -> int:
    """Nº de semanas (segunda a domingo, horário de Brasília) desde EPOCA."""
    hoje = datetime.now(FUSO).date()
    return (hoje - EPOCA).days // 7


def genero_da_semana(guild_id: int) -> str:
    """Valor AniList do gênero da semana neste servidor (ex.: "Action")."""
    ciclo, pos = divmod(_indice_semana(), len(GENEROS))
    valores = sorted(GENEROS.values())
    random.Random(f"{guild_id}:{ciclo}").shuffle(valores)
    return valores[pos]


def inicio_proxima_semana() -> datetime:
    """Quando o gênero da semana troca (próxima segunda 00:00, Brasília)."""
    hoje = datetime.now(FUSO).date()
    prox = hoje - timedelta(days=hoje.weekday()) + timedelta(days=7)
    return datetime(prox.year, prox.month, prox.day, tzinfo=FUSO)


# ------------------------------ SAZONAL --------------------------------
def decada_sazonal(guild_id: int) -> str | None:
    """Chave de DECADAS definida pela staff (None = sem década sazonal). Bloqueante."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT decada FROM modificadores_sazonais WHERE guild_id = ?", (guild_id,)
        ).fetchone()
    conn.close()
    chave = str(row[0]) if row else None
    return chave if chave in DECADAS else None


def definir_decada_sazonal(guild_id: int, chave: str | None):
    """Grava (ou remove, com None) a década sazonal do servidor. Bloqueante."""
    with sqlite3.connect(DB_PATH) as conn:
        if chave:
            conn.execute(
                "INSERT INTO modificadores_sazonais (guild_id, decada, atualizado_em) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(guild_id) DO UPDATE SET "
                "decada = excluded.decada, atualizado_em = excluded.atualizado_em",
                (guild_id, chave, _agora()),
            )
        else:
            conn.execute("DELETE FROM modificadores_sazonais WHERE guild_id = ?", (guild_id,))
    conn.close()


# --------------------------- OBJETO DE SORTEIO --------------------------
@dataclass(frozen=True)
class Modificadores:
    """Modificadores ativos num sorteio. Passe para util.sortear(..., mods=mods)."""
    genero: str | None = None   # valor AniList, ex.: "Action"
    decada: str | None = None   # chave de DECADAS

    def _genero_bate(self, midia: dict) -> bool:
        return bool(self.genero) and self.genero in (midia.get("genres") or [])

    def _decada_bate(self, midia: dict) -> bool:
        if not self.decada:
            return False
        ano = (midia.get("startDate") or {}).get("year")
        if not ano:
            return False
        _, inicio, fim = DECADAS[self.decada]
        data = ano * 10000 + 101   # 1º de janeiro do ano, comparado com os limites exclusivos
        return (inicio is None or data > inicio) and (fim is None or data < fim)

    def peso(self, midia: dict) -> float:
        """Multiplicador do peso do título no sorteio (1.0 = sem modificador)."""
        p = 1.0
        if self._genero_bate(midia):
            p *= MULT_GENERO_SEMANA
        if self._decada_bate(midia):
            p *= MULT_DECADA_SAZONAL
        return p

    def avisos(self, midia: dict) -> list[str]:
        """Linhas para o embed, só dos modificadores que este título cumpre."""
        linhas = []
        if self._genero_bate(midia):
            linhas.append(f"🎯 Gênero da semana ({ROTULO_GENERO.get(self.genero, self.genero)}): "
                          f"×{MULT_GENERO_SEMANA:g} de chance")
        if self._decada_bate(midia):
            linhas.append(f"🍂 Década sazonal ({DECADAS[self.decada][0]}): "
                          f"×{MULT_DECADA_SAZONAL:g} de chance")
        return linhas


def obter_modificadores(guild_id: int) -> Modificadores:
    """Modificadores vigentes do servidor. Bloqueante: chame via asyncio.to_thread."""
    return Modificadores(genero=genero_da_semana(guild_id), decada=decada_sazonal(guild_id))


async def setup(bot):
    """Sem cog aqui. O setup vazio só evita erro se o seu loader carregar todo arquivo da pasta."""
    pass