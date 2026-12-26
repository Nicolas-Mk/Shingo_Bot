"""Cards em imagem: ícones de status, espaçamento e texto do progresso."""
from io import BytesIO

from PIL import Image, ImageDraw

from tests.base import TesteBot, nada, novo_cog

import cogs.mal_tracker as mt
import cogs.mal_visual as v


class TestIcones(TesteBot):
    def test_todo_status_tem_icone_proprio(self):
        usados = {i for i, _ in (*mt.STATUS_ANIME.values(), *mt.STATUS_MANGA.values())} | {"note", "removed"}
        self.assertEqual(usados - set(v._ICONES), set())

    def test_icone_acompanha_o_texto(self):
        """Mesma altura para todos, centro na altura das maiúsculas e dentro da largura reservada."""
        for tamanho in (40, 60, 90):
            fonte = v._fonte(tamanho)
            _, topo, _, base = fonte.getbbox("H")
            for tipo in (*v._ICONES, "desconhecido"):
                with self.subTest(tipo=tipo, tamanho=tamanho):
                    tela = Image.new("RGB", (400, 400))
                    largura = v._desenhar_icone_status(tela, tipo, 50, 100, fonte, (255, 255, 255))
                    x1, y1, x2, y2 = tela.getbbox()
                    self.assertAlmostEqual(y2 - y1, (base - topo) * v._ICONE_ESCALA, delta=2)
                    self.assertAlmostEqual((y1 + y2) / 2, 100 + (topo + base) / 2, delta=1.5)
                    self.assertGreaterEqual(x1, 49)
                    self.assertLessEqual(x2, 51 + largura)

    def test_card_e_gerado(self):
        item = dict(icone="completed", label="Completou", titulo="T" * 200, meta="Nota 8", timestamp="", capa=None)
        png = v.gerar_imagem_lote("ana", None, [item, item], v.COR_ANIME, "sub")
        self.assertEqual(Image.open(BytesIO(png)).width, v._CARD_W)

    def test_titulo_longo_termina_em_reticencias(self):
        draw, fonte = ImageDraw.Draw(Image.new("L", (1, 1))), v._fonte(24)
        self.assertEqual(v._truncar_texto(draw, "Monster", fonte, 600), "Monster")
        for titulo in ("palavra " * 40, "x" * 300):
            cortado = v._truncar_texto(draw, titulo, fonte, 600)
            self.assertTrue(cortado.endswith("…"))
            self.assertLessEqual(draw.textlength(cortado, font=fonte), 600)

    def test_texto_fica_centralizado_na_linha(self):
        for titulo, meta in (("HHH", "HHH"), ("HHH", ""), ("H " * 60, "HHH")):
            with self.subTest(titulo=titulo[:5], meta=meta):
                item = dict(icone="on_hold", label="H", titulo=titulo, meta=meta, timestamp="", capa=None)
                img = Image.open(BytesIO(v.gerar_imagem_lote("a", None, [item], v.COR_ANIME, "s"))).convert("RGB")
                topo = v._PAD + v._HEADER_H
                altura = v._ROW_H - v._GAP
                x = v._PAD + int(altura * v._COVER_RATIO) + 4
                faixa = img.crop((x, topo + 8, v._CARD_W - v._PAD - 8, topo + altura - 8))
                _, y1, _, y2 = faixa.convert("L").point(lambda p: 255 if p > 70 else 0).getbbox()
                self.assertAlmostEqual(y1, faixa.height - y2, delta=4)
                self.assertGreater(y1, 2)


class TestTextoDoProgresso(TesteBot):
    def meta(self, tipo="manga", status="reading", **mudar):
        item = dict(tipo=tipo, status=status, score=0, capitulos=12, episodios=5, total_unidades=0)
        return mt.MalTrackerCog._formatar_meta(None, {**item, **mudar})

    def test_capitulos(self):
        self.assertEqual(self.meta(ultimo_cap=380), "Cap 12 de 380")
        self.assertEqual(self.meta(total_unidades=100, ultimo_cap=380), "Cap 12 de 100")
        self.assertEqual(self.meta(), "Cap 12")
        self.assertEqual(self.meta(status="dropped", ultimo_cap=380, score=4), "Cap 12 de 380 · Nota: 4/10")
        self.assertEqual(self.meta("anime", "dropped", total_unidades=24), "EP 5 de 24")
        self.assertEqual(self.meta(status="dropped", capitulos=0), "")
        self.assertEqual(self.meta(status="on_hold", ultimo_cap=380, score=7), "Cap 12 de 380 · Nota: 7/10")
        self.assertEqual(self.meta("anime", "on_hold", total_unidades=24), "EP 5 de 24")
        self.assertEqual(self.meta("anime", "on_hold", episodios=0), "")
        self.assertEqual(self.meta(status="dropped", rereading=True, ultimo_cap=380), "Cap 12 de 380")
        self.assertEqual(self.meta(status="on_hold", rereading=True, ultimo_cap=380), "Relendo · Cap 12 de 380")

    async def test_quando_busca_o_ultimo_capitulo(self):
        buscas = []

        async def ultimo(item_id, titulo):
            buscas.append(item_id)
            return 380
        cog = novo_cog(mt.MalTrackerCog, _obter_ultimo_capitulo=ultimo, _obter_capa_bytes=nada)
        base = dict(tipo="manga", item_id="1", titulo="T", score=0, capitulos=12, total_unidades=0)
        for mudar, meta in ((dict(status="reading"), "Cap 12 de 380"), (dict(status="dropped"), "Cap 12 de 380"),
                            (dict(status="on_hold"), "Cap 12 de 380"),
                            (dict(status="dropped", capitulos=0), ""), (dict(status="plan_to_read"), ""),
                            (dict(status="reading", capitulos=400), "Cap 400")):
            with self.subTest(mudar):
                self.assertEqual((await cog._montar_item_visual({**base, **mudar}))["meta"], meta)
        self.assertEqual(len(buscas), 4)
