import asyncio
import sqlite3
from io import BytesIO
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
from utils.erros import erros
from utils.mal_comum import BRASILIA

DB_PATH = "usuarios.db"

# Pontuação: 1 episódio = 1 ponto, 1 volume = 2 pontos (conforme definido).
PESO_EPISODIO = 1
PESO_VOLUME   = 2

# Normalização de episódios por duração real (ver _multiplicador_duracao):
# um anime de 1 min/episódio não pode valer o mesmo que um de 24 min — sem
# isso, dá pra inflar a pontuação só maratonando animes curtos. 20 min é a
# duração "padrão" usada como referência; entre 20 e 30 min (a faixa mais
# comum de anime de TV) não há ajuste, pra não penalizar a maioria dos casos
# por variações pequenas e irrelevantes de duração.
BASE_DURACAO_MIN = 20
FAIXA_SEM_AJUSTE_MIN = 20
FAIXA_SEM_AJUSTE_MAX = 30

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
            SELECT
                COALESCE(SUM(volumes_mes), 0),
                COALESCE(SUM(completou_mes), 0)
            FROM mal_progresso_historico
            WHERE username = ? AND tipo = 'manga' AND mes_referencia = ?
            """,
            (username, mes),
        )
        volumes, mangas_completos = c.fetchone()

    episodios = 0
    episodios_ponderados = 0.0
    animes_completos = 0
    for ep_mes, comp_mes, duracao_min in linhas_anime:
        episodios += ep_mes
        animes_completos += comp_mes
        episodios_ponderados += ep_mes * _multiplicador_duracao(duracao_min)

    pontuacao = round(episodios_ponderados * PESO_EPISODIO + volumes * PESO_VOLUME)

    return {
        "username":             username,
        "episodios":            episodios,
        "episodios_ponderados": round(episodios_ponderados, 1),
        "animes_completos":     animes_completos,
        "volumes":              volumes,
        "mangas_completos":     mangas_completos,
        "pontuacao":            pontuacao,
    }


def montar_ranking_guild(guild_id: int, mes: str) -> list[dict]:
    """Retorna o ranking (desc. por pontuação) dos usuários monitorados nesta guild."""
    usuarios = carregar_usuarios(guild_id)
    stats = [calcular_estatisticas_usuario(u, mes) for u in usuarios]
    # Só entra no ranking quem teve alguma atividade no mês.
    stats = [s for s in stats if s["episodios"] or s["volumes"] or s["animes_completos"] or s["mangas_completos"]]
    stats.sort(key=lambda s: (s["pontuacao"], s["episodios"] + s["volumes"]), reverse=True)
    return stats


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
# Larguras das colunas de estatísticas; a de episódios também comporta os ponderados
_COLUNAS_STATS = (190, 88, 88, 80)

# Cor do número da posição; do 4º em diante, cinza
_MEDALHA_COR = {
    1: (255, 215, 0),    # ouro
    2: (200, 200, 210),  # prata
    3: (205, 127, 50),   # bronze
}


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
    f_valor   = _fonte(21 * s, negrito=True)
    f_extra   = _fonte(13 * s)

    pos_dy, pos_h = _altura_maiusculas(f_posicao)
    nome_dy, nome_h = _altura_maiusculas(f_nome)
    label_dy, label_h = _altura_maiusculas(f_label)
    valor_dy, valor_h = _altura_maiusculas(f_valor)
    extra_dy, extra_h = _altura_maiusculas(f_extra)

    av_tam = _AV_TAM * s
    mascara_avatar = _mascara_circular((av_tam, av_tam))
    esp_nome, esp_valor = 17 * s, 9 * s       # nome -> rótulos -> valores
    bloco_h = nome_h + esp_nome + label_h + esp_valor + valor_h

    y = pad
    for i, dados in enumerate(usuarios_pagina):
        posicao = indice_inicial + i
        draw.rounded_rectangle((pad, y, card_w - pad - 1, y + linha_h - 1), radius=8 * s, fill=_ROW_BG)

        # Posição, centralizada na coluna dela
        texto = str(posicao)
        px = pad + (_POSICAO_W * s - draw.textlength(texto, font=f_posicao)) / 2
        draw.text((px, y + (linha_h - pos_h) // 2 - pos_dy), texto, font=f_posicao,
                  fill=_MEDALHA_COR.get(posicao, _TEXT_MUTED))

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

        # Estatísticas. Os episódios ponderados pela duração só aparecem quando diferem
        # de forma perceptível dos reais (a maioria dos animes não tem ajuste).
        ponderados = ""
        if abs(dados["episodios"] - dados["episodios_ponderados"]) >= 1:
            ponderados = f"({dados['episodios_ponderados']:.1f} pond.)"
        colunas = [
            ("Episódios", dados["episodios"], ponderados),
            ("Animes",    dados["animes_completos"], ""),
            ("Volumes",   dados["volumes"], ""),
            ("Mangás",    dados["mangas_completos"], ""),
        ]
        label_y = topo + nome_h + esp_nome
        valor_y = label_y + label_h + esp_valor
        cx = tx
        for (label, valor, extra), largura in zip(colunas, _COLUNAS_STATS):
            draw.text((cx, label_y - label_dy), label, font=f_label, fill=_TEXT_MUTED)
            valor_txt = _milhar(valor)
            draw.text((cx, valor_y - valor_dy), valor_txt, font=f_valor,
                      fill=(255, 255, 255) if valor else _TEXT_MUTED)
            if extra:
                ex = cx + draw.textlength(valor_txt, font=f_valor) + 7 * s
                draw.text((ex, valor_y + valor_h - extra_h - extra_dy), extra, font=f_extra, fill=_TEXT_MUTED)
            cx += largura * s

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
                    if ja_enviado_neste_mes(guild.id, mes_chave):
                        continue
                    total = await self._enviar_relatorio_mensal(
                        canal, guild.id, ano_alvo, mes_alvo, continuar=True
                    )
                    marcar_enviado(guild.id, mes_chave)
                self._enviadas.pop((guild.id, ano_alvo, mes_alvo), None)
                print(f"[MAL Mensal] ✅ {guild.name}: relatório de {mes_chave} enviado ({total} usuário(s)).")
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
                  f"Se falhar, tenta de hora em hora até o dia {ULTIMO_DIA_TENTATIVA}.",
            inline=False
        )
        embed.set_footer(text="Use /modulo para ativar ou desativar.")
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(MalMensalCog(bot))