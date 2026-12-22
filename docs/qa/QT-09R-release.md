# QT-09R: atualização do app instalado e proteção dos dados

**Data:** 21/12/2026. **Executor:** claude-code (agent-impl).

**Autorização do operador (21/12/2026):** "execute as 3 até done, você deve fazer tudo", sobre QT-09, QT-09R e QT-10. A instalação inicial foi feita na QT-09A; esta tarefa cobre o que ela deixou aberto e leva ao app instalado a QT-08C e a QT-09.

## Instalação

| Item | Resultado |
|---|---|
| Comando | `~/.local/opt/down-youtube-volta/instalar.sh --atualizar`, com o app fechado |
| Cópia de segurança | dados `v2`, app e lançador anteriores em `~/.local/opt/down-youtube-volta/antes-20261221-235919`; a cópia dos dados foi extraída e conferida antes da troca |
| App | 130 arquivos iguais ao projeto como aprovado no evento 1088; hashes em `MANIFESTO.sha256` |
| Dados | já preparados em `v2` desde a QT-09A; bancos com os mesmos hashes e contagens antes e depois (187 vídeos, 151 transcrições, 209 itens de histórico, 2 mensagens, 3 revisões); `integrity_check`: ok |
| Interfaces | o atalho abre a Qt e `--antiga` abre a Tkinter, conferidos em tela virtual com os dados reais |
| Padrão no código | Tkinter; quem escolhe a Qt é o lançador. A troca é da QT-10 |

O instalador ganhou `--atualizar` e `--versao-anterior` (volta ao app anterior com os dados de agora). `--desfazer` continua voltando a antes da QT-09A.

## Ensaios antes de instalar

Tudo em cópias dos dados reais, com outra pasta pessoal.

### Quem não pode gravar não grava

Em cada caso foi plantado um trabalho na fila e um parado no meio. Depois, foram tentados inserir, pegar, cancelar, recuperar e configurar. Os 317 itens comparados, entre arquivos e conteúdo dos bancos, ficaram idênticos.

| Caminho | App anterior, com os dados já preparados | Versão nova em banco que exige escritor 7 |
|---|---|---|
| CLI | recusa todas as gravações | recusa com aviso claro; listar funciona |
| API | o servidor não sobe | o servidor não sobe |
| Camada usada pelas interfaces | recusa as cinco operações | recusa as cinco operações |
| Interface Tkinter | não abre | avisa que não pode iniciar o banco |
| Interface Qt | não existe nesse app | avisa "Banco em modo somente leitura" |

- O app anterior recusa com erro técnico (`attempt to write a readonly database`), sem mensagem amigável, porque não conhece a proteção. Nem a leitura funciona nele enquanto o banco antigo estiver protegido.
- A API do app anterior rodou com o ambiente Python novo: o ambiente dele não tem o FastAPI.
- O preparo dos dados recusa quando há trabalho em execução no banco antigo.

### Cancelar trabalho de outro processo, com o Whisper ativo

| Quem executa | Quem cancela | Até parar | Whisper restante |
|---|---|---|---|
| CLI | CLI | 0,8 s | 0 |
| API | CLI | 0,8 s | 0 |
| CLI | API | 0,8 s | 0 |
| Interface Qt | CLI | 0,8 s; a tela mostrou "Cancelado." | 0 |

Nenhuma transcrição parcial foi salva, e nenhum trabalho ficou em execução.

### Versão ativa entre as duas interfaces

Tkinter mostra a versão ouvida → Qt ativa a legenda → Tkinter mostra a legenda → Qt volta à ouvida → Tkinter mostra a ouvida.

### Preparo e volta

| Modo | Preparo | Volta ao app anterior |
|---|---|---|
| Convencional | contagens iguais, banco antigo idêntico e em modo 444 | abre a interface e lista a biblioteca |
| Portátil (`portable.flag`) | sem preparar, recusa; a simulação não grava; contagens iguais em `data/v2`; nada criado na pasta pessoal | abre a interface e lista a biblioteca |

### Instalador

Instalar, tentar atualizar com o app aberto (recusado), atualizar, voltar à versão anterior (app idêntico) e desfazer: lançador, atalho e dados idênticos aos originais, inclusive as permissões.

## Suíte completa

O código é o mesmo da QT-09, aprovado no evento 1088; vale a rodada registrada em `gui-qt-validation.md`: 1069 aprovados com PySide6 e 789 sem, com uma recusa intermitente já explicada lá. Esta tarefa não muda código do projeto.

## Limites

- O preparo dos dados e a atualização podem recusar por causa de um processo passageiro de outro programa (visto com o `apport`). Nada é gravado, e basta repetir; a atualização já tenta três vezes.
- O ambiente Python não muda na atualização: se as versões do projeto mudarem, ela recusa e pede instalação nova.
- `--versao-anterior` e `--desfazer` foram ensaiados, não executados na instalação real.
- Se o processo que executa for morto à força, o Whisper continua até outro processo recuperar o trabalho. A recuperação é coberta por `test_job_cancel_contract`.
