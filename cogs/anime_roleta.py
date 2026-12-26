"""
Roleta: usuários indicam animes uns para os outros.

/adicionar_roleta cria direto uma quest 'aceita' (origem='roleta') para o indicado.
A recompensa é paga pelo _verificar_quests do quest_anime.py, igual às outras quests.
O anime pode ser buscado pelo nome (autocomplete) ou pelo ID do MyAnimeList.

/mural_roleta lista TODAS as indicações do servidor em um mês/ano (padrão: o atual),
cruzando com o mal_snapshots para mostrar o progresso real de cada pessoa
(status e nota). Quem já concluiu fica marcado como CONCLUÍDO.

A conta do MAL/AniList do indicado vem do Discord vinculado no /mal_entrar
(ver _contas_do_discord em anime_utils).
"""
import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from cogs.utils.anime_utils import (
    DB_PATH,
    TABLE,
    _agora,
    _calcular_oferta,
    _contas_do_discord,
    _fmt_data,
    _status_do_snapshot,
    _usuario_registrado,
)
from utils.erros import ErroServicoExterno, erros

# ----------------------------- CONFIGURAÇÃO -----------------------------
MAX_ROLETA_ATIVAS = 3          # indicações pendentes por pessoa (por servidor)
COOLDOWN_INDICAR_SEG = 30.0    # intervalo entre usos do comando, por usuário

ANILIST_URL = "https://graphql.anilist.co"

# Confira com os campos usados no AnimeUtils.sortear / _calcular_oferta
ANIME_FIELDS = """
    idMal
    title { romaji english }
    format
    status
    episodes
    duration
    averageScore
    popularity
    genres
    tags { name rank }
    startDate { year }
    coverImage { large }
"""
QUERY_BUSCA = (
    "query ($busca: String) { Page(perPage: 10) { "
    "media(search: $busca, type: ANIME, sort: SEARCH_MATCH) { " + ANIME_FIELDS + " } } }"
)
QUERY_ID = "query ($id: Int) { Media(idMal: $id, type: ANIME) { " + ANIME_FIELDS + " } }"

MESES = ["Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
         "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro"]
FUSO = timezone(timedelta(hours=-3))   # horário de Brasília: é nele que o mês é contado

ROTULOS_PROGRESSO = {
    "watching":      "Assistindo",
    "completed":     "Completou",
    "on_hold":       "Em pausa",
    "dropped":       "Dropou",
    "plan_to_watch": "Planeja assistir",
}


# ------------------------------- BANCO ---------------------------------
def _ja_completou(username: str, mal_id: int) -> bool:
    """True se o anime já está 'completed' na lista (a quest nunca pagaria nesse caso)."""
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            f"SELECT snapshot FROM {TABLE} "
            "WHERE username = ? COLLATE NOCASE AND tipo = 'anime' AND item_id = ?",
            (username, int(mal_id)),
        ).fetchone()
    finally:
        conn.close()
    return bool(row) and _status_do_snapshot(row[0]) == "completed"


def _criar_roleta(discord_id: int, guild_id: int, mal_username: str, anime: dict,
                  minutos: int, recompensa: int, prazo: int) -> tuple[str | None, str | None]:
    """
    Cria a quest já como 'aceita'. Retorna (expira_iso, None) ou (None, motivo),
    com motivo "repetida" ou "limite". Tudo na mesma transação.
    """
    titulo = anime["title"]["english"] or anime["title"]["romaji"]
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        conn.execute("BEGIN IMMEDIATE")
        agora_iso = _agora()

        repetida = conn.execute(
            "SELECT 1 FROM anime_quests WHERE discord_id = ? AND guild_id = ? "
            "AND origem = 'roleta' AND status = 'aceita' AND mal_id = ?",
            (discord_id, guild_id, anime["idMal"]),
        ).fetchone()
        if repetida:
            return None, "repetida"

        ativas = conn.execute(
            "SELECT COUNT(*) FROM anime_quests WHERE discord_id = ? AND guild_id = ? "
            "AND origem = 'roleta' AND status = 'aceita' "
            "AND (expira_em IS NULL OR expira_em > ?)",
            (discord_id, guild_id, agora_iso),
        ).fetchone()[0]
        if ativas >= MAX_ROLETA_ATIVAS:
            return None, "limite"

        agora = datetime.now(timezone.utc)
        expira = (agora + timedelta(days=prazo)).isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO anime_quests "
            "(discord_id, guild_id, mal_username, mal_id, titulo, formato, minutos, "
            " recompensa, prazo_dias, criada_em, status, aceita_em, expira_em, origem) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'aceita', ?, ?, 'roleta')",
            (discord_id, guild_id, mal_username, anime["idMal"], titulo, anime["format"],
             minutos, recompensa, prazo, agora_iso,
             agora.isoformat(timespec="seconds"), expira),
        )
        conn.commit()
        return expira, None
    finally:
        conn.close()


# ------------------------------- MURAL ---------------------------------
def _texto_progresso(snapshot_json: str | None) -> tuple[str, str]:
    """Traduz o snapshot do mal_snapshots em (status, nota)."""
    if snapshot_json is None:
        return "Ainda não está na lista", "Sem nota"
    try:
        d = json.loads(snapshot_json)
    except (TypeError, ValueError):
        return "Sem dados", "Sem nota"

    status = d.get("status")
    rotulo = ROTULOS_PROGRESSO.get(status, status or "?")
    reassistindo = bool(d.get("is_rewatching"))
    if reassistindo:
        rotulo = "Reassistindo"

    ep = d.get("num_episodes_watched") or 0
    if ep and (reassistindo or status in ("watching", "on_hold", "dropped")):
        rotulo += f" (EP {ep})"

    nota = d.get("score") or 0
    return rotulo, (f"Nota {nota}/10" if nota else "Sem nota")


def _intervalo_mes(ano: int, mes: int) -> tuple[str, str]:
    """Início (inclusive) e fim (exclusivo) do mês, em ISO UTC, p/ comparar com aceita_em."""
    inicio = datetime(ano, mes, 1, tzinfo=FUSO)
    fim = datetime(ano + (mes == 12), mes % 12 + 1, 1, tzinfo=FUSO)
    return (inicio.astimezone(timezone.utc).isoformat(timespec="seconds"),
            fim.astimezone(timezone.utc).isoformat(timespec="seconds"))


def _mural_roleta(guild_id: int, ano: int, mes: int) -> list[dict]:
    """
    Todas as indicações da roleta feitas no mês/ano (pendentes, concluídas e vencidas),
    de todos os usuários, cruzadas com o mal_snapshots (progresso real na lista).
    Pendentes primeiro, concluídas por último.
    """
    inicio, fim = _intervalo_mes(ano, mes)
    agora = datetime.now(timezone.utc)

    conn = sqlite3.connect(DB_PATH)
    try:
        quests = conn.execute(
            "SELECT discord_id, mal_username, mal_id, titulo, recompensa, status, expira_em "
            "FROM anime_quests "
            "WHERE guild_id = ? AND origem = 'roleta' AND status IN ('aceita', 'completa') "
            "AND aceita_em >= ? AND aceita_em < ? "
            "ORDER BY aceita_em DESC",
            (guild_id, inicio, fim),
        ).fetchall()

        linhas = []
        for did, username, mal_id, titulo, recompensa, status, expira in quests:
            snap = conn.execute(
                f"SELECT snapshot FROM {TABLE} "
                "WHERE username = ? COLLATE NOCASE AND tipo = 'anime' AND item_id = ?",
                (username, int(mal_id)),
            ).fetchone()
            snap_json = snap[0] if snap else None

            if status == "completa" and snap_json is None:
                prog_status, prog_nota = "Completou", "Sem nota"
            else:
                prog_status, prog_nota = _texto_progresso(snap_json)

            # "acabou" = quest paga OU já está completed na lista
            concluida = status == "completa" or (
                snap_json is not None and _status_do_snapshot(snap_json) == "completed"
            )

            expirada = False
            if not concluida and expira:
                try:
                    expirada = datetime.fromisoformat(expira) <= agora
                except (ValueError, TypeError):
                    pass

            linhas.append({
                "discord_id": did, "username": username, "mal_id": mal_id,
                "titulo": titulo, "recompensa": recompensa, "expira_em": expira,
                "prog_status": prog_status, "prog_nota": prog_nota,
                "concluida": concluida, "expirada": expirada,
            })
    finally:
        conn.close()

    linhas.sort(key=lambda l: l["concluida"])   # estável: mantém a ordem por data dentro de cada grupo
    return linhas


class MuralRoletaView(discord.ui.LayoutView):
    """Mural paginado da roleta (Components V2)."""

    POR_PAGINA = 6

    def __init__(self, guild_id: int, owner_id: int, ano: int, mes: int,
                 linhas: list[dict], pagina: int = 0):
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.owner_id = owner_id
        self.ano = ano
        self.mes = mes
        self.linhas = linhas
        self.total_paginas = max(1, -(-len(linhas) // self.POR_PAGINA))
        self.pagina = min(max(0, pagina), self.total_paginas - 1)
        self._montar()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Use `/mural_roleta` para abrir o seu mural.", ephemeral=True
            )
            return False
        return True

    def _montar(self):
        inicio = self.pagina * self.POR_PAGINA
        pagina = self.linhas[inicio:inicio + self.POR_PAGINA]
        periodo = f"{MESES[self.mes - 1]} de {self.ano}"

        if pagina:
            blocos = []
            for q in pagina:
                # linha 1: [CONCLUÍDO] usuário → anime
                tag = "`CONCLUÍDO` " if q["concluida"] else ""

                # linha 2: status · nota
                linha_status = f"{q['prog_status']} · {q['prog_nota']}"

                # linha 3: recompensa · prazo
                linha_recompensa = f"{q['recompensa']} flingers"
                if not q["concluida"] and q["expira_em"]:
                    if q["expirada"]:
                        linha_recompensa += " · prazo encerrado"
                    else:
                        try:
                            ts = int(datetime.fromisoformat(q["expira_em"]).timestamp())
                            linha_recompensa += f" · prazo <t:{ts}:R>"
                        except ValueError:
                            pass

                blocos.append(
                    f"{tag}**<@{q['discord_id']}>** → "
                    f"[{q['titulo']}](https://myanimelist.net/anime/{q['mal_id']})\n"
                    f"-# {linha_status}\n"
                    f"-# {linha_recompensa}"
                )
            corpo = "\n\n".join(blocos)
        else:
            corpo = f"Nenhuma indicação em {periodo}. Use `/adicionar_roleta` para começar."

        concluidas = sum(1 for q in self.linhas if q["concluida"])
        container = discord.ui.Container(
            discord.ui.TextDisplay(f"# Mural da roleta — {periodo}"),
            discord.ui.TextDisplay(corpo),
            accent_color=0xE67E22,
        )
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            f"-# {len(self.linhas)} indicação(ões) · {concluidas} concluída(s) · "
            f"Página {self.pagina + 1}/{self.total_paginas}"
        ))

        anterior = discord.ui.Button(label="Anterior", style=discord.ButtonStyle.secondary,
                                     disabled=self.pagina == 0)
        proxima = discord.ui.Button(label="Próxima", style=discord.ButtonStyle.secondary,
                                    disabled=self.pagina >= self.total_paginas - 1)
        atualizar = discord.ui.Button(label="Atualizar", style=discord.ButtonStyle.primary)

        async def ir(interaction: discord.Interaction, delta: int):
            await interaction.response.edit_message(view=MuralRoletaView(
                self.guild_id, self.owner_id, self.ano, self.mes,
                self.linhas, self.pagina + delta))

        async def cb_anterior(interaction: discord.Interaction):
            await ir(interaction, -1)

        async def cb_proxima(interaction: discord.Interaction):
            await ir(interaction, +1)

        async def cb_atualizar(interaction: discord.Interaction):
            novas = await asyncio.to_thread(
                _mural_roleta, self.guild_id, self.ano, self.mes)
            await interaction.response.edit_message(view=MuralRoletaView(
                self.guild_id, self.owner_id, self.ano, self.mes,
                novas, self.pagina))

        anterior.callback = cb_anterior
        proxima.callback = cb_proxima
        atualizar.callback = cb_atualizar
        container.add_item(discord.ui.ActionRow(anterior, proxima, atualizar))
        self.add_item(container)


# -------------------------------- COG ----------------------------------
class RoletaCog(commands.Cog):
    """Roleta: indicações de anime entre usuários, pagas pela verificação das quests."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._session: aiohttp.ClientSession | None = None

    async def cog_unload(self):
        if self._session and not self._session.closed:
            await self._session.close()

    # ---- AniList ----
    async def _anilist(self, query: str, variables: dict) -> dict | None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        async with self._session.post(
            ANILIST_URL, json={"query": query, "variables": variables},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status == 404:      # o AniList responde 404 quando o ID não existe
                return None
            corpo = await resp.json(content_type=None)
            if resp.status != 200 or corpo.get("errors"):
                raise ErroServicoExterno(f"AniList {resp.status}: {corpo.get('errors')}")
            return corpo["data"]

    async def _buscar_por_id(self, mal_id: int) -> dict | None:
        data = await self._anilist(QUERY_ID, {"id": mal_id})
        return data["Media"] if data else None

    async def _buscar_por_nome(self, texto: str) -> list[dict]:
        data = await self._anilist(QUERY_BUSCA, {"busca": texto})
        if not data:
            return []
        return [m for m in data["Page"]["media"] if m.get("idMal")]  # sem idMal não dá pra rastrear

    @staticmethod
    def _rotulo(m: dict) -> str:
        titulo = m["title"]["english"] or m["title"]["romaji"]
        ano = (m.get("startDate") or {}).get("year")
        return f"{titulo} ({ano})" if ano else titulo

    # ---- Autocomplete ----
    async def _autocomplete_anime(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        current = current.strip()
        if len(current) < 2:
            return []
        try:
            if current.isdecimal():
                m = await self._buscar_por_id(int(current))
                itens = [m] if m and m.get("idMal") else []
            else:
                itens = await self._buscar_por_nome(current)
        except Exception as e:
            erros.registrar(e, "autocomplete da roleta")
            return []
        return [
            app_commands.Choice(name=self._rotulo(m)[:100], value=str(m["idMal"]))
            for m in itens
        ][:25]

    # ---- /adicionar_roleta ----
    @app_commands.command(
        name="adicionar_roleta",
        description="Indique um anime para alguém: quando a pessoa completar, ela ganha flingers."
    )
    @app_commands.describe(
        usuario="Quem vai receber a indicação",
        anime="Nome do anime (escolha na lista) ou o ID dele no MyAnimeList",
    )
    @app_commands.autocomplete(anime=_autocomplete_anime)
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, COOLDOWN_INDICAR_SEG, key=lambda i: i.user.id)
    async def adicionar_roleta(
        self, interaction: discord.Interaction, usuario: discord.Member, anime: str
    ):
        guild_id = interaction.guild_id

        if usuario.bot:
            await interaction.response.send_message("Bots não assistem anime. 🤖", ephemeral=True)
            return
        if usuario.id == interaction.user.id:
            await interaction.response.send_message(
                "A roleta é para indicar animes para **outras** pessoas.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)

        # 1) o indicado precisa existir nos flingers e ter conta do MAL vinculada
        if not await asyncio.to_thread(_usuario_registrado, usuario.id, guild_id):
            await interaction.followup.send(
                f"⚠️ {usuario.mention} não está registrado neste servidor (`/registrar`).",
                ephemeral=True,
            )
            return
        contas = await asyncio.to_thread(_contas_do_discord, usuario.id, guild_id)
        if not contas:
            await interaction.followup.send(
                f"⚠️ {usuario.mention} não tem conta do MAL/AniList vinculada. "
                "Ela precisa usar o `/mal_entrar` primeiro.",
                ephemeral=True,
            )
            return
        mal_username = contas[0]  # se tiver mais de uma conta vinculada, usa a primeira

        # 2) resolve o anime: número = ID do MAL; texto = melhor resultado da busca
        anime = anime.strip()
        try:
            if anime.isdecimal():
                media = await self._buscar_por_id(int(anime))
            else:
                resultados = await self._buscar_por_nome(anime)
                media = resultados[0] if resultados else None
        except Exception as e:
            erros.registrar(e, "Erro AniList")
            await interaction.followup.send(
                "⚠️ Não consegui falar com o AniList agora. Tente de novo em instantes.",
                ephemeral=True,
            )
            return

        if media is None or not media.get("idMal"):
            await interaction.followup.send(
                "❌ Não encontrei esse anime. Tente outro nome ou use o **ID do MyAnimeList** "
                "(o número na URL: `myanimelist.net/anime/`**`ID`**`/...`).",
                ephemeral=True,
            )
            return

        if media.get("status") in ("NOT_YET_RELEASED", "RELEASING"):
            await interaction.followup.send(
                f"⏳ **{self._rotulo(media)}** ainda não terminou de sair, então não dá para "
                "completá-lo. Indique um anime já finalizado.",
                ephemeral=True,
            )
            return

        # a recompensa é calculada por episódios × duração: sem isso não há como pagar
        if not media.get("episodes") or not media.get("duration"):
            await interaction.followup.send(
                f"❌ O AniList não informa os episódios ou a duração de **{self._rotulo(media)}**, "
                "então não dá para calcular a recompensa. Indique outro anime.",
                ephemeral=True,
            )
            return

        # 3) se já está completed na lista, a quest nunca pagaria
        if await asyncio.to_thread(_ja_completou, mal_username, media["idMal"]):
            await interaction.followup.send(
                f"❌ **{mal_username}** já completou **{self._rotulo(media)}**.", ephemeral=True
            )
            return

        # 4) recompensa e prazo pela mesma fórmula das quests (sem recusas)
        minutos, recompensa, prazo, _ = _calcular_oferta(media, 0)

        expira, motivo = await asyncio.to_thread(
            _criar_roleta, usuario.id, guild_id, mal_username, media,
            minutos, recompensa, prazo,
        )
        if expira is None:
            texto = {
                "repetida": f"❌ {usuario.mention} já tem essa indicação ativa.",
                "limite": f"❌ {usuario.mention} já tem {MAX_ROLETA_ATIVAS} indicações da roleta pendentes.",
            }[motivo]
            await interaction.followup.send(texto, ephemeral=True)
            return

        titulo = media["title"]["english"] or media["title"]["romaji"]
        await interaction.followup.send("✅ Indicação enviada!", ephemeral=True)
        try:
            await interaction.channel.send(
                f"🎰 {interaction.user.mention} indicou **{titulo}** para {usuario.mention}!\n"
                f"Complete no MAL até {_fmt_data(expira)} para ganhar **{recompensa}** flingers."
            )
        except discord.NotFound:
            pass  # mensagem já apagada
        except discord.HTTPException as e:
            erros.registrar(e, "ao avisar da indicação da roleta")
        print(f"[Roleta] {interaction.user} indicou '{titulo}' para {usuario} (guild {guild_id}).")

    # ---- /mural_roleta ----
    @app_commands.command(
        name="mural_roleta",
        description="Veja as indicações da roleta de um mês e o progresso de cada pessoa."
    )
    @app_commands.describe(
        mes="Mês das indicações (padrão: mês atual)",
        ano="Ano das indicações (padrão: ano atual)",
    )
    @app_commands.choices(mes=[
        app_commands.Choice(name=nome, value=i) for i, nome in enumerate(MESES, start=1)
    ])
    @app_commands.guild_only()
    async def mural_roleta(
        self,
        interaction: discord.Interaction,
        mes: app_commands.Choice[int] | None = None,
        ano: app_commands.Range[int, 2020, 2100] | None = None,
    ):
        await interaction.response.defer()
        hoje = datetime.now(FUSO)
        m = mes.value if mes else hoje.month
        a = ano if ano else hoje.year

        linhas = await asyncio.to_thread(_mural_roleta, interaction.guild_id, a, m)
        view = MuralRoletaView(interaction.guild_id, interaction.user.id, a, m, linhas)
        await interaction.followup.send(view=view, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: commands.Bot):
    await bot.add_cog(RoletaCog(bot))