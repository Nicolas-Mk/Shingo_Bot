"""
Card de conclusão compartilhado (quest, pedido da guilda, roleta, raid; anime e mangá).

Gera a imagem de "concluído" (mal_visual.gerar_imagem_quest) com o emoji de aplicativo da
origem e posta no canal do MAL Tracker; se algo falhar, cai no aviso em texto.
Para uma origem nova: some uma linha em EMOJI_POR_ORIGEM, SUBTITULO_POR_ORIGEM e _TEXTO_AVISO.
Para um tipo de mídia novo: some uma chave nos dois dicionários por tipo.

O dict `q` esperado (o mesmo que os _verificar_* devolvem): discord_id, guild_id, titulo,
recompensa, origem, mal_username, mal_id e, opcionalmente, tipo ("anime", o padrão, ou "manga").
O `tipo` escolhe a capa no cache do MAL Tracker (mal_capas), o subtítulo e o aviso em texto.

Os _verificar_* dos cogs também devolvem, na mesma lista das pagas, dicts com
`evento="abandonada"` (o anime/mangá foi dropado): não têm recompensa, não geram card de
conclusão e servem para o MAL Tracker mostrar o emoji da origem no card de "Dropou".

Uso em um cog:
    self.cards = CardsConclusao(bot)
    await self.cards.anunciar(q, self.util.avisar_canal)
"""
import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from io import BytesIO

import discord

from cogs.config_cog import get_config
from cogs.mal_visual import gerar_imagem_quest
from cogs.utils.anime_utils import DB_PATH
from utils.erros import erros

FUSO_BRASILIA = timezone(timedelta(hours=-3))

TIPO_PADRAO = "anime"

# origem -> nome do emoji de aplicativo (Developer Portal; precisa bater exatamente).
# Vale para anime e mangá. Se o emoji da origem não existir no portal, usa EMOJI_FALLBACK.
EMOJI_POR_ORIGEM = {"roleta": "wheel", "pessoal": "quest", "guilda": "quest", "raid": "raid"}
EMOJI_FALLBACK = "quest"

# tipo -> origem -> subtítulo do card
SUBTITULO_POR_ORIGEM = {
    "anime": {
        "roleta": "Roleta concluída",
        "pessoal": "Quest concluída",
        "guilda": "Pedido da guilda concluído",
        "raid": "Raid concluída",
    },
    "manga": {
        "pessoal": "Quest de mangá concluída",
        "guilda": "Pedido de mangá concluído",
        "raid": "Raid de mangá concluída",
    },
}

# tipo -> origem -> aviso em texto (reserva caso o card visual não possa ser enviado)
_TEXTO_AVISO = {
    "anime": {
        "guilda": "🏛️ <@{discord_id}> concluiu o pedido da guilda **{titulo}** e ganhou **{recompensa}** flingers!",
        "roleta": "🎰 <@{discord_id}> completou a indicação da roleta **{titulo}** e ganhou **{recompensa}** flingers!",
        "raid": "⚔️ <@{discord_id}> concluiu a raid **{titulo}** e ganhou **{recompensa}** flingers!",
        "pessoal": "🎉 <@{discord_id}> concluiu a quest **{titulo}** e ganhou **{recompensa}** flingers!",
    },
    "manga": {
        "guilda": "🏛️ <@{discord_id}> concluiu o pedido da guilda de mangá **{titulo}** e ganhou **{recompensa}** flingers!",
        "raid": "⚔️ <@{discord_id}> concluiu a raid de mangá **{titulo}** e ganhou **{recompensa}** flingers!",
        "pessoal": "🎉 <@{discord_id}> concluiu a quest de mangá **{titulo}** e ganhou **{recompensa}** flingers!",
    },
}

# tipo -> origem -> DM enviada quando o item é dropado e a quest/pedido/raid/roleta é
# abandonada sozinha (ver os _verificar_* dos cogs, evento "abandonada")
_TEXTO_ABANDONO = {
    "anime": {
        "pessoal": "🏳️ Você dropou **{titulo}**, então a sua quest foi abandonada automaticamente.",
        "guilda": "🏳️ Você dropou **{titulo}**, então o pedido da guilda foi abandonado automaticamente.",
        "roleta": "🏳️ Você dropou **{titulo}**, então a indicação da roleta foi abandonada automaticamente.",
        "raid": "🏳️ Você dropou **{titulo}**, então a sua participação na raid foi abandonada automaticamente.",
    },
    "manga": {
        "pessoal": "🏳️ Você dropou **{titulo}**, então a sua quest de mangá foi abandonada automaticamente.",
        "guilda": "🏳️ Você dropou **{titulo}**, então o pedido da guilda de mangá foi abandonado automaticamente.",
        "raid": "🏳️ Você dropou **{titulo}**, então a sua participação na raid de mangá foi abandonada automaticamente.",
    },
}

# origem -> texto que o MAL Tracker acrescenta na linha de nota do card de "Dropou"
# (ao lado do emoji da origem) quando o item dropado tinha uma quest/pedido/raid/roleta
ROTULO_CARD_ABANDONO = {
    "pessoal": "Quest abandonada",
    "guilda": "Pedido abandonado",
    "roleta": "Roleta abandonada",
    "raid": "Raid abandonada",
}

# cache compartilhado entre todos os cogs: nome do emoji -> imagem
_CACHE_EMOJIS: dict[str, bytes] = {}


def _tipo_de(q: dict) -> str:
    """Tipo de mídia do dict de conclusão ('anime' quando ausente ou desconhecido)."""
    tipo = q.get("tipo") or TIPO_PADRAO
    return tipo if tipo in SUBTITULO_POR_ORIGEM else TIPO_PADRAO


def texto_aviso(q: dict) -> str:
    """Aviso em texto da conclusão (reserva caso o card não possa ser enviado)."""
    modelos = _TEXTO_AVISO[_tipo_de(q)]
    modelo = modelos.get(q.get("origem") or "pessoal", modelos["pessoal"])
    return modelo.format(**q)


def texto_abandono(q: dict) -> str:
    """DM do abandono automático (item dropado). `q` é o dict do evento "abandonada"."""
    modelos = _TEXTO_ABANDONO[_tipo_de(q)]
    modelo = modelos.get(q.get("origem") or "pessoal", modelos["pessoal"])
    return modelo.format(**q)


def _avatar_do_banco(username: str) -> bytes | None:
    """Avatar salvo pelo MAL Tracker (mal_avatares), ou None."""
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT icon FROM mal_avatares WHERE username = ? COLLATE NOCASE", (username,)
        ).fetchone()
    except sqlite3.Error as e:
        erros.registrar(e, "ao ler o avatar do banco")
        return None
    finally:
        conn.close()
    return row[0] if row else None


def _capa_do_banco(mal_id: int, tipo: str = TIPO_PADRAO) -> bytes | None:
    """Capa já comprimida no cache do MAL Tracker (mal_capas), ou None."""
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT imagem FROM mal_capas WHERE item_id = ? AND tipo = ?", (str(mal_id), tipo)
        ).fetchone()
    except sqlite3.Error as e:
        erros.registrar(e, "ao ler a capa do banco")
        return None
    finally:
        conn.close()
    return row[0] if row else None


class CardsConclusao:
    """Instancie uma vez por cog: self.cards = CardsConclusao(bot)."""

    def __init__(self, bot):
        self.bot = bot

    async def emoji_bytes(self, nome: str) -> bytes | None:
        """Imagem de um emoji de aplicativo pelo nome (cacheada; cai em EMOJI_FALLBACK)."""
        if nome in _CACHE_EMOJIS:
            return _CACHE_EMOJIS[nome]
        try:
            por_nome = {e.name: e for e in await self.bot.fetch_application_emojis()}
            alvo = por_nome.get(nome) or por_nome.get(EMOJI_FALLBACK)
            if alvo is not None:
                _CACHE_EMOJIS[nome] = await alvo.read()
            else:
                print(f"[Conclusao] Emoji '{nome}' (nem o '{EMOJI_FALLBACK}') não existe no portal")
        except Exception as e:
            erros.registrar(e, f"Erro ao buscar o emoji '{nome}'")
        return _CACHE_EMOJIS.get(nome)

    async def selo(self, origem: str | None) -> bytes | None:
        """Emoji que identifica a origem (wheel/quest/raid), para os cards."""
        return await self.emoji_bytes(EMOJI_POR_ORIGEM.get(origem or "pessoal", EMOJI_FALLBACK))

    async def gerar(self, q: dict) -> bytes:
        """PNG da conclusão, com avatar/capa do cache do MAL Tracker."""
        origem = q.get("origem") or "pessoal"
        tipo = _tipo_de(q)
        avatar, capa = await asyncio.to_thread(
            lambda: (_avatar_do_banco(q["mal_username"]), _capa_do_banco(q["mal_id"], tipo))
        )
        selo = await self.selo(origem)
        hora = datetime.now(FUSO_BRASILIA).strftime("%H:%M")
        subtitulos = SUBTITULO_POR_ORIGEM[tipo]
        return await asyncio.to_thread(
            gerar_imagem_quest,
            q["mal_username"], avatar, q["titulo"],
            f"+{q['recompensa']} flingers",
            subtitulos.get(origem, subtitulos["pessoal"]),
            capa, selo, hora,
        )

    async def anunciar(self, q: dict, avisar_canal):
        """
        Posta o card no canal do MAL; se algo falhar, cai no aviso em texto.
        `avisar_canal` é o `util.avisar_canal` do cog (corrotina: guild_id, texto).
        """
        canal_id = get_config(q["guild_id"], "canal_mal")
        canal = self.bot.get_channel(canal_id) if canal_id else None
        if canal is not None:
            try:
                png = await self.gerar(q)
                await canal.send(file=discord.File(BytesIO(png), filename="concluido.png"))
                return
            except Exception as e:
                erros.registrar(e, "Erro ao enviar o card de conclusão")
        await avisar_canal(q["guild_id"], texto_aviso(q))