# Interface PySide6: contratos técnicos

Tarefa `QT-01` · 15/12/2026 · Código em `97c634c` · Plano: [PLAN-gui-qt.md](../plans/PLAN-gui-qt.md) · Equivalência: [gui-qt-equivalencia.md](gui-qt-equivalencia.md)

Regras que valem para todas as telas, para a CLI e para a API. Nada aqui está implementado. Os nomes de tabelas, colunas e módulos novos são os que as tarefas QT-02 devem criar.

Revisado após o parecer do GPT (REV-01 a REV-14) e a segunda revisão (evento 709 do ESAA). "Testado" indica ensaio em banco ou pasta temporários; o código do app não mudou.

## 1. Camadas

1. `gui_qt/` mostra estado e dispara ações. Não importa `database`, não executa SQL, rede nem subprocessos.
2. `app/` contém as regras. Não importa Qt nem Tkinter.
3. `gui_qt/bridge.py` executa serviços em segundo plano e devolve o resultado por sinais. Resposta de uma tela fechada ou de um pedido substituído é descartada.
4. **Tkinter, durante a transição:** Fila, cancelamento e confirmação passam a usar os serviços da QT-02, com ajuste mínimo. Sem isso, as duas interfaces divergiriam ao se alternarem. A Biblioteca do Tkinter também respeita a versão ativa (seção 8), porque continuará em uso depois que o Qt criar comparações. As demais telas Tkinter não mudam.

## 2. Dados de desenvolvimento e app instalado

**Problema reproduzido.** O app instalado em `~/.local/opt/down-youtube-app` usa o mesmo banco. `database.py`, `claim_next_queued_job` pega qualquer trabalho `queued`, e `app/jobs.py`, `_default_process_job` trata tipo desconhecido como link. Num banco temporário, um trabalho de conversão foi pego, tratado como link e encerrado como `done` sem converter nada.

**Regras de isolamento**

1. `config.py` aceita a variável `YT_TRANSCRIBER_DATA_DIR`. Desenvolvimento e testes sempre a definem. Não usar `portable.flag` para isso: ele depende da pasta atual e muda a forma como os caminhos são gravados.
2. Com a variável definida, ficam dentro dela: banco principal; banco, corpus, manifesto e fila da memória; miniaturas, temporários, backups, pasta de saída, modelos e componentes baixados.
3. Uma cópia do banco real traz caminhos absolutos de produção. Por isso, no modo isolado, toda gravação, troca ou exclusão passa por uma verificação única em `config.py` que recusa destino fora da pasta, depois de resolver links simbólicos. `output_dir` externo é substituído pela subpasta padrão, com aviso.
4. Ler mídia, modelos e executáveis de fora é permitido. Atualizar ou remover, não. A única gravação externa aceita é a exportação para um destino escolhido pelo usuário naquele momento.

**Regras de compatibilidade**

5. Cada trabalho tem `kind` e `contract_version`. O programa mantém um registro dos executores que realmente possui, e só pega trabalhos cujo par está nele. Conhecer o nome `convert` não basta.

| Trabalho | Versão | Executor registrado | Pode pegar |
|---|---:|---|---|
| Transcrição | 1 | Sim | Sim |
| Transcrição | 2 | Não | Não |
| Transcrição | 2 | Sim | Sim |
| Conversão | 2 | Não | Não |
| Conversão | 2 | Sim | Sim |
| Desconhecido | Qualquer | Não | Não |

6. O que não pode ser pego permanece na fila como "precisa de versão mais nova". `_default_process_job` recusa tipo desconhecido com erro explícito, nunca como link.

**Pasta de dados própria**

7. A versão nova usa `~/.youtube_transcriber/v2/`, ou `data/v2/` no modo portátil, para banco, memória, miniaturas e backups. O app instalado hoje não conhece esse caminho e não alcança nenhum desses arquivos: não executa, cancela, recupera, insere nem grava configurações ali. Só a pasta de mídia continua comum. No modo portátil, os caminhos relativos de mídia continuam partindo da pasta do app, e não de `data/`.
8. Sem `YT_TRANSCRIBER_DATA_DIR` e sem a pasta `v2`, se houver dados antigos, a versão nova não abre nem migra nada: explica e indica o comando de preparação. Assim, executar o código do repositório por engano não toca nos dados reais.
9. O comando de preparação, usado só na instalação, exige todos os processos do app fechados e nenhum trabalho em execução. Ele faz backup verificado, copia banco e memória para uma pasta provisória, migra, confere e só então a renomeia para `v2`. Falha em qualquer passo deixa tudo como estava.
10. Em seguida, marca o banco antigo como somente leitura. Ele fica como cópia daquela data, e o app antigo não grava nele dados que depois ficariam separados.

**Testado** em cópias temporárias, com as funções do código atual: inicializar, gravar configuração, inserir, pegar, cancelar e excluir falharam no banco antigo protegido, e os dois bancos permaneceram idênticos. Na prática, o app antigo deixa de abrir. O teste dos programas completos é da QT-09R.

**Entre versões novas**

11. A tabela `app_meta` guarda `min_writer_schema`, a menor versão de esquema autorizada a gravar. `_connect` confere o valor a cada abertura. Abaixo dele, abre o banco em modo somente leitura (`mode=ro`, testado) e pede atualização. Isso vale para todas as escritas, não só para a fila.
12. Um app abaixo da versão do banco, mas ainda autorizado, usa-o sem migrar nem rebaixar.

**Uma só instalação antes da troca.** Nenhuma versão entre a QT-02A e a QT-09 é instalada, porque a proteção só fica completa com as quatro partes da QT-02. O app atual segue com o próprio banco até a QT-09R, que instala interface, CLI e API juntas e prepara os dados reais com autorização do operador. Até lá, fila nova e conversões existem só nos dados de desenvolvimento.

## 3. Trabalho, lote e fila

**Problema.** `gui/app.py`, `start_queue_items` envia a fila inteira a `create_batch_job`, que cria um único trabalho. Não há como reordenar, pausar entre itens nem ter opções por item.

**Decisão:** um trabalho por mídia. `jobs` passa a ser a única fonte da fila; `queue` fica como registro antigo, só para leitura.

### Colunas novas em `jobs`

| Coluna | Uso |
|---|---|
| `kind` | `transcribe` (padrão) ou `convert`. **QT-02A** |
| `contract_version` | 1 para registros antigos, 2 para novos. **QT-02A** |
| `executor_pid`, `executor_started_at` | Identidade do processo executor: número e instante de início. **QT-02A** |
| `child_pid`, `child_started_at` | Identidade do grupo de subprocessos em uso. **QT-02C** |
| `batch_id` | Lote de origem; nulo para CLI, API e itens avulsos |
| `position` | Ordem entre os pendentes |
| `attempt` | Número de tentativas |
| `outcome` | `transcribed`, `caption`, `converted`, `skipped_duplicate`, `skipped_no_caption`, `migrated` |
| `cancel_requested_at` | Pedido de cancelamento. **QT-02A** |
| `paused_at` | Item pausado pelo usuário durante o download |
| `legacy_queue_id` | Origem na tabela `queue`; único, evita migração dupla |

As colunas sem indicação nascem na QT-02B, e `app_meta` na QT-02A. Tabela nova `batches`: `id`, `title`, `state` (`active`, `paused`, `cancelled`), `created_at`.

### Estados

| Estado | Significado |
|---|---|
| `draft` | Na fila, ainda não autorizado a iniciar. Novo |
| `queued` | Pode iniciar quando chegar a vez |
| `running` | Em execução por um processo |
| `done`, `failed`, `cancelled` | Encerrado. Só o executor grava, exceto para itens que nunca iniciaram |

Item ignorado termina como `done` com `outcome` próprio, e a tela mostra "Ignorado". "Cancelando", "Aguardando confirmação" e "Aguardando a vez" são situações mostradas na tela, não estados gravados.

### Regras

1. "Pôr na fila" cria `draft`. "Processar fila" passa os `draft` para `queued`, num lote. "Transcrever agora" cria `queued`.
2. A vez segue `position` e, em empate, `created_at`. Trabalhos de lote pausado e itens com `paused_at` são pulados.
3. Pausar impede o início do próximo item do lote e deixa o atual terminar. A pausa não afeta CLI nem API, porque `wait_job` ficaria esperando sem aviso.
4. Reordenar e editar opções só é permitido em `draft` e `queued`, numa transação que confere o estado.
5. Uma falha não interrompe o lote. Reprocessar cria outra tentativa do mesmo item e preserva o registro da anterior em `history`.
6. Cancelamento não conta como falha nem soma tentativa.
7. Playlist é resolvida antes de enfileirar, e cada vídeo vira um trabalho. Para CLI e API, `create_job(url=playlist)` continua criando um trabalho que processa a lista inteira, com o mesmo formato de resposta.
8. **Um trabalho por vez em todo o sistema**, transcrição ou conversão. Quem espera mostra "Aguardando a vez" e o motivo. Rever só com medição de temperatura e tempo.
9. "Limpar fila" remove `draft`, `queued` e itens pausados, após confirmação com a contagem. Não toca no item em execução nem nos encerrados, que seguem no Histórico. Hoje `clear_queue` apaga tudo, inclusive o item em andamento.
10. **Pausar o download ativo** encerra o download, guarda o parcial em pasta própria do trabalho, grava `paused_at` e devolve o item a `queued`. A vez é liberada. Retomar limpa `paused_at` e continua o parcial. Não soma tentativa e sobrevive ao reinício. Se o servidor não aceitar a retomada, avisar e recomeçar. Cancelar um item pausado é imediato e apaga o parcial.

### Pegar o próximo trabalho

**Problema reproduzido.** `app/jobs.py` conta os ativos numa consulta e `claim_next_queued_job` pega o trabalho em outra. Com oito processos e 20 ms de intervalo entre as duas, os oito iniciaram trabalhos ao mesmo tempo. O GPT obteve dois com dois processos.

1. Numa única transação `BEGIN IMMEDIATE`: conferir que não há `running`; conferir que não há manutenção; escolher o primeiro por ordem entre os compatíveis, não pausados e sem cancelamento; gravar `running`, executor e heartbeat. Nenhuma consulta anterior à transação decide a vez.
2. Como segunda barreira, um índice único parcial em `jobs(status)` para `status = 'running'` impede dois ativos no próprio banco. Antes de criá-lo, a migração resolve registros `running` antigos.
3. Na manutenção (restauração ou migração), a mesma transação confere que não há `running` e grava a marca em `app_meta`. Marca de processo que já não existe é removida.

**Testado:** com a transação única, oito processos e 40 rodadas, nunca houve mais de um ativo. O índice recusou o segundo.

### Recuperação

Heartbeat vencido não prova que o executor terminou. O notebook pode ter sido suspenso. A QT-02A já deixa de liberar a vez quando o executor existe ou quando há apenas um pedido de cancelamento. O restante desta seção, com os subprocessos, é da QT-02C.

| Situação | Como reconhecer | Ação |
|---|---|---|
| Executor encerrado | O processo com aquele número e início não existe | Encerrar subprocessos restantes e só então gravar `failed`, ou `cancelled` se havia pedido |
| Execução perdida no próprio app | O executor é este processo, mas a thread do trabalho não existe mais | Encerrar subprocessos e gravar `failed`, sem esperar o app fechar |
| Executor atrasado | O processo existe, heartbeat vencido | Não liberar a vez; mostrar "sem resposta há N min" e oferecer encerrar |
| Cancelamento pedido | `cancel_requested_at` preenchido | Seção 6 |

1. A recuperação roda em `BEGIN IMMEDIATE` e só altera o registro se executor e heartbeat ainda forem os observados.
2. Todo resultado, progresso e estado final é gravado com a condição de ainda ser o executor do trabalho. Na transcrição, a condição é conferida na mesma transação que salva o texto. Quem perdeu o trabalho encerra seus subprocessos e descarta o resultado.
3. Um subprocesso só é encerrado se número e instante de início coincidirem com os gravados, para não atingir outro programa.
4. Registro antigo sem identidade de executor segue a regra atual, por validade do heartbeat.

### Migração da fila

Roda numa transação, sem nenhum `running` de executor vivo. Se houver, adiar e avisar. Trabalhos `running` sem executor passam antes pela recuperação.

Uma linha de `queue` pode já estar dentro de um trabalho `batch` antigo. Por isso os lotes vêm primeiro:

| Origem | Resultado |
|---|---|
| `batch` em `queued` | Um trabalho por item, em `queued`, no mesmo lote e ordem. O lote antigo vira `cancelled` com `outcome` `migrated` |
| `batch` em `failed` ou `cancelled` | Não é recriado; vale o estado de cada linha em `queue` |
| `queue` em `pending` ou `failed`, ainda não criada acima | `draft` |
| `queue` em `processing` | `draft`, com aviso de interrupção |
| `queue` em `done` ou `skipped` | Não migra, mesmo se citada num lote antigo |

1. `legacy_queue_id` único garante um só caminho de execução por linha, inclusive se a migração for repetida.
2. `position` segue prioridade e data de entrada; `attempt` parte de `retry_count`.
3. O item interrompido pode já ter salvo a transcrição antes da queda. Ele volta com `on_duplicate` em `ask`, e por isso não é refeito sem pergunta.
4. Duas linhas com o mesmo link são dois pedidos, como hoje.
5. `queue` não é apagada. Voltar ao Tkinter da mesma versão não perde itens, pois ele usa o mesmo serviço.

## 4. Opções por trabalho

**Problema.** `app/jobs.py`, `create_job` guarda só `asr_audio_preprocess`. O resto vem de `core/worker.py`, `_get_current_config` na hora da execução.

`options_json` na versão 2 guarda os valores efetivos no momento de enfileirar:

| Grupo | Campos |
|---|---|
| Texto | `text_source`, `caption_language`, `on_duplicate` (`ask`, `skip`, `reprocess`) |
| Whisper | `language`, `model_path`, `model_size`, `model_mtime`, `device` (`auto`, `cpu`, `gpu:N`), `device_required`, `threads`, `beam_size`, `best_of`, VAD, divisão, contexto e supressão |
| Mídia | `asr_audio_preprocess`, `keep_audio`, `keep_video`, `video_max_height`, `video_best_quality`, `audio_best_quality`, `streaming` |
| Sessão | `cookie_source` (`file`, `browser`, `none`), `cookie_path` ou `browser_name` |
| Destino | `output_dir` |
| Conversão | `profile`, `operation` (`remux`, `transcode`, `extract`), `container`, `tracks`, codecs, resolução, FPS, qualidade, `sample_rate`, `channels`, `normalize` (`off` ou alvo em LUFS), `subtitles` (`none`, `copy`, `extract`), `hwaccel` (`off`, `auto`, encoder), `allow_reencode`, `on_collision` (`rename`, `fail`), `output_path` |

1. **Não são congelados**, por descreverem a máquina: caminhos do FFmpeg e do whisper-cli, endereço do Ollama e preferências de notificação.
2. **Cookies:** guardar só a referência, com o caminho do arquivo ou o nome do navegador escolhidos ao enfileirar. Trocar o caminho global não afeta o trabalho; renovar o conteúdo do mesmo arquivo vale para ele. O conteúdo nunca vai para banco, log ou histórico, e o caminho não aparece em log nem no Histórico.
3. Modelo ausente, ou com tamanho ou data diferentes dos gravados, gera erro claro e a opção de refazer com o modelo atual. Não trocar em silêncio.
4. `device=auto` pode repetir em CPU e registra o motivo. Com `device_required`, parar e pedir autorização. Erro de mídia ou de modelo não dispara nova tentativa em CPU.
5. Campo ausente ou `contract_version` 1 usa as configurações globais, e `asr_audio_preprocess` ausente continua `off`, como hoje.
6. CLI e API mantêm os parâmetros atuais e congelam as configurações globais ao criar o trabalho. Com isso, mudar uma preferência com o trabalho na fila deixa de afetá-lo, também na CLI e na API.
7. Nenhuma opção de conversão permite sobrescrever. `on_collision` só escolhe entre nome livre e falha. Sem `allow_reencode`, uma combinação que exigiria recodificar é recusada com explicação.

## 5. Progresso e log

1. Seguir a GUI-PERF-003 e a 004: dados em memória no processo executor e cópia no banco a cada heartbeat de 10 s e no estado final.
2. Trabalho de outro processo mostra "atualizado há N s".
3. Percentual só com medida real. Sem duração conhecida, mostrar atividade sem número.
4. Gravar a linha final do log antes do estado final, para que nenhuma tela encerre o acompanhamento cedo demais.

## 6. Cancelamento

**Problemas reproduzidos.** `app/jobs.py`, `cancel_job` grava `cancelled` na hora. Com o trabalho de outro processo ainda em execução, a contagem de ativos foi a zero e o próximo trabalho foi liberado. Além disso, `core/downloader.py` e `core/streaming_downloader.py` não consultam cancelamento.

1. Cancelar `draft` ou `queued` encerra na hora.
2. Cancelar `running` grava só `cancel_requested_at`. O estado continua `running`, e a vez não é liberada.
3. O executor consulta o pedido em memória e no banco, no máximo a cada 2 s, numa thread própria que não depende do andamento do trabalho.
4. **O yt-dlp passa a rodar em subprocesso próprio**, com progresso por linhas JSON. Só o gancho de progresso não basta: ele não é chamado durante a consulta de metadados, uma conexão parada ou a junção final. FFmpeg e whisper-cli já são subprocessos.
5. Cada execução usa um grupo de processos, para alcançar também o FFmpeg aberto pelo yt-dlp. Ao cancelar: pedir o término do grupo, aguardar e forçar até 10 s após o pedido ser visto. Prazo total: até 12 s. Depois limpar os temporários do item e gravar `cancelled`. O aceite é não restar subprocesso.
6. Executor encerrado ou atrasado: seguir a recuperação da seção 3.
7. Cancelar o lote marca `batches.state` e encerra os que não iniciaram. Resultados concluídos ficam.
8. Na API, `POST /v1/jobs/{id}/cancel` mantém rota e formato. Para trabalho em execução, a resposta pode trazer `running` com `cancel_requested_at` até a conclusão. Documentar a mudança; quem precisa do estado final deve consultar o trabalho.

## 7. Confirmação

Módulo `app/interactions.py`. Pedido: `id`, `job_id`, `kind` (`duplicate_url`, `duplicate_video`, `duplicate_audio`, `quality_above_limit`, `cpu_fallback`, `reencode_required`), dados para a mensagem, opções e validade.

1. A interface registra um atendente por processo **antes** de criar trabalhos. Isso elimina a corrida de `gui/app.py`, `start_local_file`, que liga a confirmação depois de o trabalho poder iniciar.
2. `answer(id, opção)` aceita a primeira resposta e devolve falso para as demais ou atrasadas.
3. O executor espera na própria thread. A janela nunca espera.
4. Cancelar o trabalho ou fechar o app libera a espera.
5. Em 600 s sem resposta, aplicar a opção segura: duplicado é ignorado; qualidade, CPU e recodificação são recusadas. O lote continua.
6. Sem atendente (CLI, API ou outro processo), aplicar a opção segura na hora e registrar o motivo.
7. Decisões previsíveis, como recodificar ou exceder a qualidade, devem ser perguntadas antes de enfileirar sempre que possível.

## 8. Origem do texto e versão ativa

**Problema.** `transcriptions` não registra se o texto veio de legenda ou do Whisper.

### Colunas novas em `transcriptions`

| Coluna | Uso |
|---|---|
| `source_kind` | `whisper` (padrão), `caption_author`, `caption_auto` |
| `source_language` | Idioma real da legenda |
| `comparison_group` | Liga os textos de uma comparação; nulo nos demais |
| `is_effective` | 1 por padrão; em um grupo, só um texto tem 1, garantido por índice único parcial (testado). Um gatilho impede excluir a ativa enquanto houver alternativa (testado) |

1. Cada origem é um registro próprio, com segmentos próprios. Uma nunca sobrescreve a outra.
2. Biblioteca, busca, totais, chat, exportação padrão, API e memória usam só `is_effective = 1`. O acesso por número continua mostrando qualquer registro.
3. Registros existentes ficam com `is_effective = 1`. Reprocessar continua criando outra transcrição visível, como hoje; só "Comparar" cria grupo.
4. Revisão por IA pertence ao registro de origem. Trocar a versão ativa não a apaga. Se a atual tiver revisão aprovada, avisar antes de trocar.
5. A troca muda os dois registros numa transação. Falha posterior na memória não desfaz a troca.
6. Cada conversa do chat permanece ligada à transcrição em que foi criada e mostra de qual versão é.
7. Legenda válida tem texto, tempos crescentes e o idioma pedido. Legenda automática precisa ter as repetições de linha removidas antes de salvar.
8. Duplicidade por link e por vídeo considera qualquer origem; duplicidade por áudio, só `whisper`.

### Memória

**Problema.** `core/rag_bridge.py`, `app_text_transcription_ids` seleciona todo registro com texto. Entre a troca e a reindexação, o chat poderia responder com a versão anterior.

1. Trocar versão, excluir, aprovar revisão ou voltar ao original grava o pedido em `rag_index_jobs` **na mesma transação** da mudança. A tabela já existe e fica no mesmo banco; não criar outra fila.
2. Pedido de remoção é gravado mesmo com a indexação automática desligada.
3. `remember` confere cada resultado no banco antes de usar e descarta transcrição excluída, não ativa ou com pedido pendente. O contexto do chat é montado só com os resultados aceitos, não com o texto pronto da CLI.
4. Com pedido pendente, a tela mostra "Memória em atualização", e o chat daquele vídeo usa o texto completo da versão ativa.
5. Reindexar tudo, reconciliar e remover órfãos respeitam `is_effective`.

### Excluir uma versão

| Caso | Comportamento |
|---|---|
| Versão não ativa | Exclui só ela; a ativa não muda |
| Versão ativa, com alternativa | Perguntar: ativar a outra e excluir esta, excluir todas ou cancelar |
| Todas as versões | Confirmação própria, com a lista do que será removido |

Troca e exclusão ocorrem numa só transação. Revisões e conversas da versão removida vão com ela, e a confirmação informa quantas são. O serviço recusa excluir a ativa sem a escolha; nunca deixa um grupo sem versão ativa.

**Acessos diretos.** A regra fica em `database.py`, e não só no serviço, porque o Tkinter, a CLI e a memória consultam esse módulo:

1. `get_all_transcriptions`, `search_transcriptions`, `get_transcription_stats`, `get_used_transcriptions_count` e `app_text_transcription_ids` consideram só `is_effective = 1`. Busca por duplicidade e acesso por número continuam vendo todas.
2. `delete_transcription` aceita a versão a ativar, troca e exclui na mesma transação. Sem essa escolha, recusa a ativa que tenha alternativa, com erro próprio. O gatilho cobre qualquer outro caminho.
3. `gui/tabs/library_tab.py`, `_delete_selected` mostra esse caso e oferece ativar a outra versão e excluir a atual, ou cancelar. Excluir todas fica na interface Qt.

**Teste exigido, Qt → Tkinter → Qt:** criar uma comparação; no Tkinter, ver só a ativa e excluí-la com a troca; no Qt, encontrar a outra ativa, uma só entrada na memória e nenhum grupo sem versão ativa.

## 9. Conversão e Histórico

**Problema.** `history` foi feita em torno de `video_id` e não guarda operação, perfil nem tamanho.

Colunas novas em `history`, todas opcionais: `operation` (`transcribe` por padrão ou `convert`), `job_id`, `input_path`, `details_json` (perfil, codecs, duração e tamanhos).

1. Conversão não cria registro em `videos` nem em `transcriptions`, e não aciona a memória.
2. Cada item convertido gera uma linha no Histórico, com resultado ou motivo da falha. `get_history` já aceita `video_id` vazio; o título passa a ser o nome do arquivo.
3. "Limpar histórico" apaga só registros. Nunca apaga mídia.
4. **Reprocessar:** transcrição de link cria novo trabalho com o link. Arquivo local e conversão usam `input_path` e, na conversão, o mesmo perfil com outro nome de saída. Sem link nem arquivo de origem, a ação fica desativada com o motivo.

### Operações

| Operação | O que faz | Validação |
|---|---|---|
| Remultiplexação | Troca o contêiner e preserva as faixas | Argumentos com `-c copy`; mesmos codecs, faixas e duração |
| Transcodificação | Recodifica áudio ou vídeo | FFprobe e os critérios abaixo |
| Extração | Separa faixas, com cópia quando o formato permite | Só as faixas pedidas |

Se a remultiplexação atende ao pedido, ela é a sugestão. Recodificar exige `allow_reencode`.

| Característica | Como validar |
|---|---|
| Contêiner, codecs, faixas e resolução | FFprobe |
| FPS | FFprobe, taxa média; informar taxa variável na origem |
| Duração | FFprobe; diferença de até 0,5 s ou 0,5%, o que for maior |
| Qualidade pedida | Argumentos efetivos e parâmetros do encoder; o FFprobe não a comprova |
| Normalização | Medir o resultado com o FFmpeg; até 1 LU do alvo |
| Legendas extraídas | Conteúdo não vazio e tempos crescentes |
| Cópia sem recodificar | Argumentos e comparação dos dados das faixas, quando o contêiner não os altera |
| Aceleração | Log do encoder realmente usado |

As tolerâncias são valores iniciais, a confirmar na QT-05B e na QT-05D.

### Execução do FFmpeg

Vale a seção E do plano, com uma correção. A opção `-n` recusa um arquivo temporário já criado. Então:

1. **Antes de enfileirar**, testar na pasta de destino, com arquivos próprios, se ela aceita publicação atômica sem sobrescrita. Repetir o teste antes de executar. Sem esse recurso, recusar o destino e pedir outra pasta. Não há alternativa por cópia, que deixaria um arquivo parcial visível com o nome final.
2. Criar no destino uma pasta temporária exclusiva do trabalho, com um código aleatório gravado nela e no trabalho. O FFmpeg escreve só ali.
3. Executar com `-nostdin`, `-n` e `-progress pipe:1`, lendo progresso e erros sem bloquear.
4. Validar o resultado com o FFprobe e gravar no trabalho a identidade do arquivo (dispositivo e inode, ou equivalente no Windows), além do nome final pretendido.
5. Publicar numa operação única que **falha se o nome existir**: `os.link`; se a pasta não aceitar links, `renameat2` com `RENAME_NOREPLACE` no Linux ou `renamex_np` com `RENAME_EXCL` no macOS; `os.rename` no Windows. Se o nome existir, escolher outro ou falhar, conforme `on_collision`.
6. Origem e destino iguais são recusados por comparação do arquivo real, o que cobre links simbólicos e vários nomes para o mesmo arquivo.
7. Conferir espaço livre antes e tratar disco cheio durante a execução. O tamanho estimado é informativo.

**Limpeza e recuperação.** Um caminho registrado não prova que o arquivo é do app.

| Encontrado | Ação |
|---|---|
| Pasta temporária real, com o código do trabalho | Apagar |
| Pasta sem o código, com outro código ou trocada por link | Não tocar; registrar aviso |
| Arquivo final com a identidade gravada | A publicação terminou: concluir o trabalho e limpar o temporário |
| Arquivo final com outra identidade | É de terceiros: não tocar e publicar com outro nome, ou falhar |

O nome final nunca é apagado pela limpeza.

**Testado** em disco (`ext4`) e em memória, com `os.link` e `renameat2`: seis processos e 30 rodadas com um só vencedor; arquivo alheio e link simbólico preservados na colisão; arquivo próprio reconhecido depois de uma queda simulada. Com `os.link`, 40 interrupções forçadas deixaram o nome final ausente ou completo. Windows, macOS e volumes sem links não foram testados.

**Testes exigidos:** dois processos com o mesmo destino; destino criado ou trocado por terceiros durante a conversão; interrupção antes, durante e depois da publicação; volume sem publicação atômica recusado antes de converter; origem igual ao destino, por link simbólico e por outro nome; pasta temporária substituída; recuperação após queda.

## 10. Biblioteca e configurações

1. `app/library.py` pagina e filtra no SQL, devolve o total e usa campos nomeados, sem depender da posição das colunas.
2. Idioma é normalizado na leitura: `portuguese` e `pt` são o mesmo. Os registros não são reescritos.
3. Excluir uma transcrição remove revisões, conversas, mensagens e traduções na mesma transação. Não ativar chaves estrangeiras globalmente sem antes verificar o banco.
4. Salvar configurações usa uma transação única (GUI-PERF-007).
5. Restaurar backup usa a manutenção da seção 3. A cópia validada é gravada no banco em uso pela API de backup do SQLite, em vez de trocar o arquivo: **testado**, uma conexão já aberta passou a ver os dados restaurados, e a marca de manutenção sai junto. Não ativar WAL: em teste anterior, a troca do arquivo com conexão aberta falhou sem avisar.
6. Um banco restaurado de versão antiga passa pela migração antes do uso.
7. **Apagar mídia:** a mesma mídia pode servir a várias transcrições. Mostrar quais a usam e pedir confirmação com a lista. Os textos permanecem, sem os botões de abrir mídia. Mídia usada por trabalho na fila ou em execução não pode ser apagada.

### Limites de imagens e tarefas auxiliares

Valores iniciais propostos na revisão, a ajustar com medição na QT-06B.

| Recurso | Limite |
|---|---:|
| Cargas de miniatura simultâneas | 2 |
| Cache de imagens em memória | 64 MiB |
| Cache em disco | 256 MiB |
| Itens por página | 50 |
| Consultas de prévia simultâneas por tela | 1 |
| Espera após digitar na busca | 250 ms |

O cache em disco descarta o item usado há mais tempo. Com um trabalho em execução, não gerar quadros pelo FFmpeg: usar cache, miniatura remota ou capa reserva e deixar a geração para depois.

## 11. Esquema e reversão

1. Todas as mudanças só acrescentam tabelas e colunas, com valor padrão. Nenhuma coluna é removida ou renomeada.
2. A versão fica em `PRAGMA user_version`, conforme a GUI-PERF-002. A migração roda uma vez, em transação, após backup verificado.
3. **Reverter para o Tkinter da mesma versão:** sem perda.
4. **Reverter para o app instalado anterior:** ele volta ao banco antigo, depois de desfeita a marca de somente leitura. O que foi criado em `v2` não aparece nele, mas `v2` é preservada. Entre versões novas, o procedimento é concluir ou cancelar os pendentes e restaurar o backup, aceitando perder o que veio depois dele.

## 12. Compatibilidade a testar

| Caso | Esperado |
|---|---|
| Trabalho antigo `url`, `local` e `batch` na fila | Executa como hoje |
| Banco antigo com itens em `queue` | Migrados uma vez, inclusive os presos em `processing` |
| Linha de `queue` também citada em lote antigo na fila | Um único trabalho |
| Oito processos disputando a vez, sincronizados | Nunca mais de um `running` |
| Executor suspenso além da validade | Vez não é liberada; nenhum resultado duplicado |
| App anterior à QT-02A, com interface, CLI e API | Não alcança `v2` e não grava no banco antigo; os dois bancos e a memória ficam idênticos |
| Versão nova abaixo de `min_writer_schema` | Só leitura: pegar, cancelar, recuperar, inserir e configurar são recusados |
| Código novo sem a variável e sem `v2` | Não abre nem altera dados |
| Preparação interrompida em cada passo | Dados antigos intactos e utilizáveis |
| Comparação criada no Qt e excluída no Tkinter | Uma versão ativa, sem duplicata na memória |
| Cópia do banco real no modo isolado | Nenhum arquivo fora da pasta muda |
| `cli jobs create`, `status`, `list`, `cancel` e `library list` | Mesmos comandos e saída; campos novos só acrescentados |
| Rotas atuais da API | Mesmos campos; cancelamento conforme a seção 6 |
| Dois processos no mesmo banco | Um trabalho por vez, cancelamento cruzado efetivo |
| Sem PySide6 instalado | Tkinter, CLI e API funcionam |
