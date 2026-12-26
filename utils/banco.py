"""Gravações no usuarios.db que não podem se perder (pagamentos e devoluções)."""
import asyncio
import sqlite3

from utils.erros import erros


async def gravar_com_retentativa(acao: str, func, *args) -> bool:
    """
    Roda uma gravação fora do event loop e tenta de novo se o banco estiver
    travado. Retorna False (e registra o erro) se não conseguiu de jeito nenhum.
    """
    erro = None
    for tentativa in range(3):
        if tentativa:
            await asyncio.sleep(2)
        try:
            await asyncio.to_thread(func, *args)
            return True
        except sqlite3.Error as e:
            erro = e
    erros.registrar(erro, f"{acao}: NÃO GRAVADO depois de 3 tentativas")
    return False
