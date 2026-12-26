"""
Raid mensal de mangá: configuração, regras próprias e comandos.
O funcionamento (votação, ciclo, pagamento, cards) está em cogs/utils/raid_base.py e vale também
para o anime (anime_raid.py). Diferenças: mede em volumes, só aceita mangá japonês (PAIS) e o
sorteio do bot favorece os que não têm anime (PESO_SEM_ADAPTACAO).
"""
import random
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from cogs.utils.manga_utils import (
    STATUS_IGNORADOS_MANGA,
    TIPO_MAL,
    MangaUtils,
    _calcular_oferta_manga,
    _container_quest_manga,
    _dados_card_lite_manga,
    _dados_card_manga,
    _ids_lidos,
    _view_estatica_manga,
)
from cogs.utils.raid_base import ConfigRaid, RaidBanco, RaidBase

PAIS = "JP"                     # país de origem no AniList: "JP" = só mangá japonês (sem manhwa/manhua).
                                # None = qualquer origem ("KR" = manhwa, "CN" = manhua, "TW" = taiwanês)
PESO_SEM_ADAPTACAO = 2.0        # chance relativa de o bot sortear um mangá SEM anime (1.0 = igual aos demais)

# Campos pedidos além do básico para o card (_dados_card_manga): se o seu manga_utils usa mais
# algum campo do AniList, acrescente aqui.
QUERY_MANGA_POR_MAL = """
query ($idMal: Int) {
  Media(idMal: $idMal, type: MANGA) {
    id
    idMal
    title { romaji english }
    format
    status
    countryOfOrigin
    volumes
    chapters
    averageScore
    popularity
    isAdult
    genres
    startDate { year }
    tags { name rank }
    siteUrl
    coverImage { large extraLarge }
    relations {
      edges {
        relationType
        node { idMal type }
      }
    }
  }
}
"""

QUERY_BUSCA_MANGA = """
query ($busca: String, $formato: MediaFormat, $pais: CountryCode) {
  Page(page: 1, perPage: 25) {
    media(search: $busca, type: MANGA, format: $formato, countryOfOrigin: $pais, isAdult: false, sort: SEARCH_MATCH) {
      idMal
      title { romaji english }
      status
      volumes
      startDate { year }
    }
  }
}
"""

# ----------------------------- CONFIGURAÇÃO -----------------------------
# O que não aparece aqui (custo dos votos, dias de inscrição, horários...) usa o padrão de ConfigRaid;
# para mudar só no mangá, basta acrescentar a linha.
CFG = ConfigRaid(
    tipo=TIPO_MAL, nome="mangá", utils=MangaUtils, status_plan=STATUS_IGNORADOS_MANGA,
    col_tamanho="volumes", col_medida="volumes", campo_tamanho="volumes",
    chave_modulo="modulo_raid_manga_ativo",

    ids_consumidos=_ids_lidos, calcular_oferta=_calcular_oferta_manga, dados_card=_dados_card_manga,
    dados_card_lite=_dados_card_lite_manga, container=_container_quest_manga,
    view_estatica=_view_estatica_manga,

    query_por_mal=QUERY_MANGA_POR_MAL, query_busca=QUERY_BUSCA_MANGA,
    formato="MANGA",

    # Sorteio do bot (a faixa de volumes vale também para as sugestões dos usuários)
    nota_min=75,
    pop_min=30000,
    pop_max=None,               # ex.: 300000
    tam_min=3,
    tam_max=12,
    ano_min=None,               # ex.: 1995
    ano_max=2020,
    min_entries=50,

    log="MangaRaid", do_tipo=" de mangá", unidade="vols", unidade_longa="volumes",
    viram="leram", viu="leu", vistos="lidos", concluiu="leu", lista_de="lista de mangás",
    ja_na_lista=("📖 Esse mangá já está na sua lista do MAL (fora do plan to read), "
                 "então não vale para a raid. Fica para a próxima!"),
    funil="nota/popularidade/volumes/ano/finalizado",
)
BANCO = RaidBanco(CFG)


def _tem_adaptacao_anime(manga: dict) -> bool:
    """True se o AniList lista uma adaptação em anime para este mangá (relação ADAPTATION -> ANIME)."""
    edges = (manga.get("relations") or {}).get("edges") or []
    return any(
        e.get("relationType") == "ADAPTATION" and (e.get("node") or {}).get("type") == "ANIME"
        for e in edges
    )


class MangaRaidCog(RaidBase):
    """Raid mensal de mangá: pool de mangás votada pelo servidor; o mais votado vira a raid."""

    cfg, banco = CFG, BANCO

    def _incompleto(self, midia: dict) -> bool:
        return not midia.get("volumes")

    def _completar_dados(self, midia: dict, vencedor: dict):
        # sem os volumes no AniList, usa os que a pool guardou (senão pagaria por 1 volume só)
        midia["volumes"] = midia.get("volumes") or vencedor.get("tamanho")

    def _variaveis_sorteio(self, params: dict) -> dict:
        params["pais"] = None if params.get("qualquer_origem") else PAIS
        filtros = {"status": "FINISHED", "minVol": params["tam_min"] - 1, "maxVol": params["tam_max"] + 1}
        if params["pais"]:
            filtros["country"] = params["pais"]   # JP separa mangá de manhwa (KR) e manhua (CN)
        return filtros

    def _variaveis_busca(self) -> dict:
        return {"pais": PAIS} if PAIS else {}

    def _recusa(self, midia: dict) -> str | None:
        if midia.get("format") != CFG.formato:
            return (f"Só entram títulos do formato **{CFG.formato}** "
                    f"(esse é {midia.get('format') or 'desconhecido'}; novels e one-shots ficam de fora).")
        if PAIS and midia.get("countryOfOrigin") != PAIS:
            return f"Só entram mangás com origem **{PAIS}** (sem manhwa/manhua)."
        if midia.get("status") != "FINISHED":
            return "Esse mangá ainda não foi finalizado."
        if self._incompleto(midia):
            return "O AniList não tem o número de volumes desse mangá."
        return None

    def _sortear(self, validos: list[tuple], quantos: int) -> list[tuple]:
        """Dá peso PESO_SEM_ADAPTACAO aos mangás sem anime (os demais pesam 1), sem repetir."""
        restantes, escolhidos = list(validos), []
        while restantes and len(escolhidos) < quantos:
            pesos = [1.0 if _tem_adaptacao_anime(m) else PESO_SEM_ADAPTACAO for m, _ in restantes]
            escolha = random.choices(restantes, weights=pesos, k=1)[0]
            escolhidos.append(escolha)
            restantes = [v for v in restantes if v[0]["idMal"] != escolha[0]["idMal"]]
        return escolhidos

    def _detalhe_valido(self, midia: dict) -> str:
        return " • tem anime" if _tem_adaptacao_anime(midia) else " • sem anime"

    # ---- Comandos (o corpo está em RaidBase) ----
    @app_commands.command(
        name="raid_manga_adicionar",
        description=f"Sugere um mangá para a pool da raid do mês ({CFG.custo_adicionar} flingers)."
    )
    @app_commands.describe(manga="Digite o nome e escolha na lista")
    @app_commands.guild_only()
    async def raid_manga_adicionar(self, interaction: discord.Interaction, manga: str):
        await self._adicionar(interaction, manga)

    @raid_manga_adicionar.autocomplete("manga")
    async def _autocomplete_manga(self, interaction: discord.Interaction, atual: str):
        return await self._autocompletar(atual)

    @app_commands.command(
        name="manga_raid_agora",
        description="[Admin] Encerra a votação atual agora e publica a raid com o mangá mais votado."
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def manga_raid_agora(self, interaction: discord.Interaction):
        await self._encerrar_agora(interaction)

    @app_commands.command(
        name="manga_raid_teste",
        description="[Admin] Simula o sorteio dos mangás do bot na pool. Nada é publicado nem salvo."
    )
    @app_commands.describe(
        nota_min=f"Nota mínima do AniList, estritamente acima (padrão {CFG.nota_min})",
        popularidade_min=f"Popularidade mínima no AniList (padrão {CFG.pop_min})",
        popularidade_max="Popularidade máxima no AniList, corta os famosos demais (padrão: sem teto)",
        vols_min=f"Mínimo de volumes (padrão {CFG.tam_min})",
        vols_max=f"Máximo de volumes (padrão {CFG.tam_max})",
        ano_min="Ano de estreia mínimo, inclusive (padrão: sem limite)",
        ano_max="Ano de estreia máximo, inclusive (padrão: sem limite)",
        max_vistos_pct=f"Descarta se esse % ou mais do servidor já leu (padrão {int(CFG.max_fracao_vistos * 100)})",
        paginas=f"Páginas de 50 candidatos a baixar (padrão {CFG.max_paginas})",
        permitir_sequencias="Aceitar mangás com prequel/série principal (padrão: não)",
        incluir_repetidos="Ignorar o histórico e permitir mangás que já foram raid (padrão: não)",
        qualquer_origem=f"Aceitar também manhwa/manhua, sem filtrar o país (padrão: só {PAIS or 'qualquer'})",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def manga_raid_teste(
        self,
        interaction: discord.Interaction,
        nota_min: Optional[app_commands.Range[int, 0, 100]] = None,
        popularidade_min: Optional[app_commands.Range[int, 0, 10000000]] = None,
        popularidade_max: Optional[app_commands.Range[int, 1, 10000000]] = None,
        vols_min: Optional[app_commands.Range[int, 1, 5000]] = None,
        vols_max: Optional[app_commands.Range[int, 1, 5000]] = None,
        max_vistos_pct: Optional[app_commands.Range[int, 1, 100]] = None,
        ano_min: Optional[app_commands.Range[int, 1950, 2100]] = None,
        ano_max: Optional[app_commands.Range[int, 1950, 2100]] = None,
        paginas: Optional[app_commands.Range[int, 1, 10]] = None,
        permitir_sequencias: bool = False,
        incluir_repetidos: bool = False,
        qualquer_origem: bool = False,
    ):
        await self._testar(
            interaction, max_vistos_pct=max_vistos_pct, nota_min=nota_min,
            pop_min=popularidade_min, pop_max=popularidade_max, tam_min=vols_min, tam_max=vols_max,
            ano_min=ano_min, ano_max=ano_max, paginas=paginas,
            ignorar_historico=incluir_repetidos, permitir_sequencias=permitir_sequencias,
            qualquer_origem=qualquer_origem,
        )

    @app_commands.command(
        name="manga_raid_limpar",
        description="[Admin/teste] Apaga a raid e a pool de mangá deste ciclo (não estorna flingers)."
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def manga_raid_limpar(self, interaction: discord.Interaction):
        await self._limpar(interaction)


async def setup(bot: commands.Bot):
    await bot.add_cog(MangaRaidCog(bot))
