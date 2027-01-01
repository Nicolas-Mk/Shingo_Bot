"""
Perfil em imagem: o card do /perfil, o background personalizado e o envio dele.

O background é comprado na loja (item de sistema, ver cogs/loja.py), uma vez por servidor;
depois disso a pessoa troca a imagem quando quiser. Sem imagem, o fundo é COR_FUNDO_PADRAO.
"""
import asyncio
import functools
import re
import sqlite3
import unicodedata
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from io import BytesIO

import aiohttp
import discord
from PIL import Image, ImageDraw, ImageFont, ImageOps

from cogs.mal_visual import (
    _SS, _abrir_imagem, _altura_maiusculas, _finalizar_canvas, _fonte,
    _mascara_circular, _mascara_icone, _para_jpeg, _placeholder_avatar,
)
from cogs.utils.badges_utils import Badge, BadgeDoPerfil, ler_badges
from cogs.utils.radar_utils import ListaDoPerfil, desenhar_radar, ler_lista
from utils.mal_comum import nome_fonte
from utils.niveis import xp_necessario
from utils.ui_v2 import formatar_nome

DB_PATH = "usuarios.db"

COR_FUNDO_PADRAO = (52, 68, 120)   # perfil de quem não tem background personalizado
COR_PAINEL       = (13, 17, 25, 185)   # escuro e translúcido: o texto fica legível em qualquer imagem
OPACIDADE_BACKGROUND = 0.8             # o resto é COR_ATRAS: escurece a imagem para o texto aparecer
COR_ATRAS        = COR_PAINEL[:3]
COR_BARRA        = (99, 155, 255)
COR_BARRA_VAZIA  = (52, 60, 80)
_BRANCO          = (255, 255, 255)

LARGURA, MARGEM, ESPACO, RAIO = 860, 24, 12, 14
RADAR = (80, 60)         # metade da largura e da altura do gráfico
LARGURA_RADAR = 364      # com os textos dos lados
LARGURA_ECONOMIA = 300
BADGES_POR_LINHA = 4
DESCRICAO_LINHAS = 15   # mais que isso (só com muitas quebras de linha) termina em "…"

TAMANHO_MAX_ARQUIVO = 8 * 1024 * 1024
PIXELS_MAX = 50_000_000     # imagem pequena em disco pode ocupar gigabytes ao abrir
LADO_MAX   = 2 * LARGURA

MSG_SEM_ITEM = "❌ Você ainda não tem o **Background de perfil**. Compre em `/loja`."
MSG_IMAGEM_INVALIDA = "❌ Não consegui usar esse arquivo. Envie uma imagem png, jpg ou webp."


# ──────────────────────────────────────────────
#  Banco (bloqueante: chamar com asyncio.to_thread)
# ──────────────────────────────────────────────

@dataclass
class Perfil:
    nome: str
    nome_exibido: str
    registrado_em: str
    descricao: str
    xp: int
    nivel: int
    carteira: int
    banco: int
    colocacao: int   # no /topnivel do servidor
    background: bytes | None = None
    badges: list[BadgeDoPerfil] = field(default_factory=list)
    lista: ListaDoPerfil | None = None


def ler_perfil(user_id: int, guild_id: int, nome_exibido: str) -> Perfil | None:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        r = conn.execute(
            """
            SELECT u.nome, u.discriminator, u.data_registro, u.descricao, u.xp, u.nivel,
                   u.flingers, u.banco, b.imagem,
                   (SELECT COUNT(*) + 1 FROM usuarios o
                    WHERE o.guild_id = u.guild_id
                      AND (-o.nivel, -o.xp, o.id) < (-u.nivel, -u.xp, u.id))   -- mesma ordem do /topnivel
            FROM usuarios u
            LEFT JOIN perfil_backgrounds b ON b.discord_id = u.id AND b.guild_id = u.guild_id
            WHERE u.id = ? AND u.guild_id = ?
            """,
            (user_id, guild_id),
        ).fetchone()
        badges = ler_badges(conn, user_id, guild_id)
        lista = ler_lista(conn, user_id, guild_id)
    if not r:
        return None
    nome = formatar_nome(r[0] or nome_exibido, r[1])
    return Perfil(nome, nome_exibido, r[2] or "", r[3] or "", r[4], r[5], r[6] or 0, r[7] or 0, r[9], r[8],
                  badges, lista)


def tem_background(user_id: int, guild_id: int) -> bool:
    """Se a pessoa comprou o item (mesmo que ainda não tenha enviado uma imagem)."""
    with closing(sqlite3.connect(DB_PATH)) as conn:
        return conn.execute(
            "SELECT 1 FROM perfil_backgrounds WHERE discord_id = ? AND guild_id = ?", (user_id, guild_id)
        ).fetchone() is not None


def salvar_background(user_id: int, guild_id: int, imagem: bytes) -> bool:
    """Só grava para quem comprou o item. Retorna se gravou."""
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        return conn.execute(
            "UPDATE perfil_backgrounds SET imagem = ? WHERE discord_id = ? AND guild_id = ?",
            (imagem, user_id, guild_id),
        ).rowcount > 0


# ──────────────────────────────────────────────
#  Texto com emoji e outros alfabetos
# ──────────────────────────────────────────────
#
# A fonte dos cards não tem emoji colorido, japonês nem coreano, e aqui o texto é livre.
# Cada trecho usa a primeira fonte que tem o caractere.

_FONTE_EMOJI = "seguiemj.ttf"
_RESERVAS = ("YuGothM.ttc", "malgun.ttf", "seguisym.ttf")


@functools.lru_cache(maxsize=64)
def _fonte_reserva(nome: str, tamanho: int) -> ImageFont.FreeTypeFont | None:
    try:
        return ImageFont.truetype(nome, tamanho)
    except OSError:
        return None


@functools.lru_cache(maxsize=4096)
def _tem_glifo(nome: str | None, negrito: bool, ch: str) -> bool:
    """Compara com o desenho de "caractere inexistente" da própria fonte. nome=None: fonte dos cards."""
    fonte = _fonte(20, negrito) if nome is None else _fonte_reserva(nome, 20)
    return fonte is not None and bytes(fonte.getmask(ch)) != bytes(fonte.getmask("\uffff"))


def _nome_da_fonte(ch: str, negrito: bool) -> str | None:
    if ord(ch) >= 0x1F000 and _tem_glifo(_FONTE_EMOJI, False, ch):
        return _FONTE_EMOJI
    if ch.isspace() or _tem_glifo(None, negrito, ch):
        return None
    return next((f for f in (*_RESERVAS, _FONTE_EMOJI) if _tem_glifo(f, False, ch)), None)


def _trechos(texto: str, negrito: bool) -> list[tuple[str | None, str]]:
    """Divide em [(fonte, trecho)]. Junções e variações de emoji seguem o caractere anterior."""
    trechos: list[tuple[str | None, str]] = []
    for ch in texto:
        junta = ch in "\u200d\ufe0f" or unicodedata.combining(ch)
        nome = trechos[-1][0] if junta and trechos else _nome_da_fonte(ch, negrito)
        if trechos and trechos[-1][0] == nome:
            trechos[-1] = (nome, trechos[-1][1] + ch)
        else:
            trechos.append((nome, ch))
    return trechos


class _Texto:
    """Mede e escreve texto livre num tamanho."""

    def __init__(self, draw: ImageDraw.ImageDraw, tamanho: int, negrito: bool = False):
        self.draw, self.tamanho, self.negrito = draw, tamanho * _SS, negrito
        self.fonte = _fonte(self.tamanho, negrito)
        self.topo, self.altura = _altura_maiusculas(self.fonte)
        self._base = self.fonte.getmetrics()[0]

    def _partes(self, texto: str):
        for nome, trecho in _trechos(texto, self.negrito):
            yield (_fonte_reserva(nome, self.tamanho) if nome else self.fonte), trecho, nome == _FONTE_EMOJI

    def largura(self, texto: str) -> float:
        return sum(self.draw.textlength(t, font=f, embedded_color=cor) for f, t, cor in self._partes(texto))

    def escrever(self, x: float, y: float, texto: str, cor):
        """`y` é o topo das letras maiúsculas."""
        base = y - self.topo + self._base
        for fonte, trecho, colorido in self._partes(texto):
            self.draw.text((x, base), trecho, font=fonte, fill=cor, anchor="ls", embedded_color=colorido)
            x += self.draw.textlength(trecho, font=fonte, embedded_color=colorido)

    def cortar(self, texto: str, largura: float) -> str:
        if self.largura(texto) <= largura:
            return texto
        while texto and self.largura(texto + "…") > largura:
            texto = texto[:-1]
        return texto + "…"

    def quebrar(self, texto: str, largura: float) -> list[str]:
        """Linhas que cabem em `largura`. Mantém as quebras do texto e parte palavra longa demais."""
        linhas = []
        for paragrafo in texto.splitlines():
            atual = ""
            for palavra in paragrafo.split():
                teste = f"{atual} {palavra}".strip()
                if self.largura(teste) <= largura:
                    atual = teste
                    continue
                if atual:
                    linhas.append(atual)
                atual = palavra
                while self.largura(atual) > largura:
                    n = 1
                    while self.largura(atual[:n + 1]) <= largura:
                        n += 1
                    linhas.append(atual[:n])
                    atual = atual[n:]
            linhas.append(atual)
        return linhas


# ──────────────────────────────────────────────
#  Imagem (bloqueante: chamar com asyncio.to_thread)
# ──────────────────────────────────────────────

def comprimir_background(conteudo: bytes) -> bytes:
    """Reduz a imagem enviada e converte em JPEG. ValueError/OSError se não servir."""
    with Image.open(BytesIO(conteudo)) as img:
        if img.width * img.height > PIXELS_MAX:
            raise ValueError("imagem com pixels demais")
        img = ImageOps.exif_transpose(img)   # foto de celular vem deitada, com a rotação à parte
        img.thumbnail((LADO_MAX, LADO_MAX), Image.LANCZOS)
        img = img.convert("RGBA")
        fundo = Image.new("RGBA", img.size, COR_FUNDO_PADRAO + (255,))   # no lugar da transparência
        return _para_jpeg(Image.alpha_composite(fundo, img).convert("RGB"), 82)


def _milhar(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def _data(registrado_em: str) -> str:
    try:
        return datetime.fromisoformat(registrado_em).strftime("%d/%m/%Y")
    except ValueError:
        return registrado_em


def _que_caiba(draw: ImageDraw.ImageDraw, texto: str, largura: float, maior: int, menor: int) -> _Texto:
    """Negrito no maior tamanho em que `texto` cabe; no menor ainda pode ser preciso cortar."""
    for tamanho in range(maior, menor, -2):
        t = _Texto(draw, tamanho, negrito=True)
        if t.largura(texto) <= largura:
            return t
    return _Texto(draw, menor, negrito=True)


def _desenhar_medalha(canvas: Image.Image, badge: Badge, x: int, y: int, lado: int):
    """Medalha com fita, num quadrado de `lado` px."""
    draw = ImageDraw.Draw(canvas)
    escura = tuple(int(c * 0.62) for c in badge.cor)
    cx, r = x + lado / 2, lado * 0.33
    cy = y + lado - r
    for sentido, cor in ((-1, (196, 62, 72)), (1, (150, 42, 54))):   # as duas pontas da fita
        draw.polygon([(cx + sentido * lado * 0.36, y), (cx + sentido * lado * 0.10, y),
                      (cx - sentido * lado * 0.06, cy), (cx + sentido * lado * 0.20, cy)], fill=cor)
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=escura)
    r *= 0.84
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=badge.cor)
    if len(badge.simbolo) <= 2:
        draw.text((cx, cy), badge.simbolo, font=_fonte(int(r * 1.25), True), fill=_BRANCO, anchor="mm",
                  stroke_width=_SS // 2, stroke_fill=escura)
    else:
        icone = _mascara_icone(badge.simbolo, int(r * 1.2))
        canvas.paste(_BRANCO, (round(cx - icone.width / 2), round(cy - icone.height / 2)), icone)


def desenhar_paineis(canvas: Image.Image, caixas: list[tuple]):
    """Painéis translúcidos do card."""
    camada = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    desenho = ImageDraw.Draw(camada)
    for caixa in caixas:
        desenho.rounded_rectangle(caixa, radius=RAIO * _SS, fill=COR_PAINEL)
    canvas.paste(camada, (0, 0), camada)


def gerar_card_perfil(p: Perfil, avatar: bytes | None) -> bytes:
    s = _SS
    margem, espaco, pad = MARGEM * s, ESPACO * s, 18 * s
    largura = LARGURA * s
    interno = largura - 2 * margem - 2 * pad

    medida = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    t_desc = _Texto(medida, 18)
    descricao = re.sub(r"<a?(:\w+:)\d+>", r"\1", p.descricao).strip()   # emote do servidor vira :nome:
    linhas = t_desc.quebrar(descricao or "Sem descrição definida.", interno)
    if len(linhas) > DESCRICAO_LINHAS:
        linhas = linhas[:DESCRICAO_LINHAS]
        linhas[-1] = t_desc.cortar(linhas[-1] + "…", interno)

    av_tam, linha_h = 120 * s, 27 * s
    eixos = p.lista.eixos if p.lista else []
    topo_h = av_tam + 2 * pad
    desc_h = 2 * pad + linha_h * (len(linhas) - 1) + t_desc.altura
    meio_h = 136 * s   # nível e economia, lado a lado
    medalha, badge_h = 50 * s, 62 * s
    linhas_badges = max(1, -(-len(p.badges) // BADGES_POR_LINHA))
    titulo_h = _Texto(medida, 17).altura + 16 * s
    badges_h = 2 * pad + titulo_h + (linhas_badges * badge_h - (badge_h - medalha) if p.badges else t_desc.altura)
    altura = 2 * margem + 3 * espaco + topo_h + desc_h + meio_h + badges_h

    # Fundo cobrindo o card inteiro, recortado pelo centro
    canvas = Image.new("RGB", (largura, altura), COR_FUNDO_PADRAO)
    if p.background:
        fundo = _abrir_imagem(p.background, canvas)
        fundo = ImageOps.fit(fundo, (largura, altura), Image.LANCZOS)
        canvas = Image.blend(Image.new("RGB", fundo.size, COR_ATRAS), fundo, OPACIDADE_BACKGROUND)

    # Painéis translúcidos
    y_topo = margem
    y_desc = y_topo + topo_h + espaco
    y_meio = y_desc + desc_h + espaco
    y_badges = y_meio + meio_h + espaco
    direita = largura - margem
    x_eco = direita - LARGURA_ECONOMIA * s
    paineis = [(margem, y_topo, direita, y_topo + topo_h),
               (margem, y_desc, direita, y_desc + desc_h),
               (margem, y_meio, x_eco - espaco, y_meio + meio_h),
               (x_eco, y_meio, direita, y_meio + meio_h),
               (margem, y_badges, direita, y_badges + badges_h)]
    desenhar_paineis(canvas, paineis)

    draw = ImageDraw.Draw(canvas)
    t_sub = _Texto(draw, 17)
    t_desc = _Texto(draw, 18)
    t_forte = _Texto(draw, 22, negrito=True)
    x0 = margem + pad

    # Avatar e nome, centralizados um no outro
    foto = ImageOps.fit(_abrir_imagem(avatar, _placeholder_avatar()), (av_tam, av_tam), Image.LANCZOS)
    canvas.paste(foto, (x0, y_topo + (topo_h - av_tam) // 2), _mascara_circular((av_tam, av_tam)))
    tx = x0 + av_tam + 24 * s
    tw = direita - (LARGURA_RADAR * s if eixos else pad) - tx
    t_nome = _que_caiba(draw, p.nome_exibido, tw, 32, 22)
    dados = [f"@{p.nome}", f"Registrado em {_data(p.registrado_em)}"]
    if p.lista:
        dados.append(f"{nome_fonte(p.lista.fonte)}: {p.lista.username}")
    vao = 16 * s
    y = y_topo + (topo_h - t_nome.altura - len(dados) * (vao + t_sub.altura)) // 2
    t_nome.escrever(tx, y, t_nome.cortar(p.nome_exibido, tw), _BRANCO)
    y += t_nome.altura + vao
    for dado in dados:
        t_dado = t_sub if t_sub.largura(dado) <= tw else _Texto(draw, 15)
        t_dado.escrever(tx, y, t_dado.cortar(dado, tw), _BRANCO)
        y += t_sub.altura + vao

    # Gráfico da lista
    if eixos:
        desenhar_radar(canvas, direita - LARGURA_RADAR * s / 2, y_topo + topo_h / 2,
                       RADAR[0] * s, RADAR[1] * s, eixos, _Texto(draw, 14), _Texto(draw, 17, negrito=True), _BRANCO, s)

    # Descrição
    for n, linha in enumerate(linhas):
        t_desc.escrever(x0, y_desc + pad + n * linha_h, linha, _BRANCO)

    # Nível, barra de XP e colocação, centralizados na altura do painel
    falta = xp_necessario(p.nivel)
    fracao = min(1, max(0, p.xp / falta))
    barra_h, vao, vao_rodape = 20 * s, 18 * s, 14 * s
    barra_w = x_eco - espaco - pad - x0
    y = y_meio + (meio_h - t_forte.altura - vao - barra_h - vao_rodape - t_sub.altura) // 2
    t_forte.escrever(x0, y, f"Nível {p.nivel}", _BRANCO)
    xp = f"{_milhar(p.xp)} / {_milhar(falta)} XP"
    t_sub.escrever(x0 + barra_w - t_sub.largura(xp), y + t_forte.altura - t_sub.altura, xp, _BRANCO)
    y += t_forte.altura + vao
    draw.rounded_rectangle((x0, y, x0 + barra_w, y + barra_h), radius=barra_h // 2, fill=COR_BARRA_VAZIA)
    if fracao:
        cheio = max(barra_w * fracao, barra_h)
        draw.rounded_rectangle((x0, y, x0 + cheio, y + barra_h), radius=barra_h // 2, fill=COR_BARRA)
    y += barra_h + vao_rodape
    t_sub.escrever(x0, y, f"{_milhar(p.colocacao)}º no ranking do servidor", _BRANCO)
    porcento = f"{int(fracao * 100)}%"
    t_sub.escrever(x0 + barra_w - t_sub.largura(porcento), y, porcento, _BRANCO)

    # Saldo: total à esquerda; carteira e banco à direita, na altura do título e do total
    x, eco_w = x_eco + pad, LARGURA_ECONOMIA * s - 2 * pad
    total = _milhar(p.carteira + p.banco)
    total_w = eco_w * 0.43
    t_total = _que_caiba(draw, total, total_w, 28, 14)
    t_menor, t_menor_valor = _Texto(draw, 15), _Texto(draw, 15, negrito=True)
    total_h, vao = _Texto(draw, 28, negrito=True).altura, 22 * s
    y = y_meio + (meio_h - t_forte.altura - vao - total_h) // 2
    y_total = y + t_forte.altura + vao
    t_forte.escrever(x, y, "Saldo", _BRANCO)
    t_total.escrever(x, y_total + (total_h - t_total.altura) // 2, t_total.cortar(total, total_w), _BRANCO)
    x_dir, dir_w = x + total_w + 14 * s, eco_w - total_w - 14 * s
    for rotulo, valor, centro in (("Carteira", p.carteira, y + t_forte.altura / 2),
                                  ("Banco", p.banco, y_total + total_h / 2)):
        ty = centro - t_menor.altura / 2
        t_menor.escrever(x_dir, ty, rotulo, _BRANCO)
        texto = t_menor_valor.cortar(_milhar(valor), dir_w - t_menor.largura(rotulo) - 8 * s)
        t_menor_valor.escrever(x_dir + dir_w - t_menor_valor.largura(texto), ty, texto, _BRANCO)

    # Badges
    y = y_badges + pad
    t_sub.escrever(x0, y, "Badges", _BRANCO)
    y += titulo_h
    if not p.badges:
        t_desc.escrever(x0, y, "Nenhuma badge ainda.", _BRANCO)
    t_badge, t_vezes = _Texto(draw, 16, negrito=True), _Texto(draw, 14)
    col_w = interno / BADGES_POR_LINHA
    for n, b in enumerate(p.badges):
        x = x0 + (n % BADGES_POR_LINHA) * col_w
        topo = y + n // BADGES_POR_LINHA * badge_h
        _desenhar_medalha(canvas, b.badge, round(x), topo, medalha)
        bx, bw = x + medalha + 8 * s, col_w - medalha - 14 * s
        ty = topo + (medalha - t_badge.altura - 11 * s - t_vezes.altura) // 2
        t_badge.escrever(bx, ty, t_badge.cortar(b.badge.nome, bw), _BRANCO)
        vezes = f"{b.vezes}x · {b.ultima}" if b.vezes > 1 else b.ultima
        t_vezes.escrever(bx, ty + t_badge.altura + 11 * s, t_vezes.cortar(vezes, bw), _BRANCO)

    return _finalizar_canvas(canvas)


# ──────────────────────────────────────────────
#  Discord
# ──────────────────────────────────────────────

async def ler_avatar(usuario: discord.abc.User) -> bytes | None:
    """None se a foto não puder ser baixada: o card sai sem ela."""
    try:
        return await usuario.display_avatar.replace(format="png", size=512).read()
    except (discord.DiscordException, aiohttp.ClientError, asyncio.TimeoutError):
        return None


async def montar_card(usuario: discord.abc.User, guild_id: int) -> discord.File | None:
    """Card do perfil pronto para enviar, ou None se a pessoa não está registrada."""
    perfil = await asyncio.to_thread(ler_perfil, usuario.id, guild_id, usuario.display_name)
    if perfil is None:
        return None
    png = await asyncio.to_thread(gerar_card_perfil, perfil, await ler_avatar(usuario))
    return discord.File(BytesIO(png), filename="perfil.png")


async def trocar_background(user_id: int, guild_id: int, anexo: discord.Attachment) -> str | None:
    """Guarda a imagem enviada. Retorna a mensagem de erro, ou None se deu certo."""
    if not await asyncio.to_thread(tem_background, user_id, guild_id):
        return MSG_SEM_ITEM
    if anexo.size > TAMANHO_MAX_ARQUIVO:
        return f"❌ Imagem muito grande (máximo {TAMANHO_MAX_ARQUIVO // 1024 // 1024} MB)."
    try:
        imagem = await asyncio.to_thread(comprimir_background, await anexo.read())
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, discord.HTTPException):
        return MSG_IMAGEM_INVALIDA
    if not await asyncio.to_thread(salvar_background, user_id, guild_id, imagem):
        return MSG_SEM_ITEM
    return None


class EnviarBackgroundModal(discord.ui.Modal, title="Background do perfil"):
    imagem = discord.ui.Label(
        text="Imagem",
        description="png, jpg ou webp, até 8 MB. Na horizontal fica melhor.",
        component=discord.ui.FileUpload(min_values=1, max_values=1),
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        erro = await trocar_background(interaction.user.id, interaction.guild_id, self.imagem.component.values[0])
        if erro:
            await interaction.followup.send(erro, ephemeral=True)
            return
        await interaction.followup.send(
            "✅ Background atualizado! Seu perfil ficou assim:",
            file=await montar_card(interaction.user, interaction.guild_id), ephemeral=True,
        )


class BotaoEnviarBackground(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Enviar imagem", emoji="🖼️", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction):
        if not await asyncio.to_thread(tem_background, interaction.user.id, interaction.guild_id):
            await interaction.response.send_message(MSG_SEM_ITEM, ephemeral=True)
            return
        await interaction.response.send_modal(EnviarBackgroundModal())
