"""Top do servidor e cache de títulos."""
import asyncio
import json

from tests.base import GUILD, Interacao, TesteBot, banco_travado, novo_cog, sql

import cogs.mal_top_anime as top_anime
import cogs.mal_top_manga as top_manga
import cogs.utils.titulos_utils as tit


class TestTitulos(TesteBot):
    def setUp(self):
        super().setUp()
        self.pedidos, self.anilist_fora, self.sem_mal = [], set(), set()

        async def anilist(tipo, ids):
            self.pedidos.append(("anilist", tipo, list(ids)))
            return {i: f"AL {i}" for i in ids if i not in self.anilist_fora}

        async def mal(tipo, ids, comando=False):
            self.pedidos.append(("mal", tipo, list(ids)))
            return {i: f"MAL {i}" for i in ids if i not in self.sem_mal}
        self.trocar(tit, "_buscar_anilist", anilist)
        self.trocar(tit, "_buscar_mal", mal)

    async def segundo_plano(self):
        for _ in range(200):
            await asyncio.sleep(0.005)
            if not tit._em_troca and not sql("SELECT 1 FROM mal_titulos WHERE fonte = 'anilist'"):
                return

    async def test_primeira_vez_usa_o_lote_e_depois_so_o_cache(self):
        self.assertEqual(await tit.obter_titulos("anime", ["1", "2"]), {"1": "AL 1", "2": "AL 2"})
        await self.segundo_plano()
        self.pedidos.clear()
        self.assertEqual(await tit.obter_titulos("anime", ["1", "2"]), {"1": "MAL 1", "2": "MAL 2"})
        self.assertEqual(self.pedidos, [])

    async def test_busca_so_o_que_falta_e_separa_anime_de_manga(self):
        tit._salvar_cache("anime", {"1": "Guardado"}, "mal")
        self.assertEqual((await tit.obter_titulos("anime", ["1", "2"]))["1"], "Guardado")
        self.assertEqual(self.pedidos[0], ("anilist", "anime", ["2"]))
        self.assertEqual(await tit.obter_titulos("manga", ["1"]), {"1": "AL 1"})
        await self.segundo_plano()

    async def test_sem_anilist_usa_o_mal_e_titulo_desconhecido_nao_vai_para_o_cache(self):
        self.anilist_fora, self.sem_mal = {"1", "2"}, {"2"}
        self.assertEqual(await tit.obter_titulos("anime", ["1", "2"]), {"1": "MAL 1"})
        self.assertEqual(sql("SELECT item_id, fonte FROM mal_titulos"), [("1", "mal")])

    async def test_cache_que_nao_grava_nao_derruba_o_comando(self):
        self.trocar(tit, "_salvar_cache", banco_travado)
        self.assertEqual(await tit.obter_titulos("anime", ["1"]), {"1": "AL 1"})
        await asyncio.sleep(0.05)

    def test_anilist_nao_substitui_titulo_do_mal(self):
        tit._salvar_cache("anime", {"1": "MAL"}, "mal")
        tit._salvar_cache("anime", {"1": "AL"}, "anilist")
        self.assertEqual(sql("SELECT titulo, fonte FROM mal_titulos"), [("MAL", "mal")])

    async def test_comandos_mostram_o_ranking(self):
        for tipo, mod, cog, comando in (("anime", top_anime, top_anime.MalTopCog, "mal_top_servidor"),
                                        ("manga", top_manga, top_manga.MalTopMangaCog, "mal_top_servidor_manga")):
            with self.subTest(tipo):
                for n in range(mod.MIN_MEMBROS):
                    sql("INSERT OR IGNORE INTO mal_usuarios (guild_id, username) VALUES (?, ?)", GUILD, f"u{n}")
                    for item, nota, status in (("1", 7, "completed"), ("2", 9, "completed"), ("3", 10, "dropped")):
                        sql("INSERT INTO mal_snapshots (username, tipo, item_id, snapshot) VALUES (?, ?, ?, ?)",
                            f"u{n}", tipo, item, json.dumps({"status": status, "score": nota}))
                i = Interacao()
                await getattr(cog, comando).callback(novo_cog(cog), i, None, None)
                self.assertLess(i.texto.index("AL 2"), i.texto.index("AL 1"))
                self.assertIn("9.00/10", i.texto)
                self.assertNotIn("AL 3", i.texto)
                select = (mod.AnimeSelect if tipo == "anime" else mod.MangaSelect)(i.view)
                select.atualizar_opcoes()
                self.assertEqual([o.label for o in select.options], ["AL 2", "AL 1"])
        await self.segundo_plano()
