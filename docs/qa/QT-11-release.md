# QT-11: publicação no Git

**Data:** 22/12/2026. **Executor:** claude-code (agent-impl).

**Pedido do operador (21/12/2026):** "Adicione uma ultima tarefa que é a publicação no git, ao final revise o readme e faça o commit / push".

## O que vai no commit

As mudanças acumuladas desde `4f2240e` na branch `gui-perf`: GUI-PERF, QT-02 a QT-10 e esta tarefa. Um commit só, porque as tarefas alteraram os mesmos arquivos e nenhuma foi registrada em separado.

## Documentação revista

- **README:** relido inteiro contra o código depois da QT-10, sem novas mudanças.
- **`docs/guides/web-api.md`:** citava a interface Tkinter e não tinha o estado `draft`.
- **`docs/guides/youtube-long-term-memory.md`:** os caminhos apontavam para a pasta anterior à 4.0, que não é mais atualizada.

## Conferência antes de publicar

O repositório é público.

- Busca por chaves e tokens conhecidos (OpenAI, GitHub, AWS, Google, PyPI, Slack, chaves privadas) nos arquivos novos e alterados: nada encontrado.
- Nenhum e-mail pessoal nem caminho absoluto da pasta pessoal nos arquivos novos e alterados.
- Bancos, corpus, ambiente Python e o registro do ESAA seguem ignorados pelo `.gitignore`.

Deixados de fora:

| Item | Motivo |
|---|---|
| `.roadmap/write-requests/` | registro interno do ESAA; passa a ser ignorado |
| Relatório técnico sobre a parada do Codex Security, em `docs/qa` | documento interno, com custos e caminhos locais; continua só na máquina |

A branch vai ao `origin` sem juntar à `main`. O número do commit e a conferência em clone limpo ficam na revisão desta tarefa, porque o relatório faz parte do próprio commit.
