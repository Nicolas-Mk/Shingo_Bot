"""
Criptografia do texto das mensagens guardadas para o Markov.

A chave fica em CHAVE_MENSAGENS, no .env, fora do banco e dos backups. Sem ela o texto gravado
não pode ser lido. Para criar uma: python -m utils.cripto
"""
import os
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

VARIAVEL = "CHAVE_MENSAGENS"


class ChaveAusente(RuntimeError):
    """A chave não está no .env ou não é válida."""


@lru_cache(maxsize=1)
def _fernet(chave: str) -> Fernet:
    try:
        return Fernet(chave)
    except ValueError:
        # "from None": o erro original não acrescenta nada e a chave não deve aparecer no console
        raise ChaveAusente(f"{VARIAVEL} no .env não é uma chave válida.") from None


def _cifra() -> Fernet:
    chave = os.getenv(VARIAVEL, "").strip()
    if not chave:
        raise ChaveAusente(f"Falta {VARIAVEL} no .env.")
    return _fernet(chave)


def conferir_chave() -> None:
    """Lança ChaveAusente se não der para criptografar."""
    _cifra()


def criptografar(texto: str) -> str:
    return _cifra().encrypt(texto.encode("utf-8")).decode("ascii")


def descriptografar(cifrado: str) -> str | None:
    """Texto original, ou None se foi gravado com outra chave ou está corrompido."""
    try:
        return _cifra().decrypt(cifrado.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        return None


if __name__ == "__main__":
    print(Fernet.generate_key().decode())
