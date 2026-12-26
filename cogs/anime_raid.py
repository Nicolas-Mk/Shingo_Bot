"""
Raid mensal de anime: configuração, regras próprias e comandos.
O funcionamento (votação, ciclo, pagamento, cards) está em cogs/utils/raid_base.py e vale também
para o mangá (manga_raid.py).
"""
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from cogs.utils.anime_utils import (
    STATUS_IGNORADOS,
    AnimeUtils,
    _calcular_oferta,
    _container_quest,
    _dados_card,
    _dados_card_lite,
    _ids_vistos,
    _view_estatica,
)
from cogs.utils.raid_base import ConfigRaid, RaidBanco, RaidBase

DURACAO_PADRAO_MIN = 24         # usada na raid se o AniList não informar a duração do episódio

QUERY_ANIME_POR_MAL = """
query ($idMal: Int) {
  Media(idMal: $idMal, type: ANIME) {
    id
    idMal
    title { romaji english }
    format
    status
    episodes
    duration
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

QUERY_BUSCA = """
query ($busca: String, $formato: MediaFormat) {
  Page(page: 1, perPage: 25) {
    media(search: $busca, type: ANIME, format: $formato, isAdult: false, sort: SEARCH_MATCH) {
      idMal
      title { romaji english }
      status
      episodes
      startDate { year }
    }
  }
}
"""

# ----------------------------- CONFIGURAÇÃO -----------------------------
# O que não aparece aqui (custo dos votos, dias de inscrição, horários...) usa o padrão de ConfigRaid;
# para mudar só no anime, basta acrescentar a linha.
CFG = ConfigRaid(
    tipo="anime", nome="anime", utils=AnimeUtils, status_plan=STATUS_IGNORADOS,
    col_tamanho="episodios", col_medida="minutos", campo_tamanho="episodes",
    chave_modulo="modulo_raid_ativo",   # mesmo esquema do módulo de pedidos

    ids_consumidos=_ids_vistos, calcular_oferta=_calcular_oferta, dados_card=_dados_card,
    dados_card_lite=_dados_card_lite, container=_container_quest, view_estatica=_view_estatica,

    query_por_mal=QUERY_ANIME_POR_MAL, query_busca=QUERY_BUSCA,
    formato="TV",

    # Sorteio do bot (a faixa de episódios vale também para as sugestões dos usuários)
    nota_min=70,
    pop_min=1000,
    pop_max=50000,
    tam_min=10,
    tam_max=40,
    ano_min=1990,
    ano_max=2000,
    min_entries=400,

    log="AnimeRaid", do_tipo="", unidade="eps", unidade_longa="episódios",
    viram="viram", viu="viu", vistos="vistos", concluiu="completou", lista_de="lista",
    ja_na_lista=("📺 Esse anime já está na sua lista do MAL (fora do plan to watch), "
                 "então não vale para a raid. Fica para a próxima!"),
    funil="nota/popularidade/episódios/ano",
)
BANCO = RaidBanco(CFG)


class RaidCog(RaidBase):
    """Raid mensal: pool de animes votada pelo servidor; o mais votado vira a raid."""

    cfg, banco = CFG, BANCO
    serie_principal = "primeira temporada/série principal"

    def _incompleto(self, midia: dict) -> bool:
        return not midia.get("duration") or not midia.get("episodes")

    def _completar_dados(self, midia: dict, vencedor: dict):
        # Sem um valor a apuração falharia para sempre, então usa o que a pool guardou e a duração
        # comum de TV.
        if self._incompleto(midia):
            midia["episodes"] = midia.get("episodes") or vencedor.get("tamanho") or 1
            midia["duration"] = midia.get("duration") or DURACAO_PADRAO_MIN
            print(f"[{CFG.log}] {vencedor['mal_id']} sem episódios/duração no AniList: usando "
                  f"{midia['episodes']} × {midia['duration']}min")

    def _variaveis_sorteio(self, params: dict) -> dict:
        # episodes_greater = "maior que", episodes_lesser = "menor que"
        return {"minEp": params["tam_min"] - 1, "maxEp": params["tam_max"] + 1}

    def _recusa(self, midia: dict) -> str | None:
        if midia.get("format") != CFG.formato:
            return f"Só entram animes do formato **{CFG.formato}** (esse é {midia.get('format') or 'desconhecido'})."
        if midia.get("status") != "FINISHED":
            return "Esse anime ainda não terminou de ser exibido."
        if self._incompleto(midia):
            return "O AniList não tem o número de episódios/duração desse anime."
        return None

    # ---- Comandos (o corpo está em RaidBase) ----
    @app_commands.command(
        name="raid_anime_adicionar",
        description=f"Sugere um anime para a pool da raid do mês ({CFG.custo_adicionar} flingers)."
    )
    @app_commands.describe(anime="Digite o nome e escolha na lista")
    @app_commands.guild_only()
    async def raid_anime_adicionar(self, interaction: discord.Interaction, anime: str):
        await self._adicionar(interaction, anime)

    @raid_anime_adicionar.autocomplete("anime")
    async def _autocomplete_anime(self, interaction: discord.Interaction, atual: str):
        return await self._autocompletar(atual)

    @app_commands.command(
        name="anime_raid_agora",
        description="[Admin] Encerra a votação atual agora e publica a raid com o anime mais votado."
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def anime_raid_agora(self, interaction: discord.Interaction):
        await self._encerrar_agora(interaction)

    @app_commands.command(
        name="anime_raid_teste",
        description="[Admin] Simula o sorteio dos animes do bot na pool. Nada é publicado nem salvo."
    )
    @app_commands.describe(
        nota_min=f"Nota mínima do AniList, estritamente acima (padrão {CFG.nota_min})",
        popularidade_min=f"Popularidade mínima no AniList (padrão {CFG.pop_min})",
        popularidade_max="Popularidade máxima no AniList, corta os famosos demais (padrão: sem teto)",
        eps_min=f"Mínimo de episódios (padrão {CFG.tam_min})",
        eps_max=f"Máximo de episódios (padrão {CFG.tam_max})",
        ano_min="Ano de estreia mínimo, inclusive (padrão: sem limite)",
        ano_max="Ano de estreia máximo, inclusive (padrão: sem limite)",
        max_vistos_pct=f"Descarta se esse % ou mais do servidor já viu (padrão {int(CFG.max_fracao_vistos * 100)})",
        paginas=f"Páginas de 50 candidatos a baixar (padrão {CFG.max_paginas})",
        permitir_sequencias="Aceitar animes com prequel/série principal (padrão: não)",
        incluir_repetidos="Ignorar o histórico e permitir animes que já foram raid (padrão: não)",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def anime_raid_teste(
        self,
        interaction: discord.Interaction,
        nota_min: Optional[app_commands.Range[int, 0, 100]] = None,
        popularidade_min: Optional[app_commands.Range[int, 0, 10000000]] = None,
        popularidade_max: Optional[app_commands.Range[int, 1, 10000000]] = None,
        eps_min: Optional[app_commands.Range[int, 1, 2000]] = None,
        eps_max: Optional[app_commands.Range[int, 1, 2000]] = None,
        max_vistos_pct: Optional[app_commands.Range[int, 1, 100]] = None,
        ano_min: Optional[app_commands.Range[int, 1950, 2100]] = None,
        ano_max: Optional[app_commands.Range[int, 1950, 2100]] = None,
        paginas: Optional[app_commands.Range[int, 1, 10]] = None,
        permitir_sequencias: bool = False,
        incluir_repetidos: bool = False,
    ):
        await self._testar(
            interaction, max_vistos_pct=max_vistos_pct, nota_min=nota_min,
            pop_min=popularidade_min, pop_max=popularidade_max, tam_min=eps_min, tam_max=eps_max,
            ano_min=ano_min, ano_max=ano_max, paginas=paginas,
            ignorar_historico=incluir_repetidos, permitir_sequencias=permitir_sequencias,
        )

    @app_commands.command(
        name="anime_raid_limpar",
        description="[Admin/teste] Apaga a raid e a pool de anime deste ciclo (não estorna flingers)."
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def anime_raid_limpar(self, interaction: discord.Interaction):
        await self._limpar(interaction)


async def setup(bot: commands.Bot):
    await bot.add_cog(RaidCog(bot))
