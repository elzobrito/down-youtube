# Plano: nova interface em PySide6

Tarefa `QT-01` · 15/12/2026 · Código em `97c634c`, branch `gui-perf` · [Equivalência](../spec/gui-qt-equivalencia.md) · [Contratos](../spec/gui-qt-contratos.md)

**Situação:** migração aprovada pelo operador em 15/12/2026, com o escopo completo da proposta v3, sem recursos adiados. A troca da interface padrão ainda exige aprovação própria, na QT-10. Nada foi implementado.

Este plano consolida a v3, preparada pelo Codex a partir das versões de Claude Code e da revisão do GPT. Esta versão incorpora o parecer do GPT, com os achados REV-01 a REV-14, e as quatro pendências da segunda revisão. Os originais ficam fora do repositório, em `~/desenvolvimento/down-youtube-qt-prototipo/`. Em divergência com a v3, vale este plano; em detalhe técnico, valem os contratos.

## Correções em relação à v3

| Ponto | Correção |
|---|---|
| Fila | Hoje toda a fila vira um só trabalho. Passa a haver um trabalho por mídia, agrupado em lote (contratos, seção 3) |
| App instalado | Usa o mesmo banco e executaria uma conversão como link. A versão nova passa a ter pasta de dados própria, que o app antigo não conhece; no desenvolvimento, dados isolados (seção 2) |
| Execução simultânea | Um trabalho por vez, transcrição ou conversão, com a espera visível (seção 3) |
| Histórico de conversões | `history` ganha colunas próprias (seção 9) |
| Origem do texto | Legenda e Whisper são registros separados, com uma versão ativa (seção 8) |
| Arquivo temporário do FFmpeg | `-n` recusa arquivo já criado; a publicação falha se o nome final já existir (seção 9) |
| Uso dos serviços pelo Tkinter | Obrigatório para fila, cancelamento e confirmação. A Biblioteca do Tkinter respeita a versão ativa (seções 1 e 8). Opcional no resto |
| Recursos novos antes da troca | Os grupos A a E existem só na interface Qt, aberta por opção explícita. O Tkinter recebe apenas correções |
| Cancelamento | Também não interrompe downloads hoje; passa a interromper (seção 6) |
| Vez de execução | Escolha do trabalho numa só transação, com barreira no banco (seção 3) |
| Memória após trocar a versão | Pedido gravado na mesma transação e versões inativas fora do chat (seção 8) |

**Whisper Studio:** o repositório de referência não declara licença (consulta ao GitHub em 15/12/2026). Usar as ideias; não copiar código, textos nem imagens sem autorização do autor. As ligações abaixo servem para consulta de comportamento.

## Fora do escopo

Player de vídeo ou áudio integrado, reprodução sincronizada, controles de reprodução e dependências `QtMultimedia` ou `QtMultimediaWidgets`. Biblioteca e Histórico mantêm **Abrir externamente**. Clicar no cartão abre a transcrição. O motor continua sendo o whisper.cpp, sem PyTorch.

## Decisão

Criar uma interface nova em PySide6, em `gui_qt/`, ao lado da atual. A interface Tkinter continua sendo a padrão até a nova cobrir todas as funções. Download, transcrição, fila, banco, CLI e API não mudam de tecnologia.

**Motivo:** o operador quer um visual moderno (menu lateral, área de entrada em destaque, cartões com miniatura). Com `customtkinter`, quase todas as telas também seriam refeitas, com limites em sombras, animação e listas longas. Se haverá reescrita, o Qt entrega mais por ela.

**O que esta troca não promete:** acelerar a transcrição. O ganho é visual e de organização. A responsividade depende das tarefas GUI-PERF, não da biblioteca.

## Fatos verificados

| Fato | Evidência |
|---|---|
| A interface atual tem cerca de 5.800 linhas | `gui/app.py` 607, `gui/tabs` 3.496, `gui/widgets` cerca de 1.180, `gui/themes` 509 |
| O processamento não depende de Tkinter | Fora de `gui/`, só testes e o ensaio de desempenho importam `tkinter` |
| A interface acessa banco e núcleo diretamente | As abas importam `database`, `core.*` e `utils.backup`; `app/library.py` cobre só parte da biblioteca |
| A API não basta para uma interface web | `api/main.py` expõe trabalhos e leitura da biblioteca, sem configurações, chat, fila ou revisão |
| A confirmação de reprocessamento bloqueia o worker | `gui/app.py`, `_confirm_action`: espera até 600 s pela resposta na interface |
| Há dados para os cartões | 152 de 186 vídeos têm link de miniatura e duração; a disponibilidade das imagens não foi testada |
| O inventário encontrou onze defeitos atuais | [Equivalência](../spec/gui-qt-equivalencia.md), seção 9 |
| A busca atual procura no texto, incluindo a revisão aprovada | `database.py`, `search_transcriptions`; o protótipo filtra só o título |
| PySide6 instala no ambiente atual | `PySide6-Essentials` 6.12.1 em Python 3.14; ambiente isolado com 262 MB |

## Acoplamentos a resolver antes das telas

| Problema | Evidência | Contrato |
|---|---|---|
| A tela da fila grava o estado e conta tentativas | `gui/tabs/queue_tab.py`, `update_status` | Seção 3 |
| Só a limpeza de áudio é congelada por trabalho | `app/jobs.py`, `create_job`; `core/worker.py`, `_get_current_config` | Seção 4 |
| Cancelar por outro processo libera a vez sem parar o executor | `app/jobs.py`, `cancel_job`; reproduzido | Seção 6 |
| A confirmação prende o worker por até 600 s | `gui/app.py`, `_confirm_action` | Seção 7 |

## Desempenho

O ensaio da GUI-PERF-001 mediu 191 s sem GUI e 347 s com GUI no áudio de 1.539 s, uma execução de cada, sempre sem GUI primeiro. A repetição abaixo usou as mesmas funções, em ordem alternada e banco temporário.

| Ordem | GUI | Whisper | CPU do Python | Frequência média da CPU | Temperatura CPU / GPU |
|---|---|---:|---:|---:|---:|
| 1 | Ligada | 154 s | 18,9 s | 1.368 MHz | 95 / 91 °C |
| 2 | Desligada | 262 s | 10,0 s | 841 MHz | 95 / 92 °C |
| 3 | Desligada | 322 s | 12,4 s | 816 MHz | 95 / 92 °C |
| 4 | Ligada | 358 s | 61,1 s | 817 MHz | 95 / 92 °C |

Os textos foram idênticos. O tempo cresceu a cada execução, com ou sem GUI, e a mais rápida foi com GUI. A ordem dos ensaios e a queda de frequência em temperatura alta dificultam isolar o efeito da interface. São quatro execuções com outros programas abertos: não provam que o custo da GUI é zero, mas não sustentam os 81%.

O custo de CPU da GUI existe, de 19 a 61 s de CPU do Python contra 10 a 12 s sem ela. As correções GUI-PERF-002 e 003 continuam necessárias, e trocar de biblioteca sem elas manteria boa parte desse custo.

## Alternativas

| Opção | Por que não é a indicada |
|---|---|
| Manter Tkinter e só corrigir | Menor custo e risco, mas não atende ao objetivo visual |
| customtkinter | Já instalado, porém exige refazer telas e mantém os limites do Tkinter |
| pywebview com HTML/JS | Exige ampliar a API e manter duas linguagens |
| Electron ou Tauri | Mesmo custo da anterior, mais outro ecossistema de empacotamento |

## Protótipo

Fica em `~/desenvolvimento/down-youtube-qt-prototipo`, fora do repositório. É referência visual, não base de código. Execute `./iniciar.sh`. Usa dados fictícios, não importa o app e não acessa o banco.

- **Desenhado:** Nova transcrição, com trabalho simulado, cancelamento e detalhes recolhíveis; Biblioteca com 1.000 itens e busca; temas claro e escuro.
- **Não desenhado:** Converter mídia, Fila, Histórico, Configurações, chat, revisão de transcrições e menu de ações dos cartões. "Pôr na fila" e "Abrir arquivo" estão desativados.
- **Medição sem tela real (offscreen):** abertura entre 0,36 e 0,47 s, incluindo a carga do Qt; atraso p95 de cerca de 11 ms num evento de 50 ms, com a lista rolando. O trabalho simulado terminou no início dessa medição, então ela não representa carga.
- **Limite da medição:** não se compara ao app atual. Faltam banco, miniaturas reais, rede e Whisper.

As capturas estão na pasta `capturas/` do protótipo.

## Arquitetura

1. **Telas** em `gui_qt/` só exibem estado e disparam ações. Não executam SQL, rede nem subprocessos.
2. **Serviços** em `app/`, sem dependência de Qt, concentram o que hoje está nas abas: biblioteca, fila, configurações, chat e revisões. O Tkinter passa a usar os de fila, cancelamento e confirmação, e sua Biblioteca respeita a versão ativa; os demais são opcionais para ele.
3. **Ponte** em `gui_qt/` executa serviços em segundo plano e devolve resultados por sinais. Só a thread principal altera widgets.
4. **Trabalhos** continuam em `app.jobs`. A tela lê progresso e log em memória, conforme GUI-PERF-003 e 004, e trata trabalhos de outro processo pela cópia do heartbeat (intervalo de 10 s mais o tempo de gravação).
5. **Confirmação** segue a seção 7 dos contratos; a tela mostra o pedido sem bloquear a janela.
6. **Biblioteca** alterna entre cartões e lista compacta e preserva a busca no conteúdo. As listas usam modelo e delegate, com carga em páginas. Miniaturas são baixadas em segundo plano, com limite de tamanho, cache em disco e imagem reserva.
7. **Desempenho na tela:** uma linha discreta mostra dispositivo, velocidade, tempo decorrido e restante; só com valores medidos (GUI-PERF-008 a 010). O resto fica nos detalhes.
8. **Escolha da interface:** opção explícita em `main.py`. Sem a opção, abre o Tkinter. Sem PySide6 instalado, a CLI, a API e o Tkinter seguem funcionando.

## Recursos selecionados do Whisper Studio

A referência é o [código do Whisper Studio em edf07128](https://github.com/Incorretos/whisper-studio/tree/edf07128b272fee69825e324dfb88cc8e5af736d). As ideias abaixo são adaptações para o YouTube Transcriber. Os grupos A a E indicam onde integrar e testar cada melhoria. A etapa e o teste de cada recurso estão na seção 10 da [equivalência](../spec/gui-qt-equivalencia.md).

### A · Entrada, download e fila

Referências · [Prévia, seleção e opções por item](https://github.com/Incorretos/whisper-studio/blob/edf07128b272fee69825e324dfb88cc8e5af736d/studio/ui/downloads.py#L138-L255) · [Processamento pelo yt-dlp](https://github.com/Incorretos/whisper-studio/blob/edf07128b272fee69825e324dfb88cc8e5af736d/studio/engine/jobs.py#L80-L93)

| Funcionalidade | Comportamento e aceite |
|---|---|
| Entrada de mídia | Aceitar links em várias linhas e arquivos arrastados. Exibir prévia estática com título, miniatura e duração. Cancelar a prévia não cria um trabalho. |
| Playlist | Selecionar todos, nenhum ou parte dos vídeos. Identificar duplicados e indisponíveis, contar a seleção e sinalizar durações desconhecidas. Enfileirar os itens válidos na ordem escolhida. |
| Opções por item | Preservar qualidade máxima e oferecer limites de 2160p, 1080p, 720p e 480p. Guardar pasta, formato, idioma, modelo, dispositivo, limpeza e retenção por item. Alterar as preferências depois de enfileirar não muda a execução. Nunca ultrapassar o limite escolhido sem aviso e consentimento. |
| Sessão | Manter arquivo de cookies e oferecer sessão de navegador compatível por escolha explícita. Gravar apenas a referência da sessão. Verificar que logs, histórico e trabalhos não expõem cookies. |
| Fila e pausa | Reordenar pendentes e pausar o início do próximo item. Oferecer pausa do download ativo apenas quando a retomada for confiável. Testar reinício, retomada indisponível e cancelamento durante pausa. Preservar os resultados já concluídos. |

### B · Aproveitamento de legendas

O [download de legendas pelo yt-dlp](https://github.com/Incorretos/whisper-studio/blob/edf07128b272fee69825e324dfb88cc8e5af736d/studio/engine/jobs.py#L175-L182) permite dispensar o reconhecimento de voz em parte dos trabalhos. Uma legenda válida precisa ter texto, tempos utilizáveis e o idioma solicitado.

| Escolha por item | Comportamento |
|---|---|
| Sempre transcrever com Whisper | Padrão atual, inclusive quando existe legenda. |
| Preferir legenda do autor | Se a legenda publicada não for utilizável, executar o Whisper. |
| Preferir legenda disponível | Tentar a publicada, depois a automática e por fim o Whisper. |
| Somente legenda | Se faltar uma legenda válida, indicar o motivo e seguir o lote sem executar o Whisper. |
| Comparar | Preservar a legenda e a transcrição local separadamente. Permitir escolher o texto ativo. Se faltar legenda, conservar a transcrição e avisar. |

Preservar origem, idioma e tempos separadamente das revisões por IA. Não substituir silenciosamente uma revisão aprovada. Respeitar a retenção de áudio e vídeo. Quando bastar a legenda e a retenção estiver desligada, dispensar a transferência da mídia.

**Aceite** — Testar legenda publicada, automática, ausente, inválida e em idioma diferente. Conferir os segmentos na exportação SRT/VTT e a versão usada pela busca, pelo chat e pelo RAG. Trocar a versão ativa não deve duplicar a indexação.

### C · Biblioteca e miniaturas

Combinar o [cache de capas](https://github.com/Incorretos/whisper-studio/blob/edf07128b272fee69825e324dfb88cc8e5af736d/studio/engine/covers.py#L75-L113) com o modelo paginado do protótipo. Tentar, em ordem, a imagem em cache, a miniatura remota, um quadro do vídeo local extraído pelo FFmpeg e a capa gráfica de reserva. Limitar memória e disco, deduplicar pedidos e invalidar a capa quando o arquivo mudar. Priorizar itens visíveis com um grupo limitado de tarefas de imagem, separado das operações gerais, seguindo o padrão de [tarefas e sinais Qt](https://github.com/Incorretos/whisper-studio/blob/edf07128b272fee69825e324dfb88cc8e5af736d/studio/ui/tasks.py).

Buscar por título, nome de arquivo e conteúdo, inclusive revisão aprovada. Oferecer copiar link, abrir pasta, abrir externamente, converter e transcrever novamente. Se faltar a mídia, manter leitura, revisões e exportação do texto. Distinguir remoção do registro de exclusão física.

**Aceite** — Testar rolagem rápida, cache cheio, arquivo substituído, tela fechada durante a carga e operação sem rede. Uma resposta atrasada não pode trocar a imagem do cartão errado.

### D · Central de diagnóstico, modelos e dispositivo

Inspirada na [tela de componentes](https://github.com/Incorretos/whisper-studio/blob/edf07128b272fee69825e324dfb88cc8e5af736d/studio/ui/updates.py), a seção de Configurações mostra o ambiente realmente aberto, caminhos, versões e último teste de yt-dlp, FFmpeg, FFprobe, whisper-cli, modelos, GPU, Ollama e RAG. Identificar o que é opcional em cada operação.

- Oferecer Automático, CPU e GPUs selecionáveis pelo binário. Mostrar separadamente a preferência e o backend confirmado. Em modo automático, registrar o motivo da nova tentativa em CPU quando a GPU falhar. Se a GPU foi exigida, pedir autorização antes de mudar. Preservar erros de mídia ou modelo.
- Gerenciar modelos compatíveis com whisper.cpp, tamanho, espaço necessário e teste de carregamento. Proteger o modelo em uso. Manter o motor existente sem acrescentar PyTorch.
- Separar consulta de versões de instalação. Exigir ação explícita para baixar ou atualizar. Conferir origem, integridade e funcionamento antes da substituição. Preservar a versão anterior se houver falha. Para componentes gerenciados externamente, indicar o método de atualização correspondente.

**Aceite** — Testar CPU forçada, CUDA confirmado, GPU indisponível, ausência de telemetria, modelo incompatível e atualização interrompida. A falta de Ollama ou do Whisper não deve impedir uma conversão local.

### E · Converter mídia com o próprio FFmpeg

**Fluxo de uso** — Entrar em **Converter mídia** no menu lateral, escolher ou arrastar um ou mais arquivos, conferir as faixas, selecionar perfil e pasta e enviar à Fila. A Biblioteca também oferece **Converter** para mídias locais. Mostrar o nome de saída de cada item antes da execução. Ao concluir, oferecer abrir a pasta ou iniciar uma transcrição separada por escolha do usuário.

O [conversor do Whisper Studio](https://github.com/Incorretos/whisper-studio/blob/edf07128b272fee69825e324dfb88cc8e5af736d/studio/engine/jobs.py#L40-L79) serve de referência para a experiência em lote. O serviço em `app/` usa os executáveis já configurados. O FFprobe identifica a mídia, o FFmpeg faz a conversão e `app.jobs` controla a fila, o progresso, o histórico e o cancelamento. A operação local independe de rede, yt-dlp, Whisper, Ollama e RAG.

| Modo | Escolhas |
|---|---|
| Simples | MP4 compatível (H.264 e AAC), MKV, WebM, extrair áudio para MP3, M4A, WAV ou FLAC e trocar contêiner sem recodificar. Manter a resolução de origem por padrão. |
| Avançado | Seleção de faixas, codecs, resolução, FPS, qualidade constante ou bitrate conforme o encoder, canais, frequência de amostragem, normalização, extração de legendas e aceleração disponível. Explicar opções incompatíveis. |

#### Execução e proteção dos arquivos

1. Consultar o FFprobe em JSON para obter contêiner, faixas, codecs, dimensões e duração. Detectar os encoders da instalação local. Validar NVENC com uma conversão curta antes de oferecê-lo como funcional. A detecção de CUDA pelo Whisper é independente desse teste.
2. Montar argumentos validados, sem shell, com mapeamento explícito de faixas. Para trocar o contêiner, usar `-c copy` somente se as faixas forem compatíveis. Informar antes de descartar faixas ou recodificar. Desativar filtros que exigem recodificação no modo de cópia.
3. Registrar origem, destino, perfil e opções de cada item com um tipo de operação distinto de transcrição. Manter compatibilidade com trabalhos antigos e com leitura pela CLI e API. Executar fora da thread Qt, com `-nostdin`, `-n` e `-progress pipe:1`. Consumir progresso e diagnóstico sem bloquear os canais do processo.
4. Quando houver duração confiável, estimar o avanço pelo tempo de saída. Para duração desconhecida, mostrar atividade sem inventar um percentual. Só anunciar conclusão após saída bem-sucedida e validação das faixas, codecs e duração pelo FFprobe.
5. Recusar caminhos de origem e destino equivalentes. Resolver colisões por nome livre ou escolha de novo destino. Usar nome temporário único na pasta de saída, com extensão adequada e sem criar o arquivo antes, porque `-n` o recusaria. Publicar numa operação única que falha se o nome final existir. Recusar, antes de converter, pastas que não ofereçam esse recurso. Nunca apagar a fonte.
6. Ao cancelar, encerrar o processo do item, aguardar sua saída e limpar apenas o temporário próprio. Uma falha isolada permite continuar o lote. Cancelar o lote impede iniciar os próximos itens. Preservar resultados válidos e registrar motivo, duração, tamanho e caminho por item.

#### Testes de aceite do conversor

A QT-05B cobre todas as linhas, exceto "Opções avançadas", que é da QT-05D. A QT-05C repete o lote, o cancelamento e o fechamento pela tela.

| Cenário | Evidência esperada |
|---|---|
| AVI com vídeo e áudio → MP4 | FFprobe confirma H.264, AAC, dimensões e duração compatíveis. Hash de origem inalterado. |
| MP4 → MP3 e WAV | Somente a faixa de áudio escolhida. Vídeo sem áudio gera diagnóstico específico. |
| MP4 → MKV por cópia | Comando sem transcodificação. Faixas e codecs preservados. Perfil incompatível bloqueado com explicação. |
| Opções avançadas | Validar cada característica conforme os contratos, seção 9. Testar encoder indisponível, legenda incompatível e duração desconhecida. |
| Lote com nomes repetidos, espaços, acentos e arquivo inválido | Nenhuma sobrescrita. Erro por item, contagem final coerente, demais saídas válidas e reprocessamento só dos itens escolhidos. |
| Cancelamento, falta de espaço e fechamento | Nenhum parcial publicado, fonte intacta, nenhum processo órfão e recuperação consistente ao reabrir. |
| Isolamento | Converter com Whisper e rede indisponíveis. Biblioteca de textos e índice RAG permanecem inalterados. |

**Verificação de viabilidade em 15/12/2026** — Em amostra sintética de 2 s, 320 × 180, o FFmpeg local 8.0.1 converteu AVI (MPEG-4 e PCM) em MP4 (H.264 e AAC), extraiu MP3 e copiou as faixas para MKV. O FFprobe confirmou os formatos. O ensaio cobre apenas as ferramentas de linha de comando. A tela, a fila de conversão e a aceleração por hardware ainda precisam de validação integrada.

## Efeito nas tarefas GUI-PERF

Registrado no ESAA nos eventos 692 a 696. As tarefas 002, 003, 008, 009, 010 e 012 não mudaram.

| Tarefa | Ajuste |
|---|---|
| 004 | Leitura do log por posição em `app/`; mínimo no Tkinter |
| 006 | Resolução de links em `app/input_resolution.py`, reutilizável |
| 005 | Só a retirada da varredura de disco da thread da interface |
| 007 | Só a gravação única das configurações e a proteção da restauração |
| 011 | Comparação de duração com temperatura, frequência e ordem controladas |

Ordem: 012 → 002 → 003 → 004 → 006 → 005; depois 007 e 008 → 009 → 010; por fim 011.

## Etapas da migração

As dez etapas da v3 foram mantidas. As grandes foram divididas para que cada tarefa possa ser entregue e revisada sozinha. Esta QT-01 é a primeira. Nenhuma outra começa antes da GUI-PERF-011. A QT-09R foi acrescentada na revisão: a QT-10 exige uso diário prévio, e nenhuma etapa instalava a interface nova nem migrava o banco real. A QT-02R, que atualizaria o app instalado antes, foi retirada: com pasta de dados própria, ela deixou de ser necessária, e instalaria uma proteção incompleta.

| Tarefa | Tipo | Entrega | Depende de |
|---|---|---|---|
| **QT-02A** | impl | Isolar dados de desenvolvimento e recusar trabalhos desconhecidos | GUI-PERF-011 |
| **QT-02B** | impl | Criar lotes, opções por trabalho e serviço de fila | QT-02A |
| **QT-02C** | impl | Tornar cancelamento e confirmação efetivos | QT-02B |
| **QT-02D** | impl | Criar serviços de biblioteca, origem do texto, histórico, arquivos e configurações | QT-02B |
| **QT-03** | impl | Criar a base Qt: janela, navegação, temas e ponte | QT-02C, QT-02D |
| **QT-04A** | impl | Nova transcrição com opções por item e progresso | QT-03 |
| **QT-04B** | impl | Prévia de mídia e escolha de vídeos da playlist | QT-04A |
| **QT-04C** | impl | Aproveitar legendas publicadas e automáticas | QT-04A |
| **QT-05A** | impl | Telas de Fila e Histórico | QT-04A |
| **QT-05B** | impl | Executor de conversão simples | QT-02C, QT-02D |
| **QT-05C** | impl | Tela Converter mídia, individual e em lote | QT-05A, QT-05B |
| **QT-05D** | impl | Conversor avançado e aceleração por hardware | QT-05C |
| **QT-06A** | impl | Biblioteca em cartões e lista | QT-03 |
| **QT-06B** | impl | Miniaturas com cache e capa reserva | QT-06A |
| **QT-06C** | impl | Leitor, exportação, ações de mídia e versão ativa | QT-04C, QT-05C, QT-06A |
| **QT-07A** | impl | Revisão por IA | QT-06C |
| **QT-07B** | impl | Chat e memória | QT-06C |
| **QT-08A** | impl | Configurações, notificações, backup e restauração | QT-03 |
| **QT-08B** | impl | Diagnóstico e escolha de dispositivo | QT-08A |
| **QT-08C** | impl | Modelos e atualização de componentes | QT-08B |
| **QT-09** | qa | Validar equivalência, desempenho e acessibilidade | QT-04B, QT-05D, QT-06B, QT-07A, QT-07B, QT-08C |
| **QT-09R** | impl | Instalar a versão com Qt opcional para uso diário | QT-09 |
| **QT-10** | impl | Trocar a interface padrão | QT-09R |

A remoção do Tkinter fica para uma decisão posterior.

### Alvos e aceite

Dados prontos para o cadastro no ESAA. Os IDs remetem à [equivalência](../spec/gui-qt-equivalencia.md).

| Tarefa | Alvos | Aceite |
|---|---|---|
| QT-02A | `config.py`, `database.py`, `app/jobs.py`, `core/rag_bridge.py`, `utils/backup.py`, `tests/test_data_isolation.py`, `tests/test_job_compat.py`, `tests/test_job_claim.py` | Contratos, seção 2, exceto o comando de preparação, e "Pegar o próximo trabalho" da seção 3. Cria `kind`, `contract_version`, `executor_pid`, `executor_started_at`, `cancel_requested_at` e `app_meta`. Cancelar trabalho em execução só registra o pedido, e executor vivo nunca perde a vez; conferir com dois processos. Não é instalada. Oito processos disputando nunca passam de um ativo. Com cópia do banco real, pasta de produção simulada idêntica antes e depois. V-11 corrigido. |
| QT-02B | `app/jobs.py`, `app/models.py`, `app/queue.py`, `app/job_options.py`, `core/worker.py`, `database.py`, `utils/data_upgrade.py`, `gui/app.py`, `gui/tabs/queue_tab.py`, `tests/test_queue_service.py`, `tests/test_queue_migration.py`, `tests/test_job_options.py`, `tests/test_data_upgrade.py` | Contratos, seções 3, 4, 11 e 12. Tkinter usa o mesmo serviço. A-05 e A-07 no serviço. V-05 e V-06 corrigidos. Migração conforme a tabela da seção 3, com lotes antigos, sem caminho duplo e repetível. Usa o pedido de cancelamento da QT-02A e exige nenhum executor vivo. Comando de preparação da seção 2, interrompido em cada passo sem afetar os dados antigos. |
| QT-02C | `app/interactions.py`, `app/jobs.py`, `core/worker.py`, `core/downloader.py`, `core/download_process.py`, `core/streaming_downloader.py`, `core/transcriber.py`, `core/audio.py`, `database.py`, `gui/app.py`, `tests/test_job_cancel_contract.py`, `tests/test_interactions.py` | Contratos, seções 6 e 7, e "Recuperação" da seção 3. Executor morto com subprocesso ainda ativo só libera a vez depois de encerrá-lo. Download em subprocesso. Dois processos, cancelamento em até 12 s em cada fase, inclusive conexão parada, resposta atrasada, fechamento e expiração. Nenhum subprocesso restante. V-04 e V-07 corrigidos. |
| QT-02D | `app/library.py`, `app/history.py`, `app/files.py`, `app/settings.py`, `database.py`, `core/rag_bridge.py`, `gui/tabs/library_tab.py`, `tests/test_library_service.py`, `tests/test_text_source.py`, `tests/test_history_service.py`, `tests/test_files_service.py`, `tests/test_settings_service.py` | Contratos, seções 8, 9 e 10. Paginação com 10.000 registros, idioma normalizado e saída da CLI e da API compatível. M-03 no serviço. Memória coerente com a versão ativa, inclusive com falha entre as etapas. V-03 e V-09 corrigidos; V-01, V-02 e V-10 só no serviço. Na aba Biblioteca do Tkinter, só a regra da versão ativa, com o teste Qt → Tkinter → Qt simulado pelos serviços. |
| QT-03 | `gui_qt/`, `main.py`, `requirements-qt.txt`, `tests/test_qt_shell.py`, `tests/test_qt_theme.py`, `tests/test_qt_shortcuts.py`, `tests/test_qt_close.py` | G-01 a G-14. Tkinter segue padrão; sem PySide6, CLI, API e Tkinter funcionam. Nome e ícone conferidos em Wayland e X11, inclusive o aviso do portal visto no protótipo. |
| QT-04A | `gui_qt/pages/new_transcription.py`, `gui_qt/widgets/`, `gui_qt/models/`, `core/downloader.py`, `core/streaming_downloader.py`, `app/cookie_source.py`, `tests/test_qt_new_transcription.py`, `tests/test_qt_progress.py`, `tests/test_qt_log.py`, `tests/test_cookie_source.py`, `tests/test_download_quality.py` | D-01 a D-18, A-01, A-04, A-05 e A-06. D-05 e D-06 com a escolha simples de hoje; a seleção de vídeos é da QT-04B. Sucesso, falha, cancelamento, confirmação, lote com opções diferentes e trabalho de outro processo. |
| QT-04B | `app/input_resolution.py`, `core/url_resolver.py`, `gui_qt/pages/playlist.py`, `tests/test_input_resolution.py`, `tests/test_qt_playlist.py` | A-02 e A-03. Lista de 1.000 vídeos sem travar; expiração e cancelamento da consulta. |
| QT-04C | `app/captions.py`, `core/captions.py`, `core/worker.py`, `gui_qt/pages/new_transcription.py`, `tests/test_captions.py` | L-01 e L-02. Legenda inválida nunca é salva como válida. |
| QT-05A | `gui_qt/pages/queue.py`, `gui_qt/pages/history.py`, `app/queue.py`, `core/downloader.py`, `tests/test_qt_queue.py`, `tests/test_qt_history.py`, `tests/test_download_pause.py` | F-01 a F-10, H-01 a H-05, A-07 e A-08. V-10 conferido na tela. Mil itens, reinício com fila pausada e tentativas. |
| QT-05B | `app/conversion.py`, `core/media_converter.py`, `app/jobs.py`, `tests/test_media_conversion.py` | K-01 e K-02, sem tela. Testes do conversor, exceto opções avançadas, e os de publicação da seção 9 dos contratos. Funciona sem Whisper, rede e memória. |
| QT-05C | `gui_qt/pages/convert.py`, `tests/test_qt_conversion.py` | K-01 pela tela. Nome de saída visível antes de executar; espera e erros por item. |
| QT-05D | `core/media_converter.py`, `app/conversion.py`, `gui_qt/pages/convert.py`, `tests/test_media_conversion_advanced.py` | K-03 e K-04. Linha "Opções avançadas" dos testes. Encoder ausente, legenda incompatível e duração desconhecida. |
| QT-06A | `gui_qt/pages/library.py`, `gui_qt/models/`, `gui_qt/widgets/`, `tests/test_qt_library.py` | B-01 a B-08, B-13, B-14, B-15, B-20 e M-01. V-01 e V-02 conferidos na tela. Imagens sintéticas; o cache é da QT-06B. Busca no conteúdo e carga por páginas. |
| QT-06B | `app/covers.py`, `gui_qt/models/`, `tests/test_covers.py` | M-02. 1.000 miniaturas dentro dos limites dos contratos, seção 10; biblioteca utilizável sem rede. |
| QT-06C | `gui_qt/pages/reader.py`, `gui_qt/pages/library.py`, `app/library.py`, `tests/test_qt_reader.py`, `tests/test_qt_library.py`, `tests/test_text_source.py`, `tests/test_qt_conversion.py` | B-10 a B-12, B-16 a B-19, L-03, M-04, M-05 e K-05. Teste Qt → Tkinter → Qt com as duas telas. |
| QT-07A | `app/revisions.py`, `gui_qt/pages/revisions.py`, `tests/test_revisions_service.py`, `tests/test_qt_revisions.py` | B-09 e R-01 a R-10. Ollama simulado nos testes automáticos. |
| QT-07B | `app/chat.py`, `gui_qt/pages/chat.py`, `tests/test_chat_service.py`, `tests/test_qt_chat.py` | C-01 a C-07. Resposta em fluxo sem travar, fechamento durante a resposta e Ollama indisponível. |
| QT-08A | `gui_qt/pages/settings.py`, `app/settings.py`, `integrations/notifications.py`, `utils/backup.py`, `tests/test_qt_settings.py`, `tests/test_notifications.py`, `tests/test_backup_sqlite.py` | S-01 e S-03 a S-17, G-15 e V-08. Notificação no Linux por `notify-send`, quando presente. |
| QT-08B | `app/diagnostics.py`, `app/devices.py`, `core/transcriber.py`, `gui_qt/pages/diagnostics.py`, `tests/test_diagnostics.py`, `tests/test_device_selection.py` | S-02, T-01 e T-02. Dispositivo exibido vem da execução, não da preferência. |
| QT-08C | `app/models_manager.py`, `app/components.py`, `gui_qt/pages/diagnostics.py`, `tests/test_model_manager.py`, `tests/test_component_updates.py` | T-03 e T-04. Atualização interrompida preserva a versão anterior. Nenhum download sem ação explícita. |
| QT-09 | `docs/qa/gui-qt-validation.md`, `tests/test_qt_accessibility.py`, `tests/bench_gui_jobs.py` | Todos os IDs da equivalência com evidência. Critérios gerais atendidos. O ensaio da GUI-PERF-001 é ampliado para três modos, com mesma mídia, modelo, banco e coleta e regressão dos grupos A a E. |
| QT-09R | `docs/qa/QT-09R-release.md` | Autorização do operador no momento. Backup verificado, dados preparados em `v2` e Tkinter ainda padrão. Antes de instalar, em cópia dos dados: o app anterior e uma versão nova abaixo de `min_writer_schema` tentam inserir, pegar, cancelar, recuperar e configurar, por interface, CLI e API, sem alterar nada. Cancelamento entre dois processos com subprocesso ativo, versão ativa entre as duas interfaces e retorno ao app anterior testados. Tarefa do tipo `release`. |
| QT-10 | `main.py`, `requirements.txt`, `README.md`, `docs/qa/QT-10-release.md` | Aprovação explícita do operador após uso diário. Retorno ao Tkinter testado sem perda de dados. |

### Regras de cadastro e execução

- Tarefas `impl` precisam de `--boundary-grant` para cada alvo fora de `src/` e `tests/`. Pastas terminadas em `/` valem para os arquivos dentro delas.
- Usar `--required-review-mode regression`, salvo QT-09R e QT-10 (`release`).
- Um agente por vez no repositório. Tarefas sem dependência entre si podem trocar de ordem, não rodar juntas.
- Executar a suíte completa ao fim de cada tarefa e definir `YT_TRANSCRIBER_DATA_DIR` em toda execução manual a partir da QT-02A.
- Não instalar nem alterar `~/.local/opt/down-youtube-app` fora da QT-09R e da QT-10. São também as únicas que podem preparar ou migrar os dados reais.
- Revisar alvos e nomes de módulos ao cadastrar, pois as tarefas GUI-PERF ainda mudarão parte do código.

## Critérios gerais

| Critério | Meta |
|---|---|
| Thread principal | Nenhuma rede, SQL demorado ou subprocesso |
| Atraso de evento sob carga | p95 abaixo de 100 ms |
| Atualização visual normal | p95 de até 16 ms |
| Duração da transcrição | Acréscimo mediano de até 5% sobre a execução sem interface |
| Biblioteca | 1.000 itens com miniaturas distintas; ensaio adicional com 10.000 |
| Memória | Sem crescimento contínuo após 20 trabalhos |
| Cancelamento e fechamento | Nenhum subprocesso ou thread órfão |
| Sem rede | Biblioteca utilizável, com imagem reserva |
| Telas | 1000×650, 1366×768 e 1920×1080; escala de 100% a 200%; Wayland e X11 |
| Acessibilidade | Uso por teclado, foco visível e contraste nos dois temas |

**Comparação de duração:** três condições com o mesmo núcleo (sem interface, Tkinter corrigido e PySide6), em ordem balanceada, com no mínimo três execuções de cada. Antes de cada uma, aguardar a mesma temperatura inicial. Registrar frequência e temperatura, e repetir o bloco se a frequência média variar mais de 10% entre as condições. Se ainda assim variar, declarar o resultado inconclusivo, sem aprovar nem reprovar pelo limite de 5%.

Windows só é declarado compatível depois de testado.

## Riscos

| Risco | Tratamento |
|---|---|
| Perder função pouco visível | Lista de equivalência e troca só na QT-10 |
| Escopo grande atrasar o uso | Entregas divididas; a interface Qt pode ser aberta por opção desde a QT-03, com dados de desenvolvimento, e com os dados reais a partir da QT-09R |
| App instalado antigo no mesmo banco | Pasta de dados própria, preparada só na QT-09R; banco antigo em somente leitura |
| Dados separados após voltar ao app antigo | `v2` é preservada, e a volta é avisada como perda de acesso ao que veio depois |
| Download em subprocesso mudar o comportamento | Testes de cookies, playlist, progresso e nova tentativa na QT-02C |
| Manter duas interfaces por muito tempo | Tkinter recebe apenas correções; sem funções novas |
| Lógica duplicada entre interfaces | Extrair para `app/` na QT-02 e, quando necessário, antes de cada tela |
| Instalação maior | Dependência opcional até a QT-10; usar `PySide6-Essentials` |
| Licença do Qt | PySide6 é oferecido sob LGPL, GPL ou licença comercial; conferir obrigações antes de distribuir um executável |
| Erros entre threads e no fechamento | Sinais, cancelamento explícito e testes de fechamento durante trabalho |

## Decisões do operador

| Decisão | Situação |
|---|---|
| Migrar para PySide6 com a v3 completa | Aprovada em 15/12/2026 |
| Sete exclusões da equivalência (seção 8) | Aprovadas em 15/12/2026 |
| Instalar a versão com Qt opcional e preparar os dados reais | Pendente, na QT-09R |
| Trocar a interface padrão | Pendente, na QT-10 |
