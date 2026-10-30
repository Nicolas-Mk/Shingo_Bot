"""
Raid mensal de mangá: todo dia RAID_DIA_INICIO (fuso RAID_TZ) o bot publica no canal do MAL
Tracker um mangá famoso e bom que a maioria do servidor ainda não leu. Todo mundo pode entrar,
SÓ nos RAID_DIAS_INSCRICAO dias a partir do início; depois as inscrições fecham. Cada
participante tem um prazo individual para concluir. Tabelas próprias (manga_raids e
manga_raid_participantes): não ocupa vaga de MAX_QUESTS_ATIVAS_MANGA nem mexe no cooldown.

O dia de início padrão (15) é diferente do da raid de anime (dia 1) para as duas não saírem juntas.
"""
import asyncio
import random
import sqlite3
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.utils.anime_utils import (
    CHAVE_CANAL_MAL,
    DB_PATH,
    INTERVALO_FALLBACK_MIN,
    POR_PAGINA,
    REGISTRO_COL_GUILD,
    REGISTRO_COL_USERNAME,
    REGISTRO_TABELA,
    TABLE,
    _agora,
    _canal_mal,
    _fmt_data,
    _mal_do_discord,
    _mal_registrado_no_servidor,
    _status_do_snapshot,
    _usuario_registrado,
)
from cogs.utils.manga_utils import (
    STATUS_IGNORADOS_MANGA,
    TIPO_MAL,
    MangaUtils,
    _calcular_oferta_manga,
    _embed_quest_manga,
    _ids_lidos,
)

# ----------------------------- CONFIGURAÇÃO -----------------------------
COR_RAID = 0xE74C3C
RAID_TZ = "America/Sao_Paulo"
RAID_DIA_INICIO = 15            # dia do mês em que a raid sai (a de anime sai no dia 1)
RAID_DIAS_INSCRICAO = 2         # inscrições abertas por esses dias a partir do início
RAID_RETRY_MIN = 30
INTERVALO_RAID_MIN = 5
RAID_FORMATO = "MANGA"
RAID_VOL_MIN, RAID_VOL_MAX = 3, 12
RAID_NOTA_MIN = 75              # nota do AniList ESTRITAMENTE acima disso (mangá costuma ter nota mais alta)
RAID_POPULARIDADE_MIN = 30000   # nº de usuários com o mangá na lista do AniList (ajuste ao gosto)
RAID_POPULARIDADE_MAX = None    # teto de popularidade (None = sem teto). Ex.: 300000
RAID_MAX_FRACAO_VISTOS = 0.5    # só entra se menos de 50% do servidor já leu
RAID_ANO_MAX = None             # ano de estreia máximo, inclusive (None = sem limite)
RAID_MAX_PAGINAS = 6
RAID_MULT = 1.5
CHAVE_MODULO_RAID = "modulo_raid_manga_ativo"


# ------------------------------- BANCO ---------------------------------
# manga_raids: aberta -> encerrada. manga_raids.expira_em = fim das INSCRIÇÕES.
# manga_raid_participantes: aceita -> completa | vencida (prazo individual).

def _mes_local() -> tuple[str, int]:
    agora = datetime.now(ZoneInfo(RAID_TZ))
    return agora.strftime("%Y-%m"), agora.day


def _fim_inscricoes_iso() -> str:
    """Fim das inscrições da raid do mês atual (UTC ISO): RAID_DIAS_INSCRICAO dias após o início do dia RAID_DIA_INICIO."""
    tz = ZoneInfo(RAID_TZ)
    agora = datetime.now(tz)
    inicio = datetime(agora.year, agora.month, RAID_DIA_INICIO, tzinfo=tz)
    fim = inicio + timedelta(days=RAID_DIAS_INSCRICAO)
    return fim.astimezone(timezone.utc).isoformat(timespec="seconds")


def _fim_inscricoes_manual_iso() -> str:
    """Raid publicada na mão fora da janela: contada a partir de agora."""
    return (datetime.now(timezone.utc) + timedelta(days=RAID_DIAS_INSCRICAO)).isoformat(timespec="seconds")


def _contagem_vistos(guild_id: int) -> tuple[Counter, int]:
    """
    (quantos usuários do servidor já leram cada mal_id, total de usuários com lista de mangá
    sincronizada). Tudo menos plan_to_read conta como lido. Bloqueante.
    """
    contagem: Counter = Counter()
    total = 0
    with sqlite3.connect(DB_PATH) as conn:
        if REGISTRO_TABELA:
            usernames = [r[0] for r in conn.execute(
                f"SELECT DISTINCT {REGISTRO_COL_USERNAME} FROM {REGISTRO_TABELA} "
                f"WHERE {REGISTRO_COL_GUILD} = ?", (guild_id,)
            ).fetchall()]
        else:
            usernames = [r[0] for r in conn.execute(
                f"SELECT DISTINCT username FROM {TABLE} WHERE tipo = ?", (TIPO_MAL,)
            ).fetchall()]

        for username in usernames:
            rows = conn.execute(
                f"SELECT item_id, snapshot FROM {TABLE} "
                "WHERE username = ? COLLATE NOCASE AND tipo = ?", (username, TIPO_MAL)
            ).fetchall()
            if not rows:
                continue  # lista de mangá nunca sincronizada: não entra na conta
            total += 1
            for item_id, snapshot in rows:
                if _status_do_snapshot(snapshot) in STATUS_IGNORADOS_MANGA:
                    continue
                try:
                    contagem[int(item_id)] += 1
                except (TypeError, ValueError):
                    continue
    conn.close()
    return contagem, total


def _mal_ids_raids(guild_id: int) -> list[int]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT mal_id FROM manga_raids WHERE guild_id = ?", (guild_id,)
        ).fetchall()
    conn.close()
    return [int(r[0]) for r in rows]


def _guildas_com_raid_devida(mes: str) -> list[tuple[int, int]]:
    """(guild_id, canal_id) com canal_mal, módulo ativo e SEM raid de mangá neste mês."""
    devidos = []
    with sqlite3.connect(DB_PATH) as conn:
        canais = conn.execute(
            "SELECT guild_id, CAST(valor AS INTEGER) FROM guild_config WHERE chave = ?",
            (CHAVE_CANAL_MAL,),
        ).fetchall()
        for guild_id, canal_id in canais:
            if not canal_id:
                continue
            modulo = conn.execute(
                "SELECT valor FROM guild_config WHERE guild_id = ? AND chave = ?",
                (guild_id, CHAVE_MODULO_RAID),
            ).fetchone()
            if modulo is not None and int(modulo[0]) == 0:
                continue
            ja = conn.execute(
                "SELECT 1 FROM manga_raids WHERE guild_id = ? AND mes = ?", (guild_id, mes)
            ).fetchone()
            if ja is None:
                devidos.append((guild_id, canal_id))
    conn.close()
    return devidos


def _registrar_raid(guild_id: int, canal_id: int, message_id: int, mes: str, manga: dict,
                    volumes: int, recompensa: int, prazo: int, expira_em: str
                    ) -> list[tuple[int, int]]:
    """Registra a raid e encerra as anteriores ainda abertas. Retorna [(canal_id, message_id)]."""
    titulo = manga["title"]["english"] or manga["title"]["romaji"]
    conn = sqlite3.connect(DB_PATH)
    try:
        anteriores = conn.execute(
            "SELECT canal_id, message_id FROM manga_raids WHERE guild_id = ? AND status = 'aberta'",
            (guild_id,),
        ).fetchall()
        conn.execute(
            "UPDATE manga_raids SET status = 'encerrada' WHERE guild_id = ? AND status = 'aberta'",
            (guild_id,),
        )
        conn.execute(
            "INSERT INTO manga_raids "
            "(guild_id, canal_id, message_id, mes, mal_id, titulo, formato, volumes, recompensa, "
            " prazo_dias, status, criada_em, expira_em) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'aberta', ?, ?)",
            (guild_id, canal_id, message_id, mes, manga["idMal"], titulo, manga["format"],
             volumes, recompensa, prazo, _agora(), expira_em),
        )
        conn.commit()
        return anteriores
    finally:
        conn.close()


def _raids_para_encerrar() -> list[tuple[int, int]]:
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT id, canal_id, message_id FROM manga_raids "
            "WHERE status = 'aberta' AND expira_em <= ?", (_agora(),)
        ).fetchall()
        for rid, _, _ in rows:
            conn.execute("UPDATE manga_raids SET status = 'encerrada' WHERE id = ?", (rid,))
        conn.commit()
        return [(c, m) for _, c, m in rows]
    finally:
        conn.close()


def _limpar_raids_do_mes(guild_id: int, mes: str) -> list[tuple[int, int]]:
    """SÓ PARA TESTES: apaga as raids de mangá do mês (e participantes). Não estorna flingers."""
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT id, canal_id, message_id FROM manga_raids WHERE guild_id = ? AND mes = ?",
            (guild_id, mes),
        ).fetchall()
        for rid, _, _ in rows:
            conn.execute("DELETE FROM manga_raid_participantes WHERE raid_id = ?", (rid,))
            conn.execute("DELETE FROM manga_raids WHERE id = ?", (rid,))
        conn.commit()
        return [(c, m) for _, c, m in rows]
    finally:
        conn.close()


def _raid_aberta(message_id: int) -> int | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT mal_id FROM manga_raids "
            "WHERE message_id = ? AND status = 'aberta' AND expira_em > ?",
            (message_id, _agora()),
        ).fetchone()
    conn.close()
    return int(row[0]) if row else None


def _participar_raid_db(message_id: int, discord_id: int, guild_id: int,
                        mal_username: str) -> tuple[str, dict | None]:
    """Inscreve o usuário (só com inscrições abertas). Retorna ("ok", info) ou ("indisponivel"|"repetida", None)."""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute(
            "SELECT id, titulo, recompensa, prazo_dias FROM manga_raids "
            "WHERE message_id = ? AND guild_id = ? AND status = 'aberta' AND expira_em > ?",
            (message_id, guild_id, _agora()),
        ).fetchone()
        if not r:
            return "indisponivel", None
        rid, titulo, recompensa, prazo = r

        if conn.execute(
            "SELECT 1 FROM manga_raid_participantes WHERE raid_id = ? AND discord_id = ?",
            (rid, discord_id),
        ).fetchone():
            return "repetida", None

        agora = datetime.now(timezone.utc)
        agora_iso = agora.isoformat(timespec="seconds")
        expira = (agora + timedelta(days=prazo)).isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO manga_raid_participantes "
            "(raid_id, discord_id, guild_id, mal_username, status, entrou_em, expira_em) "
            "VALUES (?, ?, ?, ?, 'aceita', ?, ?)",
            (rid, discord_id, guild_id, mal_username, agora_iso, expira),
        )
        conn.commit()
        return "ok", {"titulo": titulo, "recompensa": recompensa, "expira": expira}
    finally:
        conn.close()


def _verificar_raids() -> tuple[list[dict], list[dict]]:
    """Completou dentro do prazo individual -> credita; prazo estourado -> vencida. Bloqueante."""
    pagas, vencidas = [], []
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        parts = conn.execute(
            "SELECT p.id, p.discord_id, p.guild_id, p.mal_username, r.mal_id, r.titulo, "
            "r.recompensa, p.entrou_em, p.expira_em "
            "FROM manga_raid_participantes p JOIN manga_raids r ON r.id = p.raid_id "
            "WHERE p.status = 'aceita'"
        ).fetchall()
        agora = _agora()

        for (pid, discord_id, guild_id, username, mal_id, titulo, recompensa,
             entrou_em, expira_em) in parts:
            row = conn.execute(
                f"SELECT snapshot, updated_at FROM {TABLE} "
                "WHERE username = ? COLLATE NOCASE AND tipo = ? AND item_id = ?",
                (username, TIPO_MAL, int(mal_id)),
            ).fetchone()

            completo, atualizado = False, None
            if row:
                snapshot, atualizado = row
                completo = _status_do_snapshot(snapshot) == "completed"
                if completo and atualizado and entrou_em and atualizado < entrou_em:
                    completo = False
            no_prazo = not (expira_em and atualizado and atualizado > expira_em)

            if completo and no_prazo:
                cur = conn.execute(
                    "UPDATE manga_raid_participantes SET status = 'completa', concluida_em = ? "
                    "WHERE id = ? AND status = 'aceita'", (agora, pid)
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    continue
                cur = conn.execute(
                    "UPDATE usuarios SET flingers = flingers + ? WHERE id = ? AND guild_id = ?",
                    (recompensa, discord_id, guild_id),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    print(f"[MangaRaid] Participação {pid}: usuário {discord_id} não encontrado "
                          f"na guild {guild_id}, flingers não creditados")
                    continue
                conn.commit()
                pagas.append({"discord_id": discord_id, "guild_id": guild_id,
                              "titulo": titulo, "recompensa": recompensa})

            elif expira_em and agora > expira_em:
                cur = conn.execute(
                    "UPDATE manga_raid_participantes SET status = 'vencida' "
                    "WHERE id = ? AND status = 'aceita'", (pid,)
                )
                conn.commit()
                if cur.rowcount == 1:
                    vencidas.append({"discord_id": discord_id, "titulo": titulo})
    finally:
        conn.close()
    return pagas, vencidas


# ------------------------------ EMBEDS ---------------------------------
def _embed_raid(manga: dict, volumes: int, recompensa: int, prazo: int,
                fim_iso: str, nao_viu_pct: float | None) -> discord.Embed:
    titulo = manga["title"]["english"] or manga["title"]["romaji"]
    embed = _embed_quest_manga(manga, volumes, recompensa, prazo, None, 1.0, 0)
    embed.title = f"⚔️ RAID de mangá do mês: {titulo}"
    embed.color = COR_RAID
    if manga.get("popularity"):
        embed.add_field(
            name="🔥 Popularidade",
            value=f"{manga['popularity']:,}".replace(",", ".") + " usuários",
            inline=True,
        )
    if nao_viu_pct is not None:
        embed.add_field(name="👥 Ainda não leram", value=f"{nao_viu_pct:.0f}% do servidor", inline=True)
    fim_ts = int(datetime.fromisoformat(fim_iso).timestamp())
    embed.add_field(
        name="🗓️ Inscrições",
        value=f"até <t:{fim_ts}:f> (<t:{fim_ts}:R>)",
        inline=True,
    )
    embed.set_footer(
        text=f"Inscrições só por {RAID_DIAS_INSCRICAO} dias • "
             "não ocupa vaga de quest • sem limite de participantes"
    )
    return embed


# -------------------------------- VIEWS --------------------------------
class MangaRaidView(discord.ui.View):
    """Botão persistente da raid (timeout=None + custom_id fixo, registrado no cog_load)."""

    def __init__(self, cog: "MangaRaidCog"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Participar da raid", style=discord.ButtonStyle.danger,
                       emoji="⚔️", custom_id="manga_raid:participar")
    async def participar(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog._clicou_raid(interaction)


class MangaRaidUsuarioMalModal(discord.ui.Modal, title="Participar da raid de mangá"):
    usuario = discord.ui.TextInput(
        label="Seu usuário do MAL",
        placeholder="O mesmo do /mal_entrar",
        max_length=64,
    )

    def __init__(self, cog: "MangaRaidCog", message: discord.Message):
        super().__init__()
        self.cog = cog
        self.message = message

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog._participar_raid(interaction, self.message, self.usuario.value.strip())


# -------------------------------- COG ----------------------------------
class MangaRaidCog(commands.Cog):
    """Raid mensal de mangá: um mangá famoso e bom que a maioria do servidor ainda não leu."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.util = MangaUtils(bot)
        self.view_raid: MangaRaidView | None = None
        self._raid_retry: dict[int, float] = {}
        self._lock_verificacao = asyncio.Lock()

    async def cog_load(self):
        await self.util.iniciar()
        self.view_raid = MangaRaidView(self)
        self.bot.add_view(self.view_raid)
        self.raids_mensais.start()
        self.verificar_raids_fallback.start()

    async def cog_unload(self):
        self.raids_mensais.cancel()
        self.verificar_raids_fallback.cancel()
        await self.util.fechar()

    # ---- Verificação das raids ----
    @commands.Cog.listener("on_mal_ciclo_concluido")
    async def _apos_ciclo_mal(self):
        await self._rodar_verificacao()

    @tasks.loop(minutes=INTERVALO_FALLBACK_MIN)
    async def verificar_raids_fallback(self):
        await self._rodar_verificacao()

    @verificar_raids_fallback.before_loop
    async def _antes_da_verificacao(self):
        await self.bot.wait_until_ready()

    async def _rodar_verificacao(self):
        async with self._lock_verificacao:
            await self._verificar_raids_e_avisar()

    async def _verificar_raids_e_avisar(self):
        try:
            pagas, vencidas = await asyncio.to_thread(_verificar_raids)
        except Exception as e:
            print(f"[MangaRaid] Erro na verificação: {e}")
            return
        for q in pagas:
            print(f"[MangaRaid] {q['discord_id']} completou '{q['titulo']}' (+{q['recompensa']})")
            await self.util.dm(
                q["discord_id"],
                f"⚔️ **Raid concluída!** Você leu **{q['titulo']}** "
                f"e ganhou **{q['recompensa']}** flingers."
            )
            await self.util.avisar_canal(
                q["guild_id"],
                f"⚔️ <@{q['discord_id']}> concluiu a raid de mangá **{q['titulo']}** "
                f"e ganhou **{q['recompensa']}** flingers!"
            )
        for q in vencidas:
            await self.util.dm(
                q["discord_id"],
                f"⌛ O prazo da raid de mangá **{q['titulo']}** acabou. Fica para a próxima!"
            )

    # ---- Loop de publicação/encerramento ----
    @tasks.loop(minutes=INTERVALO_RAID_MIN)
    async def raids_mensais(self):
        # 1) fecha as raids cujas inscrições acabaram (tira o botão da mensagem)
        try:
            for canal_id, msg_id in await asyncio.to_thread(_raids_para_encerrar):
                await self._marcar_raid_encerrada(canal_id, msg_id)
        except Exception as e:
            print(f"[MangaRaid] Erro ao encerrar raids: {e}")

        # 2) publica a do mês, só dentro da janela [RAID_DIA_INICIO, RAID_DIA_INICIO + DIAS).
        # Se o bot estava offline no primeiro dia, ainda publica no seguinte, com menos tempo.
        mes, dia = _mes_local()
        if not (RAID_DIA_INICIO <= dia < RAID_DIA_INICIO + RAID_DIAS_INSCRICAO):
            return
        try:
            devidos = await asyncio.to_thread(_guildas_com_raid_devida, mes)
        except Exception as e:
            print(f"[MangaRaid] Erro ao ver raids devidas: {e}")
            return
        agora = time.time()
        for guild_id, canal_id in devidos:
            if self._raid_retry.get(guild_id, 0) > agora:
                continue
            try:
                ok = await self._publicar_raid(guild_id, canal_id, mes)
            except Exception as e:
                print(f"[MangaRaid] Erro ao publicar raid (guild {guild_id}): {e}")
                ok = False
            if not ok:
                self._raid_retry[guild_id] = agora + RAID_RETRY_MIN * 60

    @raids_mensais.before_loop
    async def _antes_das_raids(self):
        await self.bot.wait_until_ready()

    # ---- Sorteio ----
    async def _avaliar_raid(self, guild_id: int, *, nota_min: int | None = None,
                            pop_min: int | None = None, pop_max: int | None = None,
                            vol_min: int | None = None, vol_max: int | None = None,
                            max_vistos: float | None = None,
                            ano_max: int | None = None, paginas: int | None = None,
                            ignorar_historico: bool = False,
                            permitir_sequencias: bool = False) -> dict:
        """
        Aplica os critérios da raid e devolve o resultado completo (usado pelo sorteio real
        e pelo /manga_raid_teste). Parâmetros None usam as constantes RAID_*.
        Nota, popularidade, volumes, status FINISHED e "já foi raid" são filtrados pelo
        próprio AniList; aqui ficam prequel pendente e fração do servidor que já leu.
        """
        nota_min = RAID_NOTA_MIN if nota_min is None else nota_min
        pop_min = RAID_POPULARIDADE_MIN if pop_min is None else pop_min
        pop_max = RAID_POPULARIDADE_MAX if pop_max is None else pop_max
        vol_min = RAID_VOL_MIN if vol_min is None else vol_min
        vol_max = RAID_VOL_MAX if vol_max is None else vol_max
        max_vistos = RAID_MAX_FRACAO_VISTOS if max_vistos is None else max_vistos
        paginas = RAID_MAX_PAGINAS if paginas is None else paginas
        ano_max = RAID_ANO_MAX if ano_max is None else ano_max

        contagem, total = await asyncio.to_thread(_contagem_vistos, guild_id)
        excluir = [] if ignorar_historico else await asyncio.to_thread(_mal_ids_raids, guild_id)
        base = {
            "ids": excluir,
            "format": RAID_FORMATO,
            "status": "FINISHED",
            "minVol": vol_min - 1,
            "maxVol": vol_max + 1,
            "minPop": pop_min,
            "minScore": nota_min,
            "perPage": POR_PAGINA,
        }
        if pop_max is not None:
            base["maxPop"] = pop_max
        if ano_max is not None:
            base["startMax"] = (ano_max + 1) * 10000
        candidatos: list[dict] = []
        for pagina in range(1, paginas + 1):
            resp = await self.util.consulta({**base, "page": pagina})
            candidatos.extend(resp["media"])
            if not resp["pageInfo"]["hasNextPage"]:
                break

        validos: list[tuple[dict, float | None]] = []
        quase: list[tuple[dict, float]] = []
        descartes = {"dados_incompletos": 0, "prequel_pendente": 0, "muito_visto": 0}
        for a in candidatos:
            if a.get("idMal") is None or not a.get("volumes"):
                descartes["dados_incompletos"] += 1
                continue
            if not permitir_sequencias and self.util.prequel_pendente(a, set()):
                descartes["prequel_pendente"] += 1
                continue
            fracao_vista = (contagem[a["idMal"]] / total) if total else None
            if fracao_vista is not None and fracao_vista >= max_vistos:
                descartes["muito_visto"] += 1
                quase.append((a, fracao_vista * 100))
                continue
            nao_viu = (1 - fracao_vista) * 100 if fracao_vista is not None else None
            validos.append((a, nao_viu))

        return {
            "params": {
                "nota_min": nota_min, "pop_min": pop_min, "pop_max": pop_max, "vol_min": vol_min,
                "vol_max": vol_max, "max_vistos": max_vistos, "ano_max": ano_max, "paginas": paginas,
                "ignorar_historico": ignorar_historico,
                "permitir_sequencias": permitir_sequencias,
            },
            "candidatos": len(candidatos),
            "total_usuarios": total,
            "historico": len(excluir),
            "descartes": descartes,
            "validos": validos,
            "quase": quase,
        }

    async def _sortear_raid(self, guild_id: int) -> tuple[dict, float | None] | None:
        r = await self._avaliar_raid(guild_id)
        print(f"[MangaRaid] guild {guild_id}: {r['candidatos']} candidatos, "
              f"{len(r['validos'])} válidos, {r['total_usuarios']} usuários na conta, "
              f"descartes: {r['descartes']}")
        if not r["validos"]:
            return None
        return random.choice(r["validos"])

    async def _publicar_raid(self, guild_id: int, canal_id: int, mes: str,
                             fim_iso: str | None = None) -> bool:
        """`fim_iso` só é passado pelo comando manual; no automático vale _fim_inscricoes_iso()."""
        canal = await self.util.canal(canal_id)
        if canal is None:
            print(f"[MangaRaid] canal {canal_id} inacessível (guild {guild_id})")
            return False

        sorteio = await self._sortear_raid(guild_id)
        if sorteio is None:
            print(f"[MangaRaid] nenhum mangá atende aos critérios (guild {guild_id})")
            return False
        manga, nao_viu = sorteio

        volumes, recompensa, prazo, _ = _calcular_oferta_manga(manga, 0)
        recompensa = round(recompensa * RAID_MULT)
        fim = fim_iso or _fim_inscricoes_iso()
        embed = _embed_raid(manga, volumes, recompensa, prazo, fim, nao_viu)

        try:
            msg = await canal.send(embed=embed, view=self.view_raid)
        except discord.HTTPException as e:
            print(f"[MangaRaid] não consegui postar em {canal_id}: {e}")
            return False

        anteriores = await asyncio.to_thread(
            _registrar_raid, guild_id, canal_id, msg.id, mes, manga,
            volumes, recompensa, prazo, fim
        )
        print(f"[MangaRaid] publicada (guild {guild_id}): {manga['idMal']} '{embed.title}'")
        for canal_ant, msg_ant in anteriores:
            await self._marcar_raid_encerrada(canal_ant, msg_ant)
        return True

    async def _marcar_raid_encerrada(self, canal_id: int, message_id: int):
        canal = await self.util.canal(canal_id)
        if canal is None:
            return
        try:
            msg = await canal.fetch_message(message_id)
            kwargs = {"view": None}
            if msg.embeds:
                embed = msg.embeds[0].copy()
                embed.color = 0x95A5A6
                embed.set_footer(
                    text="🏁 Inscrições encerradas. Quem entrou ainda pode concluir dentro do prazo."
                )
                kwargs["embed"] = embed
            await msg.edit(**kwargs)
        except discord.HTTPException:
            pass

    # ---- Inscrição ----
    async def _clicou_raid(self, interaction: discord.Interaction):
        username = await asyncio.to_thread(_mal_do_discord, interaction.user.id, interaction.guild_id)
        if username:
            await self._participar_raid(interaction, interaction.message, username)
        else:
            await interaction.response.send_modal(MangaRaidUsuarioMalModal(self, interaction.message))

    async def _participar_raid(self, interaction: discord.Interaction,
                               message: discord.Message, username: str):
        discord_id = interaction.user.id
        guild_id = interaction.guild_id
        await interaction.response.defer(ephemeral=True)

        async def responder(texto: str):
            await interaction.followup.send(texto, ephemeral=True)

        encerrada = (f"⌛ As inscrições dessa raid já encerraram "
                     f"(só valem por {RAID_DIAS_INSCRICAO} dias).")

        if not await asyncio.to_thread(_usuario_registrado, discord_id, guild_id):
            await responder("⚠️ Você precisa estar registrado neste servidor. Use `/registrar`.")
            return
        if not await asyncio.to_thread(_mal_registrado_no_servidor, username, guild_id):
            await responder(f"❌ **{username}** não está registrado neste servidor. Use o `/mal_entrar`.")
            return

        mal_id = await asyncio.to_thread(_raid_aberta, message.id)
        if mal_id is None:
            await responder(encerrada)
            return

        ids, total_lista, _ = await asyncio.to_thread(_ids_lidos, username)
        if total_lista == 0:
            await responder(
                f"❌ Não encontrei a lista de mangás de **{username}** no banco. "
                "Ele está registrado no `/mal_entrar`?"
            )
            return
        if mal_id in ids:
            await responder(
                "📖 Esse mangá já está na sua lista do MAL (fora do plan to read), "
                "então não vale para a raid. Fica para a próxima!"
            )
            return

        resultado, info = await asyncio.to_thread(
            _participar_raid_db, message.id, discord_id, guild_id, username
        )
        if resultado == "indisponivel":
            await responder(encerrada)
        elif resultado == "repetida":
            await responder("⚔️ Você já está participando dessa raid.")
        else:
            await responder(
                f"⚔️ Você entrou na raid! **{info['titulo']}** vale **{info['recompensa']}** flingers. "
                f"Marque como Completed no MAL até {_fmt_data(info['expira'])}. "
                "Ela não ocupa vaga das suas quests."
            )

    # ---- /manga_raid_agora (admin) ----
    @app_commands.command(
        name="manga_raid_agora",
        description="[Admin] Publica a raid de mangá do mês agora (inscrições abertas por 2 dias)."
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def manga_raid_agora(self, interaction: discord.Interaction):
        canal_id = await asyncio.to_thread(_canal_mal, interaction.guild_id)
        if not canal_id:
            await interaction.response.send_message(
                "⚠️ Configure o canal do MAL Tracker com `/config_canal` primeiro.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        mes, _ = _mes_local()
        ok = await self._publicar_raid(
            interaction.guild_id, canal_id, mes, fim_iso=_fim_inscricoes_manual_iso()
        )
        await interaction.followup.send(
            f"✅ Raid publicada. Inscrições abertas por {RAID_DIAS_INSCRICAO} dias a partir de agora."
            if ok else
            "⚠️ Nenhum mangá atende aos critérios agora (ou o canal está inacessível). "
            "Use `/manga_raid_teste` para ver onde os candidatos estão caindo.",
            ephemeral=True
        )

    # ---- /manga_raid_teste (admin): simula o sorteio sem publicar nem salvar nada ----
    @app_commands.command(
        name="manga_raid_teste",
        description="[Admin] Simula o sorteio da raid de mangá com parâmetros ajustáveis. Nada é publicado nem salvo."
    )
    @app_commands.describe(
        nota_min=f"Nota mínima do AniList, estritamente acima (padrão {RAID_NOTA_MIN})",
        popularidade_min=f"Popularidade mínima no AniList (padrão {RAID_POPULARIDADE_MIN})",
        popularidade_max="Popularidade máxima no AniList, corta os famosos demais (padrão: sem teto)",
        vols_min=f"Mínimo de volumes (padrão {RAID_VOL_MIN})",
        vols_max=f"Máximo de volumes (padrão {RAID_VOL_MAX})",
        ano_max="Ano de estreia máximo, inclusive (padrão: sem limite)",
        max_vistos_pct=f"Descarta se esse % ou mais do servidor já leu (padrão {int(RAID_MAX_FRACAO_VISTOS * 100)})",
        paginas=f"Páginas de 50 candidatos a baixar (padrão {RAID_MAX_PAGINAS})",
        permitir_sequencias="Aceitar mangás com prequel/série principal (padrão: não)",
        incluir_repetidos="Ignorar o histórico e permitir mangás que já foram raid (padrão: não)",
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
        ano_max: Optional[app_commands.Range[int, 1950, 2100]] = None,
        paginas: Optional[app_commands.Range[int, 1, 10]] = None,
        permitir_sequencias: bool = False,
        incluir_repetidos: bool = False,
    ):
        await interaction.response.defer(ephemeral=True)
        try:
            r = await self._avaliar_raid(
                interaction.guild_id,
                nota_min=nota_min,
                pop_min=popularidade_min,
                pop_max=popularidade_max,
                vol_min=vols_min,
                vol_max=vols_max,
                max_vistos=(max_vistos_pct / 100) if max_vistos_pct is not None else None,
                ano_max=ano_max,
                paginas=paginas,
                ignorar_historico=incluir_repetidos,
                permitir_sequencias=permitir_sequencias,
            )
        except Exception as e:
            print(f"[MangaRaid] Erro no teste: {e}")
            await interaction.followup.send(
                f"⚠️ Erro ao consultar o AniList: `{e}`", ephemeral=True
            )
            return

        p = r["params"]
        d = r["descartes"]
        validos = r["validos"]

        def nome(a: dict) -> str:
            return (a["title"]["english"] or a["title"]["romaji"])[:38]

        def pop(a: dict) -> str:
            return f"{a.get('popularity') or 0:,}".replace(",", ".")

        historico_txt = ("ignorado" if p["ignorar_historico"]
                         else str(r["historico"]) + " já usados")

        embed = discord.Embed(
            title="🧪 Teste da raid de mangá",
            description="Simulação: nada foi publicado nem salvo.",
            color=COR_RAID,
        )
        embed.add_field(
            name="⚙️ Parâmetros usados",
            value=(
                f"Nota > **{p['nota_min']}** • Popularidade > **{p['pop_min']:,}**".replace(",", ".")
                + (f" e < **{p['pop_max']:,}**".replace(",", ".") if p["pop_max"] else " (sem teto)") + "\n"
                f"Volumes: **{p['vol_min']}–{p['vol_max']}** • Formato: **{RAID_FORMATO}** • "
                f"Estreia: **{'até ' + str(p['ano_max']) if p['ano_max'] else 'qualquer ano'}**\n"
                f"Descarta se ≥ **{p['max_vistos'] * 100:.0f}%** do servidor já leu\n"
                f"Páginas: **{p['paginas']}** • Sequências: **{'sim' if p['permitir_sequencias'] else 'não'}** "
                f"• Histórico: **{historico_txt}**"
            ),
            inline=False,
        )
        if p["pop_max"] is not None and p["pop_max"] <= p["pop_min"]:
            embed.add_field(
                name="⚠️ Faixa de popularidade vazia",
                value="O teto é menor ou igual ao piso, então o AniList não devolve nada.",
                inline=False,
            )
        embed.add_field(
            name="🔎 Funil",
            value=(
                f"Candidatos do AniList (já com nota/popularidade/volumes/finalizado): **{r['candidatos']}**\n"
                f"Dados incompletos: **{d['dados_incompletos']}**\n"
                f"Prequel pendente: **{d['prequel_pendente']}**\n"
                f"Muito lidos no servidor: **{d['muito_visto']}**\n"
                f"✅ Válidos: **{len(validos)}**"
            ),
            inline=False,
        )
        if r["total_usuarios"] == 0:
            embed.add_field(
                name="⚠️ Servidor sem listas de mangá",
                value="Nenhum usuário com lista de mangá sincronizada: a regra de \"metade do "
                      "servidor\" não filtrou nada.",
                inline=False,
            )
        else:
            embed.add_field(
                name="👥 Base do servidor",
                value=f"{r['total_usuarios']} usuário(s) com lista de mangá sincronizada",
                inline=False,
            )

        if validos:
            linhas = [
                f"• **{nome(a)}** — nota {a['averageScore']}, {a['volumes']} vols, pop {pop(a)}"
                + (f", {nv:.0f}% não leram" if nv is not None else "")
                for a, nv in validos[:10]
            ]
            if len(validos) > 10:
                linhas.append(f"… e mais {len(validos) - 10}")
            embed.add_field(name="🎯 Válidos", value="\n".join(linhas)[:1024], inline=False)
        if r["quase"]:
            quase = sorted(r["quase"], key=lambda x: x[1])[:5]
            linhas = [f"• {nome(a)} — {pct:.0f}% já leram" for a, pct in quase]
            embed.add_field(name="🚫 Quase entraram (muito lidos)", value="\n".join(linhas)[:1024],
                            inline=False)

        embeds = [embed]
        if validos:
            manga, nao_viu = random.choice(validos)
            volumes, recompensa, prazo, _ = _calcular_oferta_manga(manga, 0)
            recompensa = round(recompensa * RAID_MULT)
            previa = _embed_raid(manga, volumes, recompensa, prazo, _fim_inscricoes_iso(), nao_viu)
            previa.set_footer(text="👆 Prévia de um mangá sorteado entre os válidos (sem botão).")
            embeds.append(previa)
        await interaction.followup.send(embeds=embeds, ephemeral=True)

    # ---- /manga_raid_limpar (admin, só para testes) ----
    @app_commands.command(
        name="manga_raid_limpar",
        description="[Admin/teste] Apaga a raid de mangá deste mês e seus participantes (não estorna flingers)."
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def manga_raid_limpar(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        mes, dia = _mes_local()
        apagadas = await asyncio.to_thread(_limpar_raids_do_mes, interaction.guild_id, mes)
        self._raid_retry.pop(interaction.guild_id, None)
        for canal_id, msg_id in apagadas:
            await self._marcar_raid_encerrada(canal_id, msg_id)
        aviso = ""
        if apagadas and RAID_DIA_INICIO <= dia < RAID_DIA_INICIO + RAID_DIAS_INSCRICAO:
            aviso = (" Como ainda estamos na janela de inscrição, o loop automático vai publicar "
                     "outra raid em até 5 minutos.")
        await interaction.followup.send(
            f"🧹 {len(apagadas)} raid(s) de {mes} apagada(s).{aviso}" if apagadas
            else f"Nenhuma raid de mangá registrada em {mes} neste servidor.",
            ephemeral=True
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(MangaRaidCog(bot))