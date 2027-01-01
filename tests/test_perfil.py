"""Perfil em imagem e background comprado na loja."""
from io import BytesIO
from types import SimpleNamespace as NS

from PIL import Image

from tests.base import ANA, BIA, GUILD, Interacao, Pessoa, TesteBot, erro_http, sql

import cogs.loja as loja
import cogs.utils.perfil_utils as pu
import cogs.utils.radar_utils as radar
from cogs.user_profile import TopNivelView, UserProfileCog
from cogs.utils.badges_utils import BADGES

VERMELHO = (200, 30, 30)


def imagem(cor=VERMELHO, tamanho=(400, 300), formato="PNG", modo="RGB"):
    b = BytesIO(); Image.new(modo, tamanho, cor).save(b, formato); return b.getvalue()


def anexo(conteudo, tamanho=None):
    async def read():
        return conteudo
    return NS(size=tamanho or len(conteudo), read=read)


def pessoa(uid=ANA, avatar=None):
    async def read():
        if avatar is None:
            raise erro_http(0, 404)
        return avatar
    p = Pessoa(uid); p.display_avatar = NS(replace=lambda **k: NS(read=read)); return p


def parecida(a, b):
    return all(abs(x - y) <= 6 for x, y in zip(a, b))


class TestPerfil(TesteBot):
    def item(self, especial=loja.ESPECIAL_BACKGROUND):
        with loja._db() as conn:
            loja._garantir_itens_sistema(conn, GUILD)
        return sql("SELECT id FROM loja_itens WHERE especial = ?", especial)[0][0]

    def comprar(self, uid=ANA):
        return loja._comprar_db(GUILD, uid, self.item())

    async def perfil(self, uid=ANA, avatar=None):
        i = Interacao(pessoa(uid, avatar)); await UserProfileCog.perfil.callback(None, i); return i

    async def editar(self, uid=ANA, **opcoes):
        i = Interacao(pessoa(uid)); await UserProfileCog.editarperfil.callback(UserProfileCog(None), i, **opcoes); return i

    def card(self, i):
        return Image.open(BytesIO(i.respostas[-1][2]["file"].fp.read()))

    async def test_sem_background_usa_a_cor_padrao_mesmo_sem_avatar(self):
        self.jogador(); card = self.card(await self.perfil())
        self.assertEqual((card.width, card.getpixel((3, 3))), (pu.LARGURA, pu.COR_FUNDO_PADRAO))

    async def test_nao_registrado(self):
        self.assertIn("/registrar", (await self.perfil()).texto)
        self.assertIn("/registrar", (await self.editar(descricao="oi")).texto)

    async def test_perfil_de_outra_pessoa(self):
        self.jogador(BIA, flingers=77)
        i = Interacao(pessoa(ANA)); await UserProfileCog.perfil.callback(None, i, pessoa(BIA)); self.card(i)
        i = Interacao(pessoa(BIA)); await UserProfileCog.perfil.callback(None, i, pessoa(ANA))
        self.assertIn(f"<@{ANA}> ainda não está registrado", i.texto); self.assertNotIn("/registrar", i.texto)

    def test_item_padrao_criado_uma_vez_e_nao_volta_se_removido(self):
        item = self.item()
        self.assertEqual(sql("SELECT preco, estoque, ativo FROM loja_itens WHERE id = ?", item), [(1000, -1, 1)])
        sql("UPDATE loja_itens SET ativo = 0 WHERE id = ?", item); self.item()
        self.assertEqual(sql("SELECT ativo FROM loja_itens WHERE especial = ?", loja.ESPECIAL_BACKGROUND), [(0,)])

    async def test_comprar_enviar_e_trocar(self):
        self.jogador(flingers=2500); self.jogador(BIA)
        item, erro = self.comprar(); self.assertIsNone(erro)
        self.assertIsInstance(loja._resposta_compra(item)["view"].children[0], pu.BotaoEnviarBackground)
        self.assertIn("já possui", self.comprar()[1]); self.assertEqual(self.carteira(), 1500)
        self.assertEqual(sql("SELECT * FROM loja_compras"), [])                   # não vai para o inventário
        i = Interacao(); await loja.LojaCog.inventario.callback(None, i); self.assertIn("Background de perfil", i.texto)
        vista = loja.ItemView(GUILD, self.item(), None, 0, ANA)
        self.assertEqual([b.label for b in vista.children], ["Já adquirido", "Enviar imagem", "Voltar"])
        self.assertEqual(self.card(await self.perfil()).getpixel((3, 3)), pu.COR_FUNDO_PADRAO)
        for cor in (VERMELHO, (30, 160, 60)):
            i = await self.editar(background=anexo(imagem(cor)))
            self.assertTrue(parecida(self.card(i).getpixel((3, 3)), cor))
        self.assertEqual(self.card(await self.perfil(BIA)).getpixel((3, 3)), pu.COR_FUNDO_PADRAO)
        self.assertEqual(self.carteira(), 1500)

    async def test_modal_envia_a_imagem(self):
        self.jogador(flingers=1000); self.comprar()
        modal = pu.EnviarBackgroundModal(); modal.imagem.component._values = [anexo(imagem())]
        i = Interacao(pessoa()); await modal.on_submit(i)
        self.assertTrue(parecida(self.card(i).getpixel((3, 3)), VERMELHO))

    async def test_sem_o_item_ou_com_arquivo_ruim_nao_troca(self):
        self.jogador(flingers=1000)
        self.assertIn("/loja", (await self.editar(background=anexo(imagem()))).texto)
        self.comprar()
        self.trocar(pu, "PIXELS_MAX", 200_000)
        for ruim in (anexo(b"nada"), anexo(imagem(), 9 * 1024 * 1024), anexo(imagem(tamanho=(500, 500)))):
            i = await self.editar(background=ruim)
            self.assertIn("❌", i.texto); self.assertNotIn("file", i.respostas[-1][2])
        self.assertEqual(sql("SELECT imagem FROM perfil_backgrounds"), [(None,)])

    async def test_editar_descricao_vale_mesmo_se_a_imagem_falhar(self):
        self.jogador()
        self.assertIn("Informe", (await self.editar()).texto)
        i = await self.editar(descricao="nova", background=anexo(imagem()))
        self.assertIn("/loja", i.texto); self.assertEqual(sql("SELECT descricao FROM usuarios"), [("nova",)])

    async def test_formatos_de_imagem(self):
        for formato, modo, cor in (("JPEG", "RGB", VERMELHO), ("WEBP", "RGB", VERMELHO), ("PNG", "RGBA", (0, 0, 0, 0)),
                                   ("GIF", "P", 0), ("JPEG", "CMYK", (0, 0, 0, 0))):
            with self.subTest(f"{formato} {modo}"):
                pronta = Image.open(BytesIO(pu.comprimir_background(imagem(cor, (3000, 1000), formato, modo))))
                self.assertEqual((pronta.format, pronta.mode, pronta.size), ("JPEG", "RGB", (2 * pu.LARGURA, round(2 * pu.LARGURA / 3))))

    async def test_textos_dificeis_cabem(self):
        for descricao in ("x" * 5000, "a\n" * 2000, "😀👨‍👩‍👧 日本語 한국어 <:emote:123> " * 20, " \n "):
            sql("DELETE FROM usuarios")
            self.jogador(descricao=descricao, nivel=99, xp=0, flingers=-100, banco=10**12, data_registro=None)
            card = self.card(await self.perfil(avatar=imagem()))
            self.assertLess(card.height, 1200)

    def lista(self, username="Conta", fonte="mal", uid=ANA, guild=GUILD):
        sql("INSERT INTO mal_usuarios (guild_id, username, fonte, discord) VALUES (?, ?, ?, ?)", guild, username, fonte, uid)

    def item_da_lista(self, tipo, item, snapshot, username="Conta"):
        sql("INSERT INTO mal_snapshots (username, tipo, item_id, snapshot) VALUES (?, ?, ?, ?)", username, tipo, item, snapshot)

    async def test_grafico_so_para_quem_tem_lista_sincronizada(self):
        self.jogador(); sem = self.card(await self.perfil())
        self.lista(uid=BIA); self.lista("Outro", guild=GUILD + 1)
        self.assertIsNone(pu.ler_perfil(ANA, GUILD, "x").lista)
        self.lista("Minha", "anilist"); p = pu.ler_perfil(ANA, GUILD, "x").lista
        self.assertEqual((p.username, p.fonte, p.eixos), ("Minha", "anilist", []))   # ainda sem sync
        self.assertEqual(self.card(await self.perfil()).height, sem.height)
        self.item_da_lista("anime", "1", '{"status": "watching"}', "Minha")
        card = self.card(await self.perfil())
        def tem_grafico(c):   # na parte de baixo, à direita das badges
            return any(parecida(c.getpixel((x, y)), radar.COR_RADAR)
                       for x in range(480, c.width - 40) for y in range(c.height - 130, c.height - 30))
        self.assertTrue(tem_grafico(card)); self.assertFalse(tem_grafico(sem))

    def test_cor_do_corpo_acompanha_o_background(self):
        for cor, maior in (((230, 40, 40), 0), ((40, 200, 60), 1), ((60, 90, 240), 2)):
            corpo = pu.cor_do_corpo(Image.new("RGB", (300, 100), cor))
            self.assertEqual(corpo.index(max(corpo)), maior)
        mista = Image.new("RGB", (300, 100), (230, 40, 40)); mista.paste((40, 200, 60), (0, 0, 60, 100))
        corpo = pu.cor_do_corpo(mista); self.assertEqual(corpo.index(max(corpo)), 0)
        for cor in ((255, 255, 255), (255, 255, 0), (0, 0, 0)):   # o texto é branco: nunca claro
            self.assertLess(max(pu.cor_do_corpo(Image.new("RGB", (9, 9), cor))), 100)

    async def test_faixa_no_topo_cortada_na_diagonal(self):
        self.jogador(flingers=1000); self.comprar()
        card = self.card(await self.editar(background=anexo(imagem())))
        corpo = card.getpixel((3, card.height - 3)); self.assertFalse(parecida(corpo, VERMELHO))
        def fim(x):
            return next(y for y in range(card.height) if parecida(card.getpixel((x, y)), corpo))
        self.assertGreater(fim(3), fim(card.width - 4))
        self.assertTrue(0.25 < (fim(3) + fim(card.width - 4)) / 2 / card.height < 0.35)

    def test_numeros_do_grafico(self):
        self.jogador(); self.lista()
        for n, (tipo, snap) in enumerate((
            ("anime", '{"status": "completed", "score": 10, "num_episodes_watched": 24}'),
            ("anime", '{"status": "dropped", "score": 5, "num_episodes_watched": 3}'),
            ("anime", '{"status": "plan_to_watch", "score": 0, "num_episodes_watched": 0}'),
            ("manga", '{"status": "completed", "score": 0, "num_chapters_read": 16779890}'),
            ("manga", '{"status": "plan_to_read"}'), ("manga", "quebrado"))):
            self.item_da_lista(tipo, str(n), snap)
        eixos = {e.rotulo: e for e in pu.ler_perfil(ANA, GUILD, "x").lista.eixos}
        self.assertEqual({r: e.valor for r, e in eixos.items()}, {
            "Animes": "1", "Episódios": "27", "Nota média": "7,5",
            "Mangás": "1", "Capítulos": "16,8 mi", "Conclusão": "66%"})
        self.assertEqual(eixos["Capítulos"].fracao, 1); self.assertAlmostEqual(eixos["Nota média"].fracao, 0.7)
        self.assertTrue(all(0 <= e.fracao <= 1 for e in eixos.values()))

    def test_com_duas_contas_usa_a_maior(self):
        self.jogador(); self.lista("a"); self.lista("b")
        self.item_da_lista("anime", "1", '{"status": "plan_to_watch"}', "b")
        lista = pu.ler_perfil(ANA, GUILD, "x").lista
        self.assertEqual((lista.username, lista.eixos[2].valor, lista.eixos[3].valor), ("b", "–", "–"))

    def test_colocacao_igual_a_do_topnivel(self):
        ids = [ANA, BIA, 903, 904, 905]
        for uid, nivel, xp in zip(ids, (2, 5, 2, 2, 1), (10, 0, 90, 10, 500)):   # ANA e 904 empatadas
            self.jogador(uid, nivel=nivel, xp=xp)
            sql("UPDATE usuarios SET nome = ? WHERE id = ?", str(uid), uid)
        self.jogador(906, guild_id=GUILD + 1, nivel=99)
        ranking = [linha[0] for linha in TopNivelView(ANA, GUILD).buscar_pagina()]
        self.assertEqual(ranking, [str(u) for u in sorted(ids, key=lambda u: pu.ler_perfil(u, GUILD, "x").colocacao)])
        self.assertEqual(sorted(pu.ler_perfil(u, GUILD, "x").colocacao for u in ids), [1, 2, 3, 4, 5])

    def test_numero_curto(self):
        self.assertEqual([radar._curto(n) for n in (0, 9735, 10_000, 27_420, 1_000_000)],
                         ["0", "9.735", "10 mil", "27,4 mil", "1 mi"])

    async def test_badges_aparecem_e_aumentam_o_card(self):
        self.jogador(); alturas = [self.card(await self.perfil()).height]
        for tipos in (list(BADGES)[:1], list(BADGES)):
            for tipo in tipos:
                sql("INSERT OR IGNORE INTO perfil_badges VALUES (?, ?, ?, '2026-01', '')", ANA, GUILD, tipo)
            alturas.append(self.card(await self.perfil()).height)
        self.assertEqual(alturas, sorted(alturas)); self.assertLess(alturas[0], alturas[-1])
        self.assertEqual(len(pu.ler_perfil(ANA, GUILD, "x").badges), len(BADGES))
