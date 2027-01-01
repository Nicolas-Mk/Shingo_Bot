"""
V040 — Formato de cada mangá (mal_manga_info.formato), para pontuar light novel diferente.

Usa os nomes do MAL: manga, manhwa, manhua, light_novel, novel, one_shot, doujinshi...
NULL = ainda desconhecido. O tracker preenche a cada ciclo; para o que já estava no banco,
rode scripts/preencher_formatos.py.
"""
import sqlite3


def upgrade(conn: sqlite3.Connection):
    colunas = {r[1] for r in conn.execute("PRAGMA table_info(mal_manga_info)")}
    if "formato" not in colunas:
        conn.execute("ALTER TABLE mal_manga_info ADD COLUMN formato TEXT")
    conn.commit()
