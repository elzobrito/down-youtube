# Validação da interface Qt: equivalência, desempenho e acessibilidade

**Tarefa:** QT-09. **Data:** 21/12/2026. **Executor:** claude-code (agent-impl).

**Resultado:** as 138 funções exigidas pela equivalência têm evidência, com uma falta encontrada e corrigida aqui (G-05). Os critérios gerais do plano foram atendidos, com as ressalvas da seção Limites. As outras 7 linhas (X-01 a X-07) são exclusões já aprovadas.

## Falta corrigida

| Item | O que havia | Correção |
|---|---|---|
| G-05, abrir a pasta de saída | A janela tinha o gancho, mas nenhuma tela oferecia o botão | Botão em Nova transcrição (cabeçalho das recentes) e em Configurações (ao lado do campo). Avisa quando a pasta não existe ou nada a abre |
| `test_data_upgrade`, caso `uvicorn_api_main` | Falhava com a pasta temporária padrão do pytest, apontado na revisão da QT-08C | O app ignora de propósito processos com "pytest" no comando, e o caminho do programa falso tinha essa palavra. Só o teste mudou |

## Critérios gerais

| Critério | Meta | Medido | Situação |
|---|---|---|---|
| Thread principal | sem rede, SQL demorado ou subprocesso | `gui_qt/` não importa esses módulos (`test_import_boundaries`); com o banco travado por 300 ms, o maior atraso foi 1,2 ms | atendido |
| Atraso de evento sob carga | p95 < 100 ms | 0,7 a 0,9 ms durante a transcrição real; pico isolado de 84,5 ms | atendido |
| Atualização visual normal | p95 ≤ 16 ms | 3,1 a 4,1 ms, com desenho | atendido |
| Duração da transcrição | mediana até +5% | −1,0% | atendido |
| Biblioteca com 1.000 capas distintas | utilizável | primeira página em 368 ms; nenhum evento atrasou mais de 21 ms | atendido |
| Ensaio extra com 10.000 | — | primeira página em 340 ms; atraso p95 de 33 ms, máximo de 109 ms; +23 MB depois de percorrer tudo | informado |
| Memória | sem crescimento contínuo após 20 trabalhos | 195,8 → 197,5 MB em 20; 197,8 MB em 60; threads 1 → 1 | atendido |
| Cancelar e fechar | sem subprocesso ou thread órfão | `test_job_cancel_contract`, `test_qt_close`; toda janela dos testes confere a ponte vazia ao fechar | atendido |
| Sem rede | Biblioteca utilizável, com capa reserva | `test_covers`: `without_network_uses_the_disk_and_does_not_insist` | atendido |
| Telas | 1000×650, 1366×768, 1920×1080; 100% a 200%; Wayland e X11 | `test_qt_accessibility` nas seis telas, em 100, 125, 150 e 200%; X11 e Wayland abaixo | atendido |
| Acessibilidade | teclado, foco visível, contraste nos dois temas | `test_qt_accessibility`, abaixo | atendido |

## Duração em três modos

Mesma mídia (primeiros 300 s do arquivo de referência, SHA-256 `9fff2b6f…e79b6c23`), mesmo modelo (`ggml-small`), mesma cópia do banco e mesma coleta. Cada execução em processo próprio, em ordem alternada, depois de esperar a temperatura inicial (até 3 °C acima da referência, 88 °C na CPU e 68 °C na placa). Todas em CUDA0.

| Modo | Whisper, 3 execuções (s) | Mediana | Diferença | CPU do Python | Frequência CPU / placa |
|---|---|---|---|---|---|
| Sem interface | 19,95 / 20,32 / 19,57 | 19,95 | — | 0,21 s | 2.411 / 1.673 MHz |
| Tkinter | 19,94 / 19,87 / 19,70 | 19,87 | −0,4% | 1,12 s | 2.570 / 1.601 MHz |
| Qt | 20,58 / 19,70 / 19,75 | 19,75 | −1,0% | 2,15 s | 2.458 / 1.606 MHz |

- A frequência média variou 7,1% na CPU e 4,6% na placa entre os modos, abaixo dos 10% que invalidariam o bloco. As nove partidas ficaram na faixa. **Conclusivo.**
- O texto saiu idêntico nas nove execuções. As diferenças negativas são ruído: nenhuma interface acelera o Whisper.
- A CPU do Python no Qt inclui abrir e fechar a janela.

## Janela, Qt e Tkinter

Três processos de cada, com 200 atualizações. Valores em ms: mediana / p95 / máximo, do pior dos três.

| Medida | Tkinter | Qt |
|---|---|---|
| Atualização completa na thread principal | 5,3 / 8,5 / 15,7 | 2,4 / 4,1 / 6,2 |
| Atraso de evento, normal | 3,7 / 5,2 / 7,4 | 0,0 / 0,8 / 1,1 |
| Maior atraso com o banco travado por 300 ms | 264 | 1,2 |
| Abrir a janela | 382 | 788 |
| Atualizar a Biblioteca | 4,3 / 6,3 / 6,3 | 37,8 / 42,0 / 42,0 |

A Biblioteca do Qt lê fora da thread principal: os 42 ms são o tempo até a lista voltar, com a janela livre. O Tkinter mostra só 100 itens.

## Acessibilidade

`tests/test_qt_accessibility.py` abre as seis telas reais, com dados:

- todo controle tem nome acessível, e todo botão tem dica (G-13);
- o Tab chega a todo controle ligado, e o foco muda o desenho nos dois temas;
- contraste de texto de no mínimo 4,5:1 nos dois temas, medido nos pixels desenhados, não na lista de cores;
- nada fora da área nem com texto cortado nos três tamanhos e nas quatro escalas.

Para conferir que os testes acusam defeito, três foram provocados numa cópia (texto apagado, nomes retirados, foco sem borda): todos reprovados.

## Janela no desktop (G-02)

| Ambiente | Observado |
|---|---|
| X11 (Xvfb) | `WM_CLASS` = `youtube-transcriber`, título `YouTube Transcriber`, ícone de 512×512 na janela |
| Wayland (GNOME Shell sem monitor) | `set_app_id("youtube-transcriber")` e título corretos; o ícone vem do atalho instalado, que tem o mesmo nome |

O aplicativo também está em uso na sessão Wayland do operador desde a QT-09A.

## Suíte completa

Rodada no código final desta entrega, em dados isolados, 6 partes por vez:

| Configuração | Aprovados | Ignorados | Falhas |
|---|---|---|---|
| Com PySide6 | 1069 | 0 | 0 |
| Sem PySide6 | 789 | 273 (telas Qt) | 1 |

- A falha é a intermitente já registrada nas tarefas anteriores, em `test_data_upgrade`: o preparo dos dados recusa, por segurança, quando não consegue inspecionar um processo Python do usuário. A causa foi identificada agora: o `apport`, relator de falhas do sistema, que nesta máquina abre um Python protegido cada vez que um `pwsh` alheio ao projeto cai. Nada a ver com PySide6. O arquivo rodado sozinho: com PySide6, 12 de 12; sem, três rodadas de cinco com 12 de 12 e duas com essa recusa.
- Para quem prepara os dados, o efeito é uma recusa com aviso, sem gravar nada; basta repetir.
- Nenhuma falha nova. Nenhum teste removido ou enfraquecido. Projeto e bancos reais com os mesmos hashes antes e depois.
- 30 casos novos em relação à QT-08C, contando os 28 de acessibilidade.

## Limites

- **Escala de 200% em tela de 1920×1080:** a janela mínima (1000×650) passa a ocupar 2000×1300 pontos e não cabe. O conteúdo não corta, mas a janela sai da tela. Em 150% cabe.
- **Rolagem da Biblioteca:** saltar uma tela inteira de cartões custa 19 a 23 ms de desenho no p95, acima dos 16 ms da atualização normal. Não atrasa outros eventos de forma perceptível, mas a rolagem rápida pode perder quadros.
- **Memória:** o Qt usa cerca de 196 MB; o Tkinter, 62 MB.
- **Mídia longa:** a comparação usou 300 s, não o arquivo inteiro de 1.539 s, cuja medição anterior (GUI-PERF-011) foi inconclusiva pela temperatura. A máquina já parte de 88 °C.
- Desenho por software em tela virtual; na placa de vídeo real os tempos podem ser outros.
- **Windows não foi testado** e não deve ser declarado compatível. Leitor de tela não foi testado, só os nomes que ele leria.

## Evidência por ID

Casos em `tests/`, sem o prefixo `test_` no nome do caso.

| ID | Função | Evidência |
|---|---|---|
| G-01 | Abrir com tamanho calculado, mínimo 1000×650 | `test_qt_shell`: `shell_geometry_identity_accessibility_and_about`; `test_qt_accessibility`: `everything_fits_in_the_three_sizes` |
| G-02 | Ícone e identificação da janela no desktop | Ensaio em tela real, seção Janela no desktop |
| G-03 | Trocar de área por abas | `test_qt_shell`: `shell_geometry_identity_accessibility_and_about`, `registered_page_and_queue_hooks` |
| G-04 | Importar lista `.txt` pelo menu | `test_qt_queue`: `import_list_ignores_blanks_and_comments` |
| G-05 | Abrir pasta de saída | `test_qt_new_transcription`: `output_folder_opens_or_explains_why_not`; `test_qt_settings`: `output_folder_opens_or_explains_why_not` |
| G-06 | Sobre | `test_qt_shell`: `shell_geometry_identity_accessibility_and_about`; `test_qt_settings`: `theme_about_and_notification` |
| G-07 | Ctrl+L foca o campo de link | `test_qt_shortcuts`: `link_select_all_and_escape` |
| G-08 | Ctrl+A seleciona tudo nos campos | `test_qt_shortcuts`: `link_select_all_and_escape` |
| G-09 | Esc cancela o trabalho, salvo em campo de texto | `test_qt_shortcuts`: `link_select_all_and_escape`; `test_qt_library`: `escape_in_search_keeps_active_job` |
| G-10 | Sair com trabalho ativo pede confirmação e cancela | `test_qt_close`: `close_confirm_refuse_then_cancel`, `real_worker_interaction_and_child_shutdown` |
| G-11 | Avisar que já há um processamento | `test_qt_new_transcription`: `job_of_another_process_is_followed`; `test_qt_queue`: `add_by_enter_keeps_what_was_not_accepted` |
| G-12 | Menu de contexto: copiar, recortar, colar, selecionar tudo, limpar | `test_qt_shortcuts`: `edit_menu_keyboard_and_read_only` |
| G-13 | Dicas ao passar o mouse | `test_qt_accessibility`: `every_control_has_a_name_and_buttons_say_what_they_do` |
| G-14 | Temas claro e escuro, aplicados na hora | `test_qt_theme`: `theme_immediate_ordered_and_saved_on_close`, `theme_roundtrip_with_settings` |
| G-15 | Notificar o fim do trabalho | `test_notifications`: `linux_sends_title_and_escaped_body`, `worker_notifies_only_when_enabled` |
| D-01 | Processar link por botão ou Enter; Esc limpa o campo | `test_qt_new_transcription`: `clipboard_offer_keyboard_and_paste` |
| D-02 | Preencher com link da área de transferência ao abrir a aba, se o campo estiver vazio | `test_qt_new_transcription`: `clipboard_offer_keyboard_and_paste` |
| D-03 | Colar link pelo menu de contexto | `test_qt_new_transcription`: `clipboard_offer_keyboard_and_paste` |
| D-04 | Campo vazio: oferecer o link copiado ou avisar | `test_qt_new_transcription`: `clipboard_offer_keyboard_and_paste` |
| D-05 | Playlist: contar e confirmar antes de processar tudo | `test_qt_new_transcription`: `playlist_is_counted_and_confirmed` |
| D-06 | Vídeo com playlist: escolher só o vídeo ou a lista | `test_qt_new_transcription`: `video_inside_a_list_asks_what_to_do` |
| D-07 | Sites além do YouTube, inclusive conjuntos | `test_input_resolution`: `details_of_another_site_keep_repeated_entries_marked` |
| D-08 | Arquivo local de áudio ou vídeo | `test_qt_new_transcription`: `mixed_entries_keep_invalid_ones_in_the_field` |
| D-09 | Cancelar | `test_qt_new_transcription`: `cancel_one_item_or_the_whole_batch`; `test_job_cancel_contract`: `defect_d1_hung_server_cancel_video_and_playlist_under_12s` |
| D-10 | Confirmar reprocessamento de duplicados (link, vídeo ou áudio) | `test_qt_new_transcription`: `confirmation_is_announced_and_completion_refreshes_library`; `test_interactions`: `worker_on_duplicate_policies_and_cpu_fallback_interaction` |
| D-11 | Modo do pipeline | `test_qt_progress`: `failure_mode_and_technical_details` |
| D-12 | Progresso de download, conversão e transcrição | `test_qt_progress`: `streaming_shows_the_download_measure_and_live_speed`, `nothing_published_yet_shows_activity_without_number` |
| D-13 | Tempo, disco, threads, CPU e rede | `test_qt_progress`: `streaming_shows_the_download_measure_and_live_speed` |
| D-14 | Detalhes técnicos recolhíveis: download, conversão, transcrição e arquivos | `test_qt_progress`: `failure_mode_and_technical_details` |
| D-15 | Log com cores por nível e rolagem automática | `test_qt_log`: `levels_have_colors_in_both_themes`, `follows_the_end_unless_the_user_is_reading` |
| D-16 | Salvar log em arquivo | `test_qt_log`: `save_and_clear` |
| D-17 | Limpar log com confirmação | `test_qt_log`: `save_and_clear` |
| D-18 | Ao concluir, atualizar Biblioteca e Histórico | `test_qt_new_transcription`: `confirmation_is_announced_and_completion_refreshes_library` |
| F-01 | Adicionar link por botão ou Enter; Esc limpa | `test_qt_queue`: `add_by_enter_keeps_what_was_not_accepted` |
| F-02 | Expandir playlist ao adicionar; vídeo com lista entra sozinho | `test_input_resolution`: `resolve_single_playlist_context_external_local_and_batches` |
| F-03 | Listar link, estado e data | `test_qt_queue`: `order_changes_by_button_key_and_drag` |
| F-04 | Copiar link | `test_qt_queue`: `copy_names_and_smallest_window` |
| F-05 | Remover um ou mais selecionados | `test_qt_queue`: `remove_one_several_and_one_that_already_started` |
| F-06 | Limpar fila | `test_qt_queue`: `clear_asks_first_and_keeps_failures` |
| F-07 | Importar `.txt`, ignorando linhas vazias e com `#` | `test_qt_queue`: `import_list_ignores_blanks_and_comments` |
| F-08 | Processar pendentes e falhos | `test_qt_queue`: `process_all_or_only_the_selected`; `test_queue_service`: `defect_f08_gui_process_queue_reprocesses_failed_and_excludes_cli_failures` |
| F-09 | Atualizar estado por item e contar tentativas | `test_qt_queue`: `failure_shows_reason_and_attempts_and_can_be_retried` |
| F-10 | Manter a fila entre aberturas do app | `test_qt_queue`: `paused_queue_survives_a_restart`; `test_queue_migration`: `defect_legacy_queue_and_queued_batch_migrated_once_per_contract_table` |
| B-01 | Listar título, canal, palavras, data e uso | `test_qt_library`: `item_fields_and_missing_values` |
| B-02 | Buscar no conteúdo, inclusive revisão aprovada | `test_qt_library`: `search_fields_wildcards_and_clear`; `test_library_service`: `defect_m03_search_covers_title_filename_and_content_without_duplicates` |
| B-03 | Limpar busca por botão ou Esc | `test_qt_library`: `search_fields_wildcards_and_clear`, `escape_in_search_keeps_active_job` |
| B-04 | Filtrar por idioma | `test_qt_library`: `all_150_portuguese_items_reachable_and_filtered`; `test_library_service`: `defect_v02_language_filter_pt_matches_portuguese_without_rewriting_db` |
| B-05 | Totais de transcrições, palavras e horas | `test_qt_library`: `all_150_portuguese_items_reachable_and_filtered` |
| B-06 | Estado vazio com orientação | `test_qt_library`: `empty_error_and_retry` |
| B-07 | Prévia com título, canal, link, palavras e revisão ativa | `test_qt_library`: `preview_versions_words_and_copy` |
| B-08 | Alternar Original, Aprimorada e Estudo | `test_qt_library`: `preview_versions_words_and_copy`; `test_library_service`: `control_view_selection_matches_tk_rule` |
| B-09 | Voltar ao original, com reindexação | `test_qt_revisions`: `back_to_the_original_asks_and_updates_the_reader`; `test_revisions_service`: `reject_and_return_to_the_original_keep_the_history` |
| B-10 | Abrir leitor por botão ou duplo clique | `test_qt_reader`: `opens_by_click_double_click_and_enter` |
| B-11 | Abrir áudio externamente | `test_qt_reader`: `opens_media_folder_and_copies_link` |
| B-12 | Abrir vídeo externamente | `test_qt_reader`: `opens_media_folder_and_copies_link` |
| B-13 | Copiar texto da versão escolhida | `test_qt_library`: `preview_versions_words_and_copy` |
| B-14 | Marcar e desmarcar como usado | `test_qt_library`: `used_toggles_only_the_shown_item`; `test_library_service`: `control_set_used_is_explicit_and_refuses_unavailable` |
| B-15 | Excluir com confirmação; recusar durante aprimoramento | `test_qt_library`: `delete_single_lists_impact_and_cancel_changes_nothing`; `test_library_service`: `control_delete_is_refused_while_any_version_is_improving` |
| B-16 | Exportar TXT, SRT, VTT, DOCX, PDF e Markdown da versão escolhida | `test_qt_reader`: `exports_the_chosen_version_in_all_formats` |
| B-17 | Leitor: copiar tudo | `test_qt_library`: `preview_versions_words_and_copy` |
| B-18 | Leitor: localizar e realçar texto | `test_qt_reader`: `find_ignores_case_and_accents_and_walks_both_ways` |
| B-19 | Leitor: exportar pelos mesmos formatos | `test_qt_reader`: `exports_the_chosen_version_in_all_formats` |
| B-20 | Aviso breve de ação concluída | `test_qt_library`: `preview_versions_words_and_copy` |
| R-01 | Aprimorar com modelo local; impedir repetição simultânea | `test_qt_revisions`: `improve_shows_progress_and_opens_the_draft`; `test_revisions_service`: `same_transcription_is_not_improved_twice_at_once` |
| R-02 | Oferecer rascunho existente | `test_qt_revisions`: `existing_draft_is_offered_before_creating_another` |
| R-03 | Progresso por trecho e cancelamento sem salvar parcial | `test_qt_revisions`: `cancel_saves_nothing_and_frees_the_button`; `test_revisions_service`: `cancel_does_not_wait_for_the_model_and_saves_nothing` |
| R-04 | Ollama indisponível com mensagem clara | `test_qt_revisions`: `unavailable_ollama_is_explained_on_the_screen` |
| R-05 | Histórico de revisões: número, estado, ativa, modelo, trechos e data | `test_qt_revisions`: `history_lists_every_revision_and_only_the_draft_is_editable` |
| R-06 | Comparar original, proposta e Estudo | `test_qt_revisions`: `compares_the_original_with_the_transcription_and_the_study` |
| R-07 | Marcar propostas por duplo clique ou espaço, com recompilação | `test_qt_revisions`: `space_and_double_click_toggle_and_rebuild_the_text` |
| R-08 | Destacar propostas perigosas e não validadas | `test_qt_revisions`: `dangerous_and_unverified_are_written_not_only_coloured` |
| R-09 | Aprovar, com confirmação extra se houver comando perigoso | `test_qt_revisions`: `dangerous_approval_asks_and_the_reader_shows_the_new_text`; `test_revisions_service`: `approving_uses_the_selection_and_dangerous_needs_a_yes` |
| R-10 | Rejeitar com confirmação | `test_qt_revisions`: `reject_asks_and_keeps_the_text` |
| C-01 | Abrir chat da transcrição | `test_qt_chat`: `first_question_with_the_keyboard` |
| C-02 | Criar, abrir e excluir conversas | `test_qt_chat`: `conversations_are_listed_opened_and_deleted` |
| C-03 | Enviar com Enter; Shift+Enter quebra linha | `test_qt_chat`: `first_question_with_the_keyboard` |
| C-04 | Resposta em fluxo, com erro visível | `test_qt_chat`: `failure_gives_the_question_back_and_shows_why_once`; `test_chat_service`: `answer_streams_and_is_saved_with_its_question` |
| C-05 | Escopo do vídeo ou da biblioteca inteira | `test_qt_chat`: `each_conversation_shows_its_version_and_scope_default`; `test_chat_service`: `memory_and_scope` |
| C-06 | Usar memória e, sem resultado, o texto completo limitado | `test_chat_service`: `memory_off_or_updating_uses_the_text_in_use`, `long_history_and_long_text_are_limited` |
| C-07 | Estado do Ollama e da memória | `test_qt_chat`: `failure_gives_the_question_back_and_shows_why_once`; `test_chat_service`: `ollama_absent_or_without_the_model` |
| H-01 | Listar título, resultado e data; atualizar | `test_qt_history`: `every_record_is_reachable_and_search_is_complete`, `new_record_keeps_selection` |
| H-02 | Reprocessar por botão, menu ou duplo clique; arquivo local e conversão conforme contratos, seção 9 | `test_qt_history`: `reprocess_puts_the_link_in_the_queue`, `conversion_is_repeated_with_its_options` |
| H-03 | Copiar link | `test_qt_history`: `open_media_only_when_it_exists` |
| H-04 | Abrir áudio e vídeo externamente | `test_qt_history`: `open_media_only_when_it_exists` |
| H-05 | Limpar com confirmação | `test_qt_history`: `clear_erases_only_the_records` |
| S-01 | Caminhos de FFmpeg, whisper-cli, modelo, cookies e pasta de saída | `test_qt_settings`: `all_fields_are_saved_and_come_back`, `smallest_window_names_and_file_choice` |
| S-02 | Testar FFmpeg | `test_diagnostics`: `card_tests_what_is_typed_before_saving` |
| S-03 | Idioma e limpeza de áudio | `test_qt_settings`: `all_fields_are_saved_and_come_back`, `every_tkinter_setting_is_on_the_page` |
| S-04 | Divisão de áudio longo: limite, pedaço, sobreposição e silêncio | `test_qt_settings`: `all_fields_are_saved_and_come_back`, `long_audio_limit_of_one_hour_is_shown_and_kept` |
| S-05 | VAD, modelo VAD, contexto máximo e supressão de tokens | `test_qt_settings`: `all_fields_are_saved_and_come_back` |
| S-06 | Threads, beam size, best of e GPU | `test_qt_settings`: `all_fields_are_saved_and_come_back` |
| S-07 | Guardar áudio, guardar vídeo, melhor qualidade e streaming | `test_qt_settings`: `all_fields_are_saved_and_come_back` |
| S-08 | Ativar e testar notificações | `test_qt_settings`: `theme_about_and_notification`; `test_notifications`: `linux_refusal_and_silence_are_errors` |
| S-09 | Servidor e modelos do Ollama para chat e aprimoramento | `test_qt_settings`: `all_fields_are_saved_and_come_back` |
| S-10 | Memória: ativar, provedor, modelo e comando | `test_qt_settings`: `all_fields_are_saved_and_come_back` |
| S-11 | Memória: verificar saúde | `test_qt_settings`: `memory_check_sync_prune_and_reindex` |
| S-12 | Memória: reindexar tudo, com confirmação e backup | `test_qt_settings`: `memory_check_sync_prune_and_reindex`, `long_memory_task_stops_after_the_current_item` |
| S-13 | Memória: reconciliar | `test_qt_settings`: `memory_check_sync_prune_and_reindex` |
| S-14 | Memória: remover órfãos | `test_qt_settings`: `memory_check_sync_prune_and_reindex` |
| S-15 | Criar backup verificado | `test_qt_settings`: `backup_and_restore_from_the_page`; `test_backup_sqlite`: `backup_api_quick_check_and_hash` |
| S-16 | Restaurar backup | `test_qt_settings`: `backup_and_restore_from_the_page`; `test_backup_sqlite`: `restore_keeps_a_usable_copy_of_the_current_database` |
| S-17 | Validar e salvar tudo | `test_qt_settings`: `invalid_values_save_nothing_and_are_pointed_out`; `test_settings_service`: `control_atomic_save_settings_rolls_back_on_mid_failure` |
| V-01 | A Biblioteca mostra só as 100 transcrições mais recentes; hoje há 150 | `test_qt_library`: `all_150_portuguese_items_reachable_and_filtered`; `test_library_service`: `defect_v01_library_pagination_10000_transcriptions_total_no_gaps_and_timing` |
| V-02 | O filtro `pt` não encontra nada: as 150 transcrições estão gravadas como `portuguese` | `test_library_service`: `defect_v02_language_filter_pt_matches_portuguese_without_rewriting_db` |
| V-03 | A busca da API e da CLI devolve campos trocados: o título sai com o número do vídeo | `test_library_service`: `defect_v03_library_search_returns_title_not_video_id_in_service_api_and_cli` |
| V-04 | Cancelar não interrompe o download em andamento | `test_job_cancel_contract`: `defect_d1_hung_server_cancel_video_and_playlist_under_12s`, `defect_d2_cross_process_cancel_reaches_running_executor` |
| V-05 | Fechar o app durante a fila deixa o item em `processing`, que "Processar Fila" ignora | `test_queue_service`: `defect_gui_cancel_keeps_interrupted_and_unstarted_visible_and_reprocessable`, `defect_close_right_after_item_finishes_reverts_next_interrupted_and_keeps_prior_cancelled` |
| V-06 | Cancelar durante a transcrição conta como falha e soma uma tentativa na fila | `test_queue_migration`: `defect_v06_cancel_during_transcription_does_not_record_error_in_history` |
| V-07 | No arquivo local, a confirmação é ligada depois de o trabalho já poder iniciar | `test_interactions`: `v07_gui_registers_single_handler_before_worker_loop_and_batch_continues` |
| V-08 | Notificações só existem no Windows; no Linux a opção não tem efeito | `test_notifications`: `linux_sends_title_and_escaped_body` |
| V-09 | Excluir uma transcrição deixa conversas sem dono no banco | `test_text_source`: `defect_v09_delete_transcription_removes_chats_messages_translations_and_revisions_atomically` |
| V-10 | O Histórico mostra só 50 de 208 registros | `test_qt_history`: `every_record_is_reachable_and_search_is_complete`; `test_history_service`: `defect_v10_history_pagination_10000_records_total_filters_and_timing` |
| V-11 | Dois processos, como interface e CLI, podem executar trabalhos ao mesmo tempo | `test_job_claim`: `defect_eight_processes_40_rounds_never_more_than_one_running_and_index_rejects_second` |
| A-01 | Vários links e arquivos arrastados | `test_qt_new_transcription`: `mixed_entries_keep_invalid_ones_in_the_field`, `links_separated_by_spaces_are_separate_items` |
| A-02 | Prévia com título, miniatura e duração | `test_qt_playlist`: `preview_shows_title_channel_and_duration_without_creating_a_job` |
| A-03 | Escolha de vídeos da playlist | `test_qt_playlist`: `choosing_keeps_the_order_and_asks_the_site_only_once` |
| A-04 | Qualidade máxima ou limite de 2160p, 1080p, 720p e 480p | `test_download_quality`: `height_limit_is_strict_for_both_presets`, `above_limit_needs_consent` |
| A-05 | Opções por item | `test_qt_new_transcription`: `each_submission_freezes_its_own_options`; `test_job_options`: `defect_changing_global_settings_after_enqueue_does_not_affect_job_execution` |
| A-06 | Sessão do navegador para cookies | `test_cookie_source`: `every_download_path_uses_the_browser` |
| A-07 | Reordenar pendentes e pausar o próximo | `test_qt_queue`: `order_changes_by_button_key_and_drag`, `item_pause_skips_it_until_resumed` |
| A-08 | Pausar o download ativo | `test_download_pause`: `pause_frees_the_turn_survives_a_restart_and_resumes`; `test_qt_queue`: `download_pause_button_follows_what_is_possible` |
| L-01 | Cinco escolhas de origem do texto por item | `test_captions`: `qt_new_transcription_exposes_five_text_sources_and_caption_language`, `l01_caption_only_skips_without_whisper_and_continues_batch` |
| L-02 | Legenda sem baixar a mídia | `test_captions`: `l01_and_l02_prefer_author_caption_saves_without_downloading_media` |
| L-03 | Comparar e escolher a versão ativa | `test_qt_reader`: `comparing_changes_nothing_and_activating_switches_everywhere`; `test_text_source`: `control_qt_to_tkinter_to_qt_comparison_delete_flow` |
| M-01 | Cartões e lista compacta, com paginação | `test_qt_library`: `end_key_loads_everything_once_and_can_be_cancelled`, `layout_sizes_themes_and_long_text` |
| M-02 | Miniaturas com cache, quadro local e capa reserva | `test_covers`: `remote_cover_is_shrunk_and_kept_on_disk`, `local_frame_follows_the_file_and_waits_for_the_running_job`, `without_network_uses_the_disk_and_does_not_insist` |
| M-03 | Busca também por título e nome de arquivo | `test_library_service`: `defect_m03_search_covers_title_filename_and_content_without_duplicates` |
| M-04 | Copiar link, abrir pasta, converter e transcrever de novo | `test_qt_reader`: `opens_media_folder_and_copies_link`, `transcribe_again_waits_in_the_queue_and_keeps_the_text`, `convert_opens_the_screen_with_the_media` |
| M-05 | Remover registro separado de apagar arquivo | `test_qt_reader`: `deleting_the_record_keeps_the_media`, `erasing_media_lists_every_user_and_keeps_the_texts` |
| T-01 | Estado, caminho e versão dos componentes | `test_diagnostics`: `everything_found_with_path_and_version` |
| T-02 | Automático, CPU ou GPU específica | `test_device_selection`: `chosen_card_is_asked_for_and_confirmed`, `processor_is_forced`; `test_diagnostics`: `item_can_choose_the_device` |
| T-03 | Gerenciar modelos do whisper.cpp | `test_model_manager`: `model_appears_only_after_being_checked_and_loaded`, `card_downloads_uses_and_removes_only_on_click` |
| T-04 | Instalar e atualizar componentes por ação explícita | `test_component_updates`: `updated_version_is_the_one_downloads_use_and_can_be_undone`, `card_only_uses_the_network_after_each_click` |
| K-01 | Conversão simples, individual e em lote | `test_qt_conversion`: `one_file_shows_the_name_before_and_the_result_after`, `batch_with_equal_names_and_one_refused` |
| K-02 | Trocar contêiner sem recodificar | `test_qt_conversion`: `reencoding_and_container_only_are_choices`; `test_media_conversion`: `accept_mp4_to_mkv_remux_copy_and_incompatible_blocked` |
| K-03 | Modo avançado | `test_media_conversion_advanced`: `video_options_reach_the_file`, `simple_screen_stays_simple` |
| K-04 | Aceleração por hardware | `test_media_conversion_advanced`: `a_listed_encoder_is_only_offered_after_a_real_conversion`, `real_card` |
| K-05 | Converter a partir da Biblioteca e transcrever o resultado | `test_qt_reader`: `convert_opens_the_screen_with_the_media`; `test_qt_conversion`: `result_is_transcribed_only_by_choice` |

## Reprodução

```bash
xvfb-run -a .venv/bin/python -B tests/bench_gui_jobs.py --qt-suite --json-out janela.json
xvfb-run -a .venv/bin/python -B tests/bench_gui_jobs.py --three-modes short --short-seconds 300 --json-out duracao.json
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_qt_accessibility.py
```

O ensaio lê o banco real só para copiar e confere o SHA-256 no fim: inalterado.
