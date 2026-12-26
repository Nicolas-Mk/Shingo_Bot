import asyncio
import json
import sqlite3
from io import BytesIO
from contextlib import closing
from datetime import datetime

import aiohttp
import discord
from discord.ext import commands
from discord import app_commands
from PIL import Image, ImageDraw, ImageOps

from cogs.mal_tracker import MAL_API_BASE, MAL_CLIENT_ID
from cogs.mal_visual import (
    COR_ANIME,
    comprimir_capa,
    _SS,
    _BG,
    _CARD_BG,
    _ROW_BG,
    _TEXT_MAIN,
    _TEXT_MUTED,
    _CARD_W,
    _PAD,
    _COVER_RATIO,
    _fonte,
    _mascara_circular,
    _mascara_arredondada,
    _abrir_imagem,
    _placeholder_avatar,
    _placeholder_cover,
    _truncar_texto,
    _altura_maiusculas,
    _finalizar_canvas,
)
from cogs.mal_mensal import (
    calcular_estatisticas_usuario,
    parse_mes_str,
    MSG_MES_INVALIDO,
    MESES_PT,
)
from cogs.utils.modificadores import ROTULO_GENERO
from cogs.utils.titulos_utils import obter_titulos
from database.mal_repo import carregar_avatar, carregar_capa, carregar_usuarios, salvar_capa
from utils.erros import erros
from utils.mal_comum import BRASILIA
from utils.mal_api import mal_get

DB_PATH = "usuarios.db"
ANILIST_API = "https://graphql.anilist.co"

_ANILIST_QUERY = """
query ($idMal: Int, $type: MediaType) {
  Media(idMal: $idMal, type: $type) {
    title { romaji english }
    coverImage { medium large }
  }
}
"""

# A nota do usuário só é comparada quando ao menos este número de outras pessoas
# do servidor avaliou o título: a "média" de uma pessoa só não diz nada.
MIN_OUTRAS_NOTAS = 2
MAX_GENEROS = 4

# Top 3: capas lado a lado na proporção real do pôster (_COVER_RATIO, mesma
# usada nos cards de atualização), com uma barra escura semi-transparente na
# base: título à esquerda (uma linha, com "…") e nota à direita.
_BANNER_GAP        = 10
_BANNER_BAR_ALPHA  = 165   # opacidade da barra (0-255, baixa = mais transparente)
_BANNER_PAD        = 9     # respiro lateral da barra
_BANNER_BAR_H      = 38
_STAT_ROW_H        = 62
_STAT_DETALHE_H    = 22    # linha extra da última fileira: detalhe da nota mais diferente
_STAT_COLS         = 3
_GENEROS_H         = 62    # rótulo + nomes + barras
_AV_TAM_HEADER     = 72


# ──────────────────────────────────────────────
#  Dados — itens tocados no mês + nota atual do usuário
# ──────────────────────────────────────────────
#
# mal_progresso_historico não guarda nota (só progresso); a nota "do mês" é uma
# aproximação deliberada: pegamos a nota ATUAL em mal_snapshots pros itens
# que tiveram atividade naquele mes_referencia. Não há histórico de nota por
# mês no sistema.

def _buscar_itens_do_mes(username: str, mes: str) -> list[dict]:
    with sqlite3.connect(DB_PATH) as conn:
        c = conn.cursor()
        c.execute(
            """
            SELECT tipo, item_id, episodios_mes, capitulos_mes, volumes_mes,
                   completou_mes, duracao_ep_min, watched_at
            FROM mal_progresso_historico
            WHERE username = ? AND mes_referencia = ?
            """,
            (username, mes),
        )
        linhas = c.fetchall()

        itens = []
        for tipo, item_id, ep_mes, cap_mes, vol_mes, comp_mes, dur_min, watched_at in linhas:
            c.execute(
                "SELECT snapshot FROM mal_snapshots WHERE username = ? AND tipo = ? AND item_id = ?",
                (username, tipo, item_id),
            )
            row = c.fetchone()
            score = 0
            if row:
                try:
                    score = json.loads(row[0]).get("score", 0) or 0
                except Exception as e:
                    erros.registrar(e, "ao ler a nota de um snapshot")
                    score = 0

            itens.append({
                "tipo":           tipo,
                "item_id":        item_id,
                "episodios_mes":  ep_mes,
                "capitulos_mes":  cap_mes,
                "volumes_mes":    vol_mes,
                "completou_mes":  comp_mes,
                "duracao_ep_min": dur_min,
                "watched_at":     watched_at or "",
                "score":          score,
            })
    return itens


def _teve_atividade_real(item: dict) -> bool:
    """
    True se o item teve progresso de verdade neste mês (episódios, capítulos,
    volumes ou conclusão) — não apenas uma troca de nota.

    mal_snapshots só guarda o estado ATUAL (sem histórico), então não dá pra
    confirmar isoladamente ali "o que mudou". Mas mal_progresso_historico já
    responde essa pergunta de graça: se o item está aqui é porque seu
    mes_referencia bate com o mês consultado — e se, mesmo assim, todos os
    deltas (episodios_mes/capitulos_mes/volumes_mes/completou_mes) ficaram
    em zero, a ÚNICA coisa que pode ter gerado esse evento foi uma troca de
    nota (qualquer progresso real teria produzido um delta > 0 em
    _atualizar_progresso_mensal — ver cogs/mal_tracker.py).
    """
    return bool(
        item["episodios_mes"] or item["capitulos_mes"]
        or item["volumes_mes"] or item["completou_mes"]
    )


def _top3_por_nota(itens: list[dict]) -> list[dict]:
    """
    Os até-3 itens com maior nota (>0) no mês, EXCLUINDO itens cuja única
    atividade no mês foi trocar a nota (ver _teve_atividade_real) — senão
    um re-rate de algo assistido/lido em outro mês aparece como se fosse
    destaque "deste mês" sem ter progredido nada de fato.
    Desempate por ter completado no mês.
    """
    avaliados = [i for i in itens if i["score"] > 0 and _teve_atividade_real(i)]
    avaliados.sort(key=lambda i: (i["score"], i["completou_mes"]), reverse=True)
    return avaliados[:3]


def _nota_media(itens: list[dict]) -> float | None:
    """Média das notas dos itens com atividade real no mês (None se não houver nenhum avaliado)."""
    notas = [i["score"] for i in itens if i["score"] > 0 and _teve_atividade_real(i)]
    if not notas:
        return None
    return round(sum(notas) / len(notas), 2)


def _mes_chave_anterior(mes_chave: str) -> str:
    ano, mes = (int(p) for p in mes_chave.split("-"))
    if mes == 1:
        return f"{ano - 1:04d}-12"
    return f"{ano:04d}-{mes - 1:02d}"


# Removido: "dia mais ativo". O banco só guarda o acumulado mensal por item
# (episodios_mes/capitulos_mes) + a data do ÚLTIMO evento daquele item no mês
# (watched_at) — não um log por evento/data. Pra estimar um "dia" seria
# preciso atribuir TODO o progresso do item ao dia do último toque, o que dá
# um número que parece exato mas não é garantido pelo que o banco registra
# de verdade (se o item foi tocado em dias diferentes no mesmo mês, só o
# último "herda" o total). Sem uma tabela de log por evento, não dá pra
# afirmar isso com confiança — por isso ficou de fora.


def _formatar_tempo(minutos: int) -> str:
    horas, resto = divmod(minutos, 60)
    if not horas:
        return f"{resto}min"
    return f"{horas}h {resto}min" if resto else f"{horas}h"


def _tempo_assistido(itens: list[dict]) -> int:
    """Minutos de anime no mês. Episódio de duração desconhecida (0) não soma."""
    return sum(i["episodios_mes"] * i["duracao_ep_min"] for i in itens if i["tipo"] == "anime")


def _generos_do_mes(itens: list[dict]) -> list[tuple[str, int]]:
    """
    [(gênero, % dos títulos do mês)], do mais comum ao menos comum, no máximo MAX_GENEROS.
    Um título tem vários gêneros, então as porcentagens não somam 100. Títulos sem gênero
    no banco ficam fora da conta; gêneros sem rótulo (Hentai) não são exibidos.
    """
    contagem: dict[str, int] = {}
    com_genero = 0
    with closing(sqlite3.connect(DB_PATH)) as conn:
        for tipo in ("anime", "manga"):
            ids = [i["item_id"] for i in itens if i["tipo"] == tipo and _teve_atividade_real(i)]
            if not ids:
                continue
            marcas = ",".join("?" * len(ids))
            linhas = conn.execute(
                f"SELECT t.{tipo}_id, g.nome FROM mal_{tipo}_generos t "
                f"JOIN mal_generos g ON g.id = t.genero_id WHERE t.{tipo}_id IN ({marcas})",
                ids,
            ).fetchall()
            com_genero += len({item_id for item_id, _ in linhas})
            for _, nome in linhas:
                if nome in ROTULO_GENERO:
                    contagem[nome] = contagem.get(nome, 0) + 1

    ordenados = sorted(contagem.items(), key=lambda g: (-g[1], ROTULO_GENERO[g[0]]))
    return [(ROTULO_GENERO[nome], round(100 * n / com_genero)) for nome, n in ordenados[:MAX_GENEROS]]


def _quests_do_mes(username: str, guild_id: int, mes: str) -> tuple[int, int]:
    """
    (quantidade, flingers recebidos) das quests de anime e mangá concluídas no mês neste
    servidor, de qualquer origem. Não desconta gastos com reroll, filtros ou cooldown.
    """
    quantidade = flingers = 0
    with closing(sqlite3.connect(DB_PATH)) as conn:
        for tabela in ("anime_quests", "manga_quests"):
            n, soma = conn.execute(
                f"SELECT COUNT(*), COALESCE(SUM(recompensa), 0) FROM {tabela} "
                "WHERE mal_username = ? AND guild_id = ? "
                "AND status = 'completa' AND substr(concluida_em, 1, 7) = ?",
                (username, guild_id, mes),
            ).fetchone()
            quantidade += n
            flingers += soma
    return quantidade, flingers


def _nota_mais_diferente(username: str, guild_id: int, itens: list[dict]) -> dict | None:
    """
    O item do mês cuja nota mais se afasta da média dos outros do servidor, com a chave
    extra `media`. None se nenhum tiver MIN_OUTRAS_NOTAS avaliações. Outras contas da
    mesma pessoa não contam como "outros".
    """
    avaliados = [i for i in itens if i["score"] > 0 and _teve_atividade_real(i)]
    melhor = None
    with closing(sqlite3.connect(DB_PATH)) as conn:
        dono = conn.execute(
            "SELECT discord FROM mal_usuarios WHERE guild_id = ? AND username = ?", (guild_id, username)
        ).fetchone()
        discord_id = dono[0] if dono else None
        outros = [u for (u,) in conn.execute(
            "SELECT username FROM mal_usuarios WHERE guild_id = ? AND username <> ? "
            "AND (discord IS NULL OR discord IS NOT ?)",
            (guild_id, username, discord_id),
        )]
        marcas = ",".join("?" * len(outros))
        for item in avaliados:
            linhas = conn.execute(
                f"SELECT snapshot FROM mal_snapshots WHERE username IN ({marcas}) AND tipo = ? AND item_id = ?",
                (*outros, item["tipo"], item["item_id"]),
            ).fetchall()
            notas = [n for (snap,) in linhas if (n := json.loads(snap).get("score") or 0) > 0]
            if len(notas) < MIN_OUTRAS_NOTAS:
                continue
            media = sum(notas) / len(notas)
            if melhor is None or abs(item["score"] - media) > abs(melhor["score"] - melhor["media"]):
                melhor = {**item, "media": media}
    return melhor


# ──────────────────────────────────────────────
#  Título + capa (MAL, com fallback AniList — mesmo padrão do mal_top)
# ──────────────────────────────────────────────

async def _buscar_info_anilist(session: aiohttp.ClientSession, tipo: str, item_id: str) -> dict | None:
    tipo_al = "ANIME" if tipo == "anime" else "MANGA"
    try:
        async with session.post(
            ANILIST_API,
            json={"query": _ANILIST_QUERY, "variables": {"idMal": int(item_id), "type": tipo_al}},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
            media = (data or {}).get("data", {}).get("Media")
            if not media:
                return None
            titulo_obj = media.get("title") or {}
            capa_obj = media.get("coverImage") or {}
            return {
                "title": titulo_obj.get("english") or titulo_obj.get("romaji"),
                "capa_url": capa_obj.get("medium") or capa_obj.get("large"),
            }
    except Exception as e:
        erros.registrar(e, "ao buscar dados para o resumo")
        return None


async def _buscar_info_mal(session: aiohttp.ClientSession, tipo: str, item_id: str) -> dict | None:
    endpoint = "anime" if tipo == "anime" else "manga"
    url = f"{MAL_API_BASE}/{endpoint}/{item_id}"
    try:
        async with mal_get(
            session, url,
            params={"fields": "title,main_picture"},
            timeout=aiohttp.ClientTimeout(total=10), comando=True,
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                titulo = data.get("title")
                capa = data.get("main_picture", {}) or {}
                if titulo:
                    return {"title": titulo, "capa_url": capa.get("medium") or capa.get("large")}
    except Exception as e:
        erros.registrar(e, "ao buscar dados para o resumo")
    return await _buscar_info_anilist(session, tipo, item_id)


async def _baixar_bytes(session: aiohttp.ClientSession, url: str) -> bytes | None:
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status == 200:
                return await resp.read()
    except Exception as e:
        erros.registrar(e, "ao buscar dados para o resumo")
    return None


async def _obter_capa(session: aiohttp.ClientSession, item_id: str, tipo: str, url: str | None) -> bytes | None:
    if not url:
        return None
    cache = carregar_capa(item_id, tipo)
    if cache:
        return cache
    img_bytes = await _baixar_bytes(session, url)
    if not img_bytes:
        return None
    try:
        comprimido = comprimir_capa(img_bytes)
    except Exception as e:
        erros.registrar(e, "ao preparar uma capa do resumo")
        return None
    salvar_capa(item_id, tipo, comprimido)
    return comprimido


# ──────────────────────────────────────────────
#  Montagem dos dados do resumo
# ──────────────────────────────────────────────

def _coletar_dados(username: str, mes_chave: str, guild_id: int) -> dict | None:
    """Tudo que sai do banco. Bloqueante. None se não houve atividade no mês."""
    itens = _buscar_itens_do_mes(username, mes_chave)
    # Se NENHUM item teve progresso real (só trocas de nota, ver
    # _teve_atividade_real), trata como se o mês não tivesse atividade —
    # senão o comando mostraria um card "vazio" só porque alguém reavaliou
    # algo de outro mês.
    if not any(_teve_atividade_real(i) for i in itens):
        return None

    quests, flingers_quests = _quests_do_mes(username, guild_id, mes_chave)
    nota_media = _nota_media(itens)
    nota_media_anterior = _nota_media(_buscar_itens_do_mes(username, _mes_chave_anterior(mes_chave)))
    return {
        "stats":          calcular_estatisticas_usuario(username, mes_chave),
        "capitulos":      sum(i["capitulos_mes"] for i in itens if i["tipo"] == "manga"),
        "minutos":        _tempo_assistido(itens),
        "quests":         quests,
        "flingers_quests": flingers_quests,
        "generos":        _generos_do_mes(itens),
        "nota_diferente": _nota_mais_diferente(username, guild_id, itens),
        "top3":           _top3_por_nota(itens),
        "nota_media":     nota_media,
        "delta_nota": (
            round(nota_media - nota_media_anterior, 2)
            if nota_media is not None and nota_media_anterior is not None
            else None
        ),
    }


async def montar_resumo(username: str, mes_chave: str, guild_id: int) -> dict | None:
    """
    Dados do card (ver _coletar_dados), com título e capa do top 3 e título da nota mais
    diferente. None se o usuário não teve nenhuma atividade registrada naquele mês.
    """
    dados = await asyncio.to_thread(_coletar_dados, username, mes_chave, guild_id)
    if dados is None:
        return None

    def sem_titulo(item: dict) -> str:
        return f"{'Anime' if item['tipo'] == 'anime' else 'Mangá'} #{item['item_id']}"

    top3 = []
    async with aiohttp.ClientSession(headers={"X-MAL-CLIENT-ID": MAL_CLIENT_ID}) as session:
        for item in dados["top3"]:
            info = await _buscar_info_mal(session, item["tipo"], item["item_id"]) or {}
            capa = await _obter_capa(session, item["item_id"], item["tipo"], info.get("capa_url"))
            top3.append({**item, "titulo": info.get("title") or sem_titulo(item), "capa": capa})
    dados["top3"] = top3

    diferente = dados["nota_diferente"]
    if diferente:
        tipo, item_id = diferente["tipo"], diferente["item_id"]
        titulo = next((i["titulo"] for i in top3 if (i["tipo"], i["item_id"]) == (tipo, item_id)), None)
        if titulo is None:
            titulo = (await obter_titulos(tipo, [item_id])).get(item_id)
        diferente["titulo"] = titulo or sem_titulo(diferente)
    return dados


def _formatar_delta(delta: float | None) -> str:
    if delta is None:
        return "—"
    if delta == 0:
        return "0.0"
    return f"{delta:+.1f}"


# ──────────────────────────────────────────────
#  Card visual — cabeçalho + banners do top 3 + estatísticas
# ──────────────────────────────────────────────

def gerar_imagem_resumo(username: str, avatar_bytes: bytes | None, mes: int, ano: int, dados: dict) -> bytes:
    s = _SS
    pad, card_w = _PAD * s, _CARD_W * s

    f_user      = _fonte(32 * s, negrito=True)
    f_sub       = _fonte(18 * s)
    f_titulo_it = _fonte(15 * s, negrito=True)
    f_nota      = _fonte(20 * s, negrito=True)
    f_stat_lbl  = _fonte(16 * s)
    f_stat_val  = _fonte(26 * s, negrito=True)
    f_stat_nome = _fonte(20 * s, negrito=True)    # valor que é um título, não um número
    f_detalhe   = _fonte(14 * s)
    f_vazio     = _fonte(15 * s)

    stats = dados["stats"]
    top3 = dados["top3"]
    generos = dados["generos"]
    diferente = dados["nota_diferente"]

    # "Nota média" já embute a comparação com o mês passado.
    valor_nota_media = "—"
    if dados["nota_media"] is not None:
        valor_nota_media = f"{dados['nota_media']:.1f}"
        if dados["delta_nota"] is not None:
            valor_nota_media += f" ({_formatar_delta(dados['delta_nota'])})"

    # Nota mais diferente: o título em destaque; embaixo, a nota, a média dos outros e a diferença
    titulo_diferente, detalhe_diferente = "—", ""
    if diferente:
        media = round(diferente["media"], 1)
        titulo_diferente = diferente["titulo"]
        detalhe_diferente = (
            f"Nota {diferente['score']} · servidor {media:.1f} ({_formatar_delta(diferente['score'] - media)})"
        )

    # (rótulo, valor, complemento ao lado do valor, detalhe embaixo): 9 itens, 3 por linha
    pares_stats = [
        ("Tempo assistido",      _formatar_tempo(dados["minutos"]), "", ""),
        ("Episódios assistidos", str(stats["episodios"]), "", ""),
        ("Animes completos",     str(stats["animes_completos"]), "", ""),
        ("Capítulos lidos",      str(dados["capitulos"]), "", ""),
        ("Volumes lidos",        str(stats["volumes"]), "", ""),
        ("Mangás completos",     str(stats["mangas_completos"]), "", ""),
        ("Quests completas",     str(dados["quests"]),
         f"+{dados['flingers_quests']:,} flingers".replace(",", ".") if dados["quests"] else "", ""),
        ("Nota média",           valor_nota_media, "", ""),
        ("Nota mais diferente",  titulo_diferente, "", detalhe_diferente),
    ]

    # ── Alturas dos blocos ──
    av_tam = _AV_TAM_HEADER * s
    gap = _BANNER_GAP * s
    esp = 16 * s                 # entre os blocos

    # Capas lado a lado (3 colunas), na proporção REAL do pôster.
    n_colunas = 3
    cov_w = (card_w - pad * 2 - gap * (n_colunas - 1)) // n_colunas
    cov_h = round(cov_w / _COVER_RATIO)
    bloco_capas_h = cov_h if top3 else 26 * s

    linhas_stats = (len(pares_stats) + _STAT_COLS - 1) // _STAT_COLS
    stats_h = (linhas_stats * _STAT_ROW_H + (_STAT_DETALHE_H if diferente else 0)) * s
    generos_h = _GENEROS_H * s if generos else 0

    altura = pad + av_tam + esp + bloco_capas_h + esp + stats_h + generos_h + pad

    # ── Canvas ──
    canvas = Image.new("RGB", (card_w, altura), _BG)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((0, 0, card_w - 1, altura - 1), radius=14 * s, fill=_CARD_BG)

    # ── Cabeçalho: avatar + nome + subtítulo ──
    avatar_img = _abrir_imagem(avatar_bytes, _placeholder_avatar())
    av = ImageOps.fit(avatar_img, (av_tam, av_tam))
    canvas.paste(av, (pad, pad), _mascara_circular((av_tam, av_tam)))

    # Nome e subtítulo centralizados com o avatar, medidos pela altura das maiúsculas
    tx = pad + av_tam + 18 * s
    user_dy, user_h = _altura_maiusculas(f_user)
    sub_dy, sub_h = _altura_maiusculas(f_sub)
    esp_nome = 15 * s
    ty = pad + (av_tam - user_h - esp_nome - sub_h) // 2
    nome = _truncar_texto(draw, f"@{username}", f_user, card_w - pad - tx)
    draw.text((tx, ty - user_dy), nome, font=f_user, fill=(255, 255, 255))
    draw.text((tx, ty + user_h + esp_nome - sub_dy), f"Resumo de {MESES_PT[mes]} de {ano}", font=f_sub, fill=_TEXT_MUTED)

    y = pad + av_tam + esp

    # ── Top 3 ──
    if top3:
        pad_in, bar_h = _BANNER_PAD * s, _BANNER_BAR_H * s
        mascara = _mascara_arredondada((cov_w, cov_h), 10 * s)
        titulo_dy, titulo_h = _altura_maiusculas(f_titulo_it)
        nota_dy, nota_h = _altura_maiusculas(f_nota)
        bar_y = y + cov_h - bar_h

        for idx, item in enumerate(top3):
            col_x = pad + idx * (cov_w + gap)

            # Compõe a barra DENTRO da capa e só depois aplica a máscara
            # arredondada, assim os cantos de baixo ficam arredondados.
            cov = ImageOps.fit(_abrir_imagem(item.get("capa"), _placeholder_cover()), (cov_w, cov_h)).convert("RGB")
            overlay = Image.new("RGBA", (cov_w, bar_h), (0, 0, 0, _BANNER_BAR_ALPHA))
            cov.paste(overlay.convert("RGB"), (0, cov_h - bar_h), overlay)
            canvas.paste(cov, (col_x, y), mascara)

            nota = str(item["score"])
            nota_x = col_x + cov_w - pad_in - draw.textlength(nota, font=f_nota)
            draw.text((nota_x, bar_y + (bar_h - nota_h) // 2 - nota_dy), nota, font=f_nota, fill=(255, 255, 255))

            titulo = _truncar_texto(draw, item["titulo"], f_titulo_it, nota_x - 10 * s - (col_x + pad_in))
            draw.text((col_x + pad_in, bar_y + (bar_h - titulo_h) // 2 - titulo_dy), titulo,
                      font=f_titulo_it, fill=(255, 255, 255))
    else:
        draw.text((pad, y), "Nenhuma nota registrada neste mês.", font=f_vazio, fill=_TEXT_MUTED)
    y += bloco_capas_h + esp

    # ── Estatísticas (grade 3x3) ──
    col_w = (card_w - pad * 2) // _STAT_COLS
    val_dy, val_h = _altura_maiusculas(f_stat_val)
    det_dy, det_h = _altura_maiusculas(f_detalhe)
    for i, (label, valor, complemento, detalhe) in enumerate(pares_stats):
        sx = pad + (i % _STAT_COLS) * col_w
        sy = y + (i // _STAT_COLS) * _STAT_ROW_H * s

        draw.text((sx, sy), label, font=f_stat_lbl, fill=_TEXT_MUTED)
        base = sy + 21 * s + val_dy + val_h      # linha de base comum a todos os valores
        if detalhe:
            nome_dy, nome_h = _altura_maiusculas(f_stat_nome)
            valor = _truncar_texto(draw, valor, f_stat_nome, col_w - 4 * s)
            draw.text((sx, base - nome_h - nome_dy), valor, font=f_stat_nome, fill=(255, 255, 255))
            draw.text((sx, sy + 54 * s), detalhe, font=f_detalhe, fill=_TEXT_MUTED)
            continue
        draw.text((sx, sy + 21 * s), valor, font=f_stat_val, fill=(255, 255, 255))
        if complemento:
            cx = sx + draw.textlength(valor, font=f_stat_val) + 8 * s
            draw.text((cx, base - det_h - det_dy), complemento, font=f_detalhe, fill=_TEXT_MUTED)
    y += stats_h

    # ── Gêneros: nome, % dos títulos do mês e barra ──
    if generos:
        draw.text((pad, y), "Gêneros mais vistos (% dos títulos)", font=f_stat_lbl, fill=_TEXT_MUTED)
        vao, barra_h = 16 * s, 6 * s
        gen_w = (card_w - pad * 2 - vao * (MAX_GENEROS - 1)) // MAX_GENEROS
        for i, (nome, pct) in enumerate(generos):
            gx, gy = pad + i * (gen_w + vao), y + 27 * s
            texto_pct = f"{pct}%"
            pct_x = gx + gen_w - draw.textlength(texto_pct, font=f_detalhe)
            draw.text((pct_x, gy), texto_pct, font=f_detalhe, fill=(255, 255, 255))
            draw.text((gx, gy), _truncar_texto(draw, nome, f_detalhe, pct_x - 6 * s - gx), font=f_detalhe, fill=_TEXT_MAIN)

            by = gy + 23 * s
            draw.rounded_rectangle((gx, by, gx + gen_w - 1, by + barra_h - 1), radius=barra_h // 2, fill=_ROW_BG)
            cheio = max(barra_h, gen_w * pct // 100)
            draw.rounded_rectangle((gx, by, gx + cheio - 1, by + barra_h - 1), radius=barra_h // 2, fill=COR_ANIME)

    return _finalizar_canvas(canvas)


# ──────────────────────────────────────────────
#  Cog
# ──────────────────────────────────────────────

class ResumoMesCog(commands.Cog):
    """Resumo pessoal de atividade no MAL (top 3 por nota + estatísticas), por mês."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="resumo_mes",
        description="Mostra o resumo pessoal de atividade no MAL de um usuário, num mês específico."
    )
    @app_commands.describe(
        usuario="Usuário do MyAnimeList monitorado nesta guild (comece a digitar para filtrar)",
        mes="Mês a consultar no formato MM/AAAA (padrão: mês anterior)",
    )
    async def resumo_mes(self, interaction: discord.Interaction, usuario: str, mes: str | None = None):
        await interaction.response.defer()

        usuarios_guild = carregar_usuarios(interaction.guild_id)
        username_real = next((u for u in usuarios_guild if u.lower() == usuario.lower()), None)
        if username_real is None:
            await interaction.followup.send(
                f"⚠️ `{usuario}` não está na lista de monitorados desta guild. "
                f"Use `/mal_entrar` primeiro, ou confira o nome com `/mal_lista`.",
                ephemeral=True
            )
            return

        agora = datetime.now(BRASILIA)
        alvo = parse_mes_str(mes, agora)
        if alvo is None:
            await interaction.followup.send(MSG_MES_INVALIDO, ephemeral=True)
            return
        ano_alvo, mes_alvo = alvo
        mes_chave = f"{ano_alvo:04d}-{mes_alvo:02d}"

        dados = await montar_resumo(username_real, mes_chave, interaction.guild_id)
        if dados is None:
            await interaction.followup.send(
                f"📊 Nenhuma atividade de `{username_real}` registrada em **{MESES_PT[mes_alvo]} de {ano_alvo}**."
            )
            return

        avatar_bytes = await asyncio.to_thread(carregar_avatar, username_real)
        png_bytes = await asyncio.to_thread(
            gerar_imagem_resumo, username_real, avatar_bytes, mes_alvo, ano_alvo, dados
        )

        buffer = BytesIO(png_bytes)
        buffer.seek(0)
        await interaction.followup.send(
            file=discord.File(buffer, filename=f"resumo_{username_real}_{mes_chave}.png")
        )

    @resumo_mes.autocomplete("usuario")
    async def usuario_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Sugere os usuários monitorados na guild onde o comando está sendo digitado."""
        if interaction.guild_id is None:
            return []

        usuarios = list(carregar_usuarios(interaction.guild_id))
        busca = current.lower().strip()

        # Quem começa com o texto digitado vem primeiro, depois quem só contém.
        comecam = sorted((u for u in usuarios if u.lower().startswith(busca)), key=str.lower)
        contem = sorted(
            (u for u in usuarios if busca in u.lower() and not u.lower().startswith(busca)),
            key=str.lower,
        )

        # O Discord aceita no máximo 25 opções por vez.
        return [app_commands.Choice(name=u, value=u) for u in (comecam + contem)[:25]]


async def setup(bot: commands.Bot):
    await bot.add_cog(ResumoMesCog(bot))