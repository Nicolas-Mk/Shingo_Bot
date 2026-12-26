"""
Porta única para a API do MyAnimeList: todo GET em api.myanimelist.net passa por `mal_get`.

O MAL limita as requisições por minuto, contando a internet inteira (não só o bot). Quem passa do
limite recebe HTTP 307 para /error.json em tudo por um tempo, e essa página nunca responde.
Como ciclo do tracker, estúdios, títulos e comandos usam a mesma cota, o ritmo é controlado aqui.

    async with mal_get(session, url, params=..., timeout=...) as resp:
        ...

Em comandos use `comando=True`: tem uma parte da cota reservada e não fica esperando. Se não
houver vaga, levanta ErroServicoExterno na hora, para o comando usar o AniList.
"""
import asyncio
import time
from collections import deque
from contextlib import asynccontextmanager

import aiohttp

from utils.erros import ErroServicoExterno

JANELA = 60                 # segundos em que as requisições são contadas
LIMITE = 57                 # máximo de requisições na janela (medido em 12/2026: o MAL bloqueia em ~60)
RESERVA_COMANDOS = 3        # parte do LIMITE que só comandos usam
PAUSA_BLOQUEIO = 10         # segundos sem requisições depois de um bloqueio
TENTATIVAS_BLOQUEIO = 9


class Ritmo:
    """Conta as requisições recentes e segura as que passariam do limite."""

    def __init__(self):
        self._feitas: deque[float] = deque()
        self._bloqueado_ate = 0.0

    def _espera(self, teto: int) -> float:
        """Segundos até haver vaga (0 = pode ir)."""
        agora = time.monotonic()
        while self._feitas and self._feitas[0] <= agora - JANELA:
            self._feitas.popleft()
        espera = self._bloqueado_ate - agora
        if len(self._feitas) >= teto:
            espera = max(espera, self._feitas[len(self._feitas) - teto] + JANELA - agora)
        return max(espera, 0.0)

    async def vaga(self, comando: bool):
        teto = LIMITE if comando else LIMITE - RESERVA_COMANDOS
        while espera := self._espera(teto):
            if comando:
                raise ErroServicoExterno("limite de requisições do MAL atingido")
            await asyncio.sleep(espera + 0.01)
        self._feitas.append(time.monotonic())

    def bloqueou(self):
        agora = time.monotonic()
        if agora >= self._bloqueado_ate:
            print(f"[MAL API] ⚠️  O MAL recusou por excesso de requisições ({len(self._feitas)} no último "
                  f"minuto), pausando {PAUSA_BLOQUEIO}s.")
        self._bloqueado_ate = agora + PAUSA_BLOQUEIO


ritmo = Ritmo()


@asynccontextmanager
async def mal_get(session: aiohttp.ClientSession, url: str, *, params: dict,
                  timeout: aiohttp.ClientTimeout, comando: bool = False):
    """GET no MAL dentro do limite. Se bloquear, espera e tenta de novo (comandos desistem na hora)."""
    for _ in range(1 if comando else TENTATIVAS_BLOQUEIO):
        await ritmo.vaga(comando)
        async with session.get(url, params=params, timeout=timeout, allow_redirects=False) as resp:
            if not 300 <= resp.status < 400:
                yield resp
                return
        ritmo.bloqueou()
    raise ErroServicoExterno("o MAL continua recusando por excesso de requisições")
