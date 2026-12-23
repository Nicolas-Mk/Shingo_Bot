"""
Busca ano e gêneros no AniList para todos os animes/mangás de mal_snapshots.

Uso (na raiz do bot, depois da migration):
    python scripts/sync_anilist_info.py
    python scripts/sync_anilist_info.py --tipo manga --intervalo 6
    python scripts/sync_anilist_info.py --refazer-sem-ano

Pode interromper (Ctrl+C) e rodar de novo: continua de onde parou.
"""
import argparse
import asyncio
import sqlite3
from datetime import datetime, timezone

import aiohttp

ANILIST_API = "https://graphql.anilist.co"
LOTE = 50  # o AniList devolve até 50 mídias por página

QUERY = """
query ($ids: [Int], $type: MediaType, $page: Int) {
  Page(page: $page, perPage: 50) {
    pageInfo { hasNextPage }
    media(idMal_in: $ids, type: $type) {
      idMal
      seasonYear
      startDate { year }
      genres
    }
  }
}
"""


def pendentes(conn, tipo: str, refazer_sem_ano: bool) -> list[str]:
    extra = "OR i.ano IS NULL" if refazer_sem_ano else ""
    rows = conn.execute(
        f"""
        SELECT DISTINCT s.item_id
        FROM mal_snapshots s
        LEFT JOIN mal_{tipo}_info i ON i.{tipo}_id = s.item_id
        WHERE s.tipo = ? AND (i.anilist_sync_em IS NULL {extra})
        """,
        (tipo,),
    ).fetchall()
    return [str(r[0]) for r in rows if str(r[0]).isdigit()]


async def requisitar(session, variaveis: dict, intervalo: float) -> dict:
    """Uma requisição, respeitando o intervalo e repetindo em 429/5xx/timeout."""
    for tentativa in range(6):
        await asyncio.sleep(intervalo)
        espera = min(300, 10 * 2 ** tentativa)
        try:
            async with session.post(
                ANILIST_API, json={"query": QUERY, "variables": variaveis}
            ) as resp:
                if resp.status == 200:
                    return (await resp.json())["data"]["Page"]
                if resp.status == 429:
                    espera = int(resp.headers.get("Retry-After", 60)) + 5
                elif resp.status < 500:
                    raise RuntimeError(f"AniList {resp.status}: {await resp.text()}")
                print(f"  status {resp.status}, aguardando {espera}s")
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            print(f"  erro de rede ({e!r}), aguardando {espera}s")
        await asyncio.sleep(espera)
    raise RuntimeError("AniList não respondeu após várias tentativas. Rode de novo mais tarde.")


def salvar(conn, tipo: str, ids: list[str], midias: list[dict]):
    agora = datetime.now(timezone.utc).isoformat()
    por_id: dict[str, dict] = {}
    for m in midias:
        # um idMal pode aparecer em mais de uma entrada: junta os dados
        d = por_id.setdefault(str(m["idMal"]), {"ano": None, "generos": set()})
        d["ano"] = d["ano"] or (m.get("startDate") or {}).get("year") or m.get("seasonYear")
        d["generos"].update(m.get("genres") or [])

    with conn:  # um commit por lote
        for item_id in ids:
            d = por_id.get(item_id, {"ano": None, "generos": set()})
            # UPSERT: não apaga o estudios_sync_em que já existe
            conn.execute(
                f"""
                INSERT INTO mal_{tipo}_info ({tipo}_id, ano, anilist_sync_em)
                VALUES (?, ?, ?)
                ON CONFLICT({tipo}_id) DO UPDATE SET
                    ano = excluded.ano, anilist_sync_em = excluded.anilist_sync_em
                """,
                (item_id, d["ano"], agora),
            )
            for nome in d["generos"]:
                conn.execute("INSERT OR IGNORE INTO mal_generos (nome) VALUES (?)", (nome,))
                conn.execute(
                    f"INSERT OR IGNORE INTO mal_{tipo}_generos ({tipo}_id, genero_id) "
                    "SELECT ?, id FROM mal_generos WHERE nome = ?",
                    (item_id, nome),
                )


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--db", default="usuarios.db")
    p.add_argument("--tipo", choices=["anime", "manga", "todos"], default="todos")
    p.add_argument("--intervalo", type=float, default=4.0, help="segundos entre requisições")
    p.add_argument("--refazer-sem-ano", action="store_true")
    args = p.parse_args()

    conn = sqlite3.connect(args.db, timeout=30)  # espera se o bot estiver escrevendo
    tipos = ["anime", "manga"] if args.tipo == "todos" else [args.tipo]

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        for tipo in tipos:
            ids = pendentes(conn, tipo, args.refazer_sem_ano)
            print(f"{tipo}: {len(ids)} pendentes")

            for inicio in range(0, len(ids), LOTE):
                lote = ids[inicio:inicio + LOTE]
                midias, pagina = [], 1
                while True:
                    dados = await requisitar(
                        session,
                        {"ids": [int(i) for i in lote], "type": tipo.upper(), "page": pagina},
                        args.intervalo,
                    )
                    midias += dados["media"]
                    if not dados["pageInfo"]["hasNextPage"]:
                        break
                    pagina += 1

                salvar(conn, tipo, lote, midias)
                achados = len({m["idMal"] for m in midias})
                print(f"  {inicio + len(lote)}/{len(ids)} ({achados}/{len(lote)} encontrados)")

    conn.close()
    print("Concluído.")


if __name__ == "__main__":
    asyncio.run(main())