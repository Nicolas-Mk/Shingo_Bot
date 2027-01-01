import io
import math
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import discord
from discord.ext import commands
from discord import app_commands

from cogs.utils.perfil_utils import BotaoEnviarBackground
from utils.erros import erros


DB = "usuarios.db"
COR = 0x2E51A2
POR_PAGINA = 25  # limite de opções de um Select do Discord
DESCRICAO_MAX = 1000  # cabe no campo do embed (1024)
MSG_ICONE_INVALIDO = "❌ Ícone inválido. Use um emoji (🎯) ou um emote do Discord (`<:nome:id>`)."
POR_PAGINA_FOLHA = 10  # categorias só com itens (mostram descrição): menos por página para caber no embed

# ── Itens de sistema (criados sozinhos em todos os servidores) ──
# Compra única por usuário, com efeito automático: a compra grava uma linha em `tabela` e o
# item NÃO vai para o inventário (não há o que "usar").
ESPECIAL_SLOT = "slot_quest"
ESPECIAL_BACKGROUND = "background_perfil"


@dataclass(frozen=True)
class ItemSistema:
    nome: str
    descricao: str
    preco: int
    icone: str
    tabela: str    # (discord_id, guild_id, comprado_em): quem já comprou
    efeito: str    # mostrado depois da compra
    resumo: str    # mostrado no inventário


ITENS_SISTEMA = {
    # Vale para anime E mangá: os limites de quest leem a tabela (_max_quests / _max_quests_manga)
    ESPECIAL_SLOT: ItemSistema(
        nome="Slot extra de quest",
        descricao=(
            "Libera +1 slot de quest ativa, tanto para anime quanto para mangá "
            "(quests pessoais e pedidos da guilda). Compra única por usuário; "
            "o efeito é automático, não precisa usar."
        ),
        preco=10000,
        icone="🎟️",
        tabela="quest_slots_extras",
        efeito="+1 slot de quest ativo agora, para anime e mangá. Não precisa usar o item.",
        resumo="+1 slot de quest ativo, para anime e mangá.",
    ),
    # A imagem é guardada na mesma linha (cogs/utils/perfil_utils.py)
    ESPECIAL_BACKGROUND: ItemSistema(
        nome="Background de perfil",
        descricao=(
            "Libera uma imagem de fundo personalizada no seu `/perfil`. Compra única por usuário: "
            "depois de comprar, envie a imagem e troque quando quiser com `/editarperfil`."
        ),
        preco=1000,
        icone="🖼️",
        tabela="perfil_backgrounds",
        efeito="Background liberado! Envie sua imagem no botão abaixo ou, quando quiser, com `/editarperfil`.",
        resumo="Imagem de fundo no `/perfil`. Troque com `/editarperfil`.",
    ),
}

# Quantidade já vendida de um item. Só conta compras (quantidade > 0);
# os registros de "usar item" (quantidade = -1) NÃO devolvem estoque.
_SQL_VENDIDOS = (
    "COALESCE((SELECT SUM(c.quantidade) FROM loja_compras c "
    "WHERE c.item_id = i.id AND c.quantidade > 0), 0)"
)


# ──────────────────────────────────────────────
#  Helpers de banco
# ──────────────────────────────────────────────

@contextmanager
def _db():
    """Abre conexão, faz commit no sucesso, rollback no erro e sempre fecha."""
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _garantir_itens_sistema(conn, guild_id: int) -> int:
    """
    Cria no servidor os itens de sistema que nunca existiram nele. Se um admin removeu
    (ativo = 0), a linha continua lá e o item NÃO é recriado. Retorna quantos criou.
    """
    criados = 0
    for especial, item in ITENS_SISTEMA.items():
        existe = conn.execute(
            "SELECT 1 FROM loja_itens WHERE guild_id = ? AND especial = ?", (guild_id, especial)
        ).fetchone()
        if not existe:
            criados += conn.execute(
                "INSERT OR IGNORE INTO loja_itens "
                "(guild_id, categoria_id, nome, descricao, preco, estoque, icone, ativo, especial) "
                "VALUES (?, NULL, ?, ?, ?, -1, ?, 1, ?)",
                (guild_id, item.nome, item.descricao, item.preco, item.icone, especial),
            ).rowcount
    return criados


def _ja_comprou(conn, sistema: ItemSistema, user_id: int, guild_id: int) -> bool:
    return conn.execute(
        f"SELECT 1 FROM {sistema.tabela} WHERE discord_id = ? AND guild_id = ?", (user_id, guild_id)
    ).fetchone() is not None


def _mapa_categorias(conn, guild_id: int) -> dict[int, dict]:
    """Todas as categorias ativas do servidor: {id: {...}}."""
    rows = conn.execute(
        "SELECT id, parent_id, nome, descricao, icone FROM loja_categorias WHERE guild_id = ? AND ativo = 1",
        (guild_id,),
    ).fetchall()
    return {r["id"]: dict(r) for r in rows}


def _caminho(mapa: dict, cat_id: Optional[int], sep: str = " › ") -> str:
    """Ex.: 'Mandar animes para membros › Mandar anime pro jaré'. Vazio = raiz."""
    partes, visitados = [], set()
    while cat_id is not None and cat_id in mapa and cat_id not in visitados:
        visitados.add(cat_id)
        partes.append(mapa[cat_id]["nome"])
        cat_id = mapa[cat_id]["parent_id"]
    return sep.join(reversed(partes))


def _descendentes(conn, cat_id: int) -> list[int]:
    """IDs da categoria e de todas as suas subcategorias (recursivo)."""
    rows = conn.execute("""
        WITH RECURSIVE sub(id) AS (
            SELECT id FROM loja_categorias WHERE id = ? AND ativo = 1
            UNION ALL
            SELECT c.id FROM loja_categorias c JOIN sub s ON c.parent_id = s.id WHERE c.ativo = 1
        )
        SELECT id FROM sub
    """, (cat_id,)).fetchall()
    return [r["id"] for r in rows]


def _categoria_valida(conn, guild_id: int, cat_id: Optional[int]) -> bool:
    """None/0 = raiz (sempre válida)."""
    if not cat_id:
        return True
    row = conn.execute(
        "SELECT 1 FROM loja_categorias WHERE id = ? AND guild_id = ? AND ativo = 1",
        (cat_id, guild_id),
    ).fetchone()
    return row is not None


def _nome_exibido(icone: Optional[str], nome: str) -> str:
    return f"{icone} {nome}" if icone else nome


def _estoque_txt(estoque: int, vendidos: int, ilimitado: str = "Ilimitado") -> str:
    if estoque == -1:
        return ilimitado
    restantes = max(estoque - vendidos, 0)
    return f"{restantes} restantes" if restantes > 0 else "Esgotado"


def _parece_emoji(icone: str) -> bool:
    """
    True se for um emote do Discord (<:nome:id>) ou um emoji Unicode. Não garante que o Discord
    aceite (o emote pode ter sido apagado): para isso existe o plano B do _exibir.
    """
    if re.fullmatch(r"<a?:\w+:\d+>", icone):
        return True
    if not icone or len(icone) > 12:
        return False
    simbolo = False
    for ch in icone:
        cat = unicodedata.category(ch)
        if cat == "So" or ch in "\ufe0f\u20e3" or (cat == "Cn" and ord(ch) >= 0x1F000):
            simbolo = True   # Cn: emoji mais novo que a tabela Unicode deste Python
        elif cat[0] in "LZC" and cat != "Cf":
            return False
    return simbolo


def _emoji_select(icone: Optional[str]):
    """Converte o ícone salvo em algo aceito pelo Select (ou None se não der)."""
    icone = (icone or "").strip()
    if not _parece_emoji(icone):
        return None
    return discord.PartialEmoji.from_str(icone) if icone.startswith("<") else icone


def _cortar(texto: Optional[str], limite: int) -> str:
    """Texto que cabe em um campo de embed (o Discord recusa vazio e acima do limite)."""
    texto = (texto or "").strip()
    if len(texto) > limite:
        texto = texto[:limite - 1] + "…"
    return texto or "—"


def _quantidade_no_inventario(user_id: int, guild_id: int, item_id: int) -> int:
    """Quantidade disponível no inventário (compras - usos)."""
    with _db() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(quantidade), 0) AS total FROM loja_compras WHERE user_id = ? AND guild_id = ? AND item_id = ?",
            (user_id, guild_id, item_id),
        ).fetchone()
    return row["total"]


def _comprar_db(guild_id: int, user_id: int, item_id: int):
    """Executa a compra de 1 unidade. Retorna (item_dict, None) ou (None, mensagem_de_erro)."""
    with _db() as conn:
        conn.execute("BEGIN IMMEDIATE")  # trava escrita: evita vender além do estoque

        item = conn.execute(
            "SELECT * FROM loja_itens WHERE id = ? AND guild_id = ? AND ativo = 1",
            (item_id, guild_id),
        ).fetchone()
        if not item:
            return None, "❌ Item não encontrado."

        sistema = ITENS_SISTEMA.get(item["especial"])
        if sistema and _ja_comprou(conn, sistema, user_id, guild_id):
            return None, f"❌ Você já possui o **{item['nome']}**. A compra é única por usuário."

        custo = item["preco"]
        row = conn.execute(
            "SELECT flingers FROM usuarios WHERE id = ? AND guild_id = ?", (user_id, guild_id)
        ).fetchone()
        saldo = (row["flingers"] or 0) if row else 0
        if saldo < custo:
            return None, f"❌ Flingers insuficientes. Você precisa de **{custo}** e tem **{saldo}**."

        if item["estoque"] != -1:
            vendidos = conn.execute(
                "SELECT COALESCE(SUM(quantidade), 0) AS v FROM loja_compras WHERE item_id = ? AND quantidade > 0",
                (item_id,),
            ).fetchone()["v"]
            if item["estoque"] - vendidos <= 0:
                return None, "❌ Este item está esgotado."

        agora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "UPDATE usuarios SET flingers = flingers - ? WHERE id = ? AND guild_id = ?",
            (custo, user_id, guild_id),
        )
        if sistema:
            # efeito automático: não vai para o inventário, só registra a compra
            conn.execute(
                f"INSERT INTO {sistema.tabela} (discord_id, guild_id, comprado_em) VALUES (?, ?, ?)",
                (user_id, guild_id, agora),
            )
        else:
            conn.execute(
                "INSERT INTO loja_compras (guild_id, user_id, item_id, quantidade, comprado_em) VALUES (?, ?, ?, 1, ?)",
                (guild_id, user_id, item_id, agora),
            )
        return dict(item), None


def _resposta_compra(item: dict) -> dict:
    """Argumentos da mensagem de confirmação."""
    embed = discord.Embed(title="✅ Compra realizada!", color=discord.Color.green())
    embed.add_field(name="Item", value=item["nome"], inline=True)
    embed.add_field(name="Total pago", value=f"{item['preco']} 💵", inline=True)
    resposta = {"embed": embed, "ephemeral": True}
    sistema = ITENS_SISTEMA.get(item.get("especial"))
    if sistema:
        embed.add_field(name="Efeito", value=sistema.efeito, inline=False)
    if item.get("especial") == ESPECIAL_BACKGROUND:
        resposta["view"] = discord.ui.View(timeout=600).add_item(BotaoEnviarBackground())
    return resposta


def _remover_categoria(conn, cat_id: int) -> tuple[int, int]:
    """Soft delete da categoria, subcategorias e itens dentro delas."""
    ids = _descendentes(conn, cat_id)
    if not ids:
        return 0, 0
    ph = ",".join("?" * len(ids))
    conn.execute(f"UPDATE loja_categorias SET ativo = 0 WHERE id IN ({ph})", ids)
    cur = conn.execute(f"UPDATE loja_itens SET ativo = 0 WHERE categoria_id IN ({ph}) AND ativo = 1", ids)
    return len(ids), cur.rowcount


# ──────────────────────────────────────────────
#  Autocompletes (os valores são IDs)
# ──────────────────────────────────────────────

async def _ac_categoria(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
    with _db() as conn:
        mapa = _mapa_categorias(conn, interaction.guild_id)
    opcoes = sorted((_caminho(mapa, cid), cid) for cid in mapa)
    return [
        app_commands.Choice(name=caminho[:100], value=cid)
        for caminho, cid in opcoes
        if current.lower() in caminho.lower()
    ][:25]


async def _ac_categoria_ou_raiz(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
    escolhas = []
    if current.lower() in "raiz da loja":
        escolhas.append(app_commands.Choice(name="🏠 Raiz da loja", value=0))
    escolhas += await _ac_categoria(interaction, current)
    return escolhas[:25]


def _lista_itens_ac(guild_id: int, current: str, incluir_esgotados: bool) -> list[app_commands.Choice[int]]:
    with _db() as conn:
        mapa = _mapa_categorias(conn, guild_id)
        rows = conn.execute(f"""
            SELECT i.id, i.nome, i.preco, i.estoque, i.categoria_id, {_SQL_VENDIDOS} AS vendidos
            FROM loja_itens i
            WHERE i.guild_id = ? AND i.ativo = 1
            ORDER BY i.nome
        """, (guild_id,)).fetchall()

    escolhas = []
    for r in rows:
        esgotado = r["estoque"] != -1 and r["estoque"] - r["vendidos"] <= 0
        if esgotado and not incluir_esgotados:
            continue
        caminho = _caminho(mapa, r["categoria_id"])
        rotulo = f"{r['nome']} — {r['preco']} 💵"
        if r["estoque"] != -1:
            rotulo += f" ({_estoque_txt(r['estoque'], r['vendidos'])})"
        if caminho:
            rotulo += f" · {caminho}"
        if current.lower() in f"{r['nome']} {caminho}".lower():
            escolhas.append(app_commands.Choice(name=rotulo[:100], value=r["id"]))
    return escolhas[:25]


async def _ac_item(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
    return _lista_itens_ac(interaction.guild_id, current, incluir_esgotados=False)


async def _ac_item_admin(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
    """Inclui itens esgotados — para uso de admins."""
    return _lista_itens_ac(interaction.guild_id, current, incluir_esgotados=True)


async def _ac_inventario(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
    with _db() as conn:
        rows = conn.execute("""
            SELECT i.id, i.nome, SUM(c.quantidade) AS qtd
            FROM loja_compras c
            JOIN loja_itens i ON i.id = c.item_id
            WHERE c.user_id = ? AND c.guild_id = ?
            GROUP BY c.item_id
            HAVING SUM(c.quantidade) > 0
            ORDER BY i.nome
        """, (interaction.user.id, interaction.guild_id)).fetchall()
    return [
        app_commands.Choice(name=f"{r['nome']} (x{r['qtd']})"[:100], value=r["id"])
        for r in rows
        if current.lower() in r["nome"].lower()
    ][:25]


# ──────────────────────────────────────────────
#  Views (navegação pela árvore)
# ──────────────────────────────────────────────

async def _exibir(interaction: discord.Interaction, categoria_id: Optional[int] = None,
                  pagina: int = 0, *, nova_mensagem: bool = False):
    """
    Mostra uma página da loja. O Discord recusa a mensagem INTEIRA se um único emoji do menu
    for inválido (ex.: emote apagado); nesse caso mostra a mesma página com os ícones padrão.
    """
    async def enviar(view: "LojaView"):
        if nova_mensagem:
            await interaction.response.send_message(embeds=view.embeds, view=view, ephemeral=True)
        else:
            await interaction.response.edit_message(embeds=view.embeds, view=view)

    try:
        await enviar(LojaView(interaction.guild_id, categoria_id, pagina))
    except discord.HTTPException as e:
        if e.code != 50035:   # 50035 = conteúdo recusado; o resto não tem a ver com ícone
            raise
        erros.registrar(e, "Loja recusada pelo Discord (ícone inválido?), mostrando com ícones padrão",
                        categoria=categoria_id, pagina=pagina)
        await enviar(LojaView(interaction.guild_id, categoria_id, pagina, icones_padrao=True))


class LojaView(discord.ui.View):
    """Mostra o conteúdo de uma categoria (subcategorias + itens)."""

    def __init__(self, guild_id: int, categoria_id: Optional[int] = None, pagina: int = 0,
                 *, icones_padrao: bool = False):
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.categoria_id = categoria_id
        self.pagina = pagina
        self.icones_padrao = icones_padrao
        self.parent_id: Optional[int] = None
        self.embeds: list[discord.Embed] = []
        self.select: Optional[discord.ui.Select] = None
        self._montar()

    def _montar(self):
        self.clear_items()

        with _db() as conn:
            mapa = _mapa_categorias(conn, self.guild_id)
            if self.categoria_id not in mapa:  # raiz, ou categoria removida enquanto navegava
                self.categoria_id = None
            atual = mapa.get(self.categoria_id)
            self.parent_id = atual["parent_id"] if atual else None
            caminho = _caminho(mapa, self.categoria_id)

            subcats = sorted(
                (c for c in mapa.values() if c["parent_id"] == self.categoria_id),
                key=lambda c: c["nome"].lower(),
            )
            itens = conn.execute(f"""
                SELECT i.id, i.nome, i.descricao, i.preco, i.estoque, i.icone, {_SQL_VENDIDOS} AS vendidos
                FROM loja_itens i
                WHERE i.guild_id = ? AND i.categoria_id IS ? AND i.ativo = 1
                ORDER BY i.preco, i.nome
            """, (self.guild_id, self.categoria_id)).fetchall()

        # Categoria sem subcategorias, só com itens: mostra cada item com descrição e ícone grande
        folha = not subcats and bool(itens)
        por_pagina = POR_PAGINA_FOLHA if folha else POR_PAGINA

        entradas = [("c", c) for c in subcats] + [("i", dict(i)) for i in itens]
        total_pag = max(1, math.ceil(len(entradas) / por_pagina))
        self.pagina = min(max(self.pagina, 0), total_pag - 1)
        fatia = entradas[self.pagina * por_pagina:(self.pagina + 1) * por_pagina]

        # ── Embed ──
        titulo = f"🛒 {caminho}" if caminho else "🛒 Loja"
        descricao = (_cortar(atual["descricao"], DESCRICAO_MAX) + "\n\n") if atual and atual["descricao"] else ""
        linhas = []
        for tipo, obj in fatia:
            if tipo == "c":
                linhas.append(f"{obj['icone'] or '📁'} **{obj['nome']}**")
                continue
            estoque = _estoque_txt(obj["estoque"], obj["vendidos"], ilimitado="∞")
            linha = f"{obj['icone'] or '🛍️'} **{obj['nome']}** — {obj['preco']} 💵 · `{estoque}`"
            if folha:  # sem subcategorias: mostra a descrição logo abaixo do nome
                desc = obj["descricao"]
                if len(desc) > 200:
                    desc = desc[:197] + "…"
                linha += f"\n{desc}\n"
            linhas.append(linha)
        descricao += "\n".join(linhas) if linhas else "_Nada por aqui ainda._"

        embed = discord.Embed(title=titulo[:256], description=descricao[:4096], color=COR)
        rodape = "Escolha uma opção abaixo."
        if total_pag > 1:
            rodape += f" · Página {self.pagina + 1}/{total_pag}"
        embed.set_footer(text=rodape)
        self.embeds = [embed]

        # ── Select ──
        if fatia:
            opcoes = []
            for tipo, obj in fatia:
                if tipo == "c":
                    opcoes.append(discord.SelectOption(
                        label=obj["nome"][:100],
                        value=f"c:{obj['id']}",
                        description=(obj["descricao"] or "Categoria")[:100],
                        emoji=(not self.icones_padrao and _emoji_select(obj["icone"])) or "📁",
                    ))
                else:
                    estoque = _estoque_txt(obj["estoque"], obj["vendidos"], ilimitado="∞")
                    opcoes.append(discord.SelectOption(
                        label=obj["nome"][:100],
                        value=f"i:{obj['id']}",
                        description=f"{obj['preco']} 💵 · {estoque}"[:100],
                        emoji=(not self.icones_padrao and _emoji_select(obj["icone"])) or "🛍️",
                    ))
            self.select = discord.ui.Select(placeholder="Selecione uma categoria ou item...", options=opcoes, row=0)
            self.select.callback = self._escolheu
            self.add_item(self.select)

        # ── Botões ──
        na_raiz = self.categoria_id is None
        voltar = discord.ui.Button(label="Voltar", emoji="⬆️", style=discord.ButtonStyle.secondary, disabled=na_raiz, row=1)
        voltar.callback = self._voltar
        self.add_item(voltar)

        inicio = discord.ui.Button(label="Início", emoji="🏠", style=discord.ButtonStyle.secondary, disabled=na_raiz, row=1)
        inicio.callback = self._inicio
        self.add_item(inicio)

        if total_pag > 1:
            ant = discord.ui.Button(emoji="◀️", style=discord.ButtonStyle.primary, disabled=self.pagina == 0, row=1)
            ant.callback = self._anterior
            self.add_item(ant)
            prox = discord.ui.Button(emoji="▶️", style=discord.ButtonStyle.primary, disabled=self.pagina >= total_pag - 1, row=1)
            prox.callback = self._proxima
            self.add_item(prox)

    async def _escolheu(self, interaction: discord.Interaction):
        tipo, _, valor = self.select.values[0].partition(":")
        if tipo == "c":
            await _exibir(interaction, int(valor))
            return
        nova = ItemView(self.guild_id, int(valor), self.categoria_id, self.pagina, interaction.user.id)
        if not nova.valido:
            await _exibir(interaction, self.categoria_id, self.pagina)
            await interaction.followup.send("❌ Esse item não está mais disponível.", ephemeral=True)
            return
        await interaction.response.edit_message(embeds=nova.embeds, view=nova)

    async def _voltar(self, interaction: discord.Interaction):
        await _exibir(interaction, self.parent_id)

    async def _inicio(self, interaction: discord.Interaction):
        await _exibir(interaction)

    async def _anterior(self, interaction: discord.Interaction):
        await _exibir(interaction, self.categoria_id, self.pagina - 1)

    async def _proxima(self, interaction: discord.Interaction):
        await _exibir(interaction, self.categoria_id, self.pagina + 1)


class ItemView(discord.ui.View):
    """Detalhes de um item, com botão de compra."""

    def __init__(self, guild_id: int, item_id: int, voltar_cat: Optional[int], voltar_pag: int,
                 user_id: Optional[int] = None):
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.item_id = item_id
        self.voltar_cat = voltar_cat
        self.voltar_pag = voltar_pag
        self.user_id = user_id
        self.valido = False
        self.embed = discord.Embed()
        self.embeds: list[discord.Embed] = []
        self._montar()

    def _montar(self):
        self.clear_items()

        with _db() as conn:
            item = conn.execute(f"""
                SELECT i.*, {_SQL_VENDIDOS} AS vendidos
                FROM loja_itens i
                WHERE i.id = ? AND i.guild_id = ? AND i.ativo = 1
            """, (self.item_id, self.guild_id)).fetchone()
            mapa = _mapa_categorias(conn, self.guild_id)
            # item de compra única que o usuário já tem: botão de comprar fica desativado
            sistema = ITENS_SISTEMA.get(item["especial"]) if item else None
            ja_tem = bool(sistema and self.user_id is not None
                          and _ja_comprou(conn, sistema, self.user_id, self.guild_id))

        if not item or (item["categoria_id"] is not None and item["categoria_id"] not in mapa):
            self.valido = False
            return
        self.valido = True

        esgotado = item["estoque"] != -1 and item["estoque"] - item["vendidos"] <= 0
        caminho = _caminho(mapa, item["categoria_id"]) or "Raiz da loja"

        self.embed = discord.Embed(
            title=_nome_exibido(item["icone"], item["nome"])[:256],
            description=_cortar(item["descricao"], 4000),
            color=COR,
        )
        self.embed.add_field(name="Preço", value=f"{item['preco']} 💵", inline=True)
        self.embed.add_field(name="Estoque", value=_estoque_txt(item["estoque"], item["vendidos"]), inline=True)
        self.embed.add_field(name="Categoria", value=_cortar(caminho, 1024), inline=False)
        if ja_tem:
            self.embed.add_field(name="Status", value="✅ Você já possui este item.", inline=False)
        self.embeds = [self.embed]

        comprar = discord.ui.Button(
            label="Já adquirido" if ja_tem else "Comprar",
            emoji="✅" if ja_tem else "🛒",
            style=discord.ButtonStyle.secondary if ja_tem else discord.ButtonStyle.success,
            disabled=esgotado or ja_tem,
        )
        comprar.callback = self._comprar
        self.add_item(comprar)
        if ja_tem and item["especial"] == ESPECIAL_BACKGROUND:
            self.add_item(BotaoEnviarBackground())

        voltar = discord.ui.Button(label="Voltar", emoji="⬅️", style=discord.ButtonStyle.secondary)
        voltar.callback = self._voltar
        self.add_item(voltar)

    async def _comprar(self, interaction: discord.Interaction):
        item, erro = _comprar_db(self.guild_id, interaction.user.id, self.item_id)
        if erro:
            await interaction.response.send_message(erro, ephemeral=True)
            return

        self.user_id = interaction.user.id
        self._montar()  # atualiza o estoque exibido (e o botão, se o item for de compra única)
        if self.valido:
            await interaction.response.edit_message(embeds=self.embeds, view=self)
            await interaction.followup.send(**_resposta_compra(item))
        else:
            await interaction.response.send_message(**_resposta_compra(item))
        print(f"[Loja] {interaction.user} comprou '{item['nome']}' na guild {self.guild_id}.")

    async def _voltar(self, interaction: discord.Interaction):
        await _exibir(interaction, self.voltar_cat, self.voltar_pag)


class ConfirmarView(discord.ui.View):
    def __init__(self, ao_confirmar):
        super().__init__(timeout=60)
        self.ao_confirmar = ao_confirmar  # async def (interaction)

    @discord.ui.button(label="Confirmar", emoji="🗑️", style=discord.ButtonStyle.danger)
    async def confirmar(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await self.ao_confirmar(interaction)

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary)
    async def cancelar(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Cancelado.", view=None)


# ──────────────────────────────────────────────
#  Cog
# ──────────────────────────────────────────────

class LojaCog(commands.Cog):
    """Loja por servidor em árvore: categorias, subcategorias infinitas e itens."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # ──────────────────────────────────────────
    #  Itens de sistema: criados em todos os servidores
    # ──────────────────────────────────────────

    def _garantir_itens_em(self, guild_ids: list[int]):
        with _db() as conn:
            criados = sum(_garantir_itens_sistema(conn, gid) for gid in guild_ids)
        if criados:
            print(f"[Loja] {criados} item(ns) de sistema criado(s).")

    @commands.Cog.listener()
    async def on_ready(self):
        # on_ready pode disparar mais de uma vez; a função é idempotente.
        self._garantir_itens_em([g.id for g in self.bot.guilds])

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild):
        self._garantir_itens_em([guild.id])

    # ──────────────────────────────────────────
    #  Comandos — admin: categorias
    # ──────────────────────────────────────────

    @app_commands.command(name="categoria_criar", description="[Admin] Cria uma categoria (ou subcategoria) na loja.")
    @app_commands.describe(
        nome="Nome da categoria",
        pai="Onde ela ficará (vazio = raiz da loja)",
        descricao="Descrição da categoria (opcional)",
        icone="Emote do Discord ou emoji (opcional)",
    )
    @app_commands.autocomplete(pai=_ac_categoria_ou_raiz)
    @app_commands.checks.has_permissions(administrator=True)
    async def categoria_criar(
        self,
        interaction: discord.Interaction,
        nome: str,
        pai: Optional[int] = None,
        descricao: Optional[app_commands.Range[str, 1, DESCRICAO_MAX]] = None,
        icone: Optional[str] = None,
    ):
        nome = nome.strip()
        if not nome or len(nome) > 80:
            await interaction.response.send_message("❌ O nome deve ter entre 1 e 80 caracteres.", ephemeral=True)
            return
        icone = (icone or "").strip() or None
        if icone and not _parece_emoji(icone):
            await interaction.response.send_message(MSG_ICONE_INVALIDO, ephemeral=True)
            return

        gid = interaction.guild_id
        erro = None
        novo_id = caminho = None
        try:
            with _db() as conn:
                if not _categoria_valida(conn, gid, pai):
                    erro = "❌ Categoria pai não encontrada."
                else:
                    cur = conn.execute(
                        "INSERT INTO loja_categorias (guild_id, parent_id, nome, descricao, icone) VALUES (?, ?, ?, ?, ?)",
                        (gid, pai or None, nome, descricao, icone),
                    )
                    novo_id = cur.lastrowid
                    caminho = _caminho(_mapa_categorias(conn, gid), novo_id)
        except sqlite3.IntegrityError:
            erro = f"❌ Já existe uma categoria chamada **{nome}** nesse local."

        if erro:
            await interaction.response.send_message(erro, ephemeral=True)
            return

        embed = discord.Embed(title="✅ Categoria criada", color=COR)
        embed.add_field(name="Nome", value=_nome_exibido(icone, nome), inline=True)
        embed.add_field(name="ID", value=f"#{novo_id}", inline=True)
        embed.add_field(name="Local", value=_cortar(caminho, 1024), inline=False)
        if descricao:
            embed.add_field(name="Descrição", value=_cortar(descricao, 1024), inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)
        print(f"[Loja] Categoria '{nome}' criada na guild {gid} por {interaction.user}.")

    @app_commands.command(name="categoria_editar", description="[Admin] Edita ou move uma categoria. Deixe vazio o que não quiser alterar.")
    @app_commands.describe(
        categoria="Categoria a editar",
        novo_nome="Novo nome",
        descricao="Nova descrição",
        icone="Novo emote/emoji",
        pai="Nova categoria pai, para mover (escolha 'Raiz da loja' para mover à raiz)",
    )
    @app_commands.autocomplete(categoria=_ac_categoria, pai=_ac_categoria_ou_raiz)
    @app_commands.checks.has_permissions(administrator=True)
    async def categoria_editar(
        self,
        interaction: discord.Interaction,
        categoria: int,
        novo_nome: Optional[str] = None,
        descricao: Optional[app_commands.Range[str, 1, DESCRICAO_MAX]] = None,
        icone: Optional[str] = None,
        pai: Optional[int] = None,
    ):
        icone = (icone or "").strip() or None
        if icone and not _parece_emoji(icone):
            await interaction.response.send_message(MSG_ICONE_INVALIDO, ephemeral=True)
            return

        gid = interaction.guild_id
        erro = None
        caminho = None
        try:
            with _db() as conn:
                cat = conn.execute(
                    "SELECT * FROM loja_categorias WHERE id = ? AND guild_id = ? AND ativo = 1", (categoria, gid)
                ).fetchone()
                if not cat:
                    erro = "❌ Categoria não encontrada."
                elif all(v is None for v in (novo_nome, descricao, icone, pai)):
                    erro = "⚠️ Você não informou nenhum parâmetro para alterar."
                elif novo_nome is not None and not (1 <= len(novo_nome.strip()) <= 80):
                    erro = "❌ O nome deve ter entre 1 e 80 caracteres."
                else:
                    novo_parent = cat["parent_id"]
                    if pai is not None:
                        if pai in _descendentes(conn, categoria):
                            erro = "❌ Não é possível mover uma categoria para dentro dela mesma."
                        elif not _categoria_valida(conn, gid, pai):
                            erro = "❌ Categoria pai não encontrada."
                        else:
                            novo_parent = pai or None

                    if not erro:
                        conn.execute(
                            "UPDATE loja_categorias SET nome = ?, descricao = ?, icone = ?, parent_id = ? WHERE id = ?",
                            (
                                novo_nome.strip() if novo_nome is not None else cat["nome"],
                                descricao if descricao is not None else cat["descricao"],
                                icone if icone is not None else cat["icone"],
                                novo_parent,
                                categoria,
                            ),
                        )
                        caminho = _caminho(_mapa_categorias(conn, gid), categoria)
        except sqlite3.IntegrityError:
            erro = "❌ Já existe uma categoria com esse nome no destino."

        if erro:
            await interaction.response.send_message(erro, ephemeral=True)
            return

        await interaction.response.send_message(f"✅ Categoria atualizada: **{caminho}**", ephemeral=True)
        print(f"[Loja] Categoria #{categoria} editada na guild {gid} por {interaction.user}.")

    @app_commands.command(name="categoria_remover", description="[Admin] Remove uma categoria com tudo que está dentro dela.")
    @app_commands.describe(categoria="Categoria a remover")
    @app_commands.autocomplete(categoria=_ac_categoria)
    @app_commands.checks.has_permissions(administrator=True)
    async def categoria_remover(self, interaction: discord.Interaction, categoria: int):
        gid = interaction.guild_id
        with _db() as conn:
            mapa = _mapa_categorias(conn, gid)
            if categoria not in mapa:
                await interaction.response.send_message("❌ Categoria não encontrada.", ephemeral=True)
                return
            ids = _descendentes(conn, categoria)
            ph = ",".join("?" * len(ids))
            n_itens = conn.execute(
                f"SELECT COUNT(*) AS n FROM loja_itens WHERE categoria_id IN ({ph}) AND ativo = 1", ids
            ).fetchone()["n"]
            caminho = _caminho(mapa, categoria)
        n_subs = len(ids) - 1

        async def ao_confirmar(inter: discord.Interaction):
            with _db() as conn:
                _remover_categoria(conn, categoria)
            await inter.response.edit_message(content=f"✅ Categoria **{caminho}** removida.", view=None)
            print(f"[Loja] Categoria #{categoria} removida na guild {gid} por {inter.user}.")

        await interaction.response.send_message(
            f"⚠️ Remover **{caminho}** vai remover também **{n_subs}** subcategoria(s) e **{n_itens}** item(ns). Confirmar?",
            view=ConfirmarView(ao_confirmar),
            ephemeral=True,
        )

    @app_commands.command(name="loja_arvore", description="[Admin] Mostra a árvore completa da loja, com IDs.")
    @app_commands.checks.has_permissions(administrator=True)
    async def loja_arvore(self, interaction: discord.Interaction):
        gid = interaction.guild_id
        with _db() as conn:
            cats = _mapa_categorias(conn, gid)
            itens = conn.execute(f"""
                SELECT i.id, i.nome, i.preco, i.estoque, i.categoria_id, {_SQL_VENDIDOS} AS vendidos
                FROM loja_itens i WHERE i.guild_id = ? AND i.ativo = 1
            """, (gid,)).fetchall()

        filhos_cat: dict = {}
        for c in cats.values():
            filhos_cat.setdefault(c["parent_id"], []).append(c)
        filhos_item: dict = {}
        for i in itens:
            filhos_item.setdefault(i["categoria_id"], []).append(dict(i))

        linhas = ["🏠 Loja"]

        def rec(pai_id, prefixo):
            entradas = (
                [("c", c) for c in sorted(filhos_cat.get(pai_id, []), key=lambda c: c["nome"].lower())]
                + [("i", i) for i in sorted(filhos_item.get(pai_id, []), key=lambda i: i["nome"].lower())]
            )
            for n, (tipo, obj) in enumerate(entradas):
                ultimo = n == len(entradas) - 1
                ramo = "└─ " if ultimo else "├─ "
                if tipo == "c":
                    linhas.append(f"{prefixo}{ramo}📁 {obj['nome']}  [cat #{obj['id']}]")
                    rec(obj["id"], prefixo + ("   " if ultimo else "│  "))
                else:
                    estoque = _estoque_txt(obj["estoque"], obj["vendidos"], ilimitado="∞")
                    linhas.append(f"{prefixo}{ramo}🛍️ {obj['nome']}  [item #{obj['id']}] — {obj['preco']} 💵 ({estoque})")

        rec(None, "")
        if len(linhas) == 1:
            linhas.append("   (vazia)")
        texto = "\n".join(linhas)

        if len(texto) <= 1900:
            await interaction.response.send_message(f"```\n{texto}\n```", ephemeral=True)
        else:
            arquivo = discord.File(io.BytesIO(texto.encode("utf-8")), filename="loja_arvore.txt")
            await interaction.response.send_message("A árvore é grande, segue em arquivo:", file=arquivo, ephemeral=True)

    # ──────────────────────────────────────────
    #  Comandos — admin: itens
    # ──────────────────────────────────────────

    @app_commands.command(name="adicionar_item", description="[Admin] Cria um novo item na loja.")
    @app_commands.describe(
        nome="Nome do item",
        descricao="Descrição do item",
        preco="Preço em flingers",
        estoque="Quantidade disponível (-1 para ilimitado)",
        icone="Emote do Discord ou emoji (ex: 🎯 ou :nome_do_emote:)",
        categoria="Categoria onde o item ficará (vazio = raiz da loja)",
    )
    @app_commands.autocomplete(categoria=_ac_categoria_ou_raiz)
    @app_commands.checks.has_permissions(administrator=True)
    async def adicionar_item(
        self,
        interaction: discord.Interaction,
        nome: str,
        descricao: app_commands.Range[str, 1, DESCRICAO_MAX],
        preco: int,
        estoque: int = -1,
        icone: Optional[str] = None,
        categoria: Optional[int] = None,
    ):
        nome = nome.strip()
        if not nome or len(nome) > 80:
            await interaction.response.send_message("❌ O nome deve ter entre 1 e 80 caracteres.", ephemeral=True)
            return
        if preco <= 0:
            await interaction.response.send_message("❌ O preço deve ser maior que zero.", ephemeral=True)
            return
        if estoque == 0:
            await interaction.response.send_message("❌ Estoque não pode ser zero. Use -1 para ilimitado.", ephemeral=True)
            return
        icone = (icone or "").strip() or None
        if icone and not _parece_emoji(icone):
            await interaction.response.send_message(MSG_ICONE_INVALIDO, ephemeral=True)
            return

        gid = interaction.guild_id
        erro = None
        novo_id = caminho = None
        try:
            with _db() as conn:
                if not _categoria_valida(conn, gid, categoria):
                    erro = "❌ Categoria não encontrada."
                else:
                    cur = conn.execute(
                        "INSERT INTO loja_itens (guild_id, categoria_id, nome, descricao, preco, estoque, icone) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (gid, categoria or None, nome, descricao, preco, estoque, icone),
                    )
                    novo_id = cur.lastrowid
                    caminho = _caminho(_mapa_categorias(conn, gid), categoria or None) or "Raiz da loja"
        except sqlite3.IntegrityError:
            erro = f"❌ Já existe um item chamado **{nome}** nessa categoria."

        if erro:
            await interaction.response.send_message(erro, ephemeral=True)
            return

        embed = discord.Embed(title="✅ Item criado", color=COR)
        embed.add_field(name="Nome", value=_nome_exibido(icone, nome), inline=True)
        embed.add_field(name="Preço", value=f"{preco} flingers", inline=True)
        embed.add_field(name="Estoque", value="Ilimitado" if estoque == -1 else str(estoque), inline=True)
        embed.add_field(name="Categoria", value=_cortar(caminho, 1024), inline=False)
        embed.add_field(name="Descrição", value=_cortar(descricao, 1024), inline=False)
        embed.set_footer(text=f"ID do item: #{novo_id}")
        await interaction.response.send_message(embed=embed, ephemeral=True)
        print(f"[Loja] Item '{nome}' criado na guild {gid} por {interaction.user}.")

    @app_commands.command(name="item_remover", description="[Admin] Remove um item da loja.")
    @app_commands.describe(item="Item a remover")
    @app_commands.autocomplete(item=_ac_item_admin)
    @app_commands.checks.has_permissions(administrator=True)
    async def item_remover(self, interaction: discord.Interaction, item: int):
        with _db() as conn:
            row = conn.execute(
                "SELECT nome FROM loja_itens WHERE id = ? AND guild_id = ? AND ativo = 1",
                (item, interaction.guild_id),
            ).fetchone()
            if row:
                conn.execute("UPDATE loja_itens SET ativo = 0 WHERE id = ?", (item,))

        if not row:
            await interaction.response.send_message("❌ Item não encontrado.", ephemeral=True)
            return
        await interaction.response.send_message(f"✅ Item **{row['nome']}** removido da loja.", ephemeral=True)

    @app_commands.command(name="loja_editar_item", description="[Admin] Edita ou move um item. Deixe um parâmetro vazio para não alterá-lo.")
    @app_commands.describe(
        item="Item a editar",
        novo_nome="Novo nome do item (deixe vazio para manter)",
        descricao="Nova descrição (deixe vazio para manter)",
        preco="Novo preço em flingers (deixe vazio para manter)",
        estoque="Novo estoque, -1 para ilimitado (deixe vazio para manter)",
        icone="Novo emote/emoji (deixe vazio para manter)",
        categoria="Nova categoria, para mover o item (deixe vazio para manter)",
    )
    @app_commands.autocomplete(item=_ac_item_admin, categoria=_ac_categoria_ou_raiz)
    @app_commands.checks.has_permissions(administrator=True)
    async def loja_editar_item(
        self,
        interaction: discord.Interaction,
        item: int,
        novo_nome: Optional[str] = None,
        descricao: Optional[app_commands.Range[str, 1, DESCRICAO_MAX]] = None,
        preco: Optional[int] = None,
        estoque: Optional[int] = None,
        icone: Optional[str] = None,
        categoria: Optional[int] = None,
    ):
        icone = (icone or "").strip() or None
        if icone and not _parece_emoji(icone):
            await interaction.response.send_message(MSG_ICONE_INVALIDO, ephemeral=True)
            return

        gid = interaction.guild_id
        erro = None
        novos = caminho = None
        try:
            with _db() as conn:
                atual = conn.execute(
                    "SELECT * FROM loja_itens WHERE id = ? AND guild_id = ? AND ativo = 1", (item, gid)
                ).fetchone()
                if not atual:
                    erro = "❌ Item não encontrado."
                elif all(v is None for v in (novo_nome, descricao, preco, estoque, icone, categoria)):
                    erro = "⚠️ Você não informou nenhum parâmetro para alterar."
                elif preco is not None and preco <= 0:
                    erro = "❌ O preço deve ser maior que zero."
                elif estoque is not None and estoque == 0:
                    erro = "❌ Estoque não pode ser zero. Use -1 para ilimitado."
                elif novo_nome is not None and not (1 <= len(novo_nome.strip()) <= 80):
                    erro = "❌ O nome deve ter entre 1 e 80 caracteres."
                elif categoria is not None and not _categoria_valida(conn, gid, categoria):
                    erro = "❌ Categoria não encontrada."
                else:
                    novos = {
                        "nome": novo_nome.strip() if novo_nome is not None else atual["nome"],
                        "descricao": descricao if descricao is not None else atual["descricao"],
                        "preco": preco if preco is not None else atual["preco"],
                        "estoque": estoque if estoque is not None else atual["estoque"],
                        "icone": icone if icone is not None else atual["icone"],
                        "categoria_id": atual["categoria_id"] if categoria is None else (categoria or None),
                    }
                    conn.execute(
                        "UPDATE loja_itens SET nome = ?, descricao = ?, preco = ?, estoque = ?, icone = ?, categoria_id = ? WHERE id = ?",
                        (novos["nome"], novos["descricao"], novos["preco"], novos["estoque"],
                         novos["icone"], novos["categoria_id"], item),
                    )
                    caminho = _caminho(_mapa_categorias(conn, gid), novos["categoria_id"]) or "Raiz da loja"
        except sqlite3.IntegrityError:
            erro = "❌ Já existe um item com esse nome na categoria de destino."

        if erro:
            await interaction.response.send_message(erro, ephemeral=True)
            return

        embed = discord.Embed(title="✅ Item atualizado", color=COR)
        embed.add_field(name="Nome", value=_nome_exibido(novos["icone"], novos["nome"]), inline=True)
        embed.add_field(name="Preço", value=f"{novos['preco']} flingers", inline=True)
        embed.add_field(name="Estoque", value="Ilimitado" if novos["estoque"] == -1 else str(novos["estoque"]), inline=True)
        embed.add_field(name="Categoria", value=_cortar(caminho, 1024), inline=False)
        embed.add_field(name="Descrição", value=_cortar(novos["descricao"], 1024), inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)
        print(f"[Loja] Item #{item} editado na guild {gid} por {interaction.user}.")

    # ──────────────────────────────────────────
    #  Comandos — usuários
    # ──────────────────────────────────────────

    @app_commands.command(name="loja", description="Navegue pela loja.")
    async def loja(self, interaction: discord.Interaction):
        await _exibir(interaction, nova_mensagem=True)

    @app_commands.command(name="loja_comprar", description="Compra um item da loja.")
    @app_commands.describe(item="Item a comprar")
    @app_commands.autocomplete(item=_ac_item)
    async def loja_comprar(self, interaction: discord.Interaction, item: int):
        dados, erro = _comprar_db(interaction.guild_id, interaction.user.id, item)
        if erro:
            await interaction.response.send_message(erro, ephemeral=True)
            return
        await interaction.response.send_message(**_resposta_compra(dados))
        print(f"[Loja] {interaction.user} comprou '{dados['nome']}' na guild {interaction.guild_id}.")

    @app_commands.command(name="usar_item", description="Usa um item do seu inventário.")
    @app_commands.describe(item="Item a usar")
    @app_commands.autocomplete(item=_ac_inventario)
    async def usar_item(self, interaction: discord.Interaction, item: int):
        guild_id = interaction.guild_id
        user_id = interaction.user.id

        with _db() as conn:
            row = conn.execute(
                "SELECT id, nome, descricao FROM loja_itens WHERE id = ? AND guild_id = ?", (item, guild_id)
            ).fetchone()
        if not row:
            await interaction.response.send_message("❌ Item não encontrado.", ephemeral=True)
            return

        if _quantidade_no_inventario(user_id, guild_id, row["id"]) < 1:
            await interaction.response.send_message(
                f"❌ Você não tem **{row['nome']}** no inventário.", ephemeral=True
            )
            return

        with _db() as conn:
            conn.execute(
                "INSERT INTO loja_compras (guild_id, user_id, item_id, quantidade, comprado_em) VALUES (?, ?, ?, -1, ?)",
                (guild_id, user_id, row["id"], datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            )

        embed = discord.Embed(
            title="🎁 Item usado!",
            description=f"{interaction.user.mention} usou **{row['nome']}**.",
            color=discord.Color.orange(),
        )
        embed.add_field(name="Descrição", value=_cortar(row["descricao"], 1024), inline=False)
        await interaction.response.send_message(embed=embed)
        print(f"[Loja] {interaction.user} usou '{row['nome']}' na guild {guild_id}.")

    @app_commands.command(name="inventario", description="Veja os itens que você possui.")
    async def inventario(self, interaction: discord.Interaction):
        with _db() as conn:
            mapa = _mapa_categorias(conn, interaction.guild_id)
            itens = conn.execute("""
                SELECT i.id, i.nome, i.descricao, i.icone, i.categoria_id, SUM(c.quantidade) AS qtd
                FROM loja_compras c
                JOIN loja_itens i ON i.id = c.item_id
                WHERE c.user_id = ? AND c.guild_id = ?
                GROUP BY c.item_id
                HAVING SUM(c.quantidade) > 0
                ORDER BY i.nome
            """, (interaction.user.id, interaction.guild_id)).fetchall()
            permanentes = [s for s in ITENS_SISTEMA.values()
                           if _ja_comprou(conn, s, interaction.user.id, interaction.guild_id)]

        if not itens and not permanentes:
            await interaction.response.send_message("🎒 Seu inventário está vazio.", ephemeral=True)
            return

        embed = discord.Embed(title=f"🎒 Inventário de {interaction.user.display_name}", color=COR)
        embed.set_footer(text="Use /usar_item para usar um item.")
        for s in permanentes:
            embed.add_field(name=f"{s.icone} {s.nome} (permanente)", value=s.resumo, inline=False)
        visiveis = itens[:25 - len(permanentes)]
        for n, r in enumerate(visiveis):
            caminho = _caminho(mapa, r["categoria_id"])
            nome = f"{_nome_exibido(r['icone'], r['nome'])} (x{r['qtd']})"[:256]
            valor = _cortar(r["descricao"], 200) + (f"\n`{_cortar(caminho, 200)}`" if caminho else "")
            if len(embed) + len(nome) + len(valor) > 5900:   # o Discord aceita 6000 no embed todo
                visiveis = visiveis[:n]
                break
            embed.add_field(name=nome, value=valor, inline=False)
        if len(visiveis) < len(itens):
            embed.set_footer(text=f"Use /usar_item para usar um item. (+{len(itens) - len(visiveis)} não mostrados)")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="transferir_flingers", description="Transfere flingers para outro usuário.")
    @app_commands.describe(destinatario="Usuário que receberá os flingers", quantidade="Quantidade a transferir")
    async def transferir_flingers(
        self,
        interaction: discord.Interaction,
        destinatario: discord.Member,
        quantidade: int,
    ):
        guild_id = interaction.guild_id
        remetente = interaction.user

        if destinatario.id == remetente.id:
            await interaction.response.send_message("❌ Você não pode transferir flingers para si mesmo.", ephemeral=True)
            return
        if destinatario.bot:
            await interaction.response.send_message("❌ Não é possível transferir flingers para um bot.", ephemeral=True)
            return
        if quantidade <= 0:
            await interaction.response.send_message("❌ A quantidade deve ser maior que zero.", ephemeral=True)
            return

        erro = None
        with _db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row_rem = conn.execute(
                "SELECT flingers FROM usuarios WHERE id = ? AND guild_id = ?", (remetente.id, guild_id)
            ).fetchone()
            saldo = (row_rem["flingers"] or 0) if row_rem else 0
            row_dest = conn.execute(
                "SELECT flingers FROM usuarios WHERE id = ? AND guild_id = ?", (destinatario.id, guild_id)
            ).fetchone()

            if saldo < quantidade:
                erro = f"❌ Flingers insuficientes. Você tem **{saldo}** e tentou transferir **{quantidade}**."
            elif not row_dest:
                erro = f"❌ {destinatario.mention} não está registrado neste servidor."
            else:
                conn.execute(
                    "UPDATE usuarios SET flingers = flingers - ? WHERE id = ? AND guild_id = ?",
                    (quantidade, remetente.id, guild_id),
                )
                conn.execute(
                    "UPDATE usuarios SET flingers = flingers + ? WHERE id = ? AND guild_id = ?",
                    (quantidade, destinatario.id, guild_id),
                )

        if erro:
            await interaction.response.send_message(erro, ephemeral=True)
            return

        embed = discord.Embed(title="💸 Transferência realizada!", color=discord.Color.green())
        embed.add_field(name="De", value=remetente.mention, inline=True)
        embed.add_field(name="Para", value=destinatario.mention, inline=True)
        embed.add_field(name="Quantidade", value=f"{quantidade} 💵", inline=True)
        await interaction.response.send_message(embed=embed)
        print(f"[Loja] {remetente} transferiu {quantidade} flingers para {destinatario} na guild {guild_id}.")


async def setup(bot: commands.Bot):
    await bot.add_cog(LojaCog(bot))