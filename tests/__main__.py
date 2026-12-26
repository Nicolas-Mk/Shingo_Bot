"""
Roda todos os testes do bot. Na pasta do projeto:

    python -m tests                 todos
    python -m tests blackjack       só os arquivos com "blackjack" no nome
    python -m tests -v              mostra o nome de cada teste

Pode rodar com o bot ligado: os testes usam um banco temporário e não acessam a internet.
"""
import os
import sys
import unittest

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    for saida in (sys.stdout, sys.stderr):
        saida.reconfigure(encoding="utf-8", errors="replace")
    filtros = [a for a in sys.argv[1:] if not a.startswith("-")]
    padroes = [f"test_*{f}*.py" for f in filtros] or ["test_*.py"]

    suite = unittest.TestSuite()
    for padrao in padroes:
        suite.addTests(unittest.defaultTestLoader.discover(
            os.path.join(RAIZ, "tests"), pattern=padrao, top_level_dir=RAIZ))
    if not suite.countTestCases():
        print("Nenhum teste encontrado para:", ", ".join(filtros) or "test_*.py")
        return 1

    # buffer: o que o bot imprime só aparece nos testes que falharem
    resultado = unittest.TextTestRunner(verbosity=2 if "-v" in sys.argv else 1, buffer=True).run(suite)
    return 0 if resultado.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
