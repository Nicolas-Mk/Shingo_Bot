"""
Gráfico hexagonal do /perfil: números da lista (MAL/AniList) vinculada à pessoa no servidor.

A escala é fixa, não uma comparação com os outros: o gráfico só muda quando a própria lista muda.
"""
import math
import sqlite3
from dataclasses import dataclass

from PIL import Image, ImageDraw

from cogs.utils.anime_utils import SQL_GRAFIAS_DA_CONTA

# Valor que encosta na borda, perto dos 10% maiores entre as listas acompanhadas.
# Quantidades usam raiz quadrada: sem ela, quase toda lista ficaria colada no centro.
CHEIO_ANIMES, CHEIO_EPISODIOS = 2000, 27_000
CHEIO_MANGAS, CHEIO_CAPITULOS = 320, 35_000
FAIXA_NOTA      = (4, 9)       # média; fora da faixa fica no centro ou na borda
FAIXA_CONCLUSAO = (50, 100)    # % de completos entre completos e dropados

MINIMO = 0.06   # o desenho não some no centro quando tudo é zero

# Hexágono deitado, em sentido horário: três pontas de cada lado, para os textos
# ficarem só nas laterais e o gráfico caber na altura do avatar.
PONTAS = ((0.5, -1), (1, 0), (0.5, 1), (-0.5, 1), (-1, 0), (-0.5, -1))

COR_RADAR = (99, 155, 255)
_COR_TEIA = (70, 80, 104)


@dataclass
class Eixo:
    rotulo: str
    valor: str
    fracao: float   # 0 (centro) a 1 (borda)


@dataclass
class ListaDoPerfil:
    username: str
    fonte: str
    eixos: list[Eixo]   # vazio enquanto a lista não foi sincronizada


def _curto(n: int) -> str:
    """1234 -> 1.234 | 27400 -> 27,4 mil | 16779890 -> 16,8 mi"""
    for divisor, sufixo in ((1_000_000, "mi"), (1000, "mil")):
        if n >= divisor and n >= 10_000:
            return f"{n / divisor:.1f}".replace(".0", "").replace(".", ",") + f" {sufixo}"
    return f"{n:,}".replace(",", ".")


def _quantidade(rotulo: str, n: int, cheio: int) -> Eixo:
    return Eixo(rotulo, _curto(n), math.sqrt(min(1, max(0, n) / cheio)))


def _faixa(rotulo: str, n: float | None, texto: str, faixa: tuple[int, int]) -> Eixo:
    """`n` None: ainda não dá para calcular (nenhuma nota, nada terminado)."""
    if n is None:
        return Eixo(rotulo, "–", 0)
    return Eixo(rotulo, texto, min(1, max(0, (n - faixa[0]) / (faixa[1] - faixa[0]))))


def _eixos(conn: sqlite3.Connection, username: str) -> tuple[int, list[Eixo]]:
    """(itens na lista, eixos na ordem de PONTAS)."""
    (total, animes, episodios, mangas, capitulos, media, completos, dropados) = conn.execute(
        f"""
        SELECT COUNT(*),
               COALESCE(SUM(tipo = 'anime' AND status = 'completed'), 0), COALESCE(SUM(episodios), 0),
               COALESCE(SUM(tipo = 'manga' AND status = 'completed'), 0), COALESCE(SUM(capitulos), 0),
               AVG(NULLIF(nota, 0)),
               COALESCE(SUM(status = 'completed'), 0), COALESCE(SUM(status = 'dropped'), 0)
        FROM (
            SELECT tipo,
                   json_extract(snapshot, '$.status')               AS status,
                   json_extract(snapshot, '$.score')                AS nota,
                   json_extract(snapshot, '$.num_episodes_watched') AS episodios,
                   json_extract(snapshot, '$.num_chapters_read')    AS capitulos
            FROM mal_snapshots
            WHERE username IN ({SQL_GRAFIAS_DA_CONTA}) AND json_valid(snapshot)
        )
        """,
        (username, username),
    ).fetchone()
    if not total:
        return 0, []
    terminados = completos + dropados
    conclusao = 100 * completos / terminados if terminados else None
    return total, [
        _quantidade("Animes", animes, CHEIO_ANIMES),
        _quantidade("Episódios", episodios, CHEIO_EPISODIOS),
        _faixa("Nota média", media, f"{media or 0:.1f}".replace(".", ","), FAIXA_NOTA),
        _faixa("Conclusão", conclusao, f"{int(conclusao or 0)}%", FAIXA_CONCLUSAO),
        _quantidade("Capítulos", capitulos, CHEIO_CAPITULOS),
        _quantidade("Mangás", mangas, CHEIO_MANGAS),
    ]


def ler_lista(conn: sqlite3.Connection, user_id: int, guild_id: int) -> ListaDoPerfil | None:
    """Lista vinculada à pessoa no servidor; com duas (cadastro antigo), a maior. Bloqueante."""
    contas = conn.execute(
        "SELECT username, fonte FROM mal_usuarios WHERE discord = ? AND guild_id = ? ORDER BY username",
        (user_id, guild_id),
    ).fetchall()
    lidas = [(*_eixos(conn, username), username, fonte) for username, fonte in contas]
    if not lidas:
        return None
    _, eixos, username, fonte = max(lidas, key=lambda lida: lida[0])
    return ListaDoPerfil(username, fonte, eixos)


def desenhar_radar(canvas: Image.Image, cx: float, cy: float, raio_x: float, raio_y: float, eixos: list[Eixo],
                   t_rotulo, t_valor, cor_texto, escala: int):
    """`t_rotulo` e `t_valor` são _Texto (perfil_utils) já ligados ao canvas."""
    def pontos(fracoes):
        return [(cx + dx * raio_x * f, cy + dy * raio_y * f) for (dx, dy), f in zip(PONTAS, fracoes)]

    camada = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    desenho = ImageDraw.Draw(camada)
    for anel in (1, 0.75, 0.5, 0.25):
        borda = pontos([anel] * len(eixos))
        desenho.line(borda + borda[:2], fill=_COR_TEIA, width=escala, joint="curve")
    for ponta in pontos([1] * len(eixos)):
        desenho.line((cx, cy, *ponta), fill=_COR_TEIA, width=escala)
    canvas.paste(camada, (0, 0), camada)

    forma = pontos([max(MINIMO, e.fracao) for e in eixos])
    camada = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(camada).polygon(forma, fill=(*COR_RADAR, 90))
    canvas.paste(camada, (0, 0), camada)
    desenho = ImageDraw.Draw(canvas)
    desenho.line(forma + forma[:2], fill=COR_RADAR, width=2 * escala, joint="curve")
    r = 3 * escala
    for x, y in forma:
        desenho.ellipse((x - r, y - r, x + r, y + r), fill=COR_RADAR)

    # Valor e rótulo em três linhas de cada lado
    vao, folga = 5 * escala, 12 * escala
    bloco = t_rotulo.altura + vao + t_valor.altura
    passo = (2 * raio_y - bloco) / 2
    for n, ((dx, _), eixo) in enumerate(zip(PONTAS, eixos)):
        linha = n if dx > 0 else 5 - n
        y = cy - raio_y + linha * passo
        for texto, t in ((eixo.valor, t_valor), (eixo.rotulo, t_rotulo)):
            x = cx + raio_x + folga if dx > 0 else cx - raio_x - folga - t.largura(texto)
            t.escrever(x, y, texto, cor_texto)
            y += t.altura + vao
