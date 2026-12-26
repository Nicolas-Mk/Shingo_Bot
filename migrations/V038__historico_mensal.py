"""
V038 — Histórico mensal (mal_progresso_historico): uma linha por título POR MÊS.

mal_progresso_mensal tem uma linha por título e recomeça do zero quando ele é tocado em outro
mês, apagando o anterior. Ela continua sendo o acumulador do tracker; o histórico recebe uma cópia
de cada gravação e é o que os relatórios leem. Começa com os meses que ainda não foram apagados.
"""
import sqlite3


def upgrade(conn: sqlite3.Connection):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mal_progresso_historico (
            username        TEXT    NOT NULL,
            mes_referencia  TEXT    NOT NULL,   -- "YYYY-MM"
            tipo            TEXT    NOT NULL,   -- 'anime' ou 'manga'
            item_id         TEXT    NOT NULL,
            watched_at      TEXT    NOT NULL DEFAULT '',
            episodios_mes   INTEGER NOT NULL DEFAULT 0,
            capitulos_mes   INTEGER NOT NULL DEFAULT 0,
            volumes_mes     INTEGER NOT NULL DEFAULT 0,
            completou_mes   INTEGER NOT NULL DEFAULT 0,
            duracao_ep_min  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (username, mes_referencia, tipo, item_id)
        ) WITHOUT ROWID
    """)
    conn.execute("""
        INSERT OR IGNORE INTO mal_progresso_historico
            (username, mes_referencia, tipo, item_id, watched_at, episodios_mes, capitulos_mes,
             volumes_mes, completou_mes, duracao_ep_min)
        SELECT username, mes_referencia, tipo, item_id, watched_at, episodios_mes, capitulos_mes,
               volumes_mes, completou_mes, duracao_ep_min
        FROM mal_progresso_mensal WHERE mes_referencia != ''
    """)
    conn.commit()
