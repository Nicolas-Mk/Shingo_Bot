"""
Banco do acompanhamento de listas: usuários, avatares, capas, filtros, estado do sync, fila de
cards, snapshots, progresso mensal e favoritos (tabelas mal_*). Só SQLite: nada de Discord nem de
rede. Todas as funções são bloqueantes; em código async novo, use asyncio.to_thread.
"""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

from utils.mal_comum import FONTE_MAL, TODOS_STATUS_ANIME, TODOS_STATUS_MANGA

# Por quanto tempo um card que não pôde ser enviado continua sendo tentado (a cada ciclo).
VALIDADE_CARD_PENDENTE = timedelta(hours=24)

# ──────────────────────────────────────────────
#  Persistência — usuários
# ──────────────────────────────────────────────

def carregar_usuarios(guild_id: int) -> list[str]:
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute("SELECT username FROM mal_usuarios WHERE guild_id = ?", (guild_id,))
        rows = c.fetchall()
    return [r[0] for r in rows]


def carregar_todos_usuarios() -> list[str]:
    """Retorna lista deduplicada de todos os usernames monitorados em qualquer guild."""
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute("SELECT DISTINCT username FROM mal_usuarios")
        rows = c.fetchall()
    return [r[0] for r in rows]


def salvar_usuario(
    guild_id: int,
    username: str,
    fonte: str = FONTE_MAL,
    discord_id: int | None = None,
) -> bool:
    """
    Cadastra a conta no servidor. Retorna False, sem gravar, se ela já estiver cadastrada ou se
    este Discord já tiver outra conta (o limite é uma por pessoa em cada servidor). A checagem
    é feita no próprio INSERT, para dois cadastros simultâneos não passarem juntos.
    """
    with sqlite3.connect("usuarios.db") as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO mal_usuarios (guild_id, username, fonte, discord) "
            "SELECT ?, ?, ?, ? WHERE NOT EXISTS "
            "(SELECT 1 FROM mal_usuarios WHERE guild_id = ? AND discord = ?)",
            (guild_id, username, fonte, discord_id, guild_id, discord_id)
        )
        conn.commit()
    return cur.rowcount > 0


def conta_do_discord(guild_id: int, discord_id: int, exceto: str = "") -> str | None:
    """Conta vinculada a este Discord no servidor, fora a `exceto` (None se não houver)."""
    with sqlite3.connect("usuarios.db") as conn:
        row = conn.execute(
            "SELECT username FROM mal_usuarios WHERE guild_id = ? AND discord = ? AND username != ? "
            "ORDER BY rowid LIMIT 1",
            (guild_id, discord_id, exceto)
        ).fetchone()
    return row[0] if row else None


def dono_da_conta(guild_id: int, username: str) -> int | None:
    """ID do Discord vinculado à conta no servidor."""
    with sqlite3.connect("usuarios.db") as conn:
        row = conn.execute(
            "SELECT discord FROM mal_usuarios WHERE guild_id = ? AND username = ?", (guild_id, username)
        ).fetchone()
    return row[0] if row else None


def trocar_dono(guild_id: int, username: str, discord_id: int) -> bool:
    """
    Vincula a conta a outro Discord, só neste servidor. Retorna False, sem gravar, se a conta
    não existir ou se a pessoa já tiver outra.
    """
    with sqlite3.connect("usuarios.db") as conn:
        cur = conn.execute(
            "UPDATE mal_usuarios SET discord = ? WHERE guild_id = ? AND username = ? AND NOT EXISTS "
            "(SELECT 1 FROM mal_usuarios WHERE guild_id = ? AND discord = ? AND username != ?)",
            (discord_id, guild_id, username, guild_id, discord_id, username)
        )
        conn.commit()
    return cur.rowcount > 0


def fonte_cadastrada(username: str) -> str | None:
    """
    Retorna a fonte ('mal' ou 'anilist') com que o username foi cadastrado em
    qualquer guild (comparação case-insensitive), ou None se ainda não existe.
    """
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute(
            "SELECT fonte FROM mal_usuarios WHERE LOWER(username) = LOWER(?) LIMIT 1",
            (username,)
        )
        row = c.fetchone()
    return row[0] if row else None


def carregar_fonte(username: str) -> str:
    """Fonte do usuário; assume 'mal' se ele não estiver cadastrado."""
    return fonte_cadastrada(username) or FONTE_MAL


def carregar_fontes(guild_id: int) -> dict[str, str]:
    """Retorna { username: fonte } dos usuários da guild (uma consulta só)."""
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute("SELECT username, fonte FROM mal_usuarios WHERE guild_id = ?", (guild_id,))
        rows = c.fetchall()
    return {r[0]: r[1] for r in rows}


def remover_usuario(guild_id: int, username: str):
    with sqlite3.connect("usuarios.db") as conn:
        conn.execute(
            "DELETE FROM mal_cards_pendentes WHERE guild_id = ? AND username = ?",
            (guild_id, username)
        )
        conn.execute(
            "DELETE FROM mal_usuarios WHERE guild_id = ? AND username = ?",
            (guild_id, username)
        )
        # Limpa snapshots apenas se o usuário não estiver em nenhuma outra guild
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM mal_usuarios WHERE username = ?", (username,))
        if c.fetchone()[0] == 0:
            conn.execute("DELETE FROM mal_snapshots WHERE username = ?", (username,))
            # Sem snapshots, o sync inicial precisa rodar de novo se ele voltar.
            conn.execute("DELETE FROM mal_sync_estado WHERE username = ?", (username,))
            print(f"[MAL Tracker] Snapshots de '{username}' removidos (sem guilds restantes).")
        conn.commit()


# ──────────────────────────────────────────────
#  Persistência — avatares
# ──────────────────────────────────────────────

def carregar_avatar(username: str) -> bytes | None:
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute("SELECT icon FROM mal_avatares WHERE username = ?", (username,))
        row = c.fetchone()
    return row[0] if row else None


def salvar_avatar(username: str, icon_bytes: bytes):
    with sqlite3.connect("usuarios.db") as conn:
        conn.execute(
            "INSERT OR REPLACE INTO mal_avatares (username, icon, tamanho, atualizado_em) "
            "VALUES (?, ?, ?, ?)",
            (username, icon_bytes, len(icon_bytes), datetime.now(timezone.utc).isoformat())
        )
        conn.commit()


# ──────────────────────────────────────────────
#  Persistência — capas de anime/mangá (cache local)
# ──────────────────────────────────────────────

def _garantir_tabela_capas(conn: sqlite3.Connection):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mal_capas (
            item_id        TEXT NOT NULL,
            tipo           TEXT NOT NULL,
            imagem         BLOB NOT NULL,
            atualizado_em  TEXT NOT NULL,
            PRIMARY KEY (item_id, tipo)
        )
        """
    )


def carregar_capa(item_id: str, tipo: str) -> bytes | None:
    with sqlite3.connect("usuarios.db") as conn:
        _garantir_tabela_capas(conn)
        c = conn.cursor()
        c.execute(
            "SELECT imagem FROM mal_capas WHERE item_id = ? AND tipo = ?",
            (item_id, tipo)
        )
        row = c.fetchone()
    return row[0] if row else None


def salvar_capa(item_id: str, tipo: str, imagem_bytes: bytes):
    with sqlite3.connect("usuarios.db") as conn:
        _garantir_tabela_capas(conn)
        conn.execute(
            "INSERT OR REPLACE INTO mal_capas (item_id, tipo, imagem, atualizado_em) "
            "VALUES (?, ?, ?, ?)",
            (item_id, tipo, imagem_bytes, datetime.now(timezone.utc).isoformat())
        )
        conn.commit()

# ──────────────────────────────────────────────
#  Persistência — filtros
# ──────────────────────────────────────────────

def carregar_filtros(guild_id: int) -> dict[str, list[str]]:
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute("SELECT tipo, status FROM mal_filtros WHERE guild_id = ?", (guild_id,))
        rows = c.fetchall()

    if not rows:
        return {"anime": list(TODOS_STATUS_ANIME), "manga": list(TODOS_STATUS_MANGA)}

    resultado: dict[str, list[str]] = {"anime": [], "manga": []}
    for tipo, status in rows:
        if tipo in resultado:
            resultado[tipo].append(status)
    return resultado


def toggle_filtro(guild_id: int, tipo: str, status: str) -> bool:
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM mal_filtros WHERE guild_id = ?", (guild_id,))
        if c.fetchone()[0] == 0:
            for s in TODOS_STATUS_ANIME:
                conn.execute("INSERT OR IGNORE INTO mal_filtros (guild_id, tipo, status) VALUES (?, 'anime', ?)", (guild_id, s))
            for s in TODOS_STATUS_MANGA:
                conn.execute("INSERT OR IGNORE INTO mal_filtros (guild_id, tipo, status) VALUES (?, 'manga', ?)", (guild_id, s))
            conn.commit()

        c.execute(
            "SELECT 1 FROM mal_filtros WHERE guild_id = ? AND tipo = ? AND status = ?",
            (guild_id, tipo, status)
        )
        ativo = c.fetchone() is not None

        if ativo:
            conn.execute(
                "DELETE FROM mal_filtros WHERE guild_id = ? AND tipo = ? AND status = ?",
                (guild_id, tipo, status)
            )
            habilitado = False
        else:
            conn.execute(
                "INSERT OR IGNORE INTO mal_filtros (guild_id, tipo, status) VALUES (?, ?, ?)",
                (guild_id, tipo, status)
            )
            habilitado = True

        conn.commit()
    return habilitado


# ──────────────────────────────────────────────
#  Persistência — snapshots (por username, sem guild_id)
# ──────────────────────────────────────────────

def carregar_estado_sync(username: str) -> dict[str, datetime | None]:
    """
    Retorna { tipo: última verificação bem-sucedida } só dos tipos ("anime"/"manga")
    cujo sync inicial TERMINOU. Tipo ausente = sync pendente ou interrompido; valor
    None = sincronizado, mas ainda sem verificação registrada.
    """
    with sqlite3.connect("usuarios.db") as conn:
        rows = conn.execute(
            "SELECT tipo, verificado_em FROM mal_sync_estado WHERE username = ?",
            (username,)
        ).fetchall()
    return {tipo: datetime.fromisoformat(em) if em else None for tipo, em in rows}


def marcar_sync_concluido(username: str, tipo: str, inicio: datetime):
    """
    Marca o sync inicial como terminado. `inicio` vira a "última verificação", para
    que um item adicionado enquanto o sync rodava ainda seja reportado.
    """
    with sqlite3.connect("usuarios.db") as conn:
        conn.execute(
            "INSERT OR REPLACE INTO mal_sync_estado (username, tipo, verificado_em) VALUES (?, ?, ?)",
            (username, tipo, inicio.isoformat())
        )
        conn.commit()


def registrar_verificacao(username: str, tipo: str, quando: datetime):
    """Só atualiza linha existente: não recria o estado de quem saiu durante o ciclo."""
    with sqlite3.connect("usuarios.db") as conn:
        conn.execute(
            "UPDATE mal_sync_estado SET verificado_em = ? WHERE username = ? AND tipo = ?",
            (quando.isoformat(), username, tipo)
        )
        conn.commit()


def guilds_do_usuario(username: str) -> list[int]:
    with sqlite3.connect("usuarios.db") as conn:
        rows = conn.execute(
            "SELECT guild_id FROM mal_usuarios WHERE username = ?", (username,)
        ).fetchall()
    return [r[0] for r in rows]


def enfileirar_cards(username: str, itens_por_guild: dict[int, list[dict]]):
    """Guarda as atualizações a enviar em cada guild (ver mal_cards_pendentes, V034)."""
    agora = datetime.now(timezone.utc).isoformat()
    linhas = [
        (guild_id, username, json.dumps(item, ensure_ascii=False), agora)
        for guild_id, itens in itens_por_guild.items()
        for item in itens
    ]
    if not linhas:
        return
    with sqlite3.connect("usuarios.db") as conn:
        conn.executemany(
            "INSERT INTO mal_cards_pendentes (guild_id, username, item, criado_em) VALUES (?, ?, ?, ?)",
            linhas
        )
        conn.commit()


def carregar_cards_pendentes(guild_id: int) -> list[tuple[str, dict]]:
    """Retorna [(username, item), ...] na ordem de entrada; item["pendente_id"] identifica a linha."""
    with sqlite3.connect("usuarios.db") as conn:
        rows = conn.execute(
            "SELECT id, username, item FROM mal_cards_pendentes WHERE guild_id = ? ORDER BY id",
            (guild_id,)
        ).fetchall()
    return [(username, {**json.loads(item), "pendente_id": id_}) for id_, username, item in rows]


def remover_cards_pendentes(ids: list[int]):
    with sqlite3.connect("usuarios.db") as conn:
        conn.executemany("DELETE FROM mal_cards_pendentes WHERE id = ?", [(i,) for i in ids])
        conn.commit()


def descartar_cards_vencidos():
    """Desiste dos cards que não puderam ser enviados dentro de VALIDADE_CARD_PENDENTE."""
    corte = (datetime.now(timezone.utc) - VALIDADE_CARD_PENDENTE).isoformat()
    with sqlite3.connect("usuarios.db") as conn:
        n = conn.execute("DELETE FROM mal_cards_pendentes WHERE criado_em < ?", (corte,)).rowcount
        conn.commit()
    if n:
        print(f"[MAL Tracker] ⚠️  {n} card(s) descartado(s): não puderam ser enviados a tempo.")


def carregar_snapshots(username: str, tipo: str) -> dict[str, tuple[str, str]]:
    """
    Retorna { item_id: (snapshot_json, updated_at) } para o usuário/tipo.
    Snapshots são compartilhados entre guilds — um usuário tem apenas uma cópia
    de sua lista, independente de quantos servidores ele está monitorado.
    """
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute(
            "SELECT item_id, snapshot, updated_at FROM mal_snapshots "
            "WHERE username = ? AND tipo = ?",
            (username, tipo)
        )
        rows = c.fetchall()
    return {row[0]: (row[1], row[2]) for row in rows}


def salvar_snapshots_em_lote(
    username: str,
    tipo: str,
    itens: list[tuple[str, str, str]]  # [(item_id, snapshot_json, updated_at), ...]
):
    """
    Upsert em lote. guild_id propositalmente ausente — snapshots são globais por username.

    Usa INSERT ... ON CONFLICT DO UPDATE (em vez de INSERT OR REPLACE) e
    deliberadamente NÃO inclui `is_favorite` no SET: REPLACE apagava e
    recriava a linha inteira, resetando is_favorite pra 0 toda vez que
    qualquer campo de progresso mudava. Com upsert seletivo, is_favorite
    fica intocado aqui — quem escreve nele é atualizar_favoritos_db.

    IMPORTANTE: assume que existe uma constraint UNIQUE/PRIMARY KEY em
    (username, tipo, item_id) em mal_snapshots.
    """
    if not itens:
        return
    with sqlite3.connect("usuarios.db") as conn:
        conn.executemany(
            """
            INSERT INTO mal_snapshots (username, tipo, item_id, snapshot, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(username, tipo, item_id) DO UPDATE SET
                snapshot   = excluded.snapshot,
                updated_at = excluded.updated_at
            """,
            [(username, tipo, item_id, snap, upd) for item_id, snap, upd in itens]
        )
        conn.commit()


def remover_itens(username: str, tipo: str, item_ids: list[str]):
    """
    Remove itens que o usuário apagou da própria lista: apaga a linha em
    mal_snapshots E em mal_progresso_mensal (senão o progresso do item
    removido continuaria contando no /mal_mensal). Do histórico sai só o último
    mês em que o item teve progresso; os meses anteriores a ele ficam. Se o usuário
    recolocar o mesmo título depois, ele entra como item novo, do zero.
    """
    if not item_ids:
        return
    with sqlite3.connect("usuarios.db") as conn:
        conn.executemany(
            "DELETE FROM mal_snapshots WHERE username = ? AND tipo = ? AND item_id = ?",
            [(username, tipo, item_id) for item_id in item_ids],
        )
        conn.executemany(
            "DELETE FROM mal_progresso_historico WHERE username = ? AND tipo = ? AND item_id = ? "
            "AND mes_referencia = (SELECT p.mes_referencia FROM mal_progresso_mensal p "
            "WHERE p.username = ? AND p.tipo = ? AND p.item_id = ?)",
            [(username, tipo, item_id) * 2 for item_id in item_ids],
        )
        conn.executemany(
            "DELETE FROM mal_progresso_mensal WHERE username = ? AND tipo = ? AND item_id = ?",
            [(username, tipo, item_id) for item_id in item_ids],
        )
        conn.commit()


# ──────────────────────────────────────────────
#  Persistência — progresso mensal (tabela própria)
# ──────────────────────────────────────────────
#
# Guardado separado de mal_snapshots (que representa só o estado ATUAL do
# item no MAL). Cada linha acumula o progresso feito num item DENTRO do mês
# corrente (mes_referencia); o acumulador reinicia sozinho assim que o item
# é tocado de novo num mês diferente do salvo — então progresso parcial
# (sem terminar o anime/mangá) também conta, não só conclusões.
#
# mal_progresso_historico recebe uma cópia de cada gravação, com uma linha por item
# POR MÊS: é a tabela que os relatórios (/mal_mensal, /resumo_mes) devem ler.

def carregar_progresso_mensal(username: str, tipo: str) -> dict[str, dict]:
    """Retorna { item_id: {watched_at, mes_referencia, episodios_mes, capitulos_mes, volumes_mes, completou_mes, duracao_ep_min} }."""
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute(
            "SELECT item_id, watched_at, mes_referencia, episodios_mes, "
            "capitulos_mes, volumes_mes, completou_mes, duracao_ep_min "
            "FROM mal_progresso_mensal WHERE username = ? AND tipo = ?",
            (username, tipo)
        )
        rows = c.fetchall()

    resultado: dict[str, dict] = {}
    for item_id, watched_at, mes_ref, ep_mes, cap_mes, vol_mes, comp_mes, dur_min in rows:
        resultado[item_id] = {
            "watched_at":     watched_at or "",
            "mes_referencia": mes_ref or "",
            "episodios_mes":  ep_mes or 0,
            "capitulos_mes":  cap_mes or 0,
            "volumes_mes":    vol_mes or 0,
            "completou_mes":  comp_mes or 0,
            "duracao_ep_min": dur_min or 0,
        }
    return resultado


# [(item_id, watched_at, mes_referencia, episodios_mes, capitulos_mes, volumes_mes, completou_mes, duracao_ep_min), ...]
# duracao_ep_min: duração média do episódio em minutos (0 = desconhecida/não aplicável a mangá).
# Diferente dos outros campos, NÃO é um acumulador mensal — é um atributo do
# próprio anime, então é sempre sobrescrito com o valor mais recente conhecido
# (não reinicia quando o mês vira).
ProgressoUpsert = tuple[str, str, str, int, int, int, int, int]


def salvar_progresso_mensal_em_lote(username: str, tipo: str, itens: list[ProgressoUpsert]):
    if not itens:
        return
    with sqlite3.connect("usuarios.db") as conn:
        conn.executemany(
            """
            INSERT INTO mal_progresso_mensal
                (username, tipo, item_id, watched_at, mes_referencia,
                 episodios_mes, capitulos_mes, volumes_mes, completou_mes, duracao_ep_min)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(username, tipo, item_id) DO UPDATE SET
                watched_at     = excluded.watched_at,
                mes_referencia = excluded.mes_referencia,
                episodios_mes  = excluded.episodios_mes,
                capitulos_mes  = excluded.capitulos_mes,
                volumes_mes    = excluded.volumes_mes,
                completou_mes  = excluded.completou_mes,
                duracao_ep_min = excluded.duracao_ep_min
            """,
            [
                (username, tipo, item_id, watched_at, mes_ref, ep_mes, cap_mes, vol_mes, comp_mes, dur_min)
                for item_id, watched_at, mes_ref, ep_mes, cap_mes, vol_mes, comp_mes, dur_min in itens
            ]
        )
        # Mesma transação: as duas tabelas nunca divergem. Sem mês = baseline do sync inicial.
        conn.executemany(
            """
            INSERT OR REPLACE INTO mal_progresso_historico
                (username, tipo, item_id, watched_at, mes_referencia,
                 episodios_mes, capitulos_mes, volumes_mes, completou_mes, duracao_ep_min)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [(username, tipo, *item) for item in itens if item[2]]
        )
        conn.commit()


def salvar_formatos(formatos: dict[str, str]):
    """Guarda { item_id: formato } dos mangás em mal_manga_info. Só grava o que mudou."""
    if not formatos:
        return
    with sqlite3.connect("usuarios.db") as conn:
        conn.executemany(
            "INSERT INTO mal_manga_info (manga_id, formato) VALUES (?, ?) "
            "ON CONFLICT(manga_id) DO UPDATE SET formato = excluded.formato "
            "WHERE formato IS NOT excluded.formato",
            list(formatos.items())
        )
        conn.commit()


def criar_baseline_progresso(username: str, tipo: str, itens: list[tuple[str, int]]):
    """
    Cria a linha zerada de progresso mensal para [(item_id, duracao_ep_min), ...].
    Quem já tem linha fica intocado: refazer o sync (retomada, ou usuário que saiu e
    voltou) não pode zerar o progresso acumulado no mês.
    """
    if not itens:
        return
    with sqlite3.connect("usuarios.db") as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO mal_progresso_mensal (username, tipo, item_id, duracao_ep_min) "
            "VALUES (?, ?, ?, ?)",
            [(username, tipo, item_id, duracao) for item_id, duracao in itens]
        )
        conn.commit()


# ──────────────────────────────────────────────
#  Persistência — favoritos
# ──────────────────────────────────────────────
#
# A fonte de favoritos (Jikan) foi descontinuada, então hoje NADA chama
# estas funções. Elas ficam aqui, prontas, para quando uma nova fonte de
# dados for implementada: basta obter um set[str] de anime_ids e chamar
# atualizar_favoritos_db(username, ids).

def carregar_ultima_sync_favoritos(username: str) -> datetime | None:
    """Retorna o timestamp (UTC) da última sincronização de favoritos, ou None se nunca rodou."""
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute(
            "SELECT favoritos_sync_em FROM mal_usuarios_meta WHERE username = ?",
            (username,)
        )
        row = c.fetchone()
    if not row or not row[0]:
        return None
    try:
        return datetime.fromisoformat(row[0])
    except Exception:
        return None


def salvar_ultima_sync_favoritos(username: str, quando: datetime):
    with sqlite3.connect("usuarios.db") as conn:
        conn.execute(
            "INSERT INTO mal_usuarios_meta (username, favoritos_sync_em) VALUES (?, ?) "
            "ON CONFLICT(username) DO UPDATE SET favoritos_sync_em = excluded.favoritos_sync_em",
            (username, quando.isoformat())
        )
        conn.commit()


def _garantir_tabela_favoritos_lote(conn: sqlite3.Connection):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mal_favoritos_lote_meta (
            id             INTEGER PRIMARY KEY CHECK (id = 1),
            ultimo_lote_em TEXT NOT NULL
        )
        """
    )


def carregar_ultimo_lote_favoritos() -> datetime | None:
    """
    Timestamp (UTC) do início da última rodada de sincronização de favoritos
    (todos os usuários). Controle de lote único, diferente de
    carregar_ultima_sync_favoritos (por usuário, gravado só em caso de sucesso).
    """
    with sqlite3.connect("usuarios.db") as conn:
        _garantir_tabela_favoritos_lote(conn)
        c = conn.cursor()
        c.execute("SELECT ultimo_lote_em FROM mal_favoritos_lote_meta WHERE id = 1")
        row = c.fetchone()
    if not row:
        return None
    try:
        return datetime.fromisoformat(row[0])
    except Exception:
        return None


def marcar_inicio_lote_favoritos(quando: datetime):
    with sqlite3.connect("usuarios.db") as conn:
        _garantir_tabela_favoritos_lote(conn)
        conn.execute(
            "INSERT INTO mal_favoritos_lote_meta (id, ultimo_lote_em) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET ultimo_lote_em = excluded.ultimo_lote_em",
            (quando.isoformat(),)
        )
        conn.commit()


def atualizar_favoritos_db(username: str, ids_favoritos: set[str]):
    """
    Atualiza is_favorite em mal_snapshots para o usuário:
      - 1 para os item_ids presentes em ids_favoritos
      - 0 para todos os outros animes do usuário
    """
    with sqlite3.connect("usuarios.db") as conn:
        if ids_favoritos:
            placeholders = ",".join("?" * len(ids_favoritos))
            conn.execute(
                f"UPDATE mal_snapshots SET is_favorite = 1 "
                f"WHERE username = ? AND tipo = 'anime' AND item_id IN ({placeholders})",
                (username, *ids_favoritos),
            )
            conn.execute(
                f"UPDATE mal_snapshots SET is_favorite = 0 "
                f"WHERE username = ? AND tipo = 'anime' AND item_id NOT IN ({placeholders})",
                (username, *ids_favoritos),
            )
        else:
            conn.execute(
                "UPDATE mal_snapshots SET is_favorite = 0 WHERE username = ? AND tipo = 'anime'",
                (username,),
            )
        conn.commit()


# ──────────────────────────────────────────────
#  Persistência — último capítulo (cache do MangaUpdates)
# ──────────────────────────────────────────────

def conectar_mu() -> sqlite3.Connection:
    conn = sqlite3.connect("usuarios.db")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS mu_capitulos ("
        "item_id TEXT PRIMARY KEY, series_id INTEGER, "
        "ultimo INTEGER, consultado_em TEXT NOT NULL)"
    )
    return conn
