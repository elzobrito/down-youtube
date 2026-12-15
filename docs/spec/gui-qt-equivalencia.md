# Interface PySide6: inventário e equivalência com o Tkinter

Tarefa `QT-01` · 15/12/2026 · Código em `97c634c` · Plano: [PLAN-gui-qt.md](../plans/PLAN-gui-qt.md) · Contratos: [gui-qt-contratos.md](gui-qt-contratos.md)

Este documento lista o que a interface atual faz e onde cada ação ficará. Serve de lista de conferência para a QT-09. Os recursos novos (grupos A a E) estão separados no fim.

**Como ler:** "Origem" é `arquivo`, função. "Serviço" é o módulo em `app/` que a tela Qt chamará; os marcados com * ainda não existem. "Teste" é o teste a criar ou ampliar. Serviços são testados sem Qt; telas, com `QT_QPA_PLATFORM=offscreen`.

## 1. Janela e ações gerais

| ID | Ação atual | Origem | Serviço | Tela Qt | Teste |
|---|---|---|---|---|---|
| G-01 | Abrir com tamanho calculado, mínimo 1000×650 | `gui/app.py`, `_set_initial_geometry` | — | Janela | `test_qt_shell` |
| G-02 | Ícone e identificação da janela no desktop | `gui/app.py`, `_set_window_icon`, `run` | — | Janela (`setDesktopFileName`) | Manual, Wayland e X11 |
| G-03 | Trocar de área por abas | `gui/app.py`, `_create_notebook`, `select_tab` | — | Menu lateral | `test_qt_shell` |
| G-04 | Importar lista `.txt` pelo menu | `gui/app.py`, `_import_list` | `app/queue.py`* | Fila | `test_queue_service` |
| G-05 | Abrir pasta de saída | `gui/app.py`, `_open_output_dir` | `app/files.py`* | Nova transcrição e Configurações | `test_files_service` |
| G-06 | Sobre | `gui/app.py`, `_show_about` | — | Configurações | `test_qt_shell` |
| G-07 | Ctrl+L foca o campo de link | `gui/app.py`, `_focus_url_entry` | — | Atalho global | `test_qt_shortcuts` |
| G-08 | Ctrl+A seleciona tudo nos campos | `gui/app.py`, `_setup_global_shortcuts` | — | Nativo do Qt | `test_qt_shortcuts` |
| G-09 | Esc cancela o trabalho, salvo em campo de texto | `gui/app.py`, `_on_escape` | `app/jobs.py` | Atalho global | `test_qt_shortcuts` |
| G-10 | Sair com trabalho ativo pede confirmação e cancela | `gui/app.py`, `_on_close` | `app/jobs.py` | Janela | `test_qt_close` |
| G-11 | Avisar que já há um processamento | `gui/app.py`, `_is_busy`, `start_urls` | `app/jobs.py` | **Mudança deliberada:** entra na fila em vez de recusar | `test_queue_service` |
| G-12 | Menu de contexto: copiar, recortar, colar, selecionar tudo, limpar | `gui/widgets/context_menu.py`, `attach_entry_context_menu`, `attach_text_context_menu` | — | Menu do Qt com tradução pt_BR e a ação "Limpar" acrescentada, que ele não tem | `test_qt_shortcuts` |
| G-13 | Dicas ao passar o mouse | `gui/widgets/tooltip.py`, `ToolTip` | — | `toolTip` e nome acessível | `test_qt_accessibility` |
| G-14 | Temas claro e escuro, aplicados na hora | `gui/tabs/settings_tab.py`, `_change_theme` | `app/settings.py`* | Configurações | `test_qt_theme` |
| G-15 | Notificar o fim do trabalho | `core/worker.py`, `_notify` | `integrations/notifications.py` | — | `test_notifications` |

## 2. Nova transcrição (aba Download)

| ID | Ação atual | Origem | Serviço | Teste |
|---|---|---|---|---|
| D-01 | Processar link por botão ou Enter; Esc limpa o campo | `gui/tabs/download_tab.py`, `_create_widgets`, `_process_single` | `app/queue.py`*, `app/input_resolution.py` (GUI-PERF-006) | `test_qt_new_transcription` |
| D-02 | Preencher com link da área de transferência ao abrir a aba, se o campo estiver vazio | `gui/tabs/download_tab.py`, `check_clipboard_url` | `core/url_resolver.py` | `test_qt_new_transcription` |
| D-03 | Colar link pelo menu de contexto | `gui/tabs/download_tab.py`, `_paste_url_from_clipboard` | `core/url_resolver.py` | `test_qt_new_transcription` |
| D-04 | Campo vazio: oferecer o link copiado ou avisar | `gui/tabs/download_tab.py`, `_process_single` | — | `test_qt_new_transcription` |
| D-05 | Playlist: contar e confirmar antes de processar tudo | `gui/tabs/download_tab.py`, `_process_single` | `app/input_resolution.py` | `test_input_resolution` |
| D-06 | Vídeo com playlist: escolher só o vídeo ou a lista | `gui/tabs/download_tab.py`, `_process_single` | `app/input_resolution.py` | `test_input_resolution` |
| D-07 | Sites além do YouTube, inclusive conjuntos | `gui/tabs/download_tab.py`, `_process_single` | `app/input_resolution.py` | `test_input_resolution` |
| D-08 | Arquivo local de áudio ou vídeo | `gui/tabs/download_tab.py`, `_process_local_file` | `app/queue.py`* | `test_qt_new_transcription` |
| D-09 | Cancelar | `gui/app.py`, `cancel_process` | `app/jobs.py` | `test_job_cancel_contract` |
| D-10 | Confirmar reprocessamento de duplicados (link, vídeo ou áudio) | `gui/app.py`, `_confirm_action` | `app/interactions.py`* | `test_interactions` |
| D-11 | Modo do pipeline | `gui/tabs/download_tab.py`, `set_pipeline_mode` | `app/jobs.py` | `test_qt_progress` |
| D-12 | Progresso de download, conversão e transcrição | `gui/app.py`, `_apply_progress_state`, `_apply_progress_dict` | `app/jobs.py` | `test_qt_progress` |
| D-13 | Tempo, disco, threads, CPU e rede | `gui/app.py`, `_refresh_general_stats` | `utils/runtime_stats.py` (GUI-PERF-008) | `test_qt_progress` |
| D-14 | Detalhes técnicos recolhíveis: download, conversão, transcrição e arquivos | `gui/widgets/nerd_panel.py`, `_toggle` | `app/jobs.py` | `test_qt_progress` |
| D-15 | Log com cores por nível e rolagem automática | `gui/widgets/enhanced_log.py`, `log` | `app/jobs.py` (GUI-PERF-004) | `test_qt_log` |
| D-16 | Salvar log em arquivo | `gui/widgets/enhanced_log.py`, `_save_log` | `app/files.py`* | `test_qt_log` |
| D-17 | Limpar log com confirmação | `gui/widgets/enhanced_log.py`, `_clear_log` | — | `test_qt_log` |
| D-18 | Ao concluir, atualizar Biblioteca e Histórico | `gui/app.py`, `_on_complete` | `app/jobs.py` | `test_qt_new_transcription` |

## 3. Fila

| ID | Ação atual | Origem | Serviço | Teste |
|---|---|---|---|---|
| F-01 | Adicionar link por botão ou Enter; Esc limpa | `gui/tabs/queue_tab.py`, `_add_to_queue`, `add_url` | `app/queue.py`* | `test_queue_service` |
| F-02 | Expandir playlist ao adicionar; vídeo com lista entra sozinho | `gui/tabs/queue_tab.py`, `add_url` | `app/input_resolution.py` | `test_input_resolution` |
| F-03 | Listar link, estado e data | `gui/tabs/queue_tab.py`, `refresh`, `_insert_queue_row` | `app/queue.py`* | `test_qt_queue` |
| F-04 | Copiar link | `gui/tabs/queue_tab.py`, `_copy_selected_url` | — | `test_qt_queue` |
| F-05 | Remover um ou mais selecionados | `gui/tabs/queue_tab.py`, `_remove_from_queue` | `app/queue.py`* | `test_queue_service` |
| F-06 | Limpar fila; passa a preservar item em execução e histórico (contratos, seção 3) | `gui/tabs/queue_tab.py`, `_clear_queue` | `app/queue.py`* | `test_queue_service` |
| F-07 | Importar `.txt`, ignorando linhas vazias e com `#` | `gui/tabs/queue_tab.py`, `_import_list` | `app/queue.py`* | `test_queue_service` |
| F-08 | Processar pendentes e falhos | `gui/tabs/queue_tab.py`, `_process_queue` | `app/queue.py`* | `test_queue_service` |
| F-09 | Atualizar estado por item e contar tentativas | `gui/tabs/queue_tab.py`, `update_status` | `app/queue.py`* | `test_queue_service` |
| F-10 | Manter a fila entre aberturas do app | `database.py`, `get_queue_items` | `app/queue.py`* | `test_queue_migration` |

## 4. Biblioteca

| ID | Ação atual | Origem | Serviço | Teste |
|---|---|---|---|---|
| B-01 | Listar título, canal, palavras, data e uso | `gui/tabs/library_tab.py`, `_load_transcriptions` | `app/library.py` | `test_library_service` |
| B-02 | Buscar no conteúdo, inclusive revisão aprovada | `gui/tabs/library_tab.py`, `_search` | `app/library.py` | `test_library_service` |
| B-03 | Limpar busca por botão ou Esc | `gui/tabs/library_tab.py`, `_clear_search` | — | `test_qt_library` |
| B-04 | Filtrar por idioma | `gui/tabs/library_tab.py`, `_on_filter_change` | `app/library.py` | `test_library_service` |
| B-05 | Totais de transcrições, palavras e horas | `gui/tabs/library_tab.py`, `_load_transcriptions` | `app/library.py` | `test_library_service` |
| B-06 | Estado vazio com orientação | `gui/tabs/library_tab.py`, `_load_transcriptions` | — | `test_qt_library` |
| B-07 | Prévia com título, canal, link, palavras e revisão ativa | `gui/tabs/library_tab.py`, `_on_select`, `_render_preview` | `app/library.py` | `test_qt_library` |
| B-08 | Alternar Original, Aprimorada e Estudo | `gui/tabs/library_tab.py`, `select_transcription_view` | `app/library.py` | `test_library_service` |
| B-09 | Voltar ao original, com reindexação | `gui/tabs/library_tab.py`, `_use_original` | `app/revisions.py`* | `test_revisions_service` |
| B-10 | Abrir leitor por botão ou duplo clique | `gui/tabs/library_tab.py`, `_open_transcription` | `app/library.py` | `test_qt_reader` |
| B-11 | Abrir áudio externamente | `gui/tabs/library_tab.py`, `_open_audio` | `app/files.py`* | `test_files_service` |
| B-12 | Abrir vídeo externamente | `gui/tabs/library_tab.py`, `_open_video` | `app/files.py`* | `test_files_service` |
| B-13 | Copiar texto da versão escolhida | `gui/tabs/library_tab.py`, `_copy_text` | `app/library.py` | `test_qt_library` |
| B-14 | Marcar e desmarcar como usado | `gui/tabs/library_tab.py`, `_toggle_used` | `app/library.py` | `test_library_service` |
| B-15 | Excluir com confirmação; recusar durante aprimoramento | `gui/tabs/library_tab.py`, `_delete_selected` | `app/library.py` | `test_library_service` |
| B-16 | Exportar TXT, SRT, VTT, DOCX, PDF e Markdown da versão escolhida | `gui/tabs/library_tab.py`, `_export` | `core/exporter.py` | `test_library_service` |
| B-17 | Leitor: copiar tudo | `gui/tabs/library_tab.py`, `_copy_all` | — | `test_qt_reader` |
| B-18 | Leitor: localizar e realçar texto | `gui/tabs/library_tab.py`, `_show_search` | — | `test_qt_reader` |
| B-19 | Leitor: exportar pelos mesmos formatos | `gui/tabs/library_tab.py`, `TranscriptionViewer` | `core/exporter.py` | `test_qt_reader` |
| B-20 | Aviso breve de ação concluída | `gui/widgets/status_flash.py`, `flash` | — | `test_qt_library` |

## 5. Revisão por IA e chat

| ID | Ação atual | Origem | Serviço | Teste |
|---|---|---|---|---|
| R-01 | Aprimorar com modelo local; impedir repetição simultânea | `gui/tabs/library_tab.py`, `_improve_selected` | `app/revisions.py`* | `test_revisions_service` |
| R-02 | Oferecer rascunho existente | `gui/tabs/library_tab.py`, `_improve_selected` | `app/revisions.py`* | `test_revisions_service` |
| R-03 | Progresso por trecho e cancelamento sem salvar parcial | `gui/tabs/library_tab.py`, `ImprovementProgressDialog` | `app/revisions.py`* | `test_revisions_service` |
| R-04 | Ollama indisponível com mensagem clara | `gui/tabs/library_tab.py`, `_fail_improvement` | `app/revisions.py`* | `test_revisions_service` |
| R-05 | Histórico de revisões: número, estado, ativa, modelo, trechos e data | `gui/tabs/library_tab.py`, `_open_revision_history`, `_open_selected` | `app/revisions.py`* | `test_qt_revisions` |
| R-06 | Comparar original, proposta e Estudo | `gui/tabs/library_tab.py`, `RevisionReviewDialog` | `app/revisions.py`* | `test_qt_revisions` |
| R-07 | Marcar propostas por duplo clique ou espaço, com recompilação | `gui/tabs/library_tab.py`, `_toggle_proposal`, `_render_compiled` | `core/transcript_improver.py` | `test_qt_revisions` |
| R-08 | Destacar propostas perigosas e não validadas | `gui/tabs/library_tab.py`, `_load_proposals` | `app/revisions.py`* | `test_qt_revisions` |
| R-09 | Aprovar, com confirmação extra se houver comando perigoso | `gui/tabs/library_tab.py`, `_approve` | `app/revisions.py`* | `test_revisions_service` |
| R-10 | Rejeitar com confirmação | `gui/tabs/library_tab.py`, `_reject` | `app/revisions.py`* | `test_revisions_service` |
| C-01 | Abrir chat da transcrição | `gui/tabs/library_tab.py`, `_open_chat` | `app/chat.py`* | `test_qt_chat` |
| C-02 | Criar, abrir e excluir conversas | `gui/tabs/chat_tab.py`, `_new_session`, `_on_session_select`, `_delete_session` | `app/chat.py`* | `test_chat_service` |
| C-03 | Enviar com Enter; Shift+Enter quebra linha | `gui/tabs/chat_tab.py`, `_on_enter_press`, `_send_message` | `app/chat.py`* | `test_qt_chat` |
| C-04 | Resposta em fluxo, com erro visível | `gui/tabs/chat_tab.py`, `_process_ollama_response` | `app/chat.py`* | `test_chat_service` |
| C-05 | Escopo do vídeo ou da biblioteca inteira | `gui/tabs/chat_tab.py`, `_build_memory_context` | `app/chat.py`* | `test_chat_service` |
| C-06 | Usar memória e, sem resultado, o texto completo limitado | `gui/tabs/chat_tab.py`, `_build_memory_context` | `app/chat.py`* | `test_chat_service` |
| C-07 | Estado do Ollama e da memória | `gui/tabs/chat_tab.py`, `_check_ollama` | `app/chat.py`* | `test_qt_chat` |

## 6. Histórico

| ID | Ação atual | Origem | Serviço | Teste |
|---|---|---|---|---|
| H-01 | Listar título, resultado e data; atualizar | `gui/tabs/history_tab.py`, `refresh` | `app/history.py`* | `test_history_service` |
| H-02 | Reprocessar por botão, menu ou duplo clique; arquivo local e conversão conforme contratos, seção 9 | `gui/tabs/history_tab.py`, `_reprocess_selected` | `app/queue.py`* | `test_history_service` |
| H-03 | Copiar link | `gui/tabs/history_tab.py`, `_copy_selected_url` | — | `test_qt_history` |
| H-04 | Abrir áudio e vídeo externamente | `gui/tabs/history_tab.py`, `_open_selected_audio`, `_open_selected_video` | `app/files.py`* | `test_files_service` |
| H-05 | Limpar com confirmação | `gui/tabs/history_tab.py`, `_clear_history` | `app/history.py`* | `test_history_service` |

## 7. Configurações

| ID | Ação atual | Origem | Serviço | Teste |
|---|---|---|---|---|
| S-01 | Caminhos de FFmpeg, whisper-cli, modelo, cookies e pasta de saída | `gui/tabs/settings_tab.py`, `_browse_file`, `_browse_output_dir` | `app/settings.py`* | `test_settings_service` |
| S-02 | Testar FFmpeg | `gui/tabs/settings_tab.py`, `_test_ffmpeg` | `app/diagnostics.py`* | `test_diagnostics` |
| S-03 | Idioma e limpeza de áudio | `gui/tabs/settings_tab.py`, `_save_settings` | `app/settings.py`* | `test_settings_service` |
| S-04 | Divisão de áudio longo: limite, pedaço, sobreposição e silêncio | `gui/tabs/settings_tab.py`, `_minutes_setting`, `_save_settings` | `app/settings.py`* | `test_settings_service` |
| S-05 | VAD, modelo VAD, contexto máximo e supressão de tokens | `gui/tabs/settings_tab.py`, `_save_settings` | `app/settings.py`* | `test_settings_service` |
| S-06 | Threads, beam size, best of e GPU | `gui/tabs/settings_tab.py`, `_save_settings` | `app/settings.py`* | `test_settings_service` |
| S-07 | Guardar áudio, guardar vídeo, melhor qualidade e streaming | `gui/tabs/settings_tab.py`, `_save_settings` | `app/settings.py`* | `test_settings_service` |
| S-08 | Ativar e testar notificações | `gui/tabs/settings_tab.py`, `_test_notification` | `integrations/notifications.py` | `test_notifications` |
| S-09 | Servidor e modelos do Ollama para chat e aprimoramento | `gui/tabs/settings_tab.py`, `_save_settings` | `app/settings.py`* | `test_settings_service` |
| S-10 | Memória: ativar, provedor, modelo e comando | `gui/tabs/settings_tab.py`, `_save_settings` | `app/settings.py`* | `test_settings_service` |
| S-11 | Memória: verificar saúde | `gui/tabs/settings_tab.py`, `_rag_health` | `core/rag_bridge.py` | `test_qt_settings` |
| S-12 | Memória: reindexar tudo, com confirmação e backup | `gui/tabs/settings_tab.py`, `_rag_backfill` | `core/rag_bridge.py` | `test_qt_settings` |
| S-13 | Memória: reconciliar | `gui/tabs/settings_tab.py`, `_rag_reconcile` | `core/rag_bridge.py` | `test_qt_settings` |
| S-14 | Memória: remover órfãos | `gui/tabs/settings_tab.py`, `_rag_prune` | `core/rag_bridge.py` | `test_qt_settings` |
| S-15 | Criar backup verificado | `gui/tabs/settings_tab.py`, `_backup_database` | `utils/backup.py` | `test_backup_sqlite` |
| S-16 | Restaurar backup | `gui/tabs/settings_tab.py`, `_restore_database` | `utils/backup.py` | `test_backup_sqlite` |
| S-17 | Validar e salvar tudo | `gui/tabs/settings_tab.py`, `_save_settings` | `app/settings.py`* | `test_settings_service` |

## 8. Exclusões aprovadas pelo operador em 15/12/2026

Não serão levadas para o Qt. Nenhuma executa trabalho útil hoje.

| ID | Item | Motivo |
|---|---|---|
| X-01 | Botão Drive | `gui/tabs/library_tab.py`, `_upload_to_drive` só avisa que será adicionado |
| X-02 | Botão Traduzir | `gui/tabs/library_tab.py`, `_translate_selected` só avisa que será adicionado |
| X-03 | Exportar Todos (ZIP) | `gui/tabs/library_tab.py`, `_export_all` só avisa que será adicionado |
| X-04 | Temas extras do ttk | São próprios do Tkinter; ficam claro e escuro |
| X-05 | Ganho estimado do streaming | Valor fictício; a GUI-PERF-012 já prevê retirá-lo |
| X-06 | `VideoPreview` e `SearchBox` | Componentes sem uso; a prévia do grupo A substitui o primeiro |
| X-07 | Edição no leitor | O texto aceita digitação, mas `gui/tabs/library_tab.py`, `_load_content` descarta tudo; o leitor Qt será só leitura |

## 9. Defeitos encontrados no inventário

A equivalência é com a função pretendida, não com o defeito. Nenhum foi corrigido nesta tarefa. Onde a etapa separa serviço e tela, as abas do Tkinter continuam com o limite ou filtro antigo, porque consultam `database.py` diretamente; corrigi-las exige tarefa própria.

| ID | Defeito | Evidência | Etapa que corrige |
|---|---|---|---|
| V-01 | A Biblioteca mostra só as 100 transcrições mais recentes; hoje há 150 | `database.py`, `get_all_transcriptions` com limite padrão, sem paginação na aba | QT-02D no serviço; QT-06A na tela |
| V-02 | O filtro `pt` não encontra nada: as 150 transcrições estão gravadas como `portuguese` | `gui/tabs/library_tab.py`, `_load_transcriptions`; contagem no banco | QT-02D no serviço; QT-06A na tela |
| V-03 | A busca da API e da CLI devolve campos trocados: o título sai com o número do vídeo | `app/library.py`, `list_transcriptions`; reproduzido em banco temporário | QT-02D |
| V-04 | Cancelar não interrompe o download em andamento | `core/downloader.py` e `core/streaming_downloader.py` não consultam cancelamento | QT-02C |
| V-05 | Fechar o app durante a fila deixa o item em `processing`, que "Processar Fila" ignora | `gui/tabs/queue_tab.py`, `_process_queue` aceita só `pending` e `failed` | QT-02B |
| V-06 | Cancelar durante a transcrição conta como falha e soma uma tentativa na fila | `core/worker.py`, `processar_lista` | QT-02B |
| V-07 | No arquivo local, a confirmação é ligada depois de o trabalho já poder iniciar | `gui/app.py`, `start_local_file` | QT-02C |
| V-08 | Notificações só existem no Windows; no Linux a opção não tem efeito | `integrations/notifications.py`, `notify_completion` depende de `winotify` | QT-08A |
| V-09 | Excluir uma transcrição deixa conversas sem dono no banco | `database.py`, `_connect` não ativa chaves estrangeiras; reproduzido. No banco real não há casos | QT-02D |
| V-10 | O Histórico mostra só 50 de 208 registros | `database.py`, `get_history` com limite padrão | QT-02D no serviço; QT-05A na tela |
| V-11 | Dois processos, como interface e CLI, podem executar trabalhos ao mesmo tempo | `app/jobs.py` conta os ativos fora da transação de `database.py`, `claim_next_queued_job`; reproduzido pelo GPT e nesta revisão | QT-02A; chega ao app instalado na QT-09R |

## 10. Recursos novos da v3

Não contam para a equivalência. Todos estão no escopo aprovado e devem passar nos próprios testes antes da QT-09.

### Grupo A: entrada, download e fila

| ID | Recurso | Etapa | Aceite | Teste |
|---|---|---|---|---|
| A-01 | Vários links e arquivos arrastados | QT-04A | Mistura de links, arquivos válidos e inválidos gera um item por entrada válida e aponta as inválidas | `test_qt_new_transcription` |
| A-02 | Prévia com título, miniatura e duração | QT-04B | Cancelar a prévia não cria trabalho; resposta atrasada é descartada | `test_input_resolution` |
| A-03 | Escolha de vídeos da playlist | QT-04B | Todos, nenhum ou parte; duplicados, indisponíveis e duração desconhecida sinalizados; ordem preservada | `test_qt_playlist` |
| A-04 | Qualidade máxima ou limite de 2160p, 1080p, 720p e 480p | QT-04A | Nunca ultrapassar o limite sem aviso e consentimento | `test_download_quality` |
| A-05 | Opções por item | QT-02B, QT-04A | Mudar preferências depois de enfileirar não altera a execução | `test_job_options` |
| A-06 | Sessão do navegador para cookies | QT-04A | Só a referência é gravada; logs, histórico e trabalhos não contêm cookies | `test_cookie_source` |
| A-07 | Reordenar pendentes e pausar o próximo | QT-02B, QT-05A | Ordem e pausa sobrevivem ao reinício; o item ativo termina | `test_queue_service` |
| A-08 | Pausar o download ativo | QT-05A | Oferecido só no modo tradicional com retomada comprovada; senão, oferecer cancelar. Pausa sobrevive ao reinício e libera a vez | `test_download_pause` |

### Grupo B: legendas

| ID | Recurso | Etapa | Aceite | Teste |
|---|---|---|---|---|
| L-01 | Cinco escolhas de origem do texto por item | QT-04C | Legenda publicada, automática, ausente, inválida e em outro idioma seguem a regra escolhida | `test_captions` |
| L-02 | Legenda sem baixar a mídia | QT-04C | Com retenção desligada, nenhum arquivo de mídia é transferido | `test_captions` |
| L-03 | Comparar e escolher a versão ativa | QT-06C | Busca, chat, exportação e memória usam só a versão ativa, sem indexação dupla; excluir a versão ativa segue os contratos, seção 8 | `test_text_source` |

### Grupo C: Biblioteca

| ID | Recurso | Etapa | Aceite | Teste |
|---|---|---|---|---|
| M-01 | Cartões e lista compacta, com paginação | QT-06A | 1.000 itens com imagens sintéticas distintas e ensaio com 10.000 | `test_qt_library` |
| M-02 | Miniaturas com cache, quadro local e capa reserva | QT-06B | Cache cheio, arquivo trocado, tela fechada e sem rede; imagem nunca aparece no cartão errado; 1.000 miniaturas dentro dos limites dos contratos, seção 10 | `test_covers` |
| M-03 | Busca também por título e nome de arquivo | QT-02D | Resultado único por transcrição | `test_library_service` |
| M-04 | Copiar link, abrir pasta, converter e transcrever de novo | QT-06C | Sem mídia, texto, revisões e exportação continuam disponíveis | `test_qt_library` |
| M-05 | Remover registro separado de apagar arquivo | QT-06C | Cada ação diz o que será removido e pede confirmação própria; mídia compartilhada lista as transcrições afetadas | `test_library_service` |

### Grupo D: diagnóstico, modelos e dispositivo

| ID | Recurso | Etapa | Aceite | Teste |
|---|---|---|---|---|
| T-01 | Estado, caminho e versão dos componentes | QT-08B | Falta de Ollama ou Whisper não impede conversão local | `test_diagnostics` |
| T-02 | Automático, CPU ou GPU específica | QT-08B | CPU forçada, CUDA confirmada, GPU ausente e troca registrada com motivo; GPU exigida pede autorização antes de mudar | `test_device_selection` |
| T-03 | Gerenciar modelos do whisper.cpp | QT-08C | Espaço conferido, carregamento testado, modelo em uso protegido | `test_model_manager` |
| T-04 | Instalar e atualizar componentes por ação explícita | QT-08C | Origem e integridade conferidas; falha preserva a versão anterior | `test_component_updates` |

### Grupo E: conversor de mídia

| ID | Recurso | Etapa | Aceite | Teste |
|---|---|---|---|---|
| K-01 | Conversão simples, individual e em lote | QT-05B, QT-05C | Tabela de testes do conversor no plano | `test_media_conversion` |
| K-02 | Trocar contêiner sem recodificar | QT-05B | Faixas e codecs preservados; combinação incompatível bloqueada com explicação | `test_media_conversion` |
| K-03 | Modo avançado | QT-05D | Cada característica validada pelo método indicado nos contratos, seção 9 | `test_media_conversion_advanced` |
| K-04 | Aceleração por hardware | QT-05D | Oferecida só após conversão curta bem-sucedida | `test_media_conversion_advanced` |
| K-05 | Converter a partir da Biblioteca e transcrever o resultado | QT-06C | Transcrição só começa por escolha do usuário | `test_qt_library`, `test_qt_conversion` |
