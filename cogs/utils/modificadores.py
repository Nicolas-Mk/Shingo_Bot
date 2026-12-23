"""
Modificadores de sorteio (anime e mangá), por servidor:

  - SEMANAL: toda segunda-feira (00:00, horário de Brasília) mudam um gênero e um tema.
      * Gênero: títulos com esse gênero valem MULT_GENERO_SEMANA "bilhetes" (3x o peso).
      * Tema: qualquer tag do AniList (Isekai, School, Baseball, Gambling...). Títulos com a
        tag (relevância >= RANK_MIN_TEMA) valem MULT_TEMA_SEMANA bilhetes (2x o peso).
  - SAZONAL: uma década escolhida pela staff (/config_decada_sazonal). Títulos que estrearam
    nessa década valem MULT_DECADA_SAZONAL bilhetes (2x o peso dos demais).

Os três se multiplicam se o título cumprir todos (3 x 2 x 2 = 12x). Também se multiplicam com o
peso do "plan to watch" que já existe. Os modificadores NÃO mexem na recompensa.

Gênero e tema da semana não são guardados no banco: saem de um embaralhamento determinístico
por (servidor, ciclo), então cada um aparece uma vez por ciclo, sem repetir na sequência, e a
ordem é diferente em cada servidor. A década sazonal fica na tabela modificadores_sazonais
(migration V014).

A lista de temas vem da API do AniList (MediaTagCollection), é guardada em um JSON ao lado do
banco e renovada a cada TTL_TAGS_DIAS dias. Se renovar e a lista mudar, o tema da semana pode
trocar uma vez no meio da semana (o ciclo depende do tamanho da lista).
"""
import asyncio
import json
import random
import sqlite3
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from cogs.utils.anime_utils import DB_PATH, _agora

# ----------------------------- CONFIGURAÇÃO -----------------------------
MULT_GENERO_SEMANA = 2.5
MULT_TEMA_SEMANA = 2.5
MULT_DECADA_SAZONAL = 1.5

RANK_MIN_TEMA = 60        # relevância mínima (0-100) da tag no título para valer como tema

FUSO = timezone(timedelta(hours=-3))      # a semana vira na segunda 00:00 de Brasília
EPOCA = date(2024, 1, 1)                  # uma segunda-feira: base da contagem de semanas

# ---- Lista de temas (tags do AniList) ----
ANILIST_URL = "https://graphql.anilist.co"
ARQ_TAGS = Path(DB_PATH).parent / "anilist_tags.json"   # cache da lista bruta
TTL_TAGS_DIAS = 90
EXCLUIR_TAGS_ADULTAS = True      # tags +18 nunca viram tema da semana
EXCLUIR_TAGS_SPOILER = True      # tags marcadas como spoiler geral também não
# Categorias do AniList a ignorar (ex.: {"Demographic", "Cast-Main Cast"}). Vazio = todas valem.
# Dica: tags muito comuns ("Male Protagonist") deixam o bônus sem graça, já que quase todo
# título ganha; se isso incomodar, exclua a categoria aqui.
CATEGORIAS_EXCLUIDAS: set[str] = set()
TAGS_EXCLUIDAS: set[str] = set()  # nomes de tags específicas para nunca sortear

# Tradução opcional para o aviso do embed. O que não estiver aqui aparece com o nome do AniList.
ROTULO_TEMA_PT = {
    "School": "Escola",
    "Super Power": "Super poderes",
    "Magic": "Magia",
    "Military": "Militar",
    "Historical": "Histórico",
    "Space": "Espaço",
    "Vampire": "Vampiros",
    "Video Games": "Videogames",
    "Survival": "Sobrevivência",
    "Reincarnation": "Reencarnação",
    "Post-Apocalyptic": "Pós-apocalíptico",
    "Martial Arts": "Artes marciais",
    "Gods": "Deuses",
    "Demons": "Demônios",
    "Revenge": "Vingança",
    "Detective": "Detetive",
    "Mythology": "Mitologia",
    "Zombie": "Zumbis",
    "Pirates": "Piratas",
    "Robots": "Robôs",
    "Dystopian": "Distopia",
    "Baseball": "Beisebol",
    "Gambling": "Apostas",
    "Philosophy": "Filosofia",
    "Anti-Hero": "Anti-herói",
    "Blackmail": "Chantagem",
}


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


# ------------------------------ TAGS (TEMAS) ---------------------------
_QUERY_TAGS = "query { MediaTagCollection { name category isAdult isGeneralSpoiler } }"
_lock_tags = threading.Lock()
_tags_mem: list[str] = []         # lista filtrada em memória
_tags_tentativa = 0.0             # quando foi a última tentativa de carregar (backoff se falhar)
RETRY_TAGS_SEG = 600


def _baixar_tags() -> list[dict]:
    corpo = json.dumps({"query": _QUERY_TAGS}).encode()
    req = urllib.request.Request(
        ANILIST_URL, data=corpo,
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": "anime-bot/1.0"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        dados = json.load(resp)
    return dados["data"]["MediaTagCollection"]


def _tags_brutas() -> list[dict]:
    """Lista bruta de tags: cache em disco se estiver fresco, senão baixa (e regrava)."""
    antigo = None
    try:
        with open(ARQ_TAGS, encoding="utf-8") as f:
            antigo = json.load(f)
    except (OSError, ValueError):
        pass
    if antigo and time.time() - antigo.get("baixado_em", 0) < TTL_TAGS_DIAS * 86400:
        return antigo.get("tags", [])
    try:
        tags = _baixar_tags()
        tmp = Path(str(ARQ_TAGS) + ".tmp")
        tmp.write_text(json.dumps({"baixado_em": time.time(), "tags": tags}), encoding="utf-8")
        tmp.replace(ARQ_TAGS)
        return tags
    except Exception as e:
        print(f"[Modificadores] Não consegui baixar as tags do AniList: {e}")
        return antigo.get("tags", []) if antigo else []   # cache vencido ainda serve


def _filtrar_tags(tags: list[dict]) -> list[str]:
    nomes = set()
    for t in tags:
        nome = t.get("name")
        if not nome or nome in TAGS_EXCLUIDAS:
            continue
        if EXCLUIR_TAGS_ADULTAS and t.get("isAdult"):
            continue
        if EXCLUIR_TAGS_SPOILER and t.get("isGeneralSpoiler"):
            continue
        if (t.get("category") or "") in CATEGORIAS_EXCLUIDAS:
            continue
        nomes.add(nome)
    return sorted(nomes)


def temas_disponiveis() -> list[str]:
    """Nomes das tags que podem ser tema da semana. Bloqueante (pode baixar na 1ª vez)."""
    global _tags_mem, _tags_tentativa
    with _lock_tags:
        if _tags_mem:
            return _tags_mem
        if time.time() - _tags_tentativa < RETRY_TAGS_SEG:
            return []                      # falhou há pouco: não trava cada sorteio
        _tags_tentativa = time.time()
        _tags_mem = _filtrar_tags(_tags_brutas())
        return _tags_mem


def rotulo_tema(valor: str) -> str:
    """Nome de exibição do tema (tradução, se houver; senão o nome do AniList)."""
    return ROTULO_TEMA_PT.get(valor, valor)


# ------------------------------ SEMANAL --------------------------------
def _indice_semana() -> int:
    """Nº de semanas (segunda a domingo, horário de Brasília) desde EPOCA."""
    hoje = datetime.now(FUSO).date()
    return (hoje - EPOCA).days // 7


def _escolha_da_semana(valores: list[str], semente: str) -> str:
    """Item da semana: embaralha a lista por (semente, ciclo) e pega a posição da semana."""
    ciclo, pos = divmod(_indice_semana(), len(valores))
    ordem = sorted(valores)
    random.Random(f"{semente}:{ciclo}").shuffle(ordem)
    return ordem[pos]


def genero_da_semana(guild_id: int) -> str:
    """Valor AniList do gênero da semana neste servidor (ex.: "Action")."""
    return _escolha_da_semana(list(GENEROS.values()), str(guild_id))


def tema_da_semana(guild_id: int) -> str | None:
    """Nome da tag de tema da semana neste servidor (ex.: "Isekai"). None se a lista de
    tags não estiver disponível. Bloqueante."""
    temas = temas_disponiveis()
    if not temas:
        return None
    return _escolha_da_semana(temas, f"tema:{guild_id}")


def inicio_proxima_semana() -> datetime:
    """Quando o gênero/tema da semana troca (próxima segunda 00:00, Brasília)."""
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
    tema: str | None = None     # nome da tag AniList, ex.: "Isekai"

    def _genero_bate(self, midia: dict) -> bool:
        return bool(self.genero) and self.genero in (midia.get("genres") or [])

    def _tema_bate(self, midia: dict) -> bool:
        if not self.tema:
            return False
        return any(
            t.get("name") == self.tema and (t.get("rank") or 0) >= RANK_MIN_TEMA
            for t in (midia.get("tags") or [])
        )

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
        if self._tema_bate(midia):
            p *= MULT_TEMA_SEMANA
        if self._decada_bate(midia):
            p *= MULT_DECADA_SAZONAL
        return p

    def avisos(self, midia: dict) -> list[str]:
        """Linhas para o embed, só dos modificadores que este título cumpre."""
        linhas = []
        if self._genero_bate(midia):
            linhas.append(f"🎯 Gênero da semana ({ROTULO_GENERO.get(self.genero, self.genero)}): "
                          f"×{MULT_GENERO_SEMANA:g} de chance")
        if self._tema_bate(midia):
            linhas.append(f"🧩 Tema da semana ({rotulo_tema(self.tema)}): "
                          f"×{MULT_TEMA_SEMANA:g} de chance")
        if self._decada_bate(midia):
            linhas.append(f"🍂 Década sazonal ({DECADAS[self.decada][0]}): "
                          f"×{MULT_DECADA_SAZONAL:g} de chance")
        return linhas


def obter_modificadores(guild_id: int) -> Modificadores:
    """Modificadores vigentes do servidor. Bloqueante: chame via asyncio.to_thread."""
    return Modificadores(
        genero=genero_da_semana(guild_id),
        decada=decada_sazonal(guild_id),
        tema=tema_da_semana(guild_id),
    )


async def setup(bot):
    """Sem cog aqui. Só aquece a lista de tags (baixa/lê o cache) para o 1º sorteio não esperar."""
    await asyncio.to_thread(temas_disponiveis)