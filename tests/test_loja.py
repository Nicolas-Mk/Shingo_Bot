"""Loja: compra, estoque, slot único, inventário, categorias e ícones."""
import threading

from tests.base import ANA, BIA, GUILD, Interacao, TesteBot, erro_http, sql, tentar

import cogs.loja as loja
from cogs.loja import LojaCog


def como_o_discord(kwargs):
    """Recusa o que o Discord recusaria: embed grande demais, campo vazio ou emoji inválido."""
    for e in kwargs.get("embeds") or ([kwargs["embed"]] if kwargs.get("embed") else []):
        if (len(e) > 6000 or len(e.description or "") > 4096 or len(e.fields) > 25
                or any(len(f.value) > 1024 or len(f.name) > 256 or not f.value.strip() for f in e.fields)):
            raise erro_http(50035, 400)
    for c in getattr(kwargs.get("view"), "children", ()):
        for op in getattr(c, "options", ()):
            if str(op.emoji) in ("ção", "❤❤", "<:apagado:123>"):
                raise erro_http(50035, 400)


class TestLoja(TesteBot):
    def item(self, nome="Item", preco=10, estoque=-1, descricao="d", icone=None, categoria=None, especial=None):
        sql("INSERT INTO loja_itens (guild_id, categoria_id, nome, descricao, preco, estoque, icone, especial) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", GUILD, categoria, nome, descricao, preco, estoque, icone, especial)
        return sql("SELECT MAX(id) FROM loja_itens")[0][0]

    def categoria(self, nome, pai=None):
        sql("INSERT INTO loja_categorias (guild_id, parent_id, nome) VALUES (?, ?, ?)", GUILD, pai, nome)
        return sql("SELECT MAX(id) FROM loja_categorias")[0][0]

    async def usar(self, comando, *args):
        i = Interacao(validar=como_o_discord)
        self.assertIsNone(await tentar(getattr(LojaCog, comando).callback(LojaCog(None), i, *args)))
        self.assertTrue(i.respostas)
        return i

    def test_comprar_debita_e_entrega(self):
        self.jogador(flingers=25); item = self.item()
        self.assertIsNone(loja._comprar_db(GUILD, ANA, item)[1])
        self.assertEqual((self.carteira(), loja._quantidade_no_inventario(ANA, GUILD, item)), (15, 1))

    def test_compra_recusada_nao_cobra(self):
        self.jogador(flingers=5); caro = self.item(preco=10)
        self.assertIsNotNone(loja._comprar_db(GUILD, ANA, caro)[1])
        self.assertIsNotNone(loja._comprar_db(GUILD, ANA, 9999)[1])
        self.assertIsNotNone(loja._comprar_db(GUILD + 1, ANA, caro)[1])   # item de outro servidor
        self.assertEqual(self.carteira(), 5)

    def test_estoque_nao_vende_a_mais_com_compras_simultaneas(self):
        self.jogador(flingers=1000); item = self.item(estoque=3)
        ts = [threading.Thread(target=loja._comprar_db, args=(GUILD, ANA, item)) for _ in range(8)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual((self.carteira(), loja._quantidade_no_inventario(ANA, GUILD, item)), (970, 3))

    def test_slot_extra_e_compra_unica_e_aumenta_o_limite(self):
        from cogs.utils.anime_utils import MAX_QUESTS_ATIVAS, _max_quests
        self.jogador(flingers=100); self.jogador(BIA)
        slot = self.item("Slot", especial=loja.ESPECIAL_SLOT)
        self.assertIsNone(loja._comprar_db(GUILD, ANA, slot)[1])
        self.assertIsNotNone(loja._comprar_db(GUILD, ANA, slot)[1])
        self.assertEqual(self.carteira(), 90)
        self.assertEqual((_max_quests(ANA, GUILD), _max_quests(BIA, GUILD)), (MAX_QUESTS_ATIVAS + 1, MAX_QUESTS_ATIVAS))

    async def test_usar_item_consome_um_e_nao_devolve_estoque(self):
        self.jogador(flingers=100); item = self.item(estoque=1, descricao="x" * 5000)
        loja._comprar_db(GUILD, ANA, item)
        await self.usar("usar_item", item)
        self.assertEqual(loja._quantidade_no_inventario(ANA, GUILD, item), 0)
        self.assertIn("Você não tem", (await self.usar("usar_item", item)).texto)
        self.assertIn("esgotado", loja._comprar_db(GUILD, ANA, item)[1])

    async def test_loja_abre_mesmo_com_icone_invalido(self):
        self.item("a", icone="ção"); self.item("b", icone="❤❤", descricao="x" * 5000); self.item("c", icone="<:apagado:123>")
        i = await self.usar("loja")
        self.assertEqual(len(i.view.select.options), 3)

    async def test_inventario_cheio_abre(self):
        self.jogador(flingers=10**6)
        for n in range(30):
            loja._comprar_db(GUILD, ANA, self.item(f"{n}" + "n" * 70, descricao="y" * 900))
        self.assertIn("não mostrados", (await self.usar("inventario")).texto)

    def test_reconhece_emojis(self):
        for icone in ("🎯", "❤️", "1️⃣", "🇧🇷", "👨‍👩‍👧‍👦", "👍🏽", "<:nome:123>", "<a:anim:1>", "↔️", "🎟️", "⭐"):
            self.assertTrue(loja._parece_emoji(icone), icone)
        for icone in ("ção", "espada", ":espada:", "1", "日本", "🎯 a", ""):
            self.assertFalse(loja._parece_emoji(icone), icone)

    async def test_criar_e_editar_recusam_icone_invalido(self):
        await self.usar("adicionar_item", "Novo", "d", 5, -1, ":espada:", None)
        self.assertEqual(sql("SELECT 1 FROM loja_itens WHERE nome = 'Novo'"), [])
        await self.usar("adicionar_item", "Novo", "d", 5, -1, "🎯", None)
        item = sql("SELECT id FROM loja_itens WHERE nome = 'Novo'")[0][0]
        await self.usar("loja_editar_item", item, None, None, 9, None, "abc", None)
        self.assertEqual(sql("SELECT preco, icone FROM loja_itens WHERE id = ?", item), [(5, "🎯")])
        await self.usar("loja_editar_item", item, None, None, 9, None, None, None)
        self.assertEqual(sql("SELECT preco, icone FROM loja_itens WHERE id = ?", item), [(9, "🎯")])

    async def test_categoria_nao_entra_nela_mesma(self):
        a = self.categoria("a"); b = self.categoria("b", a)
        await self.usar("categoria_editar", a, None, None, None, b)
        self.assertEqual(sql("SELECT parent_id FROM loja_categorias WHERE id = ?", a), [(None,)])

    def test_remover_categoria_leva_subcategorias_e_itens(self):
        a = self.categoria("a"); b = self.categoria("b", a); outra = self.categoria("c")
        self.item("dentro", categoria=b); self.item("fora", categoria=outra)
        with loja._db() as conn:
            self.assertEqual(loja._remover_categoria(conn, a), (2, 1))
        self.assertEqual(sql("SELECT nome FROM loja_itens WHERE ativo = 1 AND guild_id = ?", GUILD), [("fora",)])
