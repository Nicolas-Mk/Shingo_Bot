# Shingo-Bot

Bot de Discord em português: economia (flingers), jogos, níveis, acompanhamento de listas do MyAnimeList/AniList, quests e raids de anime e mangá. discord.py 2.7, Python 3.13, SQLite, Windows. Roda com `python main.py` na raiz.

Este arquivo é um mapa: diz onde cada coisa fica e o que não dá para perceber lendo um arquivo só. Para valores (preços, prazos, chances), leia as constantes no topo do módulo; não confie em número copiado aqui. Ao mudar algo descrito abaixo, atualize este arquivo.

## Regras de trabalho

- Responder em português do Brasil. Nomes, comentários e mensagens do código também são em português.
- **Não commitar nem criar branch sem pedido.** O dono testa na prática com o bot ligado e commita depois. É normal haver muitos arquivos modificados.
- O bot costuma estar rodando nesta mesma pasta. Mudança só vale depois de reiniciar; não encerre o processo dele.
- `usuarios.db` é o banco real, de produção. Para consultar: `sqlite3.connect("file:usuarios.db?mode=ro", uri=True)`. Nunca escrever nele em teste ou script sem pedido.
- Rodar `python -m tests` depois de qualquer mudança. Bug corrigido ganha um teste.
- Os `.py` do bot usam CRLF: preserve o fim de linha de cada arquivo.

## Decisões que parecem erro, mas são de propósito

- Tracker manda **2 itens por imagem** (`ITENS_POR_IMAGEM`): com mais, a visualização no Discord piora.
- Carteira pode ficar negativa ao falhar um roubo.
- No jankenpon, o desafiante aposta só da carteira; o desafiado usa carteira e depois banco.
- Item usado da loja não volta ao estoque.
- Relatório mensal é tentado do dia 1 ao 3 (`ULTIMO_DIA_TENTATIVA`), para o caso de o bot estar desligado no dia 1.

## Estrutura

`main.py` roda as migrations, carrega 26 cogs com `add_cog` em `setup_hook` (cog novo precisa ser registrado ali), sincroniza os comandos e instala o tratador de erros. Segredos no `.env`: `DISCORD_TOKEN`, `MAL_CLIENT_ID`, `GIPHY_API_KEY`, `WEATHER_API_KEY`, `CHAVE_MENSAGENS` (criptografia; perder ou trocar a chave torna ilegíveis as mensagens já guardadas). Bibliotecas além do discord.py incluem `cryptography`.

### Geral
| Arquivo | Conteúdo |
|---|---|
| `cogs/config_cog.py` | `/config_canal`, `/modulo`. `get_config`/`set_config` (tabela `guild_config`, só inteiros), `modulo_ativo` (sem registro = ligado). Listas `CANAIS_VALIDOS` e `MODULOS_VALIDOS` |
| `cogs/economy.py` | Saldo, banco, roubo, trabalho, gerador (desafio de digitação). `transacao()` para operações de dinheiro |
| `cogs/loja.py` | Loja, categorias em árvore, inventário, transferência. Itens de sistema (`ITENS_SISTEMA`) são criados em todos os servidores, com compra única e efeito automático: slot de quest (`quest_slots_extras`) e background do perfil (`perfil_backgrounds`). Ícones validados por `_parece_emoji` |
| `cogs/games.py` + `views/blackjack_view.py`, `views/jankenpon_view.py` | Jogos: o cog guarda cooldowns e partidas; as views têm regras e dinheiro |
| `cogs/user_profile.py`, `cogs/voice_xp.py` | Registro, perfil, XP por mensagem e por call. O tempo de call em andamento é salvo em `call_sessoes` a cada minuto e retomado no `on_ready` |
| `cogs/utils/perfil_utils.py` | `/perfil` em imagem no estilo do Discord (background só na faixa do topo; o resto usa a cor predominante dele, `cor_do_corpo`), com fontes reserva para emoji e japonês/coreano, e envio do background |
| `cogs/utils/radar_utils.py` | Gráfico hexagonal do `/perfil`, com os números da lista vinculada (`ler_lista`). Escala fixa (`CHEIO_*`, `FAIXA_*`), não comparada com os outros |
| `cogs/utils/badges_utils.py` | Badges do perfil (`BADGES`, `conceder`, tabela `perfil_badges`) |
| `utils/niveis.py` | Regra única de XP: custo de cada nível, recompensa em flingers e `somar_xp` (todo ganho de XP passa por aqui) |
| `cogs/utility.py` | Clima, `/anonimo`, `/lupagom`, call cheia, links do X |
| `cogs/manutencao.py` | Uma vez por dia: cópia do banco em `Documents/backup` (guarda `COPIAS_GUARDADAS`) e, só com a cópia pronta, limpeza de `mensagens` (ficam as `HISTORICO_LIMITE` mais recentes por servidor, que é o que o Markov lê) |
| `cogs/markov_cog.py`, `cogs/help_cog.py` | Frases aleatórias; `/ajuda` (comando novo deve ser incluído em `HELP_CATEGORIAS`; um teste acusa os que faltam) |

### MyAnimeList
| Arquivo | Conteúdo |
|---|---|
| `cogs/mal_tracker.py` | Arquivo maior e mais delicado: APIs, sync, detecção, ciclo e comandos. Ver "Ciclo do tracker" |
| `database/mal_repo.py` | Todo o acesso às tabelas `mal_*` do acompanhamento (usuários, avatares, capas, filtros, fila, snapshots, progresso). Outros cogs importam daqui, não do tracker |
| `views/mal_views.py` | Telas dos comandos `/mal_*` |
| `utils/mal_comum.py` | Fontes (MAL/AniList), status, rótulos e fuso `BRASILIA` |
| `cogs/mal_visual.py` | Toda a geração de imagem dos cards (Pillow); o do perfil fica em `perfil_utils.py` |
| `cogs/mal_easter_eggs.py` | Reações especiais. Novo: subclasse de `EasterEgg` + `EASTER_EGGS_REGISTRADOS` |
| `cogs/mal_mensal.py`, `cogs/resumo_mes.py` | Ranking mensal automático e resumo individual, ambos sobre `mal_progresso_historico`. O resumo também compara notas com as dos outros do servidor (`MIN_OUTRAS_NOTAS`). Na pontuação, mangá sem volume no mês conta pelos capítulos (`CAPITULOS_POR_VOLUME`) e novels têm peso próprio (`PESOS_POR_FORMATO`). Só o loop automático premia (`premiar_mes`): flingers para o top 10 e badges, uma vez por mês em cada servidor (`mal_mensal_premios`) |
| `cogs/utils/titulos_utils.py` | `obter_titulos`: títulos dos rankings, com cache em `mal_titulos`. Buscar 50 títulos no MAL leva ~13 s, então os novos vêm do AniList em lote e são trocados pelos do MAL em segundo plano |
| `cogs/mal_lookup.py`, `mal_top_anime.py`, `mal_top_manga.py`, `mal_estudios_cog.py` | Busca de títulos e rankings do servidor |

### Quests, pedidos e raids
Anime e mangá têm tabelas espelhadas. As raids já têm base única; nas quests e nos pedidos os arquivos ainda são espelhados: **uma correção em um quase sempre vale para o outro.** Diferenças: anime mede em `minutos`, mangá em `volumes`; roleta e duo só existem em anime.

| Arquivo | Conteúdo |
|---|---|
| `cogs/anime_quest.py`, `manga_quest.py` | Quest pessoal: oferta, reroll, filtros pagos, cooldown, pagamento. Cogs `QuestCog`, `MangaQuestCog` |
| `cogs/anime_pedido.py`, `manga_pedido.py` | Pedido publicado de tempos em tempos; o primeiro a clicar leva. Cogs `PedidoGuildaCog`, `MangaPedidoCog` |
| `cogs/utils/raid_base.py` | Raid mensal por votação, igual para os dois tipos: `RaidBase` (cog), `RaidBanco` (tabelas) e `ConfigRaid` (valores padrão) |
| `cogs/anime_raid.py`, `manga_raid.py` | Só o que muda na raid: configuração (`CFG`), queries, regras próprias e comandos. Cogs `RaidCog`, `MangaRaidCog` |
| `cogs/anime_roleta.py`, `cogs/mural.py`, `cogs/modificadores.py` | Indicar anime a alguém; listar quests; comandos dos modificadores |
| `cogs/utils/anime_utils.py`, `manga_utils.py` | Base comum: constantes, recompensa (`_calcular_oferta`, `_calcular_oferta_manga`), limite (`_max_quests`), contas (`_resolver_conta`), sorteio no AniList (`AnimeUtils`, `MangaUtils`), visual do card. O de mangá reaproveita o de anime |
| `cogs/utils/duo_utils.py` | Aceitar em dupla (tudo ou nada) |
| `cogs/utils/conclusao_utils.py` | Card de conclusão e emoji por origem |
| `cogs/utils/modificadores.py` | Gênero e temas da semana (2 de `TEMAS_GERAIS` + 3 das outras tags), década sazonal: multiplicam o peso no sorteio |

### Apoio
- `utils/erros.py`: tratamento central de erros. `utils/banco.py`: `gravar_com_retentativa`.
- `utils/cripto.py`: criptografa o texto da tabela `mensagens`, que não guarda autor nem canal. Nunca gravar esse texto aberto.
- `utils/ui_v2.py`, `utils/ranking_view.py`: componentes visuais reutilizáveis.
- `database/user_manager.py`: `UserManager` (registro e `adicionar_flingers`), importado via `database/db_manager.py`.

### Ignorar
Fora de uso ou avulsos: `cogs/cinecringe.py` e `cogs/insult_cog.py` (comentados), `cogs/aplicar_sync_quests.py`, `cogs/mal_favoritos.py`, `cogs/init.py`, `scripts/`, `dist/`, `*.bak`.

## Ciclo do tracker

`MalTrackerCog.monitorar_loop` roda de hora em hora; `/mal_relatorio` usa o mesmo caminho (`verificar_guild`). Os dois passam por `_executar_ciclo`, sempre com `_lock_ciclo`:

1. **Detecção**, uma vez por usuário, com MAL e AniList em paralelo (dentro de cada fonte, um usuário por vez): `_detectar_mudancas_usuario` busca os itens recentes e compara com `mal_snapshots`. As mudanças, já filtradas por servidor, vão para a fila `mal_cards_pendentes`.
2. **Recompensas**: chama `conferir_quests`/`conferir_raids` dos cogs em `COGS_DE_RECOMPENSA`, que pagam antes de o card ser montado, para "+X flingers" sair junto do "Completou".
3. **Relatório** por servidor no `canal_mal`. Card só sai da fila depois de enviado; os que falham são tentados no ciclo seguinte e vencem em `VALIDADE_CARD_PENDENTE`.
4. Recompensa que ficou sem card é anunciada à parte (`anunciar_pagas`).
5. Dispara `mal_ciclo_concluido`; quests e raids também escutam esse evento.

Cuidados:
- Snapshots são **globais por usuário**, não por servidor. Por isso o ciclo manual percorre todos os servidores.
- A fila é gravada **antes** dos snapshots, sem `await` no meio: se o bot cair, a mudança é detectada de novo em vez de sumir.
- Usuário novo passa por um sync completo em segundo plano, com pausas longas. Sem linha em `mal_sync_estado`, a lista não é comparada (tudo pareceria novo).
- `None` da API significa falha, nunca "lista vazia".
- O MAL limita requisições por minuto pela internet inteira e, ao estourar, responde 307 para `/error.json`. Todo GET no MAL passa por `mal_get` (`utils/mal_api.py`), que controla o ritmo de todos os cogs juntos. **Medições na API real gastam a mesma cota do bot em produção.**
- `mal_progresso_mensal` é o acumulador do tracker: guarda só o último mês de cada item. `mal_progresso_historico` tem uma linha por item por mês, gravada na mesma transação; **relatórios leem dela**. Ao sair do tracker, esse progresso é preservado.
- `COGS_DE_RECOMPENSA` usa o nome das classes: renomear um cog de quest ou raid quebra o pagamento junto do card.

## Estados

- **Quest** (`anime_quests`, `manga_quests`): `oferecida` → `aceita` → `completa` | `vencida` | `abandonada`; ou `recusada`/`expirada` sem aceite. `origem`: `pessoal`, `guilda`, `roleta` (só esta não ocupa vaga).
- **Sorteio de quest**: sequência só sai se o usuário tem o prequel na lista; `dropped` e "planejo" não contam como vistos.
- **Pagamento de quest**: exige `completed` no snapshot, atualizado depois do aceite e dentro do prazo. `dropped` abandona a quest.
- **Pedido**: `aberto` → `aceito` | `expirado`. Um aberto por servidor. Aceitar cria uma quest com origem `guilda`.
- **Raid**: a pool do ciclo recebe sugestões e votos; no fim, o mais votado vira raid `aberta` (inscrições) → `encerrada`. Quem se inscreveu ainda recebe depois disso. Não ocupa vaga de quest.
- Nas raids, `banco.pool_aberta(guild_id)` devolve a pool; `banco.pool_por_apurar(pool_id)` diz se ela ainda precisa de apuração. Não confundir.

## Banco

- `username = ? COLLATE NOCASE` em `mal_snapshots` só com `item_id` junto: sozinho, anula o índice (a raid levava 12 s). Para nome digitado, usar `SQL_GRAFIAS_DA_CONTA` (`anime_utils.py`).
- Caminho relativo `usuarios.db`: depende da pasta em que o bot foi iniciado.
- `usuarios` tem chave (`id`, `guild_id`): saldo, banco, XP e nível são por servidor. `flingers` é a carteira. `xp` é só o que sobrou dentro do nível; o acumulado é `xp_total`.
- `mal_usuarios` liga conta do MAL/AniList (`fonte`) ao Discord (`discord`) em cada servidor. O limite é uma conta por pessoa em cada servidor (checado em `salvar_usuario` e `trocar_dono`), mas há cadastros antigos com duas: o código deve aceitar os dois casos.
- `mal_snapshots`, `mal_progresso_mensal`, `mal_progresso_historico` e `mal_sync_estado` são por `username` + `tipo` (`anime`/`manga`), sem servidor.
- `mal_manga_info.formato` guarda o formato com os nomes do MAL (`manga`, `manhwa`, `light_novel`...), gravado pelo tracker a cada ciclo; `NULL` = desconhecido. `scripts/preencher_formatos.py` preenche os antigos pelo AniList.
- Mudança de esquema: novo `migrations/V0NN__descricao.py` com `upgrade(conn)`, número em sequência. Roda sozinho ao iniciar. Nunca editar migration já aplicada.

## Padrões a seguir

**Dinheiro**
- Conferir saldo e debitar na mesma transação (`BEGIN IMMEDIATE`), com `UPDATE ... SET flingers = flingers - ?`. Nunca ler, somar em Python e gravar.
- Responder com `defer` antes de cobrar: interação expirada não pode custar nada ao usuário.
- Se a mensagem ou o card falhar depois da cobrança, desfazer. Pagamentos e devoluções usam `gravar_com_retentativa`.
- Marcar partida ou oferta como encerrada **antes** do primeiro `await`, para cliques simultâneos não pagarem duas vezes.
- Em lote, `try` por item: um erro não pode esconder os que já foram pagos.

**Publicar no Discord e gravar**: se o registro falhar depois do envio, apagar a mensagem.

**Erros**
- `from utils.erros import erros` e `erros.registrar(e, "o que estava fazendo", guild=...)`. Não usar `print(e)` nem `traceback`.
- Comandos, botões, listeners e loops já são registrados sozinhos. Situação prevista (DM fechada, mensagem apagada) não é erro.
- Task solta: `erros.vigiar(asyncio.create_task(...), "ação")`.
- `tasks.loop` morre de vez com exceção não tratada: colocar `@erros.loop_resistente` logo abaixo de `@tasks.loop`.

**Discord**
- SQLite e Pillow bloqueiam: em código `async` novo, usar `asyncio.to_thread`.
- Botões que sobrevivem ao reinício (pedidos, raids, pool) têm `custom_id` fixo, `timeout=None` e `bot.add_view` no `cog_load`. Não mudar o `custom_id`.
- Limites que já causaram bug: 25 opções por menu, 1024 por campo, 6000 por embed, 4000 em Components V2, 100 comandos globais.
- Número digitado pelo usuário: validar com `isdecimal()`, não `isdigit()` (aceita "²").

## Testes

```
python -m tests              # todos, ~25 s
python -m tests raids        # só arquivos com "raids" no nome
python -m tests -v
```

`unittest` puro, sem instalar nada. Cada teste usa um banco temporário criado pelas migrations, e a internet é bloqueada: pode rodar com o bot ligado.

- `tests/base.py`: `TesteBot` (`jogador()`, `saldo()`, `carteira()`, `trocar()` para simular), `sql()`, `Interacao`, `Pessoa`, `Canal`, `novo_cog()`, `erro_http()`, `banco_travado`.
- `tests/midia.py`: títulos falsos e `na_lista()`. Quests e raids têm uma classe base que roda os mesmos testes para anime e mangá.
- Comando: `Cog.comando.callback(cog, interacao, ...)`. Loop: `Cog.loop.coro(cog)`.
- `test_integridade.py` carrega o `main.py` inteiro sem conectar e acusa função duplicada e nome indefinido.
- Não cobrem: Discord real, respostas reais do MAL/AniList, aparência das imagens.
