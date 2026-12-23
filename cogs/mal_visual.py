"""
Utilitários visuais compartilhados para os cards em PNG do MAL Tracker
(estilo AniList).

Este módulo concentra TUDO que é geração/tratamento de imagem: primitivas
de desenho (fontes, máscaras, ícones, quebra de texto, supersampling), os
geradores de card completos (lote de atividades, cabeçalho do relatório e
card de quest/roleta concluída), a compressão de avatares/capas e o
carregamento de assets do disco.

Ele não conhece nada de Discord, MyAnimeList ou lógica de negócio: recebe
dados simples (str, int, bytes, dict) e devolve bytes (PNG/JPEG). Quem
precisa de um discord.File embrulha o resultado por conta própria. Isso
permite que qualquer classe nova (cogs, easter eggs...) reaproveite o mesmo
estilo visual sem depender do cog principal — evitando import circular, já
que o cog importa o manager de easter eggs.
"""

import math
import os
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont, ImageOps

# Cor RGB usada em todo o módulo.
Cor = tuple[int, int, int]

# ══════════════════════════════════════════════
#  ⚙️  CONFIGURAÇÕES
# ══════════════════════════════════════════════

# Qualidade de compressão JPEG para avatares (50-70 recomendado)
QUALIDADE_AVATAR: int = 60

# Qualidade de compressão JPEG para capas de anime/mangá
QUALIDADE_CAPA: int = 65

# Imagem fixa exibida no card de cabeçalho do relatório
ICONE_CABECALHO_PATH = os.path.join("assets", "fiscal.jpg")

# ──────────────────────────────────────────────
#  Paleta e dimensões compartilhadas
# ──────────────────────────────────────────────

_FONT_DIR = "/usr/share/fonts/truetype/dejavu/"

_BG         = (13, 17, 25)
_CARD_BG    = (22, 27, 38)
_ROW_BG     = (28, 34, 48)
_TEXT_MAIN  = (222, 226, 235)
_TEXT_MUTED = (135, 143, 160)

_CARD_W    = 780
_HEADER_H  = 70
_ROW_H     = 156   # altura da linha, já incluindo o _GAP
_GAP       = 10
_PAD       = 16

# Proporção das capas de anime/mangá (largura / altura), igual à usada pelo
# AniList (80 x 115.97) — retrato, mais alta que larga.
_COVER_RATIO = 80 / 115.97

# Fator de supersampling: tudo é desenhado nesta escala e depois reduzido
# com LANCZOS, o que elimina o serrilhado em círculos, bordas arredondadas e texto.
_SS = 3

# Cores de destaque por tipo, usadas nos cards
COR_ANIME: Cor = (99, 155, 255)   # azul
COR_MANGA: Cor = (255, 130, 130)  # vermelho/rosa
COR_QUEST: Cor = (230, 126, 34)   # laranja (quest / roleta concluída)

_PLACEHOLDER_COVER  = None
_PLACEHOLDER_AVATAR = None

# Cache em memória de arquivos lidos de disco por carregar_asset().
_ASSETS_CACHE: dict[str, bytes | None] = {}


# ──────────────────────────────────────────────
#  Primitivas de desenho
# ──────────────────────────────────────────────

def _fonte(tamanho: int, negrito: bool = False) -> ImageFont.FreeTypeFont:
    nome = "DejaVuSans-Bold.ttf" if negrito else "DejaVuSans.ttf"
    return ImageFont.truetype(_FONT_DIR + nome, tamanho)


def _mascara_arredondada(tamanho: tuple[int, int], raio: int) -> Image.Image:
    mask = Image.new("L", tamanho, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, tamanho[0] - 1, tamanho[1] - 1), radius=raio, fill=255)
    return mask


def _mascara_circular(tamanho: tuple[int, int]) -> Image.Image:
    mask = Image.new("L", tamanho, 0)
    ImageDraw.Draw(mask).ellipse((0, 0, tamanho[0] - 1, tamanho[1] - 1), fill=255)
    return mask


def _desenhar_icone_status(
    draw: ImageDraw.ImageDraw,
    tipo: str,
    cx: float,
    cy: float,
    r: float,
    cor: Cor,
):
    """
    Desenha um ícone de status como forma vetorial simples, centrado em (cx, cy)
    com "raio" r. Não depende de nenhuma fonte ter glifos de emoji — a maioria
    das fontes do sistema (como DejaVu Sans) não tem cobertura de emoji colorido,
    então desenhar as formas na mão garante que sempre vão aparecer corretamente.
    """
    espessura = max(2, int(r * 0.24))

    if tipo == "watching":
        # Triângulo de "play"
        draw.polygon(
            [(cx - r * 0.6, cy - r * 0.85), (cx - r * 0.6, cy + r * 0.85), (cx + r * 0.9, cy)],
            fill=cor,
        )
    elif tipo == "reading":
        # Livro aberto: retângulo com "lombada" central
        draw.rounded_rectangle(
            (cx - r * 0.95, cy - r * 0.7, cx + r * 0.95, cy + r * 0.7),
            radius=r * 0.18, outline=cor, width=espessura,
        )
        draw.line([(cx, cy - r * 0.7), (cx, cy + r * 0.7)], fill=cor, width=espessura)
    elif tipo == "completed":
        # Checkmark
        draw.line(
            [(cx - r * 0.8, cy + r * 0.05), (cx - r * 0.15, cy + r * 0.7), (cx + r * 0.9, cy - r * 0.7)],
            fill=cor, width=espessura, joint="curve",
        )
    elif tipo == "on_hold":
        # Duas barras (pausa)
        largura_barra = max(2, int(r * 0.42))
        draw.rounded_rectangle(
            (cx - r * 0.75, cy - r * 0.85, cx - r * 0.75 + largura_barra, cy + r * 0.85),
            radius=largura_barra * 0.3, fill=cor,
        )
        draw.rounded_rectangle(
            (cx + r * 0.3, cy - r * 0.85, cx + r * 0.3 + largura_barra, cy + r * 0.85),
            radius=largura_barra * 0.3, fill=cor,
        )
    elif tipo == "dropped":
        # X
        draw.line([(cx - r * 0.75, cy - r * 0.75), (cx + r * 0.75, cy + r * 0.75)], fill=cor, width=espessura)
        draw.line([(cx - r * 0.75, cy + r * 0.75), (cx + r * 0.75, cy - r * 0.75)], fill=cor, width=espessura)
    elif tipo == "plan":
        # Três linhas (fila / planejado)
        for dy in (-0.55, 0.0, 0.55):
            draw.line(
                [(cx - r * 0.85, cy + r * dy), (cx + r * 0.85, cy + r * dy)],
                fill=cor, width=max(2, int(r * 0.22)),
            )
    elif tipo == "note":
        # Estrela (mudança de nota)
        pontos = []
        for i in range(10):
            angulo = -math.pi / 2 + i * math.pi / 5
            raio = r if i % 2 == 0 else r * 0.45
            pontos.append((cx + raio * math.cos(angulo), cy + raio * math.sin(angulo)))
        draw.polygon(pontos, fill=cor)
    else:
        draw.ellipse((cx - r * 0.6, cy - r * 0.6, cx + r * 0.6, cy + r * 0.6), outline=cor, width=espessura)


def _truncar_texto(draw: ImageDraw.ImageDraw, texto: str, fonte: ImageFont.FreeTypeFont, largura_max: int) -> str:
    if draw.textlength(texto, font=fonte) <= largura_max:
        return texto
    while texto and draw.textlength(texto + "…", font=fonte) > largura_max:
        texto = texto[:-1]
    return texto + "…"


def _quebrar_texto(draw: ImageDraw.ImageDraw, texto: str, fonte: ImageFont.FreeTypeFont, largura_max: int) -> list[str]:
    """Quebra `texto` em várias linhas que cabem em `largura_max`, por palavra inteira."""
    palavras = texto.split()
    linhas: list[str] = []
    atual = ""
    for palavra in palavras:
        teste = f"{atual} {palavra}".strip()
        if draw.textlength(teste, font=fonte) <= largura_max:
            atual = teste
        else:
            if atual:
                linhas.append(atual)
            atual = palavra
    if atual:
        linhas.append(atual)
    return linhas


def _placeholder_cover() -> Image.Image:
    global _PLACEHOLDER_COVER
    if _PLACEHOLDER_COVER is None:
        _PLACEHOLDER_COVER = Image.new("RGB", (200, 200), (45, 50, 66))
    return _PLACEHOLDER_COVER


def _placeholder_avatar() -> Image.Image:
    global _PLACEHOLDER_AVATAR
    if _PLACEHOLDER_AVATAR is None:
        _PLACEHOLDER_AVATAR = Image.new("RGB", (150, 150), (60, 66, 84))
    return _PLACEHOLDER_AVATAR


def _abrir_imagem(img_bytes: bytes | None, fallback: Image.Image) -> Image.Image:
    if not img_bytes:
        return fallback
    try:
        return Image.open(BytesIO(img_bytes)).convert("RGB")
    except Exception:
        return fallback


def _finalizar_canvas(canvas: Image.Image) -> bytes:
    """Reduz o canvas supersampleado para o tamanho final (antialiasing) e serializa em PNG."""
    tamanho_final = (canvas.width // _SS, canvas.height // _SS)
    canvas = canvas.resize(tamanho_final, Image.LANCZOS)
    buffer = BytesIO()
    canvas.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    return buffer.getvalue()


# ──────────────────────────────────────────────
#  Assets e compressão de imagens
# ──────────────────────────────────────────────

def carregar_asset(caminho: str) -> bytes | None:
    """
    Lê um arquivo de disco (ex.: assets/fiscal.jpg) uma única vez e mantém
    o resultado em cache em memória — inclusive o fracasso (None), para o
    aviso de "não encontrado" não se repetir a cada card gerado.
    """
    if caminho not in _ASSETS_CACHE:
        conteudo: bytes | None = None
        if os.path.isfile(caminho):
            try:
                with open(caminho, "rb") as arquivo:
                    conteudo = arquivo.read()
            except Exception as e:
                print(f"[MAL Visual] ⚠️  Não foi possível carregar '{caminho}': {e}")
        else:
            print(f"[MAL Visual] ⚠️  Asset '{caminho}' não encontrado.")
        _ASSETS_CACHE[caminho] = conteudo
    return _ASSETS_CACHE[caminho]


def _para_jpeg(img: Image.Image, qualidade: int) -> bytes:
    buffer = BytesIO()
    img.save(buffer, format="JPEG", quality=qualidade, optimize=True)
    return buffer.getvalue()


def recortar_e_comprimir_avatar(img_bytes: bytes, username: str = "", qualidade: int = QUALIDADE_AVATAR) -> bytes:
    """
    Recorta o avatar num quadrado (centralizado na horizontal), reduz para
    128x128 e comprime em JPEG. `username` não é usado — fica só por
    compatibilidade com quem já chama com ele.
    """
    img = Image.open(BytesIO(img_bytes)).convert("RGB")
    largura, altura = img.size
    lado = min(largura, altura)
    esquerda = (largura - lado) // 2
    img = img.crop((esquerda, 0, esquerda + lado, lado))
    img = img.resize((128, 128), Image.LANCZOS)
    return _para_jpeg(img, qualidade)


def comprimir_capa(img_bytes: bytes, qualidade: int = QUALIDADE_CAPA) -> bytes:
    """Reduz a capa para no máximo 300x300 (mantendo proporção) e comprime em JPEG."""
    img = Image.open(BytesIO(img_bytes)).convert("RGB")
    img.thumbnail((300, 300), Image.LANCZOS)
    return _para_jpeg(img, qualidade)


# ──────────────────────────────────────────────
#  Cards visuais (estilo AniList)
# ──────────────────────────────────────────────

def gerar_imagem_lote(
    usuario: str,
    avatar_bytes: bytes | None,
    itens: list[dict],
    cor_destaque: Cor,
    subtitulo: str,
) -> bytes:
    """
    Gera um único PNG contendo as atividades de `itens` de um usuário, no
    estilo de um card do AniList: avatar + nome no topo, e para cada
    atividade uma linha com capa, status, título e detalhes. Quantos itens
    cabem por imagem é decisão de quem chama.

    Cada item em `itens` deve ter as chaves:
        icone, label, titulo, meta (str opcional), timestamp (str), capa (bytes | None)
    e, opcionalmente:
        selo (bytes | None): imagem de um emoji/selo, desenhada na borda direita
        da linha, centralizada na vertical com a linha de `meta`.

    Desenhado em escala _SS e reduzido no final para eliminar serrilhado.
    """
    s = _SS
    pad, header_h, row_h, gap, card_w = _PAD * s, _HEADER_H * s, _ROW_H * s, _GAP * s, _CARD_W * s
    raio = 8 * s                 # mesmo raio nas linhas e nas capas
    linha_h = row_h - gap        # altura do retângulo = altura da capa

    n = len(itens)
    altura = pad * 2 + header_h + n * row_h - gap
    canvas = Image.new("RGB", (card_w, altura), _BG)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((0, 0, card_w - 1, altura - 1), radius=14 * s, fill=_CARD_BG)

    f_user   = _fonte(27 * s, negrito=True)
    f_sub    = _fonte(17 * s)
    f_status = _fonte(20 * s)
    f_title  = _fonte(24 * s, negrito=True)
    f_meta   = _fonte(18 * s)

    # ── Cabeçalho: avatar + username + subtítulo ──
    av_tam = 54 * s
    avatar_img = _abrir_imagem(avatar_bytes, _placeholder_avatar())
    av = ImageOps.fit(avatar_img, (av_tam, av_tam))
    canvas.paste(av, (pad, pad), _mascara_circular((av_tam, av_tam)))

    cab_texto_x = pad + av_tam + 16 * s
    draw.text((cab_texto_x, pad + 2 * s), f"@{usuario}", font=f_user, fill=(255, 255, 255))
    draw.text((cab_texto_x, pad + 36 * s), subtitulo, font=f_sub, fill=_TEXT_MUTED)

    # Capa: só os cantos da esquerda são arredondados, os da direita ficam retos
    cov_largura = int(linha_h * _COVER_RATIO)
    mascara_capa = Image.new("L", (cov_largura, linha_h), 0)
    ImageDraw.Draw(mascara_capa).rounded_rectangle(
        (0, 0, cov_largura - 1, linha_h - 1),
        radius=raio, fill=255, corners=(True, False, False, True),
    )

    # ── Linhas de atividade ──
    y = pad + header_h
    for item in itens:
        draw.rounded_rectangle((pad, y, card_w - pad - 1, y + linha_h - 1), radius=raio, fill=_ROW_BG)

        cover_img = _abrir_imagem(item.get("capa"), _placeholder_cover())
        cov = ImageOps.fit(cover_img, (cov_largura, linha_h))
        canvas.paste(cov, (pad, y), mascara_capa)

        linha_texto_x = pad + cov_largura + 16 * s
        largura_max = card_w - pad - 12 * s - linha_texto_x

        status_y = y + 16 * s
        status_raio = 12 * s
        status_cx = linha_texto_x + status_raio
        status_cy = status_y + 13 * s
        _desenhar_icone_status(draw, item["icone"], status_cx, status_cy, status_raio, _TEXT_MUTED)

        label_x = linha_texto_x + status_raio * 2 + 10 * s
        draw.text((label_x, status_y), item["label"], font=f_status, fill=_TEXT_MUTED)

        if item.get("timestamp"):
            ts_w = draw.textlength(item["timestamp"], font=f_meta)
            draw.text((card_w - pad - 10 * s - ts_w, status_y + 2 * s), item["timestamp"], font=f_meta, fill=_TEXT_MUTED)

        titulo_disp = _truncar_texto(draw, item["titulo"], f_title, largura_max)
        draw.text((linha_texto_x, y + 58 * s), titulo_disp, font=f_title, fill=cor_destaque)

        selo_bytes = item.get("selo")
        selo_tam = 52 * s

        meta_y = y + 104 * s
        bb_meta = draw.textbbox((0, 0), "A0", font=f_meta)
        meta_cy = meta_y + (bb_meta[1] + bb_meta[3]) / 2

        if item.get("meta"):
            # com selo, o texto não pode invadir a borda direita
            largura_meta = largura_max - (selo_tam + 12 * s) if selo_bytes else largura_max
            meta_disp = _truncar_texto(draw, item["meta"], f_meta, largura_meta)
            draw.text((linha_texto_x, meta_y), meta_disp, font=f_meta, fill=_TEXT_MAIN)

        if selo_bytes:
            try:
                selo = Image.open(BytesIO(selo_bytes)).convert("RGBA").resize((selo_tam, selo_tam), Image.LANCZOS)
                if item.get("meta"):
                    selo_y = int(round(meta_cy - selo_tam / 2))
                else:
                    selo_y = y + linha_h - 12 * s - selo_tam
                canvas.paste(selo, (card_w - pad - 14 * s - selo_tam, selo_y), selo)
            except Exception as e:
                print(f"[MAL Visual] ⚠️  Não consegui desenhar o selo: {e}")

        y += row_h

    return _finalizar_canvas(canvas)


def gerar_imagem_quest(
    usuario: str,
    avatar_bytes: bytes | None,
    titulo: str,
    meta: str,
    subtitulo: str,
    capa_bytes: bytes | None,
    selo_bytes: bytes | None,
    timestamp: str = "",
    cor_destaque: Cor = COR_QUEST,
) -> bytes:
    """
    Card de quest/roleta concluída: um único item "Completou" no mesmo estilo
    dos cards de atualização, com o emoji da origem (selo) na borda direita,
    alinhado à linha de `meta`. `meta` costuma ser a recompensa (ex.: "+1728 flingers").
    """
    item = {
        "icone": "completed",
        "label": "Completou",
        "titulo": titulo,
        "meta": meta,
        "timestamp": timestamp,
        "capa": capa_bytes,
        "selo": selo_bytes,
    }
    return gerar_imagem_lote(usuario, avatar_bytes, [item], cor_destaque, subtitulo)


def gerar_imagem_cabecalho(
    total_itens: int,
    total_usuarios: int,
    quando_str: str,
) -> bytes:
    """
    Gera o card de abertura do relatório ("FISCALIZAÇÃO MYANIMELIST"),
    no mesmo estilo visual dos cards de atualização. As informações ficam
    no topo (fontes maiores) e, abaixo, um quadrado com a imagem fixa
    assets/fiscal.jpg (ICONE_CABECALHO_PATH), centralizado e em tamanho legível.
    """
    s = _SS
    pad, card_w = _PAD * s, _CARD_W * s

    f_titulo = _fonte(32 * s, negrito=True)
    f_sub    = _fonte(21 * s)

    texto_atualizacoes = "atualização" if total_itens == 1 else "atualizações"
    texto_usuarios = "usuário" if total_usuarios == 1 else "usuários"
    linha_sub = (
        f"{quando_str}   ·   {total_itens} {texto_atualizacoes} de {total_usuarios} {texto_usuarios}"
    )

    selo_tam = 200 * s

    titulo_y = pad + 6 * s
    sub_y    = titulo_y + 44 * s
    selo_y   = sub_y + 38 * s
    altura   = selo_y + selo_tam + pad

    canvas = Image.new("RGB", (card_w, altura), _BG)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((0, 0, card_w - 1, altura - 1), radius=14 * s, fill=_CARD_BG)

    titulo_w = draw.textlength("FISCALIZAÇÃO MYANIMELIST", font=f_titulo)
    draw.text(((card_w - titulo_w) // 2, titulo_y), "FISCALIZAÇÃO MYANIMELIST", font=f_titulo, fill=(255, 255, 255))

    sub_w = draw.textlength(linha_sub, font=f_sub)
    draw.text(((card_w - sub_w) // 2, sub_y), linha_sub, font=f_sub, fill=_TEXT_MUTED)

    selo_img = _abrir_imagem(carregar_asset(ICONE_CABECALHO_PATH), _placeholder_avatar())
    selo = ImageOps.fit(selo_img, (selo_tam, selo_tam))
    selo_x = (card_w - selo_tam) // 2
    canvas.paste(selo, (selo_x, selo_y), _mascara_arredondada((selo_tam, selo_tam), 16 * s))
    draw.rounded_rectangle(
        (selo_x, selo_y, selo_x + selo_tam, selo_y + selo_tam),
        radius=16 * s, outline=COR_ANIME, width=3 * s
    )

    return _finalizar_canvas(canvas)