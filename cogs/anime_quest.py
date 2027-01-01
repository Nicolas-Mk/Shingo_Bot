"""
Quest pessoal de anime: /quest_anime, reroll, compra de cooldown, /anime_abandonar e a
verificação das quests aceitas (inclusive as de origem 'guilda', criadas pelo anime_pedido.py).
A listagem (/quest_lista) e o mural (/quest_mural) ficam em quest_geral.py, juntando anime e mangá.

A conta do MAL/AniList usada na quest vem do Discord vinculado no /mal_entrar (coluna
mal_usuarios.discord); o campo `usuario` do comando é opcional (ver _resolver_conta em anime_utils).

A oferta da quest usa Discord Components V2 (discord.py 2.6+): banner no topo, informações
em texto com a capa à direita e os botões Aceitar / Recusar / Reroll / Duo dentro do próprio card.

Duo: o botão 🤝 abre um modal para escolher outra pessoa; ela recebe um convite (Sim/Não) no
canal e, se aceitar, as duas ficam com a quest e cada uma recebe a recompensa ao completar o
anime. A lógica fica em cogs/utils/duo_utils.py.

Quando uma quest é concluída, a recompensa aparece no PRÓPRIO card de "Completou" do MAL Tracker
(ao lado da nota, com o emoji da origem no canto inferior direito: wheel = roleta, quest =
pessoal/guilda, raid = raid; são os emojis de aplicativo do Developer Portal). Para isso o MAL
Tracker chama `conferir_quests` antes de montar os cards. Só quando não há card de atualização
para juntar (item filtrado, conferência fora do ciclo etc.) o bot posta um card próprio da quest.
O gerador desse card próprio vive em cogs/utils/conclusao_utils.py (compartilhado com a raid).
"""
import asyncio
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.utils.anime_utils import (
    BANNER_QUEST,
    COR_EMBED,
    DB_PATH,
    DURACOES,
    INTERVALO_FALLBACK_MIN,
    MAX_QUESTS_ATIVAS,
    REGISTRO_COL_GUILD,
    REGISTRO_COL_USERNAME,
    REGISTRO_TABELA,
    TABLE,
    AnimeUtils,
    _agora,
    _anexos,
    _calcular_oferta,
    _contas_do_discord,
    _container_quest,
    _dados_card,
    _embed_quest,
    _fmt_data,
    _fmt_venc,
    _ids_dropados,
    _ids_vistos,
    _mal_registrado_no_servidor,
    _max_quests,
    _resolver_conta,
    _rodape_quest,
    _status_do_snapshot,
    _usuario_registrado,
)
from cogs.utils.conclusao_utils import CardsConclusao, texto_abandono
from cogs.utils.duo_utils import (
    SeletorDuoModal,
    aceitar_duo_quest,
    enviar_convite,
    oferta_aberta,
    validar_parceiro,
)
# GENEROS e DECADAS agora vivem em modificadores.py (compartilhados com o mangá)
from cogs.utils.modificadores import DECADAS, GENEROS, obter_modificadores
from utils.banco import gravar_com_retentativa
from utils.erros import erros

# ----------------------------- CONFIGURAÇÃO -----------------------------
COOLDOWN_HORAS = 12           # intervalo entre pedidos de quest (conta desde o pedido)
TEMPO_PARA_ACEITAR = 600      # segundos até a oferta expirar (renova a cada clique)

# Cores da barra lateral do card em cada estado da oferta
COR_ACEITA = 0x57F287
COR_RECUSADA = 0xED4245
COR_EXPIRADA = 0x95A5A6

# Filtros pagos do /quest_anime: cada um custa o valor abaixo (os dois juntos somam).
# O débito acontece quando a oferta é criada (anime encontrado); se nenhum anime servir,
# ou se o AniList falhar, nada é cobrado. Não há reembolso se a oferta for recusada/expirar.
CUSTO_FILTRO_GENERO = 100
CUSTO_FILTRO_DECADA = 100

# Reroll da oferta (botão 🎲 na mensagem da quest): o n-ésimo reroll custa
# CUSTOS_REROLL[n-1], então são no máximo len(CUSTOS_REROLL) rerolls por oferta.
# Os filtros pagos continuam valendo no reroll, sem cobrar de novo. O reroll não
# conta como recusa e não mexe no cooldown. Só cobra se achar outro anime.
CUSTOS_REROLL = (200, 300, 400)

# Comprar o cooldown de 12h entre pedidos (botão na mensagem de cooldown).
CUSTO_COMPRAR_COOLDOWN = 500

# Os modificadores semanal (gênero) e sazonal (década) são aplicados no sorteio via
# `mods` (ver cogs/utils/modificadores.py); GENEROS e DECADAS também ficam lá.

# Emojis/subtítulos do card de conclusão: ver EMOJI_POR_ORIGEM e SUBTITULO_POR_ORIGEM em
# cogs/utils/conclusao_utils.py.


# ------------------------------- BANCO ---------------------------------
# Limite de 12h entre pedidos vale por usuário em cada servidor (os flingers também são
# por servidor). Até MAX_QUESTS_ATIVAS quests aceitas ao mesmo tempo (+1 para quem comprou
# o "Slot extra de quest" na loja; ver _max_quests em anime_utils).
#
# anime_quest_recusas: contador por servidor de quests recusadas desde a última
# aceita. Sobe em _fechar_quest (recusada) e zera em _aceitar_quest.
#
# anime_quests.cooldown_pago: 1 na última quest do usuário quando ele compra o
# cooldown (ver _comprar_cooldown); zera a espera até o próximo pedido.
#
# anime_quests.origem: 'pessoal' (/quest_anime) ou 'guilda' (pedido da guilda).
# Só as 'pessoal' contam no cooldown. A quest de quem é convidado num duo nasce 'guilda'.

def _recusas_seguidas(guild_id: int) -> int:
    """Quantas quests foram recusadas neste servidor desde a última aceita."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT recusas FROM anime_quest_recusas WHERE guild_id = ?", (guild_id,)
        ).fetchone()
    conn.close()
    return row[0] if row else 0


def _saldo(discord_id: int, guild_id: int) -> int:
    """Flingers do usuário neste servidor (0 se não estiver registrado)."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT flingers FROM usuarios WHERE id = ? AND guild_id = ?",
            (discord_id, guild_id),
        ).fetchone()
    conn.close()
    return int(row[0]) if row and row[0] else 0


def _buscar_usernames(prefixo: str, guild_id: int) -> list[str]:
    """Usernames do MAL para o autocomplete, só os registrados neste servidor."""
    with sqlite3.connect(DB_PATH) as conn:
        if REGISTRO_TABELA:
            rows = conn.execute(
                f"SELECT DISTINCT {REGISTRO_COL_USERNAME} FROM {REGISTRO_TABELA} "
                f"WHERE {REGISTRO_COL_GUILD} = ? AND {REGISTRO_COL_USERNAME} LIKE ? LIMIT 25",
                (guild_id, f"{prefixo}%"),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT DISTINCT username FROM {TABLE} "
                "WHERE tipo = 'anime' AND username LIKE ? LIMIT 25",
                (f"{prefixo}%",),
            ).fetchall()
    conn.close()
    return [r[0] for r in rows]


def _quests_ativas(discord_id: int, guild_id: int) -> list[tuple]:
    """Quests aceitas e dentro do prazo: (id, titulo, mal_id, recompensa, expira_em, origem)."""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT id, titulo, mal_id, recompensa, expira_em, origem FROM anime_quests "
            "WHERE discord_id = ? AND guild_id = ? AND status = 'aceita' "
            "AND origem != 'roleta' "
            "AND (expira_em IS NULL OR expira_em > ?) ORDER BY aceita_em",
            (discord_id, guild_id, _agora()),
        ).fetchall()
    conn.close()
    return rows


def _mal_ids_ativos(discord_id: int, guild_id: int) -> list[int]:
    """
    mal_ids das quests aceitas do usuário (qualquer origem: pessoal, guilda e roleta).
    Usado para não sortear de novo um anime que já está em andamento. A roleta não ocupa
    vaga, mas o anime continua pendente, por isso entra aqui.
    """
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT mal_id FROM anime_quests "
            "WHERE discord_id = ? AND guild_id = ? AND status = 'aceita'",
            (discord_id, guild_id),
        ).fetchall()
    conn.close()
    return [int(r[0]) for r in rows if r[0] is not None]


def _segundos_restantes(criada_em: str) -> int:
    """Segundos que faltam de cooldown para uma quest criada em `criada_em` (ISO)."""
    criada = datetime.fromisoformat(criada_em)
    restante = COOLDOWN_HORAS * 3600 - (datetime.now(timezone.utc) - criada).total_seconds()
    return max(0, int(restante))


def _segundos_ate_liberar(discord_id: int, guild_id: int) -> int:
    """Segundos até o usuário poder pedir outra quest neste servidor (0 = já pode).
    Só quests pessoais contam; aceitar um pedido da guilda não inicia cooldown."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT criada_em, cooldown_pago FROM anime_quests "
            "WHERE discord_id = ? AND guild_id = ? AND origem = 'pessoal' "
            "ORDER BY criada_em DESC, id DESC LIMIT 1",
            (discord_id, guild_id),
        ).fetchone()
    conn.close()
    if not row or not row[0] or row[1]:
        return 0  # nunca pediu, ou já pagou pra pular a espera
    return _segundos_restantes(row[0])


def _comprar_cooldown(discord_id: int, guild_id: int) -> str:
    """
    Paga CUSTO_COMPRAR_COOLDOWN para zerar a espera até o próximo pedido.
    Retorna "ok", "sem_cooldown" (não há espera para pagar) ou "sem_saldo".
    O débito e a marcação da quest acontecem na mesma transação.
    """
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("BEGIN IMMEDIATE")  # dois cliques juntos não podem cobrar duas vezes
        row = conn.execute(
            "SELECT id, criada_em, cooldown_pago FROM anime_quests "
            "WHERE discord_id = ? AND guild_id = ? AND origem = 'pessoal' "
            "ORDER BY criada_em DESC, id DESC LIMIT 1",
            (discord_id, guild_id),
        ).fetchone()
        if not row:
            return "sem_cooldown"
        quest_id, criada_em, pago = row
        if pago or not criada_em or _segundos_restantes(criada_em) <= 0:
            return "sem_cooldown"

        cur = conn.execute(
            "UPDATE usuarios SET flingers = flingers - ? "
            "WHERE id = ? AND guild_id = ? AND flingers >= ?",
            (CUSTO_COMPRAR_COOLDOWN, discord_id, guild_id, CUSTO_COMPRAR_COOLDOWN),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return "sem_saldo"
        conn.execute("UPDATE anime_quests SET cooldown_pago = 1 WHERE id = ?", (quest_id,))
        conn.commit()
        return "ok"
    finally:
        conn.close()


def _criar_quest(discord_id, guild_id, mal_username, anime, minutos, recompensa, prazo,
                 custo: int = 0) -> int | None:
    """
    Cria a oferta e devolve o id. Se houver custo (filtros pagos), debita os flingers na
    MESMA transação, só se o saldo ainda cobrir; sem saldo nada é criado e devolve None.
    """
    titulo = anime["title"]["english"] or anime["title"]["romaji"]
    quest_id = None
    with sqlite3.connect(DB_PATH) as conn:
        pago = True
        if custo:
            cur = conn.execute(
                "UPDATE usuarios SET flingers = flingers - ? "
                "WHERE id = ? AND guild_id = ? AND flingers >= ?",
                (custo, discord_id, guild_id, custo),
            )
            pago = cur.rowcount == 1
        if pago:
            cur = conn.execute(
                "INSERT INTO anime_quests "
                "(discord_id, guild_id, mal_username, mal_id, titulo, formato, minutos, "
                " recompensa, prazo_dias, criada_em) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (discord_id, guild_id, mal_username, anime["idMal"], titulo, anime["format"],
                 minutos, recompensa, prazo, _agora()),
            )
            quest_id = cur.lastrowid
    conn.close()
    return quest_id


def _trocar_quest(quest_id: int, discord_id: int, guild_id: int, anime: dict,
                  minutos: int, recompensa: int, prazo: int, custo: int) -> bool:
    """
    Reroll: troca o anime de uma oferta ainda 'oferecida' e debita o custo, tudo na mesma
    transação. Se a oferta já não estiver disponível ou o saldo não cobrir, nada muda.
    O criada_em não é alterado, então o cooldown continua contando do pedido original.
    """
    titulo = anime["title"]["english"] or anime["title"]["romaji"]
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.execute(
            "UPDATE anime_quests SET mal_id = ?, titulo = ?, formato = ?, minutos = ?, "
            "recompensa = ?, prazo_dias = ? WHERE id = ? AND status = 'oferecida'",
            (anime["idMal"], titulo, anime["format"], minutos, recompensa, prazo, quest_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False
        cur = conn.execute(
            "UPDATE usuarios SET flingers = flingers - ? "
            "WHERE id = ? AND guild_id = ? AND flingers >= ?",
            (custo, discord_id, guild_id, custo),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False
        conn.commit()
        return True
    finally:
        conn.close()


def _desfazer_quest(quest_id: int, discord_id: int, guild_id: int, custo: int):
    """A oferta não chegou ao usuário: apaga (libera o cooldown) e devolve os filtros pagos."""
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.execute(
            "DELETE FROM anime_quests WHERE id = ? AND status = 'oferecida'", (quest_id,)
        )
        if cur.rowcount == 1 and custo:
            conn.execute(
                "UPDATE usuarios SET flingers = flingers + ? WHERE id = ? AND guild_id = ?",
                (custo, discord_id, guild_id),
            )
        conn.commit()
    finally:
        conn.close()


def _dados_oferta(quest_id: int) -> tuple | None:
    """Colunas que o reroll troca, para poder voltar atrás."""
    conn = sqlite3.connect(DB_PATH)
    try:
        return conn.execute(
            "SELECT mal_id, titulo, formato, minutos, recompensa, prazo_dias "
            "FROM anime_quests WHERE id = ?", (quest_id,)
        ).fetchone()
    finally:
        conn.close()


def _desfazer_troca(quest_id: int, discord_id: int, guild_id: int, antes: tuple, custo: int):
    """O reroll não apareceu para o usuário: volta a oferta anterior e devolve o custo."""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "UPDATE anime_quests SET mal_id = ?, titulo = ?, formato = ?, minutos = ?, "
            "recompensa = ?, prazo_dias = ? WHERE id = ? AND status = 'oferecida'",
            (*antes, quest_id),
        )
        conn.execute(
            "UPDATE usuarios SET flingers = flingers + ? WHERE id = ? AND guild_id = ?",
            (custo, discord_id, guild_id),
        )
        conn.commit()
    finally:
        conn.close()


def _aceitar_quest(quest_id: int) -> tuple[str | None, str | None]:
    """
    Aceita a oferta e zera o contador de recusas.
    Retorna (data_limite_iso, None) se aceitou, ou (None, motivo) com motivo
    "indisponivel" (oferta não está mais aberta), "duplicada" (o usuário já tem uma quest
    aceita com o mesmo anime, de qualquer origem) ou "limite" (já tem o máximo de quests
    ativas: MAX_QUESTS_ATIVAS, +1 com o slot extra da loja).
    """
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("BEGIN IMMEDIATE")  # serializa com o aceite de pedidos da guilda
        row = conn.execute(
            "SELECT discord_id, guild_id, prazo_dias, mal_id FROM anime_quests "
            "WHERE id = ? AND status = 'oferecida'", (quest_id,)
        ).fetchone()
        if not row:
            return None, "indisponivel"
        discord_id, guild_id, prazo, mal_id = row

        # mesmo anime já aceito (outra oferta aberta, pedido da guilda, roleta...)
        duplicada = conn.execute(
            "SELECT 1 FROM anime_quests WHERE discord_id = ? AND guild_id = ? "
            "AND mal_id = ? AND status = 'aceita' AND id != ?",
            (discord_id, guild_id, mal_id, quest_id),
        ).fetchone()
        if duplicada:
            return None, "duplicada"

        # limite de quests ativas por usuário (base + slot extra, lido na mesma transação).
        # A roleta tem limite próprio e não ocupa vaga.
        ativas = conn.execute(
            "SELECT COUNT(*) FROM anime_quests WHERE discord_id = ? AND guild_id = ? "
            "AND status = 'aceita' AND origem != 'roleta' "
            "AND (expira_em IS NULL OR expira_em > ?)",
            (discord_id, guild_id, _agora())
        ).fetchone()[0]
        tem_slot = conn.execute(
            "SELECT 1 FROM quest_slots_extras WHERE discord_id = ? AND guild_id = ?",
            (discord_id, guild_id),
        ).fetchone()
        limite = MAX_QUESTS_ATIVAS + (1 if tem_slot else 0)
        if ativas >= limite:
            return None, "limite"

        agora = datetime.now(timezone.utc)
        expira = (agora + timedelta(days=prazo)).isoformat(timespec="seconds")
        conn.execute(
            "UPDATE anime_quests SET status = 'aceita', aceita_em = ?, expira_em = ? "
            "WHERE id = ?",
            (agora.isoformat(timespec="seconds"), expira, quest_id),
        )
        # alguém aceitou: o preço volta ao normal (mesma transação do aceite)
        conn.execute(
            "UPDATE anime_quest_recusas SET recusas = 0, atualizado_em = ? WHERE guild_id = ?",
            (_agora(), guild_id),
        )
        conn.commit()
        return expira, None
    finally:
        conn.close()


def _fechar_quest(quest_id: int, novo_status: str) -> bool:
    """Marca uma oferta ainda 'oferecida' como recusada/expirada.
    Se for recusa, soma 1 ao contador do servidor (mesma transação)."""
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT guild_id FROM anime_quests WHERE id = ? AND status = 'oferecida'",
            (quest_id,),
        ).fetchone()
        if not row:
            return False
        cur = conn.execute(
            "UPDATE anime_quests SET status = ? WHERE id = ? AND status = 'oferecida'",
            (novo_status, quest_id),
        )
        if cur.rowcount != 1:
            return False
        if novo_status == "recusada":
            conn.execute(
                "INSERT INTO anime_quest_recusas (guild_id, recusas, atualizado_em) "
                "VALUES (?, 1, ?) "
                "ON CONFLICT(guild_id) DO UPDATE SET "
                "recusas = recusas + 1, atualizado_em = excluded.atualizado_em",
                (row[0], _agora()),
            )
        conn.commit()
        return True
    finally:
        conn.close()


def _abandonar_quest(discord_id: int, guild_id: int, quest_id: int) -> str | None:
    """Abandona uma quest aceita do usuário neste servidor. Retorna o título, ou None."""
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT titulo FROM anime_quests WHERE id = ? AND discord_id = ? AND guild_id = ? "
            "AND status = 'aceita'", (quest_id, discord_id, guild_id)
        ).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE anime_quests SET status = 'abandonada' WHERE id = ? AND status = 'aceita'",
            (quest_id,),
        )
        conn.commit()
        return row[0]
    finally:
        conn.close()


def _verificar_quests() -> tuple[list[dict], list[dict], list[dict]]:
    """
    Confere as quests aceitas (pessoais, de pedidos da guilda e da roleta):
      - anime 'completed' no snapshot (atualizado depois de aceitar e dentro do
        prazo): marca como completa e credita os flingers na mesma transação;
      - prazo estourado: marca como vencida.
    Retorna (pagas, vencidas, abandonadas). Bloqueante: use asyncio.to_thread.
    Dropado depois de aceitar (e dentro do prazo): vira 'abandonada' sozinha (vale para
    pessoal, guilda e roleta).
    """
    pagas, vencidas, abandonadas = [], [], []
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        quests = conn.execute(
            "SELECT id, discord_id, guild_id, mal_username, mal_id, titulo, recompensa, "
            "aceita_em, expira_em, origem FROM anime_quests WHERE status = 'aceita'"
        ).fetchall()
        agora = _agora()

        for (qid, discord_id, guild_id, username, mal_id, titulo, recompensa,
             aceita_em, expira_em, origem) in quests:
            # try por item: as já pagas têm commit próprio e precisam chegar ao aviso (DM e card)
            try:
                row = conn.execute(
                    f"SELECT snapshot, updated_at FROM {TABLE} "
                    "WHERE username = ? COLLATE NOCASE AND tipo = 'anime' AND item_id = ?",
                    (username, int(mal_id)),
                ).fetchone()

                completo, dropado, atualizado = False, False, None
                if row:
                    snapshot, atualizado = row
                    status_lista = _status_do_snapshot(snapshot)
                    completo = status_lista == "completed"
                    dropado = status_lista == "dropped"
                    # ignora "completed"/"dropped" anteriores à entrada (aceite) do usuário
                    if atualizado and aceita_em and atualizado < aceita_em:
                        completo = dropado = False
                no_prazo = not (expira_em and atualizado and atualizado > expira_em)

                if completo and no_prazo:
                    cur = conn.execute(
                        "UPDATE anime_quests SET status = 'completa', concluida_em = ? "
                        "WHERE id = ? AND status = 'aceita'", (agora, qid)
                    )
                    if cur.rowcount != 1:
                        conn.rollback()
                        continue
                    cur = conn.execute(
                        "UPDATE usuarios SET flingers = flingers + ? WHERE id = ? AND guild_id = ?",
                        (recompensa, discord_id, guild_id),
                    )
                    if cur.rowcount != 1:
                        # usuário não existe nesse servidor: desfaz tudo e tenta na próxima rodada
                        conn.rollback()
                        print(f"[AnimeQuest] Quest {qid}: usuário {discord_id} não encontrado "
                              f"na guild {guild_id}, flingers não creditados")
                        continue
                    conn.commit()
                    pagas.append({"discord_id": discord_id, "guild_id": guild_id,
                                  "titulo": titulo, "recompensa": recompensa, "origem": origem,
                                  "mal_username": username, "mal_id": mal_id})

                elif dropado and no_prazo:
                    # o item foi dropado depois de entrar: abandona sozinho, sem o usuário pedir
                    cur = conn.execute(
                        "UPDATE anime_quests SET status = 'abandonada' "
                        "WHERE id = ? AND status = 'aceita'",
                        (qid,),
                    )
                    conn.commit()
                    if cur.rowcount == 1:
                        abandonadas.append({"discord_id": discord_id, "guild_id": guild_id,
                                            "titulo": titulo, "origem": origem,
                                            "mal_username": username, "mal_id": mal_id,
                                            "tipo": "anime", "evento": "abandonada"})

                elif expira_em and agora > expira_em:
                    cur = conn.execute(
                        "UPDATE anime_quests SET status = 'vencida' WHERE id = ? AND status = 'aceita'",
                        (qid,),
                    )
                    conn.commit()
                    if cur.rowcount == 1:
                        vencidas.append({"discord_id": discord_id, "titulo": titulo})
            except sqlite3.Error as e:
                # banco com problema: para aqui e deixa o resto para a próxima rodada
                conn.rollback()
                erros.registrar(e, f"Erro ao conferir quest {qid}; o resto fica para a próxima")
                break
            except Exception as e:
                conn.rollback()
                erros.registrar(e, f"Erro ao conferir quest {qid} (pulada nesta rodada)")
    finally:
        conn.close()
    return pagas, vencidas, abandonadas


# ------------------------------ EMBEDS ---------------------------------
def _embed_oferta(anime: dict, minutos: int, recompensa: int, prazo: int,
                  ultima: str | None, mult_nota: float = 1.0, recusas: int = 0,
                  filtros: list[str] | None = None, custo: int = 0,
                  rerolls: int = 0, mods=None) -> discord.Embed:
    """Embed da oferta de quest no formato antigo. Não é mais usado pela oferta (que agora é um
    card Components V2, ver QuestView); fica aqui só por compatibilidade com quem importar."""
    return _embed_quest(anime, minutos, recompensa, prazo, ultima, mult_nota, recusas,
                        filtros, custo, rerolls, total_rerolls=len(CUSTOS_REROLL), mods=mods)


# -------------------------------- VIEWS --------------------------------
class QuestView(discord.ui.LayoutView):
    """
    Oferta de quest em Components V2: card com banner + Aceitar / Recusar / Reroll / Duo.

    `dados` é o dict do card (ver _dados_card em anime_utils, mais `capa_png` com a capa já
    pronta para o Thumbnail); o reroll troca ele e o card é remontado por `_montar`. A cada
    mudança de estado (oferecida, aceita, recusada, expirada) o card inteiro é refeito, já
    que a mensagem em V2 não usa embed.

    `ctx` guarda o que o reroll precisa para sortear de novo com os mesmos critérios:
    usuario, formato, min_eps, max_eps, genero, decada, ids, ultima, filtros,
    custo_filtros, mods (modificadores semanal/sazonal vigentes quando a oferta foi criada)
    e oferecidos (mal_ids a não repetir: os já mostrados nesta oferta e os animes que o
    usuário já tem em quests ativas).
    """

    def __init__(self, cog: "QuestCog", quest_id: int, discord_id: int,
                 guild_id: int, dados: dict, ctx: dict):
        super().__init__(timeout=TEMPO_PARA_ACEITAR)
        self.cog = cog
        self.quest_id = quest_id
        self.discord_id = discord_id
        self.guild_id = guild_id
        self.dados = dados
        self.ctx = ctx
        self.rerolls = 0
        self.ocupado = False      # True enquanto um reroll busca outro anime
        self.message: discord.Message | None = None
        self._montar()

    # ---- Montagem do card ----
    def _montar(self, cor: int = COR_EMBED, rodape: str | None = None, botoes: bool = True):
        """(Re)monta o card. Com botoes=False sai sem os botões (estados finais)."""
        self.clear_items()

        acoes = None
        if botoes:
            aceitar = discord.ui.Button(
                label="Aceitar", style=discord.ButtonStyle.success, emoji="✅")
            aceitar.callback = self._cb_aceitar
            recusar = discord.ui.Button(
                label="Recusar", style=discord.ButtonStyle.danger, emoji="✖️")
            recusar.callback = self._cb_recusar
            botoes_lista = [aceitar, recusar]
            if self.rerolls < len(CUSTOS_REROLL):
                reroll = discord.ui.Button(
                    label=f"Reroll ({CUSTOS_REROLL[self.rerolls]})",
                    style=discord.ButtonStyle.secondary, emoji="🎲")
                reroll.callback = self._cb_reroll
                botoes_lista.append(reroll)
            duo = discord.ui.Button(
                label="Duo", style=discord.ButtonStyle.primary, emoji="🤝")
            duo.callback = self._cb_duo
            botoes_lista.append(duo)
            acoes = discord.ui.ActionRow(*botoes_lista)

        if rodape is None:
            rodape = _rodape_quest(self.ctx["ultima"], self.rerolls, len(CUSTOS_REROLL))

        self.add_item(_container_quest(
            self.dados, banner=BANNER_QUEST, cor=cor, rodape=rodape, acoes=acoes
        ))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.discord_id:
            await interaction.response.send_message("Essa quest não é sua.", ephemeral=True)
            return False
        return True

    async def _bloqueado(self, interaction: discord.Interaction) -> bool:
        """Durante um reroll os outros botões esperam (evita aceitar no meio da troca)."""
        if self.ocupado:
            await interaction.response.send_message(
                "🎲 Estou procurando outro anime, aguarde um instante.", ephemeral=True
            )
            return True
        return False

    async def _encerrar(self, interaction: discord.Interaction, ok: bool,
                        cor: int, rodape: str):
        if not ok:
            await interaction.response.send_message(
                "Essa quest não está mais disponível.", ephemeral=True
            )
            return
        self._montar(cor=cor, rodape=rodape, botoes=False)
        self.stop()
        await interaction.response.edit_message(
            view=self, **_anexos(BANNER_QUEST, self.dados, edicao=True)
        )

    # ---- Botões ----
    async def _cb_aceitar(self, interaction: discord.Interaction):
        if await self._bloqueado(interaction):
            return
        expira, motivo = await asyncio.to_thread(_aceitar_quest, self.quest_id)
        if expira is None and motivo == "duplicada":
            await interaction.response.send_message(
                "📜 Você já tem uma quest ativa com esse anime. "
                "Recuse esta oferta ou use o reroll para trocar.",
                ephemeral=True
            )
            return
        if expira is None and motivo == "limite":
            limite = await asyncio.to_thread(_max_quests, self.discord_id, self.guild_id)
            await interaction.response.send_message(
                f"📜 Você já tem {limite} quests ativas. "
                "Termine ou abandone uma (`/anime_abandonar`) antes de aceitar esta.",
                ephemeral=True
            )
            return
        await self._encerrar(
            interaction, expira is not None, COR_ACEITA,
            f"Quest aceita! Marque como Completed no MAL até {_fmt_data(expira)}."
            if expira else ""
        )

    async def _cb_recusar(self, interaction: discord.Interaction):
        if await self._bloqueado(interaction):
            return
        ok = await asyncio.to_thread(_fechar_quest, self.quest_id, "recusada")
        await self._encerrar(interaction, ok, COR_RECUSADA, "Quest recusada.")

    async def _reroll_desfeito(self, interaction: discord.Interaction, antes: tuple, custo: int):
        """Volta a oferta anterior no banco e na mensagem e avisa o usuário."""
        voltou = await gravar_com_retentativa(
            f"Devolução do reroll ({custo} flingers para {self.discord_id})",
            _desfazer_troca, self.quest_id, self.discord_id, self.guild_id, antes, custo
        )
        try:
            if self.message:
                await self.message.edit(
                    view=self, **_anexos(BANNER_QUEST, self.dados, edicao=True)
                )
            await interaction.followup.send(
                "⚠️ Não consegui mostrar o novo anime, então a oferta anterior continua valendo. "
                + ("Nada foi cobrado." if voltou
                   else f"Também não consegui devolver os **{custo}** flingers. Avise um admin."),
                ephemeral=True
            )
        except discord.HTTPException as e:
            erros.registrar(e, "Erro ao avisar do reroll desfeito")

    async def _cb_reroll(self, interaction: discord.Interaction):
        if await self._bloqueado(interaction):
            return
        if self.rerolls >= len(CUSTOS_REROLL):
            await interaction.response.send_message(
                "Você já usou todos os rerolls desta oferta.", ephemeral=True
            )
            return

        custo = CUSTOS_REROLL[self.rerolls]
        saldo = await asyncio.to_thread(_saldo, self.discord_id, self.guild_id)
        if saldo < custo:
            await interaction.response.send_message(
                f"💸 O reroll custa **{custo}** flingers e você tem **{saldo}**.", ephemeral=True
            )
            return

        self.ocupado = True
        try:
            await interaction.response.defer()  # a busca no AniList pode passar de 3s
            try:
                anime = await self.cog._sortear(
                    self.ctx["ids"], self.ctx["formato"],
                    self.ctx["min_eps"], self.ctx["max_eps"],
                    self.ctx["genero"], self.ctx["decada"],
                    excluir=self.ctx["oferecidos"],
                    mods=self.ctx.get("mods"),
                    dropados=self.ctx["dropados"],
                )
            except Exception as e:
                erros.registrar(e, "Erro AniList (reroll)")
                await interaction.followup.send(
                    "⚠️ Não consegui falar com o AniList agora. Nada foi cobrado.",
                    ephemeral=True
                )
                return

            if anime is None:
                await interaction.followup.send(
                    "😕 Não achei outro anime com esses critérios. Nada foi cobrado.",
                    ephemeral=True
                )
                return

            recusas = await asyncio.to_thread(_recusas_seguidas, self.guild_id)
            minutos, recompensa, prazo, mult_nota = _calcular_oferta(anime, recusas)

            # card novo pronto ANTES de cobrar: depois da cobrança só falta editar a mensagem
            dados_novos = _dados_card(
                anime, minutos, recompensa, prazo, mult_nota, recusas,
                self.ctx["filtros"], self.ctx["custo_filtros"], mods=self.ctx.get("mods")
            )
            dados_novos["capa_png"] = await self.cog.util.capa_quadrada(dados_novos["capa"])
            antes = await asyncio.to_thread(_dados_oferta, self.quest_id)

            ok = await asyncio.to_thread(
                _trocar_quest, self.quest_id, self.discord_id, self.guild_id,
                anime, minutos, recompensa, prazo, custo
            )
            if not ok:
                await interaction.followup.send(
                    "⚠️ Não deu para trocar: a oferta não está mais disponível ou o saldo "
                    "não cobre o reroll. Nada foi cobrado.",
                    ephemeral=True
                )
                return

            dados_antigos = self.dados
            self.rerolls += 1
            self.ctx["oferecidos"].append(anime["idMal"])
            self.dados = dados_novos
            try:
                self._montar()
                await interaction.edit_original_response(
                    view=self, **_anexos(BANNER_QUEST, self.dados, edicao=True)
                )
            except Exception as e:
                erros.registrar(e, "Erro ao mostrar o reroll, desfazendo a cobrança")
                self.rerolls -= 1
                self.dados = dados_antigos
                self._montar()
                await self._reroll_desfeito(interaction, antes, custo)
        finally:
            self.ocupado = False

    async def _cb_duo(self, interaction: discord.Interaction):
        """Abre o dialog para escolher com quem fazer a quest em duo."""
        if await self._bloqueado(interaction):
            return
        if await asyncio.to_thread(oferta_aberta, self.quest_id) is None:
            await interaction.response.send_message(
                "Essa quest não está mais disponível.", ephemeral=True
            )
            return

        async def escolheu(inter: discord.Interaction, parceiro):
            await self.cog.convidar_duo(inter, self, parceiro)

        await interaction.response.send_modal(SeletorDuoModal(escolheu))

    async def finalizar_duo(self, parceiro, expira: str):
        """Chamado quando o convidado aceita: põe o card no estado 'aceita' (sem botões)."""
        self._montar(
            cor=COR_ACEITA, botoes=False,
            rodape=f"Quest aceita em duo com {parceiro.display_name}! "
                   f"Marque como Completed no MAL até {_fmt_data(expira)}.",
        )
        self.stop()
        if self.message:
            try:
                await self.message.edit(
                    view=self, **_anexos(BANNER_QUEST, self.dados, edicao=True)
                )
            except discord.NotFound:
                pass  # mensagem já apagada
            except discord.HTTPException as e:
                erros.registrar(e, "ao atualizar o card da quest")

    async def on_timeout(self):
        fechou = await asyncio.to_thread(_fechar_quest, self.quest_id, "expirada")
        if fechou and self.message:
            self._montar(cor=COR_EXPIRADA, rodape="Quest expirada (sem resposta).", botoes=False)
            try:
                await self.message.edit(
                    view=self, **_anexos(BANNER_QUEST, self.dados, edicao=True)
                )
            except discord.NotFound:
                pass  # mensagem já apagada
            except discord.HTTPException as e:
                erros.registrar(e, "ao expirar o card da quest")


class ComprarCooldownView(discord.ui.View):
    """Botão da mensagem de cooldown: paga CUSTO_COMPRAR_COOLDOWN para pedir já."""

    def __init__(self, discord_id: int, guild_id: int):
        super().__init__(timeout=60)
        self.discord_id = discord_id
        self.guild_id = guild_id
        self.interaction: discord.Interaction | None = None
        self.comprar.label = f"Pular espera ({CUSTO_COMPRAR_COOLDOWN})"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.discord_id:
            await interaction.response.send_message("Esse botão não é seu.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Pular espera", style=discord.ButtonStyle.primary, emoji="⏩")
    async def comprar(self, interaction: discord.Interaction, button: discord.ui.Button):
        # confirma antes de cobrar: se a interação expirou, nada é debitado
        await interaction.response.defer()
        resultado = await asyncio.to_thread(_comprar_cooldown, self.discord_id, self.guild_id)
        if resultado == "sem_saldo":
            saldo = await asyncio.to_thread(_saldo, self.discord_id, self.guild_id)
            await interaction.followup.send(
                f"💸 Pular a espera custa **{CUSTO_COMPRAR_COOLDOWN}** flingers e você tem **{saldo}**.",
                ephemeral=True
            )
            return

        self.stop()
        if resultado == "ok":
            texto = (f"✅ Espera paga (−{CUSTO_COMPRAR_COOLDOWN} flingers)! "
                     "Já pode usar `/quest_anime` de novo.")
        else:  # sem_cooldown: a espera acabou enquanto a mensagem estava aberta
            texto = "Você já pode pedir uma nova quest com `/quest_anime`. Nada foi cobrado."
        await interaction.edit_original_response(content=texto, view=None)

    async def on_timeout(self):
        if self.interaction:
            try:
                await self.interaction.edit_original_response(view=None)
            except discord.HTTPException:
                pass


# -------------------------------- COG ----------------------------------
class QuestCog(commands.Cog):
    """Quests de anime: recomendação aleatória pedida pelo usuário que rende flingers."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.util = AnimeUtils(bot)
        self.cards = CardsConclusao(bot)         # card de conclusão (cogs/utils/conclusao_utils.py)
        self._lock_verificacao = asyncio.Lock()  # uma conferência de quests por vez

    async def cog_load(self):
        await self.util.iniciar()
        self.verificar_quests.start()

    async def cog_unload(self):
        self.verificar_quests.cancel()
        await self.util.fechar()

    # ---- Verificação das quests ----
    # Roda logo depois de cada ciclo do MAL Tracker (evento "mal_ciclo_concluido", disparado no
    # fim do monitorar_loop), com os snapshots já atualizados e os cards já postados: a
    # recompensa chega junto com o aviso de atualização, e não até uma hora depois.
    @commands.Cog.listener("on_mal_ciclo_concluido")
    async def _apos_ciclo_mal(self):
        await self._rodar_verificacao()

    # Rede de segurança: se o MAL Tracker estiver descarregado ou o loop dele travar, as quests
    # ainda são conferidas de tempos em tempos (INTERVALO_FALLBACK_MIN).
    @tasks.loop(minutes=INTERVALO_FALLBACK_MIN)
    @erros.loop_resistente
    async def verificar_quests(self):
        await self._rodar_verificacao()

    @verificar_quests.before_loop
    async def _antes_da_verificacao(self):
        await self.bot.wait_until_ready()

    async def _rodar_verificacao(self):
        pagas = await self.conferir_quests()
        await self.anunciar_pagas(pagas)

    async def conferir_quests(self) -> list[dict]:
        """
        Confere e paga as quests concluídas (com DM), mas NÃO anuncia no canal: devolve as pagas
        para quem chamou decidir onde mostrar. O MAL Tracker usa isso para juntar a recompensa
        ao card de "Completou"; o que não for exibido lá vai para `anunciar_pagas`.
        """
        # lock: evita duas conferências ao mesmo tempo (tracker + evento + rede de segurança)
        async with self._lock_verificacao:
            return await self._conferir()

    async def selo_da_origem(self, origem: str | None) -> bytes | None:
        """Imagem do emoji (wheel/quest/raid) que identifica a origem, para os cards.
        O MAL Tracker chama isto ao montar o card de "Completou"."""
        return await self.cards.selo(origem)

    async def _conferir(self) -> list[dict]:
        """Paga as quests concluídas, avisa por DM e devolve as pagas (sem anunciar no canal)."""
        try:
            pagas, vencidas, abandonadas = await asyncio.to_thread(_verificar_quests)
        except Exception as e:
            erros.registrar(e, "Erro na verificação")
            return []
        for q in pagas:
            print(f"[AnimeQuest] {q['discord_id']} completou '{q['titulo']}' (+{q['recompensa']})")
            await self.util.dm(
                q["discord_id"],
                f"🎉 **Quest concluída!** Você completou **{q['titulo']}** "
                f"e ganhou **{q['recompensa']}** flingers."
            )
        for q in vencidas:
            print(f"[AnimeQuest] {q['discord_id']} perdeu o prazo de '{q['titulo']}'")
            await self.util.dm(
                q["discord_id"],
                f"⌛ O prazo da quest **{q['titulo']}** acabou. Você já pode aceitar outra "
                f"quando o limite de 12h entre pedidos permitir."
            )
        for q in abandonadas:
            print(f"[Abandono] {q['discord_id']} dropou '{q['titulo']}' ({q['origem']}): abandonada automaticamente")
            await self.util.dm(q["discord_id"], texto_abandono(q))
        # a lista traz também os eventos "abandonada" (campo `evento`): o MAL Tracker usa
        # para mostrar o emoji da origem no card de "Dropou"; anunciar_pagas ignora eles
        return pagas + abandonadas

    async def anunciar_pagas(self, pagas: list[dict]):
        """Anuncia no canal (card próprio) as quests pagas que não foram juntadas a outro card."""
        for q in pagas:
            if q.get("evento", "paga") != "paga":
                continue  # abandono não tem card de conclusão
            await self.cards.anunciar(q, self.util.avisar_canal)

    # ---- Sorteio com década ----
    async def _sortear(self, ids: list[int], formato: str, min_eps: int, max_eps: int,
                       genero: str | None = None, decada: str | None = None,
                       excluir: list[int] | None = None, mods=None, dropados: set[int] = frozenset()):
        """Traduz a chave da década (DECADAS) em datas e chama o sorteio do AniList."""
        inicio = fim = None
        if decada:
            _, inicio, fim = DECADAS[decada]
        return await self.util.sortear(
            ids, formato, min_eps, max_eps, genero, inicio, fim, excluir=excluir, mods=mods,
            dropados=dropados,
        )

    # ---- Duo ----
    async def convidar_duo(self, interaction: discord.Interaction, view: "QuestView", parceiro):
        """
        Chamado pelo modal do botão Duo (interaction = envio do modal). Valida o convidado e
        publica o convite no canal; se ele aceitar, a oferta vira quest dos dois.
        """
        oferta = await asyncio.to_thread(oferta_aberta, view.quest_id)
        if oferta is None:
            await interaction.response.send_message(
                "Essa quest não está mais disponível.", ephemeral=True
            )
            return

        usuario, erro = await validar_parceiro(
            interaction.user, parceiro, interaction.guild_id, oferta["mal_id"]
        )
        if erro:
            await interaction.response.send_message(erro, ephemeral=True)
            return

        async def ao_aceitar(_):
            info, erro = await asyncio.to_thread(
                aceitar_duo_quest, view.quest_id, oferta["mal_id"], parceiro.id, usuario
            )
            if erro:
                return erro
            await view.finalizar_duo(parceiro, info["expira"])
            return None

        await enviar_convite(
            interaction, parceiro, oferta["titulo"], oferta["recompensa"], oferta["prazo"],
            ao_aceitar,
        )

    # ---- Autocomplete ----
    async def _autocomplete_usuario(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Sugere primeiro as contas vinculadas ao próprio Discord; sem vínculo, as do servidor."""
        nomes = await asyncio.to_thread(_contas_do_discord, interaction.user.id, interaction.guild_id)
        if not nomes:
            nomes = await asyncio.to_thread(_buscar_usernames, current, interaction.guild_id)
        return [
            app_commands.Choice(name=n[:100], value=n)
            for n in nomes if current.lower() in n.lower()
        ][:25]

    async def _autocomplete_quest(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        ativas = await asyncio.to_thread(_quests_ativas, interaction.user.id, interaction.guild_id)
        return [
            app_commands.Choice(name=titulo[:100], value=str(qid))
            for qid, titulo, *_ in ativas
            if current.lower() in titulo.lower()
        ][:25]

    # ---- /quest_anime ----
    @app_commands.command(
        name="quest_anime",
        description="Receba uma quest de anime e ganhe flingers ao completá-lo (1 pedido a cada 12h)."
    )
    @app_commands.describe(
        formato="Formato do anime",
        duracao="Quantidade de episódios (só para TV)",
        genero=f"Filtrar por gênero (+{CUSTO_FILTRO_GENERO} flingers)",
        decada=f"Filtrar pela década de estreia (+{CUSTO_FILTRO_DECADA} flingers)",
        usuario="Conta do MAL/AniList (opcional: usa a que você vinculou no /mal_entrar)",
    )
    @app_commands.choices(
        formato=[
            app_commands.Choice(name="TV",       value="TV"),
            app_commands.Choice(name="Filme",    value="MOVIE"),
            app_commands.Choice(name="OVA",      value="OVA"),
            app_commands.Choice(name="ONA",      value="ONA"),
            app_commands.Choice(name="Especial", value="SPECIAL"),
        ],
        duracao=[
            app_commands.Choice(name="One cour (1–15 eps)",           value="one_cour"),
            app_commands.Choice(name="Two cour (16–30 eps)",          value="two_cour"),
            app_commands.Choice(name="Anime longo (31–50 eps)",       value="longo"),
            app_commands.Choice(name="Muito longo (mais de 50 eps)", value="muito_longo"),
        ],
        genero=[app_commands.Choice(name=rotulo, value=valor) for rotulo, valor in GENEROS.items()],
        decada=[app_commands.Choice(name=rotulo, value=chave) for chave, (rotulo, _, _) in DECADAS.items()],
    )
    @app_commands.autocomplete(usuario=_autocomplete_usuario)
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, 10.0, key=lambda i: i.user.id)
    async def quest_anime(
        self,
        interaction: discord.Interaction,
        formato: app_commands.Choice[str],
        duracao: app_commands.Choice[str] | None = None,
        genero: app_commands.Choice[str] | None = None,
        decada: app_commands.Choice[str] | None = None,
        usuario: str | None = None,
    ):
        discord_id = interaction.user.id
        guild_id = interaction.guild_id

        # a duração só é usada em TV; OVA, filme, ONA e especial não filtram episódios
        if formato.value == "TV" and duracao is None:
            await interaction.response.send_message(
                "📺 Para animes de TV, escolha também a **duração**.", ephemeral=True
            )
            return

        # checagens rápidas, antes do defer, para responder só pra pessoa
        ativas = await asyncio.to_thread(_quests_ativas, discord_id, guild_id)
        limite = await asyncio.to_thread(_max_quests, discord_id, guild_id)
        if len(ativas) >= limite:
            lista = "\n".join(f"• **{a[1]}**{_fmt_venc(a[4])}" for a in ativas)
            await interaction.response.send_message(
                f"📜 Você já tem {len(ativas)} quests ativas (o limite é {limite}):\n"
                f"{lista}\n"
                "Termine uma ou use `/anime_abandonar` para liberar uma vaga "
                "(o limite de 12h entre pedidos continua valendo).",
                ephemeral=True
            )
            return

        restante = await asyncio.to_thread(_segundos_ate_liberar, discord_id, guild_id)
        if restante > 0:
            liberar = int(time.time()) + restante
            view_cd = ComprarCooldownView(discord_id, guild_id)
            await interaction.response.send_message(
                f"⏳ Você já pediu uma quest recentemente. Próxima disponível <t:{liberar}:R>.\n"
                f"Quer pedir agora? Pular a espera custa **{CUSTO_COMPRAR_COOLDOWN}** flingers.",
                ephemeral=True,
                view=view_cd,
            )
            view_cd.interaction = interaction
            return

        if not await asyncio.to_thread(_usuario_registrado, discord_id, guild_id):
            await interaction.response.send_message(
                "⚠️ Você precisa estar registrado neste servidor. Use `/registrar`.",
                ephemeral=True
            )
            return

        # conta do MAL/AniList: a vinculada ao Discord, ou a informada (se for sua ou sem dono)
        usuario, erro = await asyncio.to_thread(_resolver_conta, discord_id, guild_id, usuario)
        if erro:
            await interaction.response.send_message(erro, ephemeral=True)
            return

        if not await asyncio.to_thread(_mal_registrado_no_servidor, usuario, guild_id):
            await interaction.response.send_message(
                f"❌ **{usuario}** não está registrado neste servidor. Use o `/mal_entrar`.",
                ephemeral=True
            )
            return

        # filtros pagos: confere o saldo antes de gastar chamadas no AniList
        custo = (CUSTO_FILTRO_GENERO if genero else 0) + (CUSTO_FILTRO_DECADA if decada else 0)
        if custo:
            saldo = await asyncio.to_thread(_saldo, discord_id, guild_id)
            if saldo < custo:
                await interaction.response.send_message(
                    f"💸 Os filtros escolhidos custam **{custo}** flingers e você tem **{saldo}**.",
                    ephemeral=True
                )
                return

        await interaction.response.defer()

        ids, total_lista, ultima = await asyncio.to_thread(_ids_vistos, usuario)
        dropados = await asyncio.to_thread(_ids_dropados, usuario, "anime")
        if total_lista == 0:
            await interaction.followup.send(
                f"❌ Não encontrei a lista de **{usuario}** no banco. "
                "Ele está registrado no `/mal_entrar`?"
            )
            return

        # modificadores vigentes (gênero da semana + década sazonal do servidor)
        mods = await asyncio.to_thread(obter_modificadores, guild_id)

        # animes que o usuário já tem em quest aceita (qualquer origem): não podem ser sorteados
        ativos = await asyncio.to_thread(_mal_ids_ativos, discord_id, guild_id)

        try:
            if formato.value == "TV":
                min_eps, max_eps = DURACOES[duracao.value]
            else:
                min_eps, max_eps = 0, 100000  # sem filtro de episódios
            anime = await self._sortear(
                ids, formato.value, min_eps, max_eps,
                genero.value if genero else None,
                decada.value if decada else None,
                excluir=ativos,
                mods=mods,
                dropados=dropados,
            )
        except Exception as e:
            erros.registrar(e, "Erro AniList")
            await interaction.followup.send(
                "⚠️ Não consegui falar com o AniList agora. Tente de novo em instantes."
            )
            return

        filtros = []
        if genero:
            filtros.append(f"Gênero: {genero.name}")
        if decada:
            filtros.append(f"Década: {decada.name}")

        if anime is None:
            nomes = [n for n in (genero and genero.name, decada and decada.name) if n]
            com_filtros = f" com {' e '.join(nomes)}" if nomes else ""
            cobranca = " Seus flingers não foram cobrados." if custo else ""
            await interaction.followup.send(
                f"😕 Não achei nenhum anime **{formato.name}**"
                f"{f' ({duracao.name})' if formato.value == 'TV' else ''}{com_filtros} "
                f"que **{usuario}** ainda não tenha visto. Seu limite diário não foi gasto.{cobranca}"
            )
            return

        recusas = await asyncio.to_thread(_recusas_seguidas, guild_id)
        minutos, recompensa, prazo, mult_nota = _calcular_oferta(anime, recusas)

        quest_id = await asyncio.to_thread(
            _criar_quest, discord_id, guild_id, usuario, anime, minutos, recompensa, prazo, custo
        )
        if quest_id is None:
            # o saldo caiu entre a checagem e a criação (ex.: gastou em outro lugar)
            await interaction.followup.send(
                f"💸 Seu saldo não cobre mais os filtros (**{custo}** flingers). Nada foi cobrado."
            )
            return

        try:
            dados = _dados_card(anime, minutos, recompensa, prazo, mult_nota, recusas,
                                filtros, custo, mods=mods)
            # capa pronta para o Thumbnail (quadrado transparente com a capa na proporção original)
            dados["capa_png"] = await self.util.capa_quadrada(dados["capa"])
            ctx = {
                "usuario": usuario,
                "formato": formato.value,
                "min_eps": min_eps,
                "max_eps": max_eps,
                "genero": genero.value if genero else None,
                "decada": decada.value if decada else None,
                "ids": ids,
                "dropados": dropados,
                "ultima": ultima,
                "filtros": filtros,
                "custo_filtros": custo,
                "mods": mods,
                # já em quest ativa + o anime desta oferta: o reroll não repete nenhum deles
                "oferecidos": ativos + [anime["idMal"]],
            }
            view = QuestView(self, quest_id, discord_id, guild_id, dados, ctx)
            view.message = await interaction.followup.send(
                view=view, wait=True, **_anexos(BANNER_QUEST, dados)
            )
        except Exception as e:
            # o card não chegou: apaga a oferta para não gastar os filtros nem as 12h à toa
            erros.registrar(e, "Erro ao mostrar a quest, desfazendo a oferta")
            desfez = await gravar_com_retentativa(
                f"Devolução dos filtros da quest ({custo} flingers para {discord_id})",
                _desfazer_quest, quest_id, discord_id, guild_id, custo
            )
            await interaction.followup.send(
                "⚠️ Não consegui mostrar a quest. "
                + ("Nada foi cobrado e você já pode pedir de novo." if desfez
                   else "Também não consegui desfazer o pedido. Avise um admin.")
            )

    # ---- /anime_abandonar ----
    @app_commands.command(
        name="anime_abandonar",
        description="Abandona uma das suas quests de anime ativas (o limite de 12h entre pedidos continua)."
    )
    @app_commands.describe(quest="Qual quest abandonar (obrigatório se você tiver mais de uma)")
    @app_commands.autocomplete(quest=_autocomplete_quest)
    @app_commands.guild_only()
    async def anime_abandonar(self, interaction: discord.Interaction, quest: str | None = None):
        discord_id = interaction.user.id
        guild_id = interaction.guild_id

        ativas = await asyncio.to_thread(_quests_ativas, discord_id, guild_id)
        if not ativas:
            await interaction.response.send_message(
                "Você não tem nenhuma quest ativa.", ephemeral=True
            )
            return

        if quest is None:
            if len(ativas) > 1:
                lista = "\n".join(f"• **{a[1]}**" for a in ativas)
                await interaction.response.send_message(
                    f"Você tem {len(ativas)} quests ativas:\n{lista}\n"
                    "Escolha qual abandonar no campo `quest` do comando.",
                    ephemeral=True
                )
                return
            quest_id = ativas[0][0]
        else:
            try:
                quest_id = int(quest)
            except ValueError:
                await interaction.response.send_message(
                    "Escolha uma das suas quests na lista do campo `quest`.", ephemeral=True
                )
                return

        titulo = await asyncio.to_thread(_abandonar_quest, discord_id, guild_id, quest_id)
        if not titulo:
            await interaction.response.send_message(
                "Não encontrei essa quest entre as suas ativas.", ephemeral=True
            )
            return

        restante = await asyncio.to_thread(_segundos_ate_liberar, discord_id, guild_id)
        if restante > 0:
            extra = f"Você poderá pedir outra <t:{int(time.time()) + restante}:R>."
        else:
            extra = "Você já pode pedir outra com `/quest_anime`."
        await interaction.response.send_message(
            f"🏳️ Quest **{titulo}** abandonada. {extra}", ephemeral=True
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(QuestCog(bot))