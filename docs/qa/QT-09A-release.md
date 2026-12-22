# QT-09A — Instalação da interface Qt para uso diário

**Data:** 21/12/2026. **Executor:** claude-code (agent-impl). A revisão cabe a outro runner.

**Autorização do operador (21/12/2026):** "instalar a interface nova assim que a QT-04C for aprovada (baixar os componentes, preparar seus dados reais e trocar o atalho)". A QT-04C foi aprovada no evento 1068.

Esta tarefa antecipa parte da QT-09R, que continua aberta (ver Limites).

## O que foi instalado

| Item | Local |
|---|---|
| App novo, copiado do projeto como aprovado no evento 1068 | `~/.local/opt/down-youtube-app-qt` (hashes em `MANIFESTO.sha256`) |
| Ambiente Python, com as versões testadas no projeto (PySide6-Essentials 6.12.1) | `~/.local/opt/down-youtube-venv-qt` (lista em `versoes.txt` do app) |
| Volta: dados, lançador e atalho anteriores, e o instalador | `~/.local/opt/down-youtube-volta` |
| Dados da versão nova | `~/.youtube_transcriber/v2` |

- O lançador `~/.local/bin/youtube-transcriber` sem argumentos abre a interface Qt; com `--antiga`, a interface Tkinter do app novo, com os mesmos dados. O atalho tem a ação "Abrir a interface antiga".
- `main.py` não mudou nesta tarefa: o padrão do código continua Tkinter. Só o lançador escolhe a interface Qt.
- O app anterior, em `~/.local/opt/down-youtube-app`, não foi alterado.
- Nada foi commitado; a cópia vem do diretório de trabalho da branch `gui-perf`.

## Comandos

```
~/.cache/down-youtube-bench/instalacao/instalar.sh --executar
~/.local/opt/down-youtube-volta/instalar.sh --desfazer     # volta, com o app fechado
```

## Resultados

- `pip check` sem conflitos; a interface abriu em dados vazios antes de qualquer troca.
- Contagens iguais antes e depois: 187 vídeos, 151 transcrições, 209 itens de histórico, 2 mensagens de chat e 3 revisões. `integrity_check`: ok. Trabalhos: 54 concluídos, 5 com falha, 1 cancelado, como antes.
- Bancos antigos com o mesmo SHA-256 de antes, agora em modo 444. O banco dentro da cópia de segurança tem o mesmo hash.
- App anterior com o mesmo hash de antes.
- Atalho real aberto numa tela virtual com `gio launch`: janela `youtube-transcriber`, biblioteca real com miniaturas. `--antiga` abriu a interface Tkinter.
- Transcrição curta com o ambiente instalado, em dados isolados: placa 0 confirmada como CUDA0 e CPU forçada, ambas concluídas.

## Ensaio anterior, em cópia dos dados e outra pasta pessoal

- Instalar, abrir as duas interfaces, recusar a volta com o app aberto, voltar e abrir o app anterior. Dois ciclos completos; lançador, atalho e bancos idênticos aos originais, inclusive as permissões.
- Duas falhas provocadas: sem PySide6, nada foi trocado e as pastas novas saíram; morto logo depois de criar `v2`, o atalho antigo ficou e a volta funcionou.

## Limites

- Continuam na QT-09R: app anterior e versão abaixo de `min_writer_schema` tentando gravar por interface, CLI e API; cancelamento entre dois processos com o ambiente instalado; modo portátil.
- Não foram exercitados na versão instalada: download do YouTube, chat e memória com o Ollama.
- A volta foi ensaiada, não executada na instalação real. O que for feito na versão nova não aparece na antiga depois da volta; fica guardado em `v2-desfeito-<data>`.
- QT-08C e QT-09 ainda não foram feitas. Mudanças futuras do projeto só chegam ao app instalado com nova instalação.
