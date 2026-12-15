# Plano de correção da GUI e do desempenho do YouTube Transcriber

15 de dezembro de 2026 · GUI-PERF-000 · /home/elzobrito/desenvolvimento/down-youtube

## Objetivo e limites

Manter a interface responsiva e os indicadores verificáveis sem degradar a transcrição. Preservar Tkinter, SQLite, workers, formatos, CLI, API, recuperação e cancelamento. Nenhuma mudança de framework, modelo, qualidade de mídia ou infraestrutura. O estado de execução pertence ao ESAA. Este documento descreve trabalho futuro.

## Evidência anterior ao plano

A inspeção em tela virtual e cópia do banco encontrou 85 instruções SQL por consulta da GUI e 88 por evento de progresso. Medianas de 5,31 ms por ciclo visual completo e 5,05 ms por gravação. Sob uma transação artificial de 300 ms, o ciclo chegou a 350 ms. O log deixou de avançar após 12.000 caracteres. Em quatro amostras curtas com CUDA, o Whisper levou 2,10–2,21 s com atualização e 2,31–2,33 s sem ela. Essas amostras não demonstram efeito causal da GUI na velocidade do modelo. Não há medição integral comparável anterior.

## Protocolo de medição e critérios globais

Os limites abaixo são metas propostas de engenharia. Registrar dispersão e investigar desvios antes de mudar um limite.

1. Usar o Python de ~/.local/opt/down-youtube-venv/bin/python e registrar também a versão da .venv. Identificar código por revisão e hash dos arquivos modificados, inclusive mudanças locais anteriores. Usar mídia local idêntica, preferencialmente a de 1.539 s já disponível, com hash, ggml-small.bin, VAD, idioma, threads e segmentação constantes. Não confundir rede com tempo de inferência.
2. Isolar SQLite, downloads, saídas, backups e fila em diretório temporário. Desativar efeitos externos no ensaio. Não incluir textos, URLs privadas, cookies ou tokens nas evidências. Testar banco vazio, cópia sanitizada e volume sintético. Não alterar a instalação do usuário.
3. Após aquecimento, alternar pelo menos três pares com e sem atualização Tk, mantendo o mesmo worker e a persistência. Medir a transcrição integral e o tempo total separadamente. Confirmar igualdade de mídia, segmentos e conteúdo, documentando variações de inferência. Meta de acréscimo mediano de até 5% com GUI. Se houver alta variação, ampliar amostra e registrar incerteza.
4. Medir pelo menos 200 ciclos por cenário com relógio monotônico. Informar mediana, p95 e máximo de duração do ciclo e atraso de um evento Tk agendado a cada 50 ms. Metas de p95 de até 16 ms no ciclo normal e atraso p95 abaixo de 100 ms sob carga. No ensaio de bloqueio controlado de 300 ms, nenhum congelamento de 250 ms ou mais. Separar modais humanos e suspensões do sistema.
5. Repetir rajadas de 100 eventos, concorrência com leitor externo, falha do produtor, cancelamento e sequência de jobs. Medir SQL por operação, commits, latência até exibição e memória após 20 jobs. Investigar crescimento contínuo de widgets, threads e callbacks. Garantir entrega de estados terminais, último progresso e mensagens de erro.
6. Comparar CUDA ligado e desligado em amostras controladas. Medir CPU do sistema e do processo separadamente, backend e VRAM por PID. Conferir arquivo final com ffprobe. Exercitar streaming e download com fontes controladas. Registrar qualquer teste externo indisponível como pendente.
7. Rodar testes focados a cada etapa e a suíte de regressão isolada ao final. Exemplos de execução a partir da raiz, após configurar banco temporário e fixtures de teste.

```bash
.venv/bin/python -B -m pytest -p no:cacheprovider -q tests/test_app_jobs.py tests/test_app_worker_bridge.py tests/test_api_jobs.py tests/test_cli_jobs.py
xvfb-run -a .venv/bin/python -B -m pytest -p no:cacheprovider -q tests/test_gui_app_jobs.py tests/test_runtime_stats.py tests/test_transcriber_chunk.py tests/test_transcriber_env.py
```

## Governança e reversão

Uma tarefa por vez, com claim, execução nos caminhos autorizados, complete com evidências, revisão e verify. O plano é a única entrega desta etapa. Os caminhos abaixo são relativos à raiz absoluta indicada no início. Registrar o diff inicial e preservar mudanças alheias. Antes de qualquer migração, validar backup e restauração em cópia isolada. Preferir mudanças aditivas compatíveis com leitores antigos. Se houver regressão, parar a cadeia, registrar issue e reverter somente a mudança responsável em tarefa governada, sem reabrir done ou descartar dados novos. Não restaurar o banco real automaticamente.

## Sequência de execução

### GUI-PERF-001 — Estabelecer a linha de base reproduzível

Achados GUI 01–12. Depende de GUI-PERF-000.

Criar ensaio optativo em Tk/Xvfb com SQLite temporário no mesmo tipo de disco. Separar tempo de CPU do Python, tempo de parede, Whisper, SQL, atraso de eventos e desenho. Registrar versões, tamanho do banco, hardware, tema e modelo. Reproduzir a disputa e o log truncado.

Escrita limitada a ‘tests/bench_gui_jobs.py’, ‘docs/qa/gui-performance-before.md’.

- [ ] Executar o protocolo de medição deste plano antes de qualquer alteração funcional. Publicar amostras e percentis sem dados pessoais.
- [ ] Demonstrar isolamento de saída, banco, fila, credenciais e processos. Não iniciar trabalhos reais da fila.

### GUI-PERF-002 — Retirar a inicialização do SQLite das consultas recorrentes

Achados GUI 01, 03. Depende de GUI-PERF-001.

Separar bootstrap e migração das leituras. Manter inicialização segura no primeiro acesso por processo e banco, inclusive CLI e API. Tratar primeiro acesso concorrente, troca de caminho, restauração e falha de migração. Evitar um sinalizador global que sobreviva à troca de banco.

Escrita limitada a ‘database.py’, ‘app/jobs.py’, ‘tests/test_app_jobs.py’, ‘tests/test_gui_app_jobs.py’.

- [ ] Após bootstrap, get_job e list_jobs não executam DDL, INSERT ou transação de escrita. Demonstrar por rastreamento SQL.
- [ ] Com BEGIN IMMEDIATE de 300 ms, leitura de job existente termina antes da liberação. Testar banco novo, legado e reabertura, sem perder jobs ou configurações.

### GUI-PERF-003 — Reduzir gravações de progresso sem perder estados

Achados GUI 02, 03. Depende de GUI-PERF-002.

Agrupar eventos intermediários por job e etapa no produtor. Preservar by_stage, last e visibilidade entre processos. Descartar duplicatas, manter a atualização mais recente e descarregar pendências antes do estado terminal. Não atrasar heartbeat, cancelamento, erro ou troca de item.

Escrita limitada a ‘app/jobs.py’, ‘database.py’, ‘tests/test_app_jobs.py’, ‘tests/test_app_worker_bridge.py’.

- [ ] Em 100 eventos da mesma etapa em 1 s, persistir até 6 atualizações intermediárias mais a final. Visibilidade em até 500 ms em condições normais, inclusive se o produtor parar de emitir eventos.
- [ ] Validar lote, exceção, cancelamento, encerramento, retomada após queda e dois leitores. Nunca sobrescrever estado terminal com progresso atrasado. CLI e API mantêm o contrato.

### GUI-PERF-004 — Corrigir o acompanhamento de logs extensos

Achados GUI 08. Depende de GUI-PERF-003.

Substituir a comparação exclusiva de comprimentos por posição monotônica por job ou mecanismo equivalente. Preservar log_tail limitado. Distinguir duplicação na origem de duplicação na pintura. Limitar linhas visíveis e custo por ciclo.

Escrita limitada a ‘app/jobs.py’, ‘app/models.py’, ‘database.py’, ‘gui/app.py’, ‘gui/widgets/enhanced_log.py’, ‘core/worker.py’, ‘tests/test_gui_app_jobs.py’, ‘tests/test_app_jobs.py’.

- [ ] Ultrapassar 12.000 caracteres, inclusive linhas idênticas e Unicode. Exibir novas linhas uma vez e sinalizar perda se o produtor ultrapassar a janela inteira entre leituras.
- [ ] Testar troca de job, lote, resumo único por lote, última mensagem antes do encerramento e compatibilidade com registros antigos.

### GUI-PERF-005 — Evitar redesenho e varreduras desnecessárias

Achados GUI 05, 06, 07. Depende de GUI-PERF-004.

Comparar valores por etapa e item. Atualizar relógio separadamente. Adiar o desenho do painel NERD até expandir. Usar bytes do trabalho e arquivos conhecidos. Retirar os.walk do início e da atualização na thread Tk. Invalidar o estado ao trocar de item.

Escrita limitada a ‘gui/app.py’, ‘gui/tabs/download_tab.py’, ‘gui/widgets/nerd_panel.py’, ‘utils/runtime_stats.py’, ‘tests/test_gui_app_jobs.py’, ‘tests/test_runtime_stats.py’.

- [ ] Em 50 consultas idênticas não reescrever textos estáticos nem percorrer diretórios. Expandir o painel exibe imediatamente os últimos dados.
- [ ] Testar 10 mil arquivos sintéticos, aba oculta, alternância de tema, conclusão e cancelamento. Manter apenas um agendamento ativo por job.

### GUI-PERF-006 — Manter Download e Fila responsivos durante operações de rede

Achados GUI 04. Depende de GUI-PERF-005.

Retirar resolução remota de playlists e URLs genéricas e inserções extensas da thread Tk. Processar resultados em lotes. Preservar ordem, confirmação e tratamento de links com contexto de playlist. Tratar expiração, falha, cancelamento e fechamento.

Escrita limitada a ‘gui/app.py’, ‘gui/tabs/download_tab.py’, ‘gui/tabs/queue_tab.py’, ‘core/url_resolver.py’, ‘database.py’, ‘tests/test_gui_app_jobs.py’, ‘tests/test_gui_queue_perf.py’.

- [ ] Simular rede bloqueada por 2 s e fila de mil itens. Interface continua processando eventos. Não duplicar jobs por clique repetido nem inserir resultados obsoletos após cancelamento.
- [ ] Exercitar URL simples, playlist, lista importada, URL externa e arquivo local. Testar fechamento durante confirmação sem aguardar o timeout completo.

### GUI-PERF-007 — Eliminar bloqueios nas demais abas e medir abertura

Achados GUI 04, 11, 12. Depende de GUI-PERF-006.

Medir busca, exportação, backup, restauração, teste FFmpeg, chat, inicialização e gravação de configurações. Executar I/O demorada fora do Tk, agrupar tokens e gravações, manter seleção e filtros. Serializar restauração com trabalhos ativos. Separar apenas responsabilidades necessárias. Adiar criação de abas somente se a medição justificar.

Escrita limitada a ‘gui/app.py’, ‘gui/tabs/library_tab.py’, ‘gui/tabs/history_tab.py’, ‘gui/tabs/settings_tab.py’, ‘gui/tabs/chat_tab.py’, ‘database.py’, ‘tests/test_gui_tabs_perf.py’.

- [ ] Testar falha e sucesso com arquivos temporários, chat simulado, janela fechada e banco restaurado. Garantir que só a thread Tk altere widgets e que erros sejam visíveis.
- [ ] Registrar abertura e atualização antes/depois. Impedir restauração concorrente e gravação parcial das preferências. Nenhuma chamada externa real obrigatória nos testes automatizados.

### GUI-PERF-008 — Medir CPU, threads, disco e rede com origem explícita

Achados GUI 09. Depende de GUI-PERF-007.

Identificar CPU do sistema separadamente do processo. Distinguir threads solicitadas, automáticas e observadas. Separar bytes transferidos de tamanho final em disco. Somar faixas de áudio e vídeo sem duplicar retomadas. Expirar velocidade ao terminar o download.

Escrita limitada a ‘utils/runtime_stats.py’, ‘gui/widgets/stats_panel.py’, ‘gui/widgets/stage_progress_panel.py’, ‘gui/app.py’, ‘gui/tabs/download_tab.py’, ‘core/downloader.py’, ‘core/worker.py’, ‘core/transcriber.py’, ‘tests/test_runtime_stats.py’, ‘tests/test_gui_app_jobs.py’.

- [ ] Simular duas faixas, retomada, conversão, arquivo local e lote. Conferir tamanho final contra stat e velocidade inativa após transferência.
- [ ] Não atribuir CPU global ou threads do Python ao Whisper. Dados indisponíveis aparecem como tal. Coleta fora do caminho crítico, sem processos por atualização.

### GUI-PERF-009 — Controlar CUDA e confirmar o backend efetivo do Whisper

Achados GUI 09, 10. Depende de GUI-PERF-008.

Separar preferência de GPU, capacidade do binário e backend observado. Verificar suporte a --no-gpu ou equivalente quando desmarcado. Ler diagnósticos do Whisper antes do descarte, sem bloquear pipes. Associar GPU e VRAM ao PID quando possível. Medir a espera de 0,5 s e reduzir latência sem espera ocupada.

Escrita limitada a ‘core/transcriber.py’, ‘core/worker.py’, ‘gui/tabs/settings_tab.py’, ‘gui/widgets/stats_panel.py’, ‘gui/app.py’, ‘utils/runtime_stats.py’, ‘tests/test_transcriber_env.py’, ‘tests/test_transcriber_chunk.py’, ‘tests/test_runtime_stats.py’.

- [ ] Testar CUDA ativo, CPU forçada, ausência de GPU, binário incompatível e diagnóstico ambíguo. Se não for possível impor CPU, avisar explicitamente. Nunca anunciar CUDA por preferência ou VRAM isolada.
- [ ] Validar no desktop com ggml-small.bin, VAD e múltiplos segmentos. Comparar log do backend e nvidia-smi por PID. Sem utilitário de medição, transcrição continua com indicação de indisponibilidade.
- [ ] Confirmar cancelamento, limpeza de processos e arquivos temporários e ausência de aviso repetido por segmento.

### GUI-PERF-010 — Corrigir progresso, conversão e ganho de pipeline

Achados GUI 09, 10. Depende de GUI-PERF-009.

Propagar início e fim de extração e conversão. Preferir avanço observado do motor e ponderar segmentos pela duração útil sem sobreposição. Identificar estimativas ou usar indicador indeterminado. Retirar o ganho fictício calculado com multiplicador 1,30.

Escrita limitada a ‘core/audio.py’, ‘core/transcriber.py’, ‘core/worker.py’, ‘core/streaming_downloader.py’, ‘gui/app.py’, ‘gui/tabs/download_tab.py’, ‘gui/widgets/stage_progress_panel.py’, ‘gui/widgets/stats_panel.py’, ‘tests/test_transcriber_chunk.py’, ‘tests/test_gui_app_jobs.py’.

- [ ] Vídeo com extração, áudio, streaming e arquivo local exibem somente etapas executadas. A conversão não permanece aguardando durante a transcrição quando já ocorreu.
- [ ] Testar seis segmentos desiguais, falha, cancelamento e lote. Progresso monotônico por etapa e item. 100% somente ao concluir. Sem comparação medida, não anunciar economia.

### GUI-PERF-011 — Validar regressões e desempenho de ponta a ponta

Achados GUI 01–12. Depende de GUI-PERF-010.

Repetir o protocolo inicial no mesmo ambiente e comparar resultados. Executar suíte de jobs, GUI, API, CLI, transcrição e download. Validar manualmente o atalho instalado, janela visível, cancelamento, encerramento e reinício. Registrar limitações e regressões por tarefa.

Escrita limitada a ‘docs/qa/gui-performance-after.md’, ‘tests/test_gui_performance_regression.py’.

- [ ] Publicar tabela antes/depois, resultados brutos resumidos e comandos reproduzíveis. Separar testes simulados, Xvfb e desktop. Nenhum dado confidencial nos relatórios.
- [ ] Aplicar os critérios globais. Divergências exigem reprodução e issue ESAA vinculada. Não aprovar o conjunto com perda de dados ou sem evidência do backend e da transcrição integral.
