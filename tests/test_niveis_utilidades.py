"""XP de mensagem e de call, perfil e mensagem anônima."""
import asyncio
import importlib.util
import os
import sqlite3
from contextlib import closing
from types import SimpleNamespace as NS
from unittest import mock

from tests.base import ANA, GUILD, RAIZ, Canal, Interacao, Pessoa, TesteBot, banco_travado, erro_http, novo_cog, sql, tentar

import cogs.utility as utility
import cogs.voice_xp as voice_xp
from cogs.config_cog import set_modulo_ativo
from cogs.user_profile import UserProfileCog
from cogs.voice_xp import VoiceXPCog
from utils import niveis


class TestXpMensagem(TesteBot):
    def xp(self):
        return sql("SELECT xp, nivel, flingers FROM usuarios WHERE id = ? AND guild_id = ?", ANA, GUILD)[0]

    def dar(self):
        return novo_cog(UserProfileCog).dar_xp(ANA, GUILD, "a", "0")

    def test_registra_na_primeira_mensagem_e_respeita_o_cooldown(self):
        self.dar(); self.assertEqual(self.xp(), (5, 1, 0))
        self.dar(); self.assertEqual(self.xp(), (5, 1, 0))
        sql("UPDATE usuarios SET ultimo_xp = 0"); self.dar(); self.assertEqual(self.xp(), (10, 1, 0))

    def test_subir_de_nivel_paga(self):
        self.jogador(xp=18); self.assertEqual(self.dar(), (True, 2)); self.assertEqual(self.xp(), (4, 2, 10))

    def test_xp_total_so_aumenta(self):
        self.jogador(nivel=20, xp=94, xp_total=1139); self.dar()
        self.assertEqual(self.xp(), (4, 21, 170)); self.assertEqual(sql("SELECT xp_total FROM usuarios"), [(1144,)])


class TestRegraDeNivel(TesteBot):
    def test_custo_e_premio_sempre_crescem(self):
        custos = [niveis.xp_necessario(n) for n in range(1, 120)]
        self.assertEqual(custos, sorted(set(custos)))
        premios = [niveis.recompensa(n) for n in range(2, 120)]; self.assertEqual(premios, sorted(premios))

    def test_ritmo_combinado(self):
        total = lambda n: sum(map(niveis.xp_necessario, range(1, n)))
        self.assertEqual([total(n) for n in (20, 50, 70)], [1045, 19990, 100990])
        self.assertEqual([niveis.recompensa(n) for n in (2, 10, 20, 50, 70)], [10, 40, 160, 1000, 1960])

    def test_migration_reposiciona_os_jogadores(self):
        spec = importlib.util.spec_from_file_location("v036", os.path.join(RAIZ, "migrations", "V036__rebalancear_niveis.py"))
        v036 = importlib.util.module_from_spec(spec); spec.loader.exec_module(v036)
        self.assertEqual([v036._custo(n) for n in range(1, 120)], [niveis.xp_necessario(n) for n in range(1, 120)])
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("CREATE TABLE usuarios (id INTEGER, guild_id INTEGER, xp INTEGER, nivel INTEGER)")
            conn.executemany("INSERT INTO usuarios VALUES (?, 1, ?, ?)",
                             [(1, 10, 1), (2, 500, 9), (3, 7, 10), (4, 300, 25), (5, 0, 48)])
            conn.commit(); v036.upgrade(conn)
            self.assertEqual(conn.execute("SELECT nivel, xp, xp_total FROM usuarios ORDER BY id").fetchall(),
                             [(1, 10, 10), (9, 50, 314), (10, 0, 315), (20, 0, 1045), (40, 0, 9975)])


class TestXpCall(TesteBot):
    """O relógio é `self.agora`: andar(minutos) faz o tempo passar."""

    def setUp(self):
        super().setUp()
        self.agora = 1_000_000.0
        self.trocar(voice_xp, "time", NS(time=lambda: self.agora))
        self.canal = Canal()
        self.guild = NS(id=GUILD, name="g", system_channel=self.canal, get_channel=lambda c: None,
                        voice_channels=[NS(members=[])], stage_channels=[], get_member=lambda uid: self.membro)
        self.membro = Pessoa(ANA); self.membro.guild = self.guild
        self.ligar()

    def ligar(self):
        """Bot novo, sem nada na memória."""
        self.cog = VoiceXPCog(NS(guilds=[self.guild], get_guild=lambda g: self.guild))

    def andar(self, minutos):
        self.agora += minutos * 60

    async def voz(self, canal, mutado=False):
        self.membro.voice = NS(channel=canal, self_mute=mutado, mute=False)
        self.guild.voice_channels[0].members = [self.membro] if canal else []
        return await tentar(self.cog.on_voice_state_update(self.membro, None, self.membro.voice))

    async def salvar(self):
        await VoiceXPCog.salvar_loop.coro(self.cog)

    def total(self):
        return (sql("SELECT xp_total FROM usuarios WHERE id = ?", ANA) or [(0,)])[0][0]

    async def test_xp_a_cada_15_minutos_sem_contar_mutado(self):
        for minutos, mutado, xp in ((14, 0, 0), (15, 0, 3), (31, 0, 6), (10, 30, 0), (20, 60, 3)):
            with self.subTest(minutos=minutos, mutado=mutado):
                sql("DELETE FROM usuarios")
                await self.voz(1); self.andar(minutos)
                await self.voz(1, mutado=True); self.andar(mutado); await self.voz(None)
                self.assertEqual(self.total(), xp)

    async def test_reinicio_no_meio_da_call_nao_perde_o_tempo(self):
        await self.voz(1); self.andar(20); await self.salvar()
        self.ligar(); self.andar(5)                       # 5 min desligado não contam
        await self.cog.on_ready(); await self.cog.on_ready()
        self.andar(10); await self.voz(None)
        self.assertEqual((self.total(), sql("SELECT * FROM call_sessoes")), (6, []))

    async def test_quem_saiu_com_o_bot_desligado_recebe_uma_vez_so(self):
        await self.voz(1); self.andar(20); await self.salvar()
        self.guild.voice_channels[0].members = []
        for _ in range(2):
            self.ligar(); await self.cog.on_ready()
        self.assertEqual((self.total(), sql("SELECT * FROM call_sessoes")), (3, []))

    async def test_evento_antes_do_on_ready_retoma_o_tempo_salvo(self):
        await self.voz(1); self.andar(20); await self.salvar()
        self.ligar(); await self.voz(1, mutado=True); await self.cog.on_ready(); self.andar(60)
        await self.voz(None); self.assertEqual(self.total(), 3)

    async def test_salvar_junto_com_a_saida_nao_paga_duas_vezes(self):
        await self.voz(1); self.andar(20)
        await asyncio.gather(self.salvar(), self.voz(None), self.salvar())
        self.ligar(); await self.cog.on_ready()
        self.assertEqual((self.total(), sql("SELECT * FROM call_sessoes")), (3, []))

    async def test_erro_ao_creditar_guarda_o_tempo_para_depois(self):
        await self.voz(1); self.andar(20); await self.salvar()
        with mock.patch.object(voice_xp, "somar_xp", banco_travado):
            await self.voz(None)
        self.assertEqual(self.total(), 0)
        await self.cog.on_ready(); self.assertEqual(self.total(), 3)

    async def test_paga_e_avisa_cada_nivel_mesmo_sem_permissao_no_canal(self):
        self.jogador(); await self.voz(1); self.andar(600); await self.voz(None)
        nivel, flingers = sql("SELECT nivel, flingers FROM usuarios")[0]
        self.assertEqual((nivel, flingers, len(self.canal.enviadas)), (5, 40, 4))
        self.canal.falhar = lambda k: erro_http(50013, 403)
        await self.voz(1); self.andar(600); await self.voz(None); self.assertEqual(self.total(), 240)

    async def test_aviso_so_menciona_com_o_ping_ligado(self):
        for ping in (True, False):
            with self.subTest(ping=ping):
                sql("DELETE FROM usuarios"); self.jogador(); self.canal.enviadas.clear()
                set_modulo_ativo(GUILD, "levelup_ping", ping)
                await self.voz(1); self.andar(600); await self.voz(None)
                texto = str(self.canal.enviadas[0])
                self.assertEqual(self.membro.mention in texto, ping)
                self.assertIn(self.membro.mention if ping else self.membro.display_name, texto)


class TestAnonimo(TesteBot):
    async def enviar(self, destino, quebrar_confirmacao=False):
        i = Interacao()
        if quebrar_confirmacao:
            async def quebra(*_, **__):
                raise erro_http()
            i.followup.send = quebra
        cog = novo_cog(utility.UtilityCog)
        await tentar(utility.UtilityCog.anonimo.callback(cog, i, destino, "oi", None))
        return i

    async def test_cobranca(self):
        self.jogador(flingers=100); destino = Pessoa(2)
        await self.enviar(destino); self.assertEqual((self.carteira(), len(destino.dms)), (75, 1))
        await self.enviar(destino, quebrar_confirmacao=True)      # entregue: não devolve
        self.assertEqual((self.carteira(), len(destino.dms)), (50, 2))
        destino.dm_fechada = True
        self.assertIn("devolvidos", (await self.enviar(destino)).texto); self.assertEqual(self.carteira(), 50)

    async def test_sem_saldo(self):
        self.jogador(flingers=24); destino = Pessoa(2)
        await self.enviar(destino); self.assertEqual((self.carteira(), destino.dms), (24, []))
