import asyncio
import sqlite3
from io import BytesIO
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta

import discord
from discord.ext import commands, tasks
from discord import app_commands
from PIL import Image, ImageDraw, ImageOps

from cogs.config_cog import get_config, modulo_ativo
from database.mal_repo import carregar_avatar, carregar_usuarios
from cogs.mal_visual import (
    _SS,
    _BG,
    _CARD_BG,
    _ROW_BG,
    _TEXT_MUTED,
    _CARD_W,
    _GAP,
    _PAD,
    _fonte,
    _mascara_circular,
    _abrir_imagem,
    _placeholder_avatar,
    _altura_maiusculas,
    _truncar_texto,
    _finalizar_canvas,
)
from cogs.utils.badges_utils import BADGES, conceder
from utils.banco import gravar_com_retentativa
from utils.erros import erros
from utils.mal_comum import BRASILIA
from utils.ui_v2 import criar_aviso

DB_PATH = "usuarios.db"

# Pontuação: 1 episódio = 1 ponto, 1 volume = 2 pontos (conforme definido).
PESO_EPISODIO = 1
PESO_VOLUME   = 2

# Manhwas e webtoons costumam não ter volumes. Quando o item não teve nenhum volume
# lido no mês, os capítulos viram volumes nesta proporção (com fração: 30 cap. = 2 vol.).
CAPITULOS_POR_VOLUME = 15

# Formatos com peso próprio: (pontos por volume, capítulos que valem 1 volume). Os demais,
# e as obras de formato ainda desconhecido, usam os valores acima. Novels são puro texto:
# um volume leva umas 5 vezes o tempo de um de mangá. Nomes do MAL (mal_manga_info.formato).
PESOS_POR_FORMATO = {
    "light_novel": (10, 20),
    "novel":       (10, 20),
}

# Normalização de episódios por duração real (ver _multiplicador_duracao):
# um anime de 1 min/episódio não pode valer o mesmo que um de 24 min — sem
# isso, dá pra inflar a pontuação só maratonando animes curtos. 20 min é a
# duração "padrão" usada como referência; entre 20 e 30 min (a faixa mais
# comum de anime de TV) não há ajuste, pra não penalizar a maioria dos casos
# por variações pequenas e irrelevantes de duração.
BASE_DURACAO_MIN = 20
FAIXA_SEM_AJUSTE_MIN = 20
FAIXA_SEM_AJUSTE_MAX = 30

# Prêmios do relatório automático: os primeiros PREMIADOS ganham flingers, PREMIO_POR_POSICAO a
# mais por colocação (10º = 100 ... 1º = 1000). Os 3 primeiros também ganham medalha.
PREMIADOS = 10
PREMIO_POR_POSICAO = 100

# Quantos usuários entram em cada imagem do ranking antes de continuar em
# uma nova mensagem — mesmo valor do ITENS_POR_IMAGEM do relatório horário.
USUARIOS_POR_IMAGEM = 2

MESES_PT = [
    "", "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
    "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro",
]


# ──────────────────────────────────────────────
#  Persistência — controle de envio (evita relatório duplicado)
# ──────────────────────────────────────────────

def _garantir_tabela_envios(conn: sqlite3.Connection):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mal_mensal_envios (
            guild_id INTEGER NOT NULL,
            mes      TEXT NOT NULL,  -- "YYYY-MM"
            enviado_em TEXT NOT NULL,
            PRIMARY KEY (guild_id, mes)
        )
        """
    )


def ja_enviado_neste_mes(guild_id: int, mes: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        _garantir_tabela_envios(conn)
        c = conn.cursor()
        c.execute(
            "SELECT 1 FROM mal_mensal_envios WHERE guild_id = ? AND mes = ?",
            (guild_id, mes)
        )
        return c.fetchone() is not None


def marcar_enviado(guild_id: int, mes: str):
    with sqlite3.connect(DB_PATH) as conn:
        _garantir_tabela_envios(conn)
        conn.execute(
            "INSERT OR REPLACE INTO mal_mensal_envios (guild_id, mes, enviado_em) VALUES (?, ?, ?)",
            (guild_id, mes, datetime.now(timezone.utc).isoformat())
        )
        conn.commit()


# ──────────────────────────────────────────────
#  Agregação — lê direto de mal_progresso_historico
# ──────────────────────────────────────────────

def _multiplicador_duracao(duracao_min: int) -> float:
    """
    Peso aplicado aos episódios de um anime conforme a duração real do
    episódio. Fora da faixa "normal" (20-30 min), escala linearmente com
    (duração / 20) — um episódio de 1 min vale 0.05x, um de 40 min vale 2x.
    Duração desconhecida (0, mangá ou ainda não populada) não penaliza nem
    beneficia: conta como peso cheio (1x).
    """
    if not duracao_min or duracao_min <= 0:
        return 1.0
    if FAIXA_SEM_AJUSTE_MIN <= duracao_min <= FAIXA_SEM_AJUSTE_MAX:
        return 1.0
    return duracao_min / BASE_DURACAO_MIN


def _pontos_leitura(formato: str | None, capitulos: int, volumes: int) -> float:
    """Pontos de uma obra no mês: pelos volumes ou, se não houve nenhum, pelos capítulos."""
    por_volume, caps_por_volume = PESOS_POR_FORMATO.get(formato, (PESO_VOLUME, CAPITULOS_POR_VOLUME))
    return (volumes or capitulos / caps_por_volume) * por_volume


def calcular_estatisticas_usuario(username: str, mes: str) -> dict:
    """
    Soma, para o `mes` informado ("YYYY-MM"), o progresso acumulado na
    tabela mal_progresso_historico (episodios_mes/volumes_mes/completou_mes).

    Episódios de anime são ponderados pela duração real do episódio
    (duracao_ep_min, ver _multiplicador_duracao) ANTES de somar pontos —
    sem isso, maratonar um anime de 1 min/episódio vale o mesmo que um de
    24 min, o que permite inflar a pontuação artificialmente. O número de
    episódios exibido na UI continua sendo o bruto (real); só a pontuação
    usa o valor ponderado.

    Mangás pontuam por volume, com peso conforme o formato (ver _pontos_leitura).

    O histórico tem uma linha por item por mês, então serve para qualquer mês, mesmo
    que o item tenha sido tocado de novo depois.
    """
    with sqlite3.connect(DB_PATH) as conn:
        c = conn.cursor()
        c.execute(
            """
            SELECT episodios_mes, completou_mes, duracao_ep_min
            FROM mal_progresso_historico
            WHERE username = ? AND tipo = 'anime' AND mes_referencia = ?
            """,
            (username, mes),
        )
        linhas_anime = c.fetchall()

        c.execute(
            """
            SELECT h.capitulos_mes, h.volumes_mes, h.completou_mes, i.formato
            FROM mal_progresso_historico h
            LEFT JOIN mal_manga_info i ON i.manga_id = h.item_id
            WHERE username = ? AND tipo = 'manga' AND mes_referencia = ?
            """,
            (username, mes),
        )
        linhas_manga = c.fetchall()

    episodios = 0
    minutos = 0      # episódio de duração desconhecida (0) não soma
    episodios_ponderados = 0.0
    animes_completos = 0
    for ep_mes, comp_mes, duracao_min in linhas_anime:
        episodios += ep_mes
        minutos += ep_mes * duracao_min
        animes_completos += comp_mes
        episodios_ponderados += ep_mes * _multiplicador_duracao(duracao_min)

    capitulos = volumes = mangas_completos = 0
    pontos_leitura = 0.0
    for cap_mes, vol_mes, comp_mes, formato in linhas_manga:
        capitulos += cap_mes
        volumes += vol_mes
        mangas_completos += comp_mes
        pontos_leitura += _pontos_leitura(formato, cap_mes, vol_mes)

    pontuacao = round(episodios_ponderados * PESO_EPISODIO + pontos_leitura)

    return {
        "username":             username,
        "episodios":            episodios,
        "episodios_ponderados": round(episodios_ponderados, 1),
        "minutos":              minutos,
        "animes_completos":     animes_completos,
        "capitulos":            capitulos,
        "volumes":              volumes,
        "mangas_completos":     mangas_completos,
        "pontuacao":            pontuacao,
    }


def montar_ranking_guild(guild_id: int, mes: str) -> list[dict]:
    """Retorna o ranking (desc. por pontuação) dos usuários monitorados nesta guild."""
    usuarios = carregar_usuarios(guild_id)
    stats = [calcular_estatisticas_usuario(u, mes) for u in usuarios]
    # Só entra no ranking quem teve alguma atividade no mês.
    # A pontuação entra na conta por quem só leu capítulos de obras sem volume.
    stats = [s for s in stats if s["pontuacao"] or s["episodios"] or s["volumes"]
             or s["animes_completos"] or s["mangas_completos"]]
    stats.sort(key=lambda s: (s["pontuacao"], s["episodios"] + s["volumes"]), reverse=True)
    return stats


# ──────────────────────────────────────────────
#  Prêmios — só no relatório automático (ver MalMensalCog._premiar)
# ──────────────────────────────────────────────

@dataclass
class Premio:
    posicao: int
    username: str
    discord_id: int | None
    flingers: int = 0      # 0 = não recebeu (ver repetida)
    repetida: bool = False    # segunda conta de alguém já premiado numa posição melhor


def _campeao_de_quests(conn: sqlite3.Connection, guild_id: int, mes: str) -> tuple[int, int] | None:
    """(discord_id, quantidade) de quem mais concluiu quests no mês, de anime e mangá, de qualquer
    origem. Empate: quem ganhou mais flingers nelas e, depois, quem terminou primeiro."""
    partes = " UNION ALL ".join(
        f"SELECT discord_id, recompensa, concluida_em FROM {tabela} "
        "WHERE guild_id = :g AND status = 'completa' AND substr(concluida_em, 1, 7) = :m"
        for tabela in ("anime_quests", "manga_quests"))
    return conn.execute(
        f"SELECT discord_id, COUNT(*) FROM ({partes}) GROUP BY discord_id "
        "ORDER BY COUNT(*) DESC, SUM(recompensa) DESC, MAX(concluida_em) LIMIT 1",
        {"g": guild_id, "m": mes},
    ).fetchone()


def premiar_mes(guild_id: int, mes: str, nomes: dict[int, str]) -> tuple[list[Premio], tuple[int, int] | None] | None:
    """
    Paga os flingers e dá as medalhas do mês, tudo na mesma transação. Retorna (prêmios, campeão
    de quests), ou None se o mês já foi premiado neste servidor.

    `nomes` ({discord_id: nome}) serve para registrar quem ainda não usou a economia do bot.
    """
    ranking = [u for u in montar_ranking_guild(guild_id, mes) if u["pontuacao"] > 0][:PREMIADOS]
    agora = datetime.now(timezone.utc).isoformat()
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("INSERT OR IGNORE INTO mal_mensal_premios (guild_id, mes, pago_em) VALUES (?, ?, ?)",
                            (guild_id, mes, agora)).rowcount:
            return None

        donos = dict(conn.execute("SELECT username, discord FROM mal_usuarios WHERE guild_id = ?", (guild_id,)))
        premios, premiados = [], set()
        for posicao, usuario in enumerate(ranking, 1):
            premio = Premio(posicao, usuario["username"], donos.get(usuario["username"]))
            premios.append(premio)
            if not premio.discord_id:
                continue
            if premio.discord_id in premiados:
                premio.repetida = True
                continue
            premiados.add(premio.discord_id)
            premio.flingers = (PREMIADOS + 1 - posicao) * PREMIO_POR_POSICAO
            conn.execute(
                "INSERT OR IGNORE INTO usuarios (id, guild_id, nome, discriminator, data_registro) VALUES (?, ?, ?, '0', ?)",
                (premio.discord_id, guild_id, nomes.get(premio.discord_id, premio.username),
                 datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            )
            conn.execute("UPDATE usuarios SET flingers = flingers + ? WHERE id = ? AND guild_id = ?",
                         (premio.flingers, premio.discord_id, guild_id))
            if posicao <= 3:
                conceder(conn, premio.discord_id, guild_id, f"mensal_{posicao}", mes)

        campeao = _campeao_de_quests(conn, guild_id, mes)
        if campeao:
            conceder(conn, campeao[0], guild_id, "quests_mes", mes)
    return premios, campeao


def texto_premios(premios: list[Premio], campeao: tuple[int, int] | None) -> str:
    linhas = []
    for p in premios:
        medalha = f"{BADGES[f'mensal_{p.posicao}'].emoji} " if p.posicao <= 3 and p.flingers else ""
        if p.flingers:
            linhas.append(f"{medalha}**{p.posicao}º** <@{p.discord_id}> · +{_milhar(p.flingers)} flingers")
        elif p.repetida:
            linhas.append(f"**{p.posicao}º** `{p.username}` · segunda conta, já premiada acima")
        else:
            linhas.append(f"**{p.posicao}º** `{p.username}` · sem Discord vinculado")
    if campeao:
        quests = "1 quest" if campeao[1] == 1 else f"{campeao[1]} quests"
        linhas.append(f"\n{BADGES['quests_mes'].emoji} **Mais quests no mês:** <@{campeao[0]}> · {quests}")
    linhas.append("-# As medalhas aparecem no `/perfil`.")
    return "\n".join(linhas)


# Último dia do mês em que o loop ainda tenta enviar o relatório do mês anterior
ULTIMO_DIA_TENTATIVA = 3


def mes_anterior(referencia: datetime) -> tuple[int, int]:
    """Retorna (ano, mes) do mês anterior ao de `referencia`."""
    if referencia.month == 1:
        return referencia.year - 1, 12
    return referencia.year, referencia.month - 1


MSG_MES_INVALIDO = "❌ Mês inválido. Use o formato **MM/AAAA**, por exemplo `03/2025`."


def parse_mes_str(mes_str: str | None, agora: datetime) -> tuple[int, int] | None:
    """Converte 'MM/AAAA' pra (ano, mes); usa o mês anterior a `agora` se vazio.
    Retorna None se o texto não for um mês válido (ex.: '13/2025')."""
    if not mes_str:
        return mes_anterior(agora)
    try:
        mes_part, ano_part = mes_str.split("/")
        mes, ano = int(mes_part), int(ano_part)
    except ValueError:
        return None
    if not (1 <= mes <= 12 and 1000 <= ano <= 9999):
        return None
    return ano, mes


# ──────────────────────────────────────────────
#  Geração dos cards visuais (reaproveita o estilo do mal_tracker_cog)
# ──────────────────────────────────────────────

_LINHA_H    = 122   # altura do retângulo de cada usuário
_AV_TAM     = 78
_POSICAO_W  = 62    # coluna do número da posição
_PONTOS_W   = 112   # coluna da pontuação, à direita
_COLUNA_STATS = 236    # largura de cada coluna de estatísticas (animes e mangás)


def _formatar_tempo(minutos: int) -> str:
    horas, resto = divmod(minutos, 60)
    if not horas:
        return f"{resto}min"
    return f"{horas}h {resto}min" if resto else f"{horas}h"


def _milhar(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def gerar_cabecalho_mensal(mes: int, ano: int, total_usuarios: int, total_pontos: int) -> bytes:
    """Card de abertura, no estilo do cabeçalho do tracker (gerar_imagem_cabecalho)."""
    s = _SS
    pad, card_w = _PAD * s, _CARD_W * s

    f_titulo = _fonte(32 * s, negrito=True)
    f_sub    = _fonte(21 * s)

    titulo = "RELATÓRIO MENSAL"
    texto_usuarios = "usuário" if total_usuarios == 1 else "usuários"
    sub = f"{MESES_PT[mes]} de {ano}   ·   {total_usuarios} {texto_usuarios}   ·   {_milhar(total_pontos)} pontos"

    # Título e subtítulo centralizados no card, medidos pela altura das maiúsculas
    titulo_dy, titulo_h = _altura_maiusculas(f_titulo)
    sub_dy, sub_h = _altura_maiusculas(f_sub)
    esp = 20 * s
    margem = 26 * s
    altura = margem * 2 + titulo_h + esp + sub_h

    canvas = Image.new("RGB", (card_w, altura), _BG)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((0, 0, card_w - 1, altura - 1), radius=14 * s, fill=_CARD_BG)

    titulo_w = draw.textlength(titulo, font=f_titulo)
    draw.text(((card_w - titulo_w) // 2, margem - titulo_dy), titulo, font=f_titulo, fill=(255, 255, 255))

    sub = _truncar_texto(draw, sub, f_sub, card_w - pad * 2)
    sub_w = draw.textlength(sub, font=f_sub)
    draw.text(((card_w - sub_w) // 2, margem + titulo_h + esp - sub_dy), sub, font=f_sub, fill=_TEXT_MUTED)

    return _finalizar_canvas(canvas)


def gerar_imagem_ranking(usuarios_pagina: list[dict], indice_inicial: int, pagina: int, total_paginas: int) -> bytes:
    """
    Card com uma linha por usuário: posição, avatar, nome, estatísticas em colunas
    (rótulo em cinza e valor em negrito, como no resumo do mês) e pontuação à direita.
    """
    s = _SS
    pad, linha_h, gap, card_w = _PAD * s, _LINHA_H * s, _GAP * s, _CARD_W * s

    n = len(usuarios_pagina)
    altura = pad * 2 + n * linha_h + max(0, n - 1) * gap
    canvas = Image.new("RGB", (card_w, altura), _BG)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((0, 0, card_w - 1, altura - 1), radius=14 * s, fill=_CARD_BG)

    f_posicao = _fonte(30 * s, negrito=True)
    f_nome    = _fonte(25 * s, negrito=True)
    f_label   = _fonte(15 * s)
    f_coluna  = _fonte(21 * s)
    f_valor   = _fonte(21 * s, negrito=True)
    f_extra   = _fonte(15 * s)

    pos_dy, pos_h = _altura_maiusculas(f_posicao)
    nome_dy, nome_h = _altura_maiusculas(f_nome)
    label_dy, label_h = _altura_maiusculas(f_label)
    coluna_dy, coluna_h = _altura_maiusculas(f_coluna)
    valor_dy, valor_h = _altura_maiusculas(f_valor)
    extra_dy, extra_h = _altura_maiusculas(f_extra)

    av_tam = _AV_TAM * s
    mascara_avatar = _mascara_circular((av_tam, av_tam))
    esp_nome, esp_valor = 14 * s, 9 * s       # nome -> rótulos -> valores
    bloco_h = nome_h + esp_nome + coluna_h + esp_valor + valor_h

    y = pad
    for i, dados in enumerate(usuarios_pagina):
        posicao = indice_inicial + i
        draw.rounded_rectangle((pad, y, card_w - pad - 1, y + linha_h - 1), radius=8 * s, fill=_ROW_BG)

        # Posição, centralizada na coluna dela
        texto = str(posicao)
        px = pad + (_POSICAO_W * s - draw.textlength(texto, font=f_posicao)) / 2
        draw.text((px, y + (linha_h - pos_h) // 2 - pos_dy), texto, font=f_posicao,
                  fill=(255, 255, 255))

        # Avatar
        av_x = pad + _POSICAO_W * s
        avatar_img = _abrir_imagem(carregar_avatar(dados["username"]), _placeholder_avatar())
        canvas.paste(ImageOps.fit(avatar_img, (av_tam, av_tam)), (av_x, y + (linha_h - av_tam) // 2), mascara_avatar)

        # Pontuação
        pontos_cx = card_w - pad - _PONTOS_W * s / 2
        pontos_texto = _milhar(dados["pontuacao"])
        tam = 32
        while tam > 12 and draw.textlength(pontos_texto, font=_fonte(tam * s, negrito=True)) > (_PONTOS_W - 16) * s:
            tam -= 1      # número grande encolhe para não passar da coluna
        f_pontos = _fonte(tam * s, negrito=True)
        pontos_dy, pontos_h = _altura_maiusculas(f_pontos)
        topo = y + (linha_h - pontos_h - 11 * s - label_h) // 2
        draw.text((pontos_cx - draw.textlength(pontos_texto, font=f_pontos) / 2, topo - pontos_dy),
                  pontos_texto, font=f_pontos, fill=(255, 255, 255))
        draw.text((pontos_cx - draw.textlength("pontos", font=f_label) / 2, topo + pontos_h + 11 * s - label_dy),
                  "pontos", font=f_label, fill=_TEXT_MUTED)

        # Nome
        tx = av_x + av_tam + 18 * s
        topo = y + (linha_h - bloco_h) // 2
        nome = _truncar_texto(draw, f"@{dados['username']}", f_nome, card_w - pad - (_PONTOS_W + 8) * s - tx)
        draw.text((tx, topo - nome_dy), nome, font=f_nome, fill=(255, 255, 255))

        # Estatísticas: completos no mês em destaque e, ao lado, menor, o que foi visto/lido
        colunas = [
            ("Animes", dados["animes_completos"], dados["episodios"] or dados["minutos"],
             f"{_milhar(dados['episodios'])} ep · {_formatar_tempo(dados['minutos'])}"),
            ("Mangás", dados["mangas_completos"], dados["capitulos"] or dados["volumes"],
             f"{_milhar(dados['capitulos'])} cap · {_milhar(dados['volumes'])} vol"),
        ]
        label_y = topo + nome_h + esp_nome
        valor_y = label_y + coluna_h + esp_valor
        cx = tx
        for label, valor, teve_atividade, extra in colunas:
            draw.text((cx, label_y - coluna_dy), label, font=f_coluna, fill=(255, 255, 255))
            valor_txt = _milhar(valor)
            draw.text((cx, valor_y - valor_dy), valor_txt, font=f_valor,
                      fill=(255, 255, 255) if valor else _TEXT_MUTED)
            if teve_atividade:
                ex = cx + draw.textlength(valor_txt, font=f_valor) + 8 * s
                extra = _truncar_texto(draw, extra, f_extra, cx + (_COLUNA_STATS - 8) * s - ex)
                draw.text((ex, valor_y + valor_h - extra_h - extra_dy), extra, font=f_extra, fill=_TEXT_MUTED)
            cx += _COLUNA_STATS * s

        y += linha_h + gap

    return _finalizar_canvas(canvas)


# ──────────────────────────────────────────────
#  Cog
# ──────────────────────────────────────────────

class MalMensalCog(commands.Cog):
    """Relatório mensal de atividade (animes/mangás completados, episódios/volumes) no MAL."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # (guild, ano, mês) -> quantas mensagens do relatório já saíram (retomada após falha)
        self._enviadas: dict[tuple[int, int, int], int] = {}
        self._lock_envio = asyncio.Lock()   # loop e /mal_mensal_forcar não enviam juntos
        self.monitorar_mensal_loop.start()

    def cog_unload(self):
        self.monitorar_mensal_loop.cancel()

    # ──────────────────────────────────────────
    #  Geração + envio do relatório
    # ──────────────────────────────────────────

    @staticmethod
    def _gerar_relatorio(guild_id: int, ano: int, mes: int) -> tuple[int, list[tuple[bytes, str]]]:
        """Monta o relatório inteiro: (usuários no ranking, [(png, nome do arquivo)]).
        Bloqueante (banco + Pillow): use asyncio.to_thread."""
        ranking = montar_ranking_guild(guild_id, f"{ano:04d}-{mes:02d}")
        if not ranking:
            return 0, []

        total_pontos = sum(u["pontuacao"] for u in ranking)
        lotes = [ranking[i:i + USUARIOS_POR_IMAGEM] for i in range(0, len(ranking), USUARIOS_POR_IMAGEM)]

        imagens = [(
            gerar_cabecalho_mensal(mes, ano, len(ranking), total_pontos),
            "mal_mensal_cabecalho.png",
        )]
        indice = 1
        for pagina_idx, lote in enumerate(lotes):
            sufixo = f"_{pagina_idx + 1}" if len(lotes) > 1 else ""
            imagens.append((
                gerar_imagem_ranking(lote, indice, pagina_idx, len(lotes)), f"mal_mensal{sufixo}.png"
            ))
            indice += len(lote)
        return len(ranking), imagens

    async def _enviar_relatorio_mensal(self, canal: discord.TextChannel, guild_id: int, ano: int, mes: int,
                                       *, continuar: bool = False) -> int:
        """
        Envia o relatório. Com `continuar` (usado pelo loop), uma nova tentativa segue da
        mensagem em que a anterior parou, em vez de repetir as que já saíram no canal.
        """
        chave = (guild_id, ano, mes)
        if not continuar:
            self._enviadas.pop(chave, None)

        # tudo pronto antes do primeiro envio: erro ao gerar não deixa relatório pela metade
        total, imagens = await asyncio.to_thread(self._gerar_relatorio, guild_id, ano, mes)

        if not imagens:
            if not self._enviadas.get(chave):
                await canal.send(
                    f"📊 **Relatório mensal — {MESES_PT[mes]} de {ano}**\n"
                    f"Nenhuma atividade registrada por aqui neste período."
                )
                self._enviadas[chave] = 1
            return 0

        for n, (png_bytes, nome) in enumerate(imagens):
            if n < self._enviadas.get(chave, 0):
                continue
            await canal.send(file=discord.File(BytesIO(png_bytes), filename=nome))
            self._enviadas[chave] = n + 1
            await asyncio.sleep(0.3)

        return total

    async def _premiar(self, canal: discord.TextChannel, guild: discord.Guild, ano: int, mes: int):
        """Paga e anuncia os prêmios do mês, uma única vez por servidor."""
        nomes = {m.id: m.name for m in guild.members}
        resultado = []
        await gravar_com_retentativa(
            f"prêmios do relatório mensal de {mes:02d}/{ano} em '{guild.name}'",
            lambda: resultado.append(premiar_mes(guild.id, f"{ano:04d}-{mes:02d}", nomes)),
        )   # se não gravou, a próxima volta do loop tenta de novo
        if not resultado or resultado[0] is None:
            return
        premios, campeao = resultado[0]
        if not campeao and not any(p.flingers for p in premios):
            return
        # allowed_mentions vazio: mostra os nomes sem notificar ninguém
        await canal.send(
            view=criar_aviso(f"🏆 Prêmios de {MESES_PT[mes]} de {ano}", texto_premios(premios, campeao),
                             discord.Colour.gold()),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # ──────────────────────────────────────────
    #  Loop — todo dia 1º às 12:00 (horário de Brasília); se falhar ou o bot
    #  estiver desligado, tenta de hora em hora até o dia ULTIMO_DIA_TENTATIVA
    # ──────────────────────────────────────────

    @tasks.loop(hours=1)
    async def monitorar_mensal_loop(self):
        await self.bot.wait_until_ready()
        agora = datetime.now(BRASILIA)
        primeira = agora.day == 1 and agora.hour == 12
        if agora.day > ULTIMO_DIA_TENTATIVA or (agora.day == 1 and agora.hour < 12):
            return

        ano_alvo, mes_alvo = mes_anterior(agora)
        mes_chave = f"{ano_alvo:04d}-{mes_alvo:02d}"

        for guild in self.bot.guilds:
            try:
                if not modulo_ativo(guild.id, "mal_mensal"):
                    continue

                canal_id = get_config(guild.id, "canal_mal")
                if not canal_id:
                    if primeira:   # sem repetir o aviso a cada tentativa
                        print(f"[MAL Mensal] Guild '{guild.name}': canal_mal não configurado, pulando.")
                    continue

                canal = self.bot.get_channel(canal_id)
                if canal is None:
                    if primeira:
                        print(f"[MAL Mensal] ⚠️  Canal {canal_id} não encontrado na guild {guild.name}.")
                    continue

                async with self._lock_envio:
                    if not ja_enviado_neste_mes(guild.id, mes_chave):
                        total = await self._enviar_relatorio_mensal(
                            canal, guild.id, ano_alvo, mes_alvo, continuar=True
                        )
                        marcar_enviado(guild.id, mes_chave)
                        self._enviadas.pop((guild.id, ano_alvo, mes_alvo), None)
                        print(f"[MAL Mensal] ✅ {guild.name}: relatório de {mes_chave} enviado ({total} usuário(s)).")
                    # Fora do "if": relatório forçado por um admin não premia, mas também não tira o prêmio
                    await self._premiar(canal, guild, ano_alvo, mes_alvo)
            except Exception as e:
                erros.registrar(e, f"Erro ao processar guild '{guild.name}'")

    @monitorar_mensal_loop.before_loop
    async def antes_do_loop(self):
        await self.bot.wait_until_ready()

    @monitorar_mensal_loop.error
    async def monitorar_mensal_loop_error(self, error: Exception):
        erros.registrar(error, "erro fatal no monitorar_mensal_loop (reinicia em 60s)")
        # Sem checar is_running(): aqui a task ainda está viva, então ele é sempre True.
        await asyncio.sleep(60)
        self.monitorar_mensal_loop.restart()

    # ──────────────────────────────────────────
    #  Comandos
    # ──────────────────────────────────────────

    @app_commands.command(name="mal_mensal", description="Mostra o relatório mensal de atividade no MAL.")
    @app_commands.describe(mes="Mês a consultar no formato MM/AAAA (padrão: mês anterior)")
    async def mal_mensal(self, interaction: discord.Interaction, mes: str | None = None):
        if not modulo_ativo(interaction.guild_id, "mal_mensal"):
            await interaction.response.send_message(
                "🚫 O módulo de relatório mensal do MAL está desativado neste servidor.", ephemeral=True
            )
            return
        await interaction.response.defer()
        agora = datetime.now(BRASILIA)
        alvo = parse_mes_str(mes, agora)
        if alvo is None:
            await interaction.followup.send(MSG_MES_INVALIDO, ephemeral=True)
            return
        ano_alvo, mes_alvo = alvo

        _, imagens = await asyncio.to_thread(self._gerar_relatorio, interaction.guild_id, ano_alvo, mes_alvo)
        if not imagens:
            await interaction.followup.send(
                f"📊 Nenhuma atividade registrada em **{MESES_PT[mes_alvo]} de {ano_alvo}**."
            )
            return

        # O primeiro card responde ao comando; os demais vão como mensagens normais no canal
        for n, (png_bytes, nome) in enumerate(imagens):
            enviar = interaction.channel.send if n else interaction.followup.send
            await enviar(file=discord.File(BytesIO(png_bytes), filename=nome))

    @app_commands.command(name="mal_mensal_forcar", description="[Admin] Força o envio do relatório mensal agora.")
    @app_commands.describe(mes="Mês a enviar no formato MM/AAAA (padrão: mês anterior)")
    @app_commands.checks.has_permissions(administrator=True)
    async def mal_mensal_forcar(self, interaction: discord.Interaction, mes: str | None = None):
        if not modulo_ativo(interaction.guild_id, "mal_mensal"):
            await interaction.response.send_message(
                "🚫 O módulo de relatório mensal do MAL está desativado neste servidor. "
                "Use `/modulo` para reativá-lo antes de forçar o envio.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        agora = datetime.now(BRASILIA)
        alvo = parse_mes_str(mes, agora)
        if alvo is None:
            await interaction.followup.send(MSG_MES_INVALIDO, ephemeral=True)
            return
        ano_alvo, mes_alvo = alvo

        canal_id = get_config(interaction.guild_id, "canal_mal")
        canal = self.bot.get_channel(canal_id) if canal_id else None
        if canal is None:
            await interaction.followup.send(
                "❌ Canal do MAL não configurado. Use `/config_canal` para definir.", ephemeral=True
            )
            return

        async with self._lock_envio:
            total = await self._enviar_relatorio_mensal(canal, interaction.guild_id, ano_alvo, mes_alvo)
            # forçou o mês que o loop ainda ia enviar: marca para não sair duas vezes
            if (ano_alvo, mes_alvo) == mes_anterior(agora):
                marcar_enviado(interaction.guild_id, f"{ano_alvo:04d}-{mes_alvo:02d}")
        await interaction.followup.send(
            f"✅ Relatório de **{MESES_PT[mes_alvo]}/{ano_alvo}** enviado com **{total}** usuário(s) no ranking.",
            ephemeral=True
        )

    @app_commands.command(name="mal_mensal_status", description="[Admin] Mostra quando é o próximo relatório mensal.")
    @app_commands.checks.has_permissions(administrator=True)
    async def mal_mensal_status(self, interaction: discord.Interaction):
        proxima = self.monitorar_mensal_loop.next_iteration
        prox_str = f"<t:{int(proxima.timestamp())}:R>" if proxima else "desconhecido"

        agora = datetime.now(BRASILIA)
        if agora.day == 1 and agora.month == 1:
            ano_p, mes_p = agora.year, 1
        else:
            if agora.month == 12:
                ano_p, mes_p = agora.year + 1, 1
            else:
                ano_p, mes_p = agora.year, agora.month + 1
        mes_chave = f"{ano_p:04d}-{(mes_p - 1) or 12:02d}"

        modulo_status = "✅ Ativado" if modulo_ativo(interaction.guild_id, "mal_mensal") else "🚫 Desativado"

        embed = discord.Embed(title="📅 MAL Mensal — Status", color=0x2E51A2)
        embed.add_field(name="Módulo neste servidor", value=modulo_status, inline=False)
        embed.add_field(name="Próxima checagem do loop", value=prox_str, inline=False)
        embed.add_field(
            name="Envio",
            value="Todo dia 1º às 12:00 (horário de Brasília), reportando o mês anterior. "
                  f"Se falhar, tenta de hora em hora até o dia {ULTIMO_DIA_TENTATIVA}.\n"
                  f"Os {PREMIADOS} primeiros ganham flingers (só no relatório automático).",
            inline=False
        )
        embed.set_footer(text="Use /modulo para ativar ou desativar.")
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(MalMensalCog(bot))