#!/usr/bin/env python3
"""
Sincroniza a verificação das quests (anime_aleatorio) com o ciclo do MAL Tracker.

PROBLEMA
  O AnimeAleatorioCog conferia as quests num loop próprio (a cada 60 min) e o MAL Tracker
  atualizava os snapshots e postava os cards no loop dele (a cada 1 h). Como os relógios
  não andam juntos, o card "fulano completou X" podia sair no chat até ~1 h antes de a
  recompensa da quest ser paga.

O QUE FAZ  (3 edições em anime_aleatorio.py, 1 em mal_tracker.py)

  mal_tracker.py — no FIM de monitorar_loop, depois dos cards já postados:

      await asyncio.gather(*[processar_guild(guild) for guild in self.bot.guilds])
      + self.bot.dispatch("mal_ciclo_concluido")

  anime_aleatorio.py
    1) A constante INTERVALO_VERIFICACAO_MIN (60) vira INTERVALO_FALLBACK_MIN (180): o loop
       passa a ser só uma rede de segurança (tracker descarregado/travado).
    2) __init__ ganha  self._lock_verificacao = asyncio.Lock()
    3) O corpo do antigo loop vira o método _verificar_e_avisar (código INTACTO), chamado por
       _rodar_verificacao (que usa o lock) a partir de:
         - um listener do evento "mal_ciclo_concluido"  -> roda logo após cada ciclo do tracker
         - o loop verificar_quests (rede de segurança)

  Ordem no chat: primeiro os cards de atualização, em seguida o aviso "concluiu a quest".

USO
  python aplicar_sync_quests.py [anime_aleatorio.py] [mal_tracker.py] [--simular]

  Sem argumentos usa cogs/anime_aleatorio.py e cogs/mal_tracker.py. Com --simular só mostra o
  diff, sem gravar nada. Ao gravar, cria um .bak ao lado de cada arquivo. Se algum trecho não
  for encontrado exatamente uma vez, NADA é gravado (os dois arquivos são validados antes).
  É idempotente: rodar de novo detecta que já foi aplicado e não muda nada.
"""
import argparse
import ast
import difflib
import re
import shutil
import sys
from pathlib import Path

MARCADOR_ANIME = "on_mal_ciclo_concluido"
MARCADOR_TRACKER = 'self.bot.dispatch("mal_ciclo_concluido")'

# ---------------------------------------------------------------- anime_aleatorio.py
CONST_NOVA = '''# Rede de segurança da verificação de quests. O normal é conferir logo depois de cada ciclo do
# MAL Tracker (evento "mal_ciclo_concluido"), assim a recompensa chega junto com o aviso de
# atualização no chat. Este intervalo só vale se o tracker estiver descarregado ou travado;
# com o tracker funcionando, essa conferência não acha nada novo.
INTERVALO_FALLBACK_MIN = 180'''

INIT_ANTIGO = "        self.view_pedido: PedidoGuildaView | None = None\n"
INIT_NOVO = (
    "        self.view_pedido: PedidoGuildaView | None = None\n"
    "        self._lock_verificacao = asyncio.Lock()  # uma conferência de quests por vez\n"
)

LOOP_ANTIGO = '''    # ---- Verificação periódica ----
    @tasks.loop(minutes=INTERVALO_VERIFICACAO_MIN)
    async def verificar_quests(self):
        try:
            pagas, vencidas = await asyncio.to_thread(_verificar_quests)
'''
LOOP_NOVO = '''    # ---- Verificação das quests ----
    # Roda logo depois de cada ciclo do MAL Tracker (evento "mal_ciclo_concluido", disparado no
    # fim do monitorar_loop), com os snapshots já atualizados e os cards já postados: a
    # recompensa chega junto com o aviso de atualização, e não até uma hora depois.
    @commands.Cog.listener("on_mal_ciclo_concluido")
    async def _apos_ciclo_mal(self):
        await self._rodar_verificacao()

    # Rede de segurança: se o MAL Tracker estiver descarregado ou o loop dele travar, as quests
    # ainda são conferidas de tempos em tempos (INTERVALO_FALLBACK_MIN).
    @tasks.loop(minutes=INTERVALO_FALLBACK_MIN)
    async def verificar_quests(self):
        await self._rodar_verificacao()

    async def _rodar_verificacao(self):
        # lock: evita duas conferências ao mesmo tempo (evento + rede de segurança)
        async with self._lock_verificacao:
            await self._verificar_e_avisar()

    async def _verificar_e_avisar(self):
        try:
            pagas, vencidas = await asyncio.to_thread(_verificar_quests)
'''

# ---------------------------------------------------------------- mal_tracker.py
TRACKER_ANTIGO = "        await asyncio.gather(*[processar_guild(guild) for guild in self.bot.guilds])\n"
TRACKER_NOVO = (
    "        await asyncio.gather(*[processar_guild(guild) for guild in self.bot.guilds])\n"
    "\n"
    "        # Fim do ciclo: snapshots atualizados e relatório já postado. Avisa os outros cogs\n"
    "        # (o AnimeAleatorioCog confere as quests agora, para a recompensa sair junto com o\n"
    "        # card de atualização em vez de esperar o relógio próprio dele).\n"
    '        self.bot.dispatch("mal_ciclo_concluido")\n'
)


def _eol(texto: str) -> str:
    return "\r\n" if "\r\n" in texto else "\n"


def _trocar_unico(texto: str, antigo: str, novo: str, descricao: str) -> str:
    eol = _eol(texto)
    antigo, novo = antigo.replace("\n", eol), novo.replace("\n", eol)
    n = texto.count(antigo)
    if n != 1:
        raise ValueError(
            f"{descricao}: o trecho esperado apareceu {n}x (precisa ser exatamente 1). "
            "O arquivo pode ter sido alterado; aplique essa edição à mão (ver o topo deste script)."
        )
    return texto.replace(antigo, novo)


def patch_anime(texto: str) -> str:
    if MARCADOR_ANIME in texto:
        return texto  # já aplicado
    eol = _eol(texto)

    padrao = re.compile(r"^INTERVALO_VERIFICACAO_MIN[ \t]*=[ \t]*\d+[^\r\n]*", re.M)
    achados = padrao.findall(texto)
    if len(achados) != 1:
        raise ValueError(
            f"constante INTERVALO_VERIFICACAO_MIN: encontrada {len(achados)}x (precisa ser exatamente 1)."
        )
    novo_const = CONST_NOVA.replace("\n", eol)
    texto = padrao.sub(lambda _m: novo_const, texto, count=1)

    texto = _trocar_unico(texto, INIT_ANTIGO, INIT_NOVO, "__init__ (self.view_pedido)")
    texto = _trocar_unico(texto, LOOP_ANTIGO, LOOP_NOVO, "início de verificar_quests")

    restos = [i for i, l in enumerate(texto.splitlines(), 1) if "INTERVALO_VERIFICACAO_MIN" in l]
    if restos:
        raise ValueError(
            f"INTERVALO_VERIFICACAO_MIN ainda é usado nas linhas {restos}; troque por "
            "INTERVALO_FALLBACK_MIN (ou ajuste este script)."
        )
    return texto


def patch_tracker(texto: str) -> str:
    if MARCADOR_TRACKER in texto:
        return texto  # já aplicado
    return _trocar_unico(texto, TRACKER_ANTIGO, TRACKER_NOVO, "fim do monitorar_loop")


def main() -> int:
    ap = argparse.ArgumentParser(description="Sincroniza a verificação das quests com o ciclo do MAL Tracker.")
    ap.add_argument("anime", nargs="?", default="cogs/anime_random_cog.py")
    ap.add_argument("tracker", nargs="?", default="cogs/mal_tracker.py")
    ap.add_argument("--simular", action="store_true", help="só mostra o diff, não grava nada")
    args = ap.parse_args()

    alvos = [("anime_aleatorio", Path(args.anime), patch_anime), ("mal_tracker", Path(args.tracker), patch_tracker)]
    resultados = []  # (nome, caminho, original, novo)

    for nome, caminho, fn in alvos:
        if not caminho.is_file():
            print(f"✗ {nome}: arquivo não encontrado: {caminho}")
            return 1
        original = caminho.read_bytes().decode("utf-8")
        try:
            novo = fn(original)
            ast.parse(novo)  # garante que o resultado continua sendo Python válido
        except (ValueError, SyntaxError) as e:
            print(f"✗ {nome}: {e}\nNada foi gravado.")
            return 1
        resultados.append((nome, caminho, original, novo))

    for nome, caminho, original, novo in resultados:
        if novo == original:
            print(f"= {nome}: já estava aplicado, nada a fazer ({caminho})")
            continue
        if args.simular:
            diff = difflib.unified_diff(
                original.splitlines(keepends=True), novo.splitlines(keepends=True),
                fromfile=f"{caminho} (antes)", tofile=f"{caminho} (depois)", n=2,
            )
            sys.stdout.writelines(diff)
            print()
        else:
            shutil.copy2(caminho, f"{caminho}.bak")
            caminho.write_bytes(novo.encode("utf-8"))
            print(f"✓ {nome}: aplicado ({caminho}; backup em {caminho}.bak)")

    if args.simular:
        print("(simulação: nada foi gravado)")
    return 0


if __name__ == "__main__":
    sys.exit(main())