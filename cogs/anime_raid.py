"""
Raid mensal: todo dia 1 (fuso RAID_TZ) o bot publica no canal do MAL Tracker um anime famoso
e bom que a maioria do servidor ainda não viu. Todo mundo pode entrar, SÓ nos primeiros
RAID_DIAS_INSCRICAO dias do mês; depois as inscrições fecham. Cada participante tem um prazo
individual para concluir. Usa tabelas próprias (anime_raids e anime_raid_participantes):
não ocupa vaga de MAX_QUESTS_ATIVAS nem mexe no cooldown.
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
    STATUS_IGNORADOS,
    TABLE,
    AnimeUtils,
    _agora,
    _calcular_oferta,
    _canal_mal,
    _embed_quest,
    _fmt_data,
    _ids_vistos,
    _mal_do_discord,
    _mal_registrado_no_servidor,
    _status_do_snapshot,
    _usuario_registrado,
)

# ----------------------------- CONFIGURAÇÃO -----------------------------
COR_RAID = 0xE74C3C
RAID_TZ = "America/Sao_Paulo"
RAID_DIAS_INSCRICAO = 2         # inscrições abertas nos dias 1 e 2 do mês (fecha na virada pro dia 3)
RAID_RETRY_MIN = 30             # se não achar anime/publicar, tenta de novo em tantos minutos
INTERVALO_RAID_MIN = 5          # de quanto em quanto tempo o loop vê se há raid para publicar/encerrar
RAID_FORMATO = "TV"
RAID_EP_MIN, RAID_EP_MAX = 10, 40
RAID_NOTA_MIN = 65              # nota do AniList ESTRITAMENTE acima disso
RAID_POPULARIDADE_MIN = 1000   # nº de usuários com o anime na lista do AniList (ajuste ao gosto)
RAID_POPULARIDADE_MAX = 50000    # teto de popularidade (None = sem teto). Corta os "famosos demais"
                                # que o servidor ignora de propósito. Ex.: 400000
RAID_MAX_FRACAO_VISTOS = 0.5    # só entra se menos de 50% do servidor já viu
RAID_ANO_MAX = 2000             # ano de estreia máximo, inclusive (None = sem limite). Ex.: 2020
RAID_MAX_PAGINAS = 6            # páginas de 50 candidatos baixadas do AniList
RAID_MULT = 1.5                 # multiplicador da recompensa (1.0 = igual às quests)
CHAVE_MODULO_RAID = "modulo_raid_ativo"   # mesmo esquema do módulo de pedidos


# ------------------------------- BANCO ---------------------------------
# anime_raids: aberta -> encerrada. anime_raids.expira_em = fim das INSCRIÇÕES.
# anime_raid_participantes: aceita -> completa | vencida (prazo individual).

def _mes_local() -> tuple[str, int]:
    """('2026-11', dia do mês) no fuso da raid."""
    agora = datetime.now(ZoneInfo(RAID_TZ))
    return agora.strftime("%Y-%m"), agora.day


def _fim_inscricoes_iso() -> str:
    """
    Fim das inscrições da raid do mês atual, em UTC ISO: o início do dia
    (RAID_DIAS_INSCRICAO + 1) do mês, no fuso da raid. Com 2 dias, vai até o fim do dia 2.
    """
    tz = ZoneInfo(RAID_TZ)
    agora = datetime.now(tz)
    inicio = datetime(agora.year, agora.month, 1, tzinfo=tz)
    fim = inicio + timedelta(days=RAID_DIAS_INSCRICAO)
    return fim.astimezone(timezone.utc).isoformat(timespec="seconds")


def _fim_inscricoes_manual_iso() -> str:
    """Raid publicada na mão (comando admin) fora do início do mês: janela contada a partir de agora."""
    return (datetime.now(timezone.utc) + timedelta(days=RAID_DIAS_INSCRICAO)).isoformat(timespec="seconds")


def _contagem_vistos(guild_id: int) -> tuple[Counter, int]:
    """
    (quantos usuários do servidor já viram cada mal_id, total de usuários com lista sincronizada).
    Mesmo critério do _ids_vistos: tudo menos plan_to_watch conta como visto.
    Bloqueante: use asyncio.to_thread.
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
                f"SELECT DISTINCT username FROM {TABLE} WHERE tipo = 'anime'"
            ).fetchall()]

        for username in usernames:
            rows = conn.execute(
                f"SELECT item_id, snapshot FROM {TABLE} "
                "WHERE username = ? COLLATE NOCASE AND tipo = 'anime'", (username,)
            ).fetchall()
            if not rows:
                continue  # lista nunca sincronizada: não entra na conta
            total += 1
            for item_id, snapshot in rows:
                if _status_do_snapshot(snapshot) in STATUS_IGNORADOS:
                    continue
                try:
                    contagem[int(item_id)] += 1
                except (TypeError, ValueError):
                    continue
    conn.close()
    return contagem, total


def _mal_ids_raids(guild_id: int) -> list[int]:
    """mal_ids de raids anteriores do servidor (não repetir)."""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT mal_id FROM anime_raids WHERE guild_id = ?", (guild_id,)
        ).fetchall()
    conn.close()
    return [int(r[0]) for r in rows]


def _guildas_com_raid_devida(mes: str) -> list[tuple[int, int]]:
    """(guild_id, canal_id) com canal_mal, módulo ativo e SEM raid neste mês."""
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
                "SELECT 1 FROM anime_raids WHERE guild_id = ? AND mes = ?", (guild_id, mes)
            ).fetchone()
            if ja is None:
                devidos.append((guild_id, canal_id))
    conn.close()
    return devidos


def _registrar_raid(guild_id: int, canal_id: int, message_id: int, mes: str, anime: dict,
                    minutos: int, recompensa: int, prazo: int, expira_em: str
                    ) -> list[tuple[int, int]]:
    """Registra a raid e encerra as anteriores ainda abertas. Retorna [(canal_id, message_id)]."""
    titulo = anime["title"]["english"] or anime["title"]["romaji"]
    conn = sqlite3.connect(DB_PATH)
    try:
        anteriores = conn.execute(
            "SELECT canal_id, message_id FROM anime_raids WHERE guild_id = ? AND status = 'aberta'",
            (guild_id,),
        ).fetchall()
        conn.execute(
            "UPDATE anime_raids SET status = 'encerrada' WHERE guild_id = ? AND status = 'aberta'",
            (guild_id,),
        )
        conn.execute(
            "INSERT INTO anime_raids "
            "(guild_id, canal_id, message_id, mes, mal_id, titulo, formato, minutos, recompensa, "
            " prazo_dias, status, criada_em, expira_em) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'aberta', ?, ?)",
            (guild_id, canal_id, message_id, mes, anime["idMal"], titulo, anime["format"],
             minutos, recompensa, prazo, _agora(), expira_em),
        )
        conn.commit()
        return anteriores
    finally:
        conn.close()


def _raids_para_encerrar() -> list[tuple[int, int]]:
    """Raids abertas cujas inscrições acabaram: marca como encerradas e devolve [(canal_id, message_id)]."""
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT id, canal_id, message_id FROM anime_raids "
            "WHERE status = 'aberta' AND expira_em <= ?", (_agora(),)
        ).fetchall()
        for rid, _, _ in rows:
            conn.execute("UPDATE anime_raids SET status = 'encerrada' WHERE id = ?", (rid,))
        conn.commit()
        return [(c, m) for _, c, m in rows]
    finally:
        conn.close()


def _limpar_raids_do_mes(guild_id: int, mes: str) -> list[tuple[int, int]]:
    """
    SÓ PARA TESTES: apaga as raids do mês (e os participantes delas) deste servidor, para
    poder publicar de novo e para o anime sorteado voltar ao pool. Não estorna flingers já
    pagos. Retorna [(canal_id, message_id)] das mensagens para o bot encerrar.
    """
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT id, canal_id, message_id FROM anime_raids WHERE guild_id = ? AND mes = ?",
            (guild_id, mes),
        ).fetchall()
        for rid, _, _ in rows:
            conn.execute("DELETE FROM anime_raid_participantes WHERE raid_id = ?", (rid,))
            conn.execute("DELETE FROM anime_raids WHERE id = ?", (rid,))
        conn.commit()
        return [(c, m) for _, c, m in rows]
    finally:
        conn.close()


def _raid_aberta(message_id: int) -> int | None:
    """mal_id da raid com inscrições abertas ligada a esta mensagem (None se encerrada)."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT mal_id FROM anime_raids "
            "WHERE message_id = ? AND status = 'aberta' AND expira_em > ?",
            (message_id, _agora()),
        ).fetchone()
    conn.close()
    return int(row[0]) if row else None


def _participar_raid_db(message_id: int, discord_id: int, guild_id: int,
                        mal_username: str) -> tuple[str, dict | None]:
    """
    Inscreve o usuário na raid (só enquanto as inscrições estiverem abertas).
    NÃO olha MAX_QUESTS_ATIVAS nem cooldown (tabela própria).
    Retorna ("ok", info) ou (motivo, None): "indisponivel" ou "repetida".
    """
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute(
            "SELECT id, titulo, recompensa, prazo_dias FROM anime_raids "
            "WHERE message_id = ? AND guild_id = ? AND status = 'aberta' AND expira_em > ?",
            (message_id, guild_id, _agora()),
        ).fetchone()
        if not r:
            return "indisponivel", None
        rid, titulo, recompensa, prazo = r

        if conn.execute(
            "SELECT 1 FROM anime_raid_participantes WHERE raid_id = ? AND discord_id = ?",
            (rid, discord_id),
        ).fetchone():
            return "repetida", None

        agora = datetime.now(timezone.utc)
        agora_iso = agora.isoformat(timespec="seconds")
        expira = (agora + timedelta(days=prazo)).isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO anime_raid_participantes "
            "(raid_id, discord_id, guild_id, mal_username, status, entrou_em, expira_em) "
            "VALUES (?, ?, ?, ?, 'aceita', ?, ?)",
            (rid, discord_id, guild_id, mal_username, agora_iso, expira),
        )
        conn.commit()
        return "ok", {"titulo": titulo, "recompensa": recompensa, "expira": expira}
    finally:
        conn.close()


def _verificar_raids() -> tuple[list[dict], list[dict]]:
    """
    Confere os participantes de raids (mesma lógica do _verificar_quests do anime_quest.py):
    completou dentro do prazo individual -> credita os flingers; prazo estourado -> vencida.
    Bloqueante: use asyncio.to_thread.
    """
    pagas, vencidas = [], []
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        parts = conn.execute(
            "SELECT p.id, p.discord_id, p.guild_id, p.mal_username, r.mal_id, r.titulo, "
            "r.recompensa, p.entrou_em, p.expira_em "
            "FROM anime_raid_participantes p JOIN anime_raids r ON r.id = p.raid_id "
            "WHERE p.status = 'aceita'"
        ).fetchall()
        agora = _agora()

        for (pid, discord_id, guild_id, username, mal_id, titulo, recompensa,
             entrou_em, expira_em) in parts:
            row = conn.execute(
                f"SELECT snapshot, updated_at FROM {TABLE} "
                "WHERE username = ? COLLATE NOCASE AND tipo = 'anime' AND item_id = ?",
                (username, int(mal_id)),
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
                    "UPDATE anime_raid_participantes SET status = 'completa', concluida_em = ? "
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
                    print(f"[AnimeRaid] Participação {pid}: usuário {discord_id} não encontrado "
                          f"na guild {guild_id}, flingers não creditados")
                    continue
                conn.commit()
                pagas.append({"discord_id": discord_id, "guild_id": guild_id,
                              "titulo": titulo, "recompensa": recompensa})

            elif expira_em and agora > expira_em:
                cur = conn.execute(
                    "UPDATE anime_raid_participantes SET status = 'vencida' "
                    "WHERE id = ? AND status = 'aceita'", (pid,)
                )
                conn.commit()
                if cur.rowcount == 1:
                    vencidas.append({"discord_id": discord_id, "titulo": titulo})
    finally:
        conn.close()
    return pagas, vencidas


# ------------------------------ EMBEDS ---------------------------------
def _embed_raid(anime: dict, minutos: int, recompensa: int, prazo: int,
                fim_iso: str, nao_viu_pct: float | None) -> discord.Embed:
    titulo = anime["title"]["english"] or anime["title"]["romaji"]
    embed = _embed_quest(anime, minutos, recompensa, prazo, None, 1.0, 0)
    embed.title = f"⚔️ RAID do mês: {titulo}"
    embed.color = COR_RAID
    if anime.get("popularity"):
        embed.add_field(
            name="🔥 Popularidade",
            value=f"{anime['popularity']:,}".replace(",", ".") + " usuários",
            inline=True,
        )
    if nao_viu_pct is not None:
        embed.add_field(name="👥 Ainda não viram", value=f"{nao_viu_pct:.0f}% do servidor", inline=True)
    fim_ts = int(datetime.fromisoformat(fim_iso).timestamp())
    embed.add_field(
        name="🗓️ Inscrições",
        value=f"até <t:{fim_ts}:f> (<t:{fim_ts}:R>)",
        inline=True,
    )
    embed.set_footer(
        text=f"Inscrições só nos primeiros {RAID_DIAS_INSCRICAO} dias do mês • "
             "não ocupa vaga de quest • sem limite de participantes"
    )
    return embed


# -------------------------------- VIEWS --------------------------------
class RaidView(discord.ui.View):
    """Botão persistente da raid (timeout=None + custom_id fixo, registrado no cog_load)."""

    def __init__(self, cog: "RaidCog"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Participar da raid", style=discord.ButtonStyle.danger,
                       emoji="⚔️", custom_id="anime_raid:participar")
    async def participar(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog._clicou_raid(interaction)


class RaidUsuarioMalModal(discord.ui.Modal, title="Participar da raid"):
    usuario = discord.ui.TextInput(
        label="Seu usuário do MAL",
        placeholder="O mesmo do /mal_entrar",
        max_length=64,
    )

    def __init__(self, cog: "RaidCog", message: discord.Message):
        super().__init__()
        self.cog = cog
        self.message = message

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog._participar_raid(interaction, self.message, self.usuario.value.strip())


# -------------------------------- COG ----------------------------------
class RaidCog(commands.Cog):
    """Raid mensal: um anime famoso e bom que a maioria do servidor ainda não viu."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.util = AnimeUtils(bot)
        self.view_raid: RaidView | None = None
        self._raid_retry: dict[int, float] = {}   # guild_id -> timestamp da próxima tentativa
        self._lock_verificacao = asyncio.Lock()   # uma conferência de raids por vez

    async def cog_load(self):
        await self.util.iniciar()
        # view persistente: o botão das mensagens antigas continua valendo após reiniciar
        self.view_raid = RaidView(self)
        self.bot.add_view(self.view_raid)
        self.raids_mensais.start()
        self.verificar_raids_fallback.start()

    async def cog_unload(self):
        self.raids_mensais.cancel()
        self.verificar_raids_fallback.cancel()
        await self.util.fechar()

    # ---- Verificação das raids ----
    # Igual às quests: roda logo depois de cada ciclo do MAL Tracker, com a rede de segurança
    # (INTERVALO_FALLBACK_MIN) para o caso do tracker estar descarregado ou travado.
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
            print(f"[AnimeRaid] Erro na verificação: {e}")
            return
        for q in pagas:
            print(f"[AnimeRaid] {q['discord_id']} completou '{q['titulo']}' (+{q['recompensa']})")
            await self.util.dm(
                q["discord_id"],
                f"⚔️ **Raid concluída!** Você completou **{q['titulo']}** "
                f"e ganhou **{q['recompensa']}** flingers."
            )
            await self.util.avisar_canal(
                q["guild_id"],
                f"⚔️ <@{q['discord_id']}> concluiu a raid **{q['titulo']}** "
                f"e ganhou **{q['recompensa']}** flingers!"
            )
        for q in vencidas:
            await self.util.dm(
                q["discord_id"],
                f"⌛ O prazo da raid **{q['titulo']}** acabou. Fica para a próxima!"
            )

    # ---- Loop de publicação/encerramento ----
    @tasks.loop(minutes=INTERVALO_RAID_MIN)
    async def raids_mensais(self):
        # 1) fecha as raids cujas inscrições acabaram (tira o botão da mensagem)
        try:
            for canal_id, msg_id in await asyncio.to_thread(_raids_para_encerrar):
                await self._marcar_raid_encerrada(canal_id, msg_id)
        except Exception as e:
            print(f"[AnimeRaid] Erro ao encerrar raids: {e}")

        # 2) publica a do mês, só dentro da janela de inscrição (dias 1..RAID_DIAS_INSCRICAO).
        # Se o bot estava offline no dia 1, ainda publica no dia 2, com menos tempo de inscrição.
        mes, dia = _mes_local()
        if dia > RAID_DIAS_INSCRICAO:
            return
        try:
            devidos = await asyncio.to_thread(_guildas_com_raid_devida, mes)
        except Exception as e:
            print(f"[AnimeRaid] Erro ao ver raids devidas: {e}")
            return
        agora = time.time()
        for guild_id, canal_id in devidos:
            if self._raid_retry.get(guild_id, 0) > agora:
                continue
            try:
                ok = await self._publicar_raid(guild_id, canal_id, mes)
            except Exception as e:
                print(f"[AnimeRaid] Erro ao publicar raid (guild {guild_id}): {e}")
                ok = False
            if not ok:
                self._raid_retry[guild_id] = agora + RAID_RETRY_MIN * 60

    @raids_mensais.before_loop
    async def _antes_das_raids(self):
        await self.bot.wait_until_ready()

    # ---- Sorteio ----
    async def _avaliar_raid(self, guild_id: int, *, nota_min: int | None = None,
                            pop_min: int | None = None, pop_max: int | None = None,
                            ep_min: int | None = None, ep_max: int | None = None,
                            max_vistos: float | None = None,
                            ano_max: int | None = None, paginas: int | None = None,
                            ignorar_historico: bool = False,
                            permitir_sequencias: bool = False) -> dict:
        """
        Aplica os critérios da raid e devolve o resultado completo (usado pelo sorteio real
        e pelo /anime_raid_teste). Parâmetros None usam as constantes RAID_*.

        Nota, popularidade, nº de episódios e "já foi raid" são filtrados pelo próprio AniList
        (por isso os candidatos já chegam filtrados). Aqui ficam as regras que dependem do
        servidor: prequel pendente e fração do servidor que já viu.
        """
        nota_min = RAID_NOTA_MIN if nota_min is None else nota_min
        pop_min = RAID_POPULARIDADE_MIN if pop_min is None else pop_min
        pop_max = RAID_POPULARIDADE_MAX if pop_max is None else pop_max   # None = sem teto
        ep_min = RAID_EP_MIN if ep_min is None else ep_min
        ep_max = RAID_EP_MAX if ep_max is None else ep_max
        max_vistos = RAID_MAX_FRACAO_VISTOS if max_vistos is None else max_vistos
        paginas = RAID_MAX_PAGINAS if paginas is None else paginas
        ano_max = RAID_ANO_MAX if ano_max is None else ano_max   # None = sem limite

        contagem, total = await asyncio.to_thread(_contagem_vistos, guild_id)
        excluir = [] if ignorar_historico else await asyncio.to_thread(_mal_ids_raids, guild_id)
        base = {
            "ids": excluir,
            "format": RAID_FORMATO,
            "minEp": ep_min - 1,   # episodes_greater = "maior que"
            "maxEp": ep_max + 1,   # episodes_lesser  = "menor que"
            "minPop": pop_min,
            "minScore": nota_min,
            "perPage": POR_PAGINA,
        }
        if pop_max is not None:
            base["maxPop"] = pop_max   # popularity_lesser = "menor que"
        if ano_max is not None:
            # startDate_lesser é exclusivo e FuzzyDateInt é YYYYMMDD: < (ano+1)0000 = até 31/12 do ano
            base["startMax"] = (ano_max + 1) * 10000
        candidatos: list[dict] = []
        for pagina in range(1, paginas + 1):
            resp = await self.util.consulta({**base, "page": pagina})
            candidatos.extend(resp["media"])
            if not resp["pageInfo"]["hasNextPage"]:
                break

        validos: list[tuple[dict, float | None]] = []
        quase: list[tuple[dict, float]] = []   # descartados só por serem muito vistos
        descartes = {"dados_incompletos": 0, "prequel_pendente": 0, "muito_visto": 0}
        for a in candidatos:
            if a.get("idMal") is None or not a.get("duration") or not a.get("episodes"):
                descartes["dados_incompletos"] += 1
                continue
            # sequência: nem todos conseguem começar sem ver o prequel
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
                "nota_min": nota_min, "pop_min": pop_min, "pop_max": pop_max, "ep_min": ep_min,
                "ep_max": ep_max, "max_vistos": max_vistos, "ano_max": ano_max, "paginas": paginas,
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
        """Anime da raid + % do servidor que ainda não viu, ou None."""
        r = await self._avaliar_raid(guild_id)
        print(f"[AnimeRaid] guild {guild_id}: {r['candidatos']} candidatos, "
              f"{len(r['validos'])} válidos, {r['total_usuarios']} usuários na conta, "
              f"descartes: {r['descartes']}")
        if not r["validos"]:
            return None
        return random.choice(r["validos"])

    async def _publicar_raid(self, guild_id: int, canal_id: int, mes: str,
                             fim_iso: str | None = None) -> bool:
        """
        Publica a raid do mês. `fim_iso` (fim das inscrições) só é passado pelo comando
        manual; no fluxo automático vale o fim do dia RAID_DIAS_INSCRICAO do mês atual.
        """
        canal = await self.util.canal(canal_id)
        if canal is None:
            print(f"[AnimeRaid] canal {canal_id} inacessível (guild {guild_id})")
            return False

        sorteio = await self._sortear_raid(guild_id)
        if sorteio is None:
            print(f"[AnimeRaid] nenhum anime atende aos critérios (guild {guild_id})")
            return False
        anime, nao_viu = sorteio

        minutos, recompensa, prazo, _ = _calcular_oferta(anime, 0)
        recompensa = round(recompensa * RAID_MULT)
        fim = fim_iso or _fim_inscricoes_iso()
        embed = _embed_raid(anime, minutos, recompensa, prazo, fim, nao_viu)

        try:
            msg = await canal.send(embed=embed, view=self.view_raid)
        except discord.HTTPException as e:
            print(f"[AnimeRaid] não consegui postar em {canal_id}: {e}")
            return False

        anteriores = await asyncio.to_thread(
            _registrar_raid, guild_id, canal_id, msg.id, mes, anime,
            minutos, recompensa, prazo, fim
        )
        print(f"[AnimeRaid] publicada (guild {guild_id}): {anime['idMal']} '{embed.title}'")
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
            await interaction.response.send_modal(RaidUsuarioMalModal(self, interaction.message))

    async def _participar_raid(self, interaction: discord.Interaction,
                               message: discord.Message, username: str):
        discord_id = interaction.user.id
        guild_id = interaction.guild_id
        await interaction.response.defer(ephemeral=True)

        async def responder(texto: str):
            await interaction.followup.send(texto, ephemeral=True)

        encerrada = (f"⌛ As inscrições dessa raid já encerraram "
                     f"(só valem nos primeiros {RAID_DIAS_INSCRICAO} dias do mês).")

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

        ids, total_lista, _ = await asyncio.to_thread(_ids_vistos, username)
        if total_lista == 0:
            await responder(
                f"❌ Não encontrei a lista de **{username}** no banco. "
                "Ele está registrado no `/mal_entrar`?"
            )
            return
        if mal_id in ids:
            await responder(
                "📺 Esse anime já está na sua lista do MAL (fora do plan to watch), "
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

    # ---- /anime_raid_agora (admin) ----
    @app_commands.command(
        name="anime_raid_agora",
        description="[Admin] Publica a raid do mês agora (inscrições abertas por 2 dias)."
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def anime_raid_agora(self, interaction: discord.Interaction):
        canal_id = await asyncio.to_thread(_canal_mal, interaction.guild_id)
        if not canal_id:
            await interaction.response.send_message(
                "⚠️ Configure o canal do MAL Tracker com `/config_canal` primeiro.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        mes, _ = _mes_local()
        # fora do início do mês a janela normal já teria fechado, então conta a partir de agora
        ok = await self._publicar_raid(
            interaction.guild_id, canal_id, mes, fim_iso=_fim_inscricoes_manual_iso()
        )
        await interaction.followup.send(
            f"✅ Raid publicada. Inscrições abertas por {RAID_DIAS_INSCRICAO} dias a partir de agora."
            if ok else
            "⚠️ Nenhum anime atende aos critérios agora (ou o canal está inacessível). "
            "Use `/anime_raid_teste` para ver onde os candidatos estão caindo.",
            ephemeral=True
        )

    # ---- /anime_raid_teste (admin): simula o sorteio sem publicar nem salvar nada ----
    @app_commands.command(
        name="anime_raid_teste",
        description="[Admin] Simula o sorteio da raid com parâmetros ajustáveis. Nada é publicado nem salvo."
    )
    @app_commands.describe(
        nota_min=f"Nota mínima do AniList, estritamente acima (padrão {RAID_NOTA_MIN})",
        popularidade_min=f"Popularidade mínima no AniList (padrão {RAID_POPULARIDADE_MIN})",
        popularidade_max="Popularidade máxima no AniList, corta os famosos demais (padrão: sem teto)",
        eps_min=f"Mínimo de episódios (padrão {RAID_EP_MIN})",
        eps_max=f"Máximo de episódios (padrão {RAID_EP_MAX})",
        ano_max="Ano de estreia máximo, inclusive (padrão: sem limite)",
        max_vistos_pct=f"Descarta se esse % ou mais do servidor já viu (padrão {int(RAID_MAX_FRACAO_VISTOS * 100)})",
        paginas=f"Páginas de 50 candidatos a baixar (padrão {RAID_MAX_PAGINAS})",
        permitir_sequencias="Aceitar animes com prequel/série principal (padrão: não)",
        incluir_repetidos="Ignorar o histórico e permitir animes que já foram raid (padrão: não)",
    )
    @app_commands.checks.has_permissions()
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
                ep_min=eps_min,
                ep_max=eps_max,
                max_vistos=(max_vistos_pct / 100) if max_vistos_pct is not None else None,
                ano_max=ano_max,
                paginas=paginas,
                ignorar_historico=incluir_repetidos,
                permitir_sequencias=permitir_sequencias,
            )
        except Exception as e:
            print(f"[AnimeRaid] Erro no teste: {e}")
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
            title="🧪 Teste da raid",
            description="Simulação: nada foi publicado nem salvo.",
            color=COR_RAID,
        )
        embed.add_field(
            name="⚙️ Parâmetros usados",
            value=(
                f"Nota > **{p['nota_min']}** • Popularidade > **{p['pop_min']:,}**".replace(",", ".")
                + (f" e < **{p['pop_max']:,}**".replace(",", ".") if p["pop_max"] else " (sem teto)") + "\n"
                f"Episódios: **{p['ep_min']}–{p['ep_max']}** • Formato: **{RAID_FORMATO}** • "
                f"Estreia: **{'até ' + str(p['ano_max']) if p['ano_max'] else 'qualquer ano'}**\n"
                f"Descarta se ≥ **{p['max_vistos'] * 100:.0f}%** do servidor já viu\n"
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
                f"Candidatos do AniList (já com nota/popularidade/episódios): **{r['candidatos']}**\n"
                f"Dados incompletos: **{d['dados_incompletos']}**\n"
                f"Prequel pendente: **{d['prequel_pendente']}**\n"
                f"Muito vistos no servidor: **{d['muito_visto']}**\n"
                f"✅ Válidos: **{len(validos)}**"
            ),
            inline=False,
        )
        if r["total_usuarios"] == 0:
            embed.add_field(
                name="⚠️ Servidor sem listas",
                value="Nenhum usuário com lista sincronizada: a regra de \"metade do servidor\" "
                      "não filtrou nada.",
                inline=False,
            )
        else:
            embed.add_field(
                name="👥 Base do servidor",
                value=f"{r['total_usuarios']} usuário(s) com lista sincronizada",
                inline=False,
            )

        if validos:
            linhas = [
                f"• **{nome(a)}** — nota {a['averageScore']}, {a['episodes']} eps, pop {pop(a)}"
                + (f", {nv:.0f}% não viram" if nv is not None else "")
                for a, nv in validos[:10]
            ]
            if len(validos) > 10:
                linhas.append(f"… e mais {len(validos) - 10}")
            embed.add_field(name="🎯 Válidos", value="\n".join(linhas)[:1024], inline=False)
        if r["quase"]:
            quase = sorted(r["quase"], key=lambda x: x[1])[:5]
            linhas = [f"• {nome(a)} — {pct:.0f}% já viram" for a, pct in quase]
            embed.add_field(name="🚫 Quase entraram (muito vistos)", value="\n".join(linhas)[:1024],
                            inline=False)

        embeds = [embed]
        if validos:
            anime, nao_viu = random.choice(validos)
            minutos, recompensa, prazo, _ = _calcular_oferta(anime, 0)
            recompensa = round(recompensa * RAID_MULT)
            previa = _embed_raid(anime, minutos, recompensa, prazo, _fim_inscricoes_iso(), nao_viu)
            previa.set_footer(text="👆 Prévia de um anime sorteado entre os válidos (sem botão).")
            embeds.append(previa)
        await interaction.followup.send(embeds=embeds, ephemeral=True)

    # ---- /anime_raid_limpar (admin, só para testes) ----
    @app_commands.command(
        name="anime_raid_limpar",
        description="[Admin/teste] Apaga a raid deste mês e seus participantes (não estorna flingers)."
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def anime_raid_limpar(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        mes, dia = _mes_local()
        apagadas = await asyncio.to_thread(_limpar_raids_do_mes, interaction.guild_id, mes)
        self._raid_retry.pop(interaction.guild_id, None)
        for canal_id, msg_id in apagadas:
            await self._marcar_raid_encerrada(canal_id, msg_id)
        aviso = ""
        if apagadas and dia <= RAID_DIAS_INSCRICAO:
            aviso = (" Como ainda estamos na janela de inscrição, o loop automático vai publicar "
                     "outra raid em até 5 minutos.")
        await interaction.followup.send(
            f"🧹 {len(apagadas)} raid(s) de {mes} apagada(s).{aviso}" if apagadas
            else f"Nenhuma raid registrada em {mes} neste servidor.",
            ephemeral=True
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(RaidCog(bot))