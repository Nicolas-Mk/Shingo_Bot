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

import functools
import math
import os
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont, ImageOps
from utils.erros import erros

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


# Ícones de status. São desenhados à mão porque as fontes do sistema (como a DejaVu Sans) não
# têm emoji. Cada função desenha em branco numa máscara de lado _ICONE_BASE; tamanho e posição
# finais ficam por conta de _mascara_icone, então as medidas só importam entre si.
_ICONE_BASE = 512

# Altura do ícone em relação à altura das letras maiúsculas do texto ao lado (1.0 = igual).
_ICONE_ESCALA = 1.2
# Largura reservada para o ícone, em relação à altura dele: fixa, para os textos de todas as
# linhas começarem no mesmo lugar.
_ICONE_COLUNA = 1.3


def _traco(draw: ImageDraw.ImageDraw, pontos: list[tuple[float, float]], espessura: float, fill: int = 255):
    """Linha com pontas e junções arredondadas."""
    draw.line(pontos, fill=fill, width=int(espessura))
    r = espessura / 2
    for x, y in pontos:
        draw.ellipse((x - r, y - r, x + r, y + r), fill=fill)


def _forma(draw: ImageDraw.ImageDraw, pontos: list[tuple[float, float]], raio: float):
    """Polígono cheio com os cantos arredondados."""
    draw.polygon(pontos, fill=255)
    _traco(draw, pontos + pontos[:1], raio * 2)


def _icone_play(d):
    _forma(d, [(120, 70), (120, 442), (430, 256)], 36)


def _icone_livro(d):
    # duas páginas abertas, com um vão no lugar da lombada
    for lado in (-1, 1):
        topo = [(256 + lado * (18 + 212 * t), 118 - 48 * math.sin(math.pi * t)) for t in (i / 20 for i in range(21))]
        base = [(x, y + 300) for x, y in reversed(topo)]
        d.polygon(topo + base, fill=255)


def _icone_check(d):
    _traco(d, [(70, 270), (200, 400), (442, 128)], 92)


def _icone_pausa(d):
    for x in (100, 296):
        d.rounded_rectangle((x, 60, x + 116, 452), radius=36, fill=255)


def _icone_x(d):
    _traco(d, [(110, 110), (402, 402)], 92)
    _traco(d, [(110, 402), (402, 110)], 92)


def _icone_marcador(d):
    _forma(d, [(132, 64), (380, 64), (380, 448), (256, 344), (132, 448)], 28)


def _icone_estrela(d):
    pontos = []
    for i in range(10):
        angulo = -math.pi / 2 + i * math.pi / 5
        raio = 220 if i % 2 == 0 else 112
        pontos.append((256 + raio * math.cos(angulo), 256 + raio * math.sin(angulo)))
    _forma(d, pontos, 20)


def _icone_lixeira(d):
    d.rounded_rectangle((186, 30, 326, 120), radius=30, fill=255)          # alça
    d.rounded_rectangle((222, 66, 290, 120), radius=8, fill=0)
    d.rounded_rectangle((66, 84, 446, 146), radius=31, fill=255)           # tampa
    _forma(d, [(126, 200), (386, 200), (366, 452), (146, 452)], 26)        # corpo
    for x in (212, 300):
        _traco(d, [(x, 250), (x, 402)], 34, fill=0)


def _icone_ponto(d):
    d.ellipse((60, 60, 452, 452), fill=255)
    d.ellipse((136, 136, 376, 376), fill=0)


_ICONES = {
    "watching":  _icone_play,
    "reading":   _icone_livro,
    "completed": _icone_check,
    "on_hold":   _icone_pausa,
    "dropped":   _icone_x,
    "plan":      _icone_marcador,
    "note":      _icone_estrela,
    "removed":   _icone_lixeira,
}


@functools.lru_cache(maxsize=64)
def _mascara_icone(tipo: str, altura: int) -> Image.Image:
    """Máscara do ícone, sem margem em volta e com exatamente `altura` px."""
    base = Image.new("L", (_ICONE_BASE, _ICONE_BASE), 0)
    _ICONES.get(tipo, _icone_ponto)(ImageDraw.Draw(base))
    base = base.crop(base.getbbox())
    return base.resize((round(base.width * altura / base.height), altura), Image.LANCZOS)


def _desenhar_icone_status(
    canvas: Image.Image,
    tipo: str,
    x: int,
    y_texto: int,
    fonte: ImageFont.FreeTypeFont,
    cor: Cor,
) -> int:
    """
    Desenha o ícone de status ao lado de um texto que será escrito em `y_texto` com `fonte`.
    O tamanho e o centro vertical saem da própria fonte (altura das maiúsculas), então o ícone
    acompanha o texto se o tamanho dele mudar. Retorna a largura reservada, igual para todos.
    """
    topo, maiuscula = _altura_maiusculas(fonte)
    altura = round(maiuscula * _ICONE_ESCALA)
    coluna = round(altura * _ICONE_COLUNA)
    mascara = _mascara_icone(tipo, altura)
    centro_y = y_texto + topo + maiuscula / 2
    canvas.paste(cor, (round(x + (coluna - mascara.width) / 2), round(centro_y - altura / 2)), mascara)
    return coluna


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


def _altura_maiusculas(fonte: ImageFont.FreeTypeFont) -> tuple[int, int]:
    """(distância do y do texto até o topo das maiúsculas, altura delas)."""
    _, topo, _, base = fonte.getbbox("H")
    return topo, base - topo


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
    except Exception as e:
        erros.registrar(e, "ao abrir uma imagem (usando placeholder)")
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
                erros.registrar(e, f"Não foi possível carregar '{caminho}'")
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

    Título longo demais termina em reticências; status, título e meta ficam centralizados na linha.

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

    status_dy, status_h = _altura_maiusculas(f_status)
    titulo_dy, titulo_h = _altura_maiusculas(f_title)
    meta_dy, meta_h = _altura_maiusculas(f_meta)
    esp_bloco    = 21 * s        # entre status, título e meta
    selo_tam     = 52 * s

    # ── Linhas de atividade ──
    y = pad + header_h
    for item in itens:
        draw.rounded_rectangle((pad, y, card_w - pad - 1, y + linha_h - 1), radius=raio, fill=_ROW_BG)

        cover_img = _abrir_imagem(item.get("capa"), _placeholder_cover())
        cov = ImageOps.fit(cover_img, (cov_largura, linha_h))
        canvas.paste(cov, (pad, y), mascara_capa)

        linha_texto_x = pad + cov_largura + 16 * s
        largura_max = card_w - pad - 14 * s - linha_texto_x

        # O selo ocupa o canto direito: título e meta não podem passar por baixo dele
        selo_bytes = item.get("selo")
        largura_texto = largura_max - (selo_tam + 12 * s) if selo_bytes else largura_max

        # Status, título e meta formam um bloco só, com espaços iguais, centralizado na linha.
        # As medidas usam a altura das maiúsculas (a "tinta"), não a caixa da fonte.
        bloco_h = status_h + esp_bloco + titulo_h
        if item.get("meta"):
            bloco_h += esp_bloco + meta_h
        topo = y + (linha_h - bloco_h) // 2

        status_y = topo - status_dy
        icone_w = _desenhar_icone_status(canvas, item["icone"], linha_texto_x, status_y, f_status, _TEXT_MUTED)
        draw.text((linha_texto_x + icone_w + 9 * s, status_y), item["label"], font=f_status, fill=_TEXT_MUTED)

        if item.get("timestamp"):
            ts_w = draw.textlength(item["timestamp"], font=f_meta)
            ts_y = topo + (status_h - meta_h) / 2 - meta_dy
            draw.text((card_w - pad - 14 * s - ts_w, ts_y), item["timestamp"], font=f_meta, fill=_TEXT_MUTED)

        topo += status_h + esp_bloco
        titulo_disp = _truncar_texto(draw, item["titulo"], f_title, largura_texto)
        draw.text((linha_texto_x, topo - titulo_dy), titulo_disp, font=f_title, fill=cor_destaque)
        topo += titulo_h + esp_bloco

        if item.get("meta"):
            meta_disp = _truncar_texto(draw, item["meta"], f_meta, largura_texto)
            draw.text((linha_texto_x, topo - meta_dy), meta_disp, font=f_meta, fill=_TEXT_MAIN)

        if selo_bytes:
            try:
                selo = Image.open(BytesIO(selo_bytes)).convert("RGBA").resize((selo_tam, selo_tam), Image.LANCZOS)
                # centralizado com a linha de meta, sem encostar na borda de baixo
                limite = y + linha_h - 12 * s - selo_tam
                selo_y = min(round(topo + meta_h / 2 - selo_tam / 2), limite) if item.get("meta") else limite
                canvas.paste(selo, (card_w - pad - 14 * s - selo_tam, selo_y), selo)
            except Exception as e:
                erros.registrar(e, "Não consegui desenhar o selo")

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