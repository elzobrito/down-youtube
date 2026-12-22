# Desempenho e regressões da interface Tkinter

GUI-PERF-011 · 16/12/2026 · branch `gui-perf` · QA antes da migração para Qt

## Resultados principais

| Indicador | 97c634c | Estado avaliado | Leitura |
| --- | ---: | ---: | --- |
| Instruções SQL por get_job | 85 | 2 | PRAGMA e SELECT, zero commits na leitura |
| p95 do ciclo do script, mediana de três rodadas | 11,94 ms | 8,20 ms | Dentro de 16 ms nesta sessão |
| p95 do poll real em regime normal | 10,23 ms | 5,22 ms | 200 ciclos por versão |
| Maior poll sob trava de escrita de 300 ms | 334,26 ms | 1,85 ms | Meta de menos de 250 ms cumprida na versão atual |
| Commits de 100 progressos e 100 linhas dentro do worker | 400 | 0 | Exclui a renovação da atividade e o término |
| p95 do poll real em transcrição de 640 s | 88,30 ms | 75,25 ms | Ainda há pausas sob carga |
| p95 do atraso do timer sob a mesma carga | 51,80 ms | 36,73 ms | Dentro de 100 ms |

**A duração integral é inconclusiva.** Em uma das seis partidas, o equipamento não voltou à faixa térmica em dez minutos. Os tempos não demonstram aceleração pela interface. Na máquina sob carga, o custo de CPU do Python ainda é sensível à presença da janela. Os seis resultados integrais coincidiram por hash, com CUDA0 confirmado nos 36 trechos. O ensaio de streaming identificou perda de áudio na conversão de um M4A válido. Não há aprovação do conjunto neste relatório.

## Material e isolamento

O estado antigo (`old`) é o arquivo Git de `97c634cefb266c5b01d86a7af6cf19c5b02366de` mais uma cópia do script de medição. O atual (`new`) contém os arquivos locais sobre `4f2240eac0141125dee5cbeb543da09493109c17`. A lista de hashes ao fim distingue o conteúdo efetivamente medido. O benchmark ficou intacto. As seis execuções avisaram que não havia repositório Git na cópia. A coleta interna registrou revisão desconhecida. Revisão, ambiente e atalho foram conferidos à parte na origem.

- Linux 7.0.0-48-generic, i7-7700HQ de oito CPUs lógicas, GTX 1050 Ti de 4 GiB, driver 580.196.07. Python 3.14.4 no ambiente instalado usado nas medições e na .venv usada nos testes. Tema Light (Custom).
- HOME, banco, saídas e diretório de trabalho em ext4. SQLite em modo delete, 11.668 KiB. Backup da base aberta em mode=ro pela API SQLite. Na cópia, fila limpa, jobs neutralizados, textos e metadados substituídos e cookies, RAG e notificações desligados. 186 vídeos, 150 transcrições, 208 históricos e 59 jobs antes dos cenários. Os resultados publicados não contêm material transcrito.
- SHA-256 real antes e após os ensaios automáticos `16b55b3255d3f2a85193fc63c1e11fd2089ee1c0da7143924becd55d70a8ed06`. O indicador real_db_unchanged_sha256 foi verdadeiro nas seis rodadas e verifica somente a cópia `a2faca39d3a862ea8a769651ef16e6e3c53f24aa184796367627e0c9a2bd997c`.
- PCM s16le mono, 16 kHz. SHA-256 do WAV de 120 s `1f35700759309bc56ece7f67fd191ce0001dac875946cfe1bb18bfbbe5ed03e4` e de 1.538,88 s `5bae06ae124d767a6e1b7c2e89425b2bd04b989a0ea8064a08406e7cacf5897b`. Mesma mídia da linha de base. ggml-small.bin, português, Silero v6.2.0, threads automáticas, beam e best-of 1, contexto 1, limiar 600 s, trechos de 300 s com sobreposição de 5 s e busca de silêncio de 15 s.
- A mediana de 150 amostras a cada 2 s durante cinco minutos sem ensaio ativo foi 93 °C em x86_pkg_temp e 71 °C na GPU. Havia atividade concorrente e o contador térmico do pacote já avançava. Consulta antes de cada execução, tolerância absoluta de 3 °C nos dois dispositivos, intervalo de 3 s, limite de 599 s mais o custo da consulta. Durante o ensaio, amostras externas aproximadamente a cada segundo por scaling_cur_freq e nvidia-smi. O script original não produz essa telemetria.
- Nos pares, o mesmo run_whisper_gui_pair do benchmark usa Transcriber em thread, com persistência direta em app.jobs, e opcionalmente cria a janela. O tempo Whisper inclui a orquestração de segmentos. O ciclo real com o worker completo foi medido em separado. Aquecimento de 15 s, seguido de três pares curtos e três integrais. A ordem inicial alterna entre pares e é invertida entre blocos. A razão das frequências médias não excedeu 10% em nenhum bloco. Por isso a regra de frequência não acionou repetição.


## Ciclos na mesma sessão

Xvfb, cópia sanitizada, 200 ciclos por rodada. Cada trio indica mediana / p95 / máximo em ms. O ciclo sintetizado pelo script inclui o processamento de tarefas ociosas do Tk. A coluna do timer mede o atraso acima de 50 ms.

| Ordem | Abertura | Ciclo | CPU Python | SQL | Desenho | Timer normal | Consulta sob trava | Timer com join, máx. |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| old1 | 274.59 | 8.74 / 12.24 / 22.84 | 7.61 / 10.95 / 20.47 | 3.74 / 5.05 / 6.63 | 5.00 / 7.57 / 18.72 | 3.89 / 5.20 / 8.20 | 335.89 | 310.917 |
| new1 | 221.96 | 5.00 / 6.75 / 12.90 | 3.80 / 5.53 / 9.83 | 0.76 / 1.11 / 1.20 | 4.25 / 5.76 / 12.35 | 3.60 / 5.24 / 6.96 | 4.27 | 251.076 |
| old2 | 198.24 | 7.27 / 10.14 / 24.66 | 6.18 / 8.91 / 22.01 | 2.83 / 4.26 / 5.90 | 4.34 / 6.20 / 20.23 | 3.47 / 4.86 / 17.66 | 337.21 | 290.909 |
| new2 | 263.27 | 5.76 / 8.55 / 17.49 | 4.60 / 7.22 / 14.42 | 0.98 / 1.21 / 3.94 | 4.88 / 7.42 / 16.54 | 3.70 / 4.93 / 5.85 | 4.83 | 300.547 |
| old3 | 284.6 | 9.12 / 11.94 / 23.40 | 7.90 / 10.46 / 20.16 | 3.84 / 5.07 / 5.68 | 5.08 / 7.14 / 20.20 | 3.72 / 4.58 / 6.81 | 339.54 | 340.06 |
| new3 | 237.41 | 5.80 / 8.20 / 15.41 | 4.64 / 7.00 / 12.19 | 0.94 / 1.26 / 1.44 | 4.85 / 7.10 / 14.56 | 3.66 / 4.59 / 6.02 | 4.72 | 254.139 |

A mediana dos três p95 foi 11,94 ms em 97c634c e 8,20 ms no estado atual. Nos seis ensaios o p95 ficou dentro de 16 ms. Os 29,10 ms históricos pertencem a outra sessão. O join do script paralisa a entrega de eventos de timer. Para o critério de 250 ms vale a medição independente abaixo.

### SQLite

Após inicialização, em todos os volumes, SQL por operação e respectivos commits em parênteses. As chamadas diretas de progresso e log não usam o buffer do worker.

| Versão | init_database | get_job | get_job_row | update_progress | append_log |
| --- | --- | --- | --- | --- | --- |
| old | 84 (1) | 85 (1) | 1 (0) | 88 (2) | 88 (2) |
| new | 88 (1) | 2 (0) | 1 (0) | 5 (1) | 5 (1) |

Latências em ms. Para cada operação, mediana das três medianas / mediana dos p95 / máximo geral. 200 leituras ou 100 escritas por rodada. Rajada direta em nove amostras, mínimo a máximo.

| Versão | Banco | get_job | update_progress | append_log | 100 diretas | get_job sob trava, máx. |
| --- | --- | --- | --- | --- | --- | --- |
| old | vazio | 2.34 / 4.00 / 10.50 | 2.82 / 3.88 / 9.58 | 5.14 / 6.72 / 10.37 | 452.2–654.0 | 333.51 |
| new | vazio | 0.60 / 0.96 / 3.42 | 1.08 / 1.87 / 7.45 | 2.53 / 3.39 / 6.35 | 289.9–355.4 | 0.98 |
| old | cópia | 2.82 / 3.93 / 5.54 | 3.20 / 5.39 / 9.07 | 6.27 / 8.11 / 13.98 | 492.2–739.7 | 333.34 |
| new | cópia | 0.61 / 0.99 / 1.42 | 1.04 / 1.91 / 8.52 | 2.48 / 3.32 / 6.30 | 298.5–373.1 | 1.02 |
| old | mil vídeos | 4.05 / 5.56 / 17.34 | 4.45 / 5.92 / 11.24 | 7.06 / 10.02 / 15.44 | 639.7–913.4 | 336.77 |
| new | mil vídeos | 0.56 / 0.96 / 1.62 | 1.07 / 1.49 / 7.89 | 2.45 / 3.53 / 7.01 | 303.1–390.4 | 0.68 |

## Duração e CPU do Python

Medições por execução na versão atual. Temperaturas em °C, CPU/GPU. Frequência média em MHz dos oito processadores lógicos e do SM. O primeiro par de colunas de tempo é a duração de parede da chamada do transcritor e a duração total, que inclui abrir e fechar a janela quando ligada. CPU Python é tempo de processo, excluindo filhos. Os trios de ciclo e atraso estão em ms.

| Execução | Espera s | Início | Pico | MHz | Whisper s | Total s | CPU Python s | Ciclos | Ciclo | Atraso | pmon n | Segmentos |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| warm | 0 | 93.0 / 72 | 97.0 / 82 | 2692 / 1613 | 2.1614 | 2.1647 | 0.0407 | 0 | — | — | 1 | 4 |
| short1p1off | 3 | 95.0 / 74 | 96.0 / 89 | 2306 / 1668 | 9.8135 | 9.8164 | 0.114 | 0 | — | — | 8 | 32 |
| short1p1on | 112 | 96.0 / 74 | 96.0 / 90 | 2150 / 1664 | 9.6859 | 9.8785 | 0.6856 | 48 | 3.10 / 8.67 / 68.01 | 2.46 / 8.04 / 19.54 | 8 | 32 |
| short1p2on | 76 | 96.0 / 74 | 97.0 / 89 | 2178 / 1516 | 10.8791 | 11.1075 | 0.7874 | 54 | 3.11 / 18.06 / 95.15 | 2.41 / 8.39 / 48.45 | 9 | 32 |
| short1p2off | 121 | 95.0 / 74 | 97.0 / 89 | 2036 / 1668 | 10.087 | 10.0901 | 0.1235 | 0 | — | — | 8 | 32 |
| short1p3off | 115 | 95.0 / 74 | 97.0 / 91 | 2311 / 1657 | 10.1473 | 10.1514 | 0.1219 | 0 | — | — | 8 | 32 |
| short1p3on | 106 | 90.0 / 74 | 96.0 / 90 | 2508 / 1666 | 9.4713 | 9.6947 | 0.6662 | 47 | 2.51 / 10.46 / 67.05 | 2.19 / 8.57 / 18.29 | 8 | 32 |
| long1p1on | 85 | 90.0 / 74 | 97.0 / 95 | 965 / 1351 | 338.0373 | 338.3041 | 31.8086 | 1615 | 22.52 / 99.57 / 339.36 | 7.12 / 51.53 / 352.73 | 201 | 387 |
| long1p1off | 448 | 93.0 / 74 | 98.0 / 95 | 999 / 1257 | 371.6074 | 371.6148 | 8.2925 | 0 | — | — | 213 | 387 |
| long1p2off | 599 | 85.0 / 76 fora | 97.0 / 95 | 902 / 1210 | 410.3591 | 410.3679 | 9.3796 | 0 | — | — | 232 | 387 |
| long1p2on | 514 | 95.0 / 74 | 97.0 / 97 | 1025 / 1408 | 284.468 | 285.3619 | 26.7593 | 1361 | 19.71 / 88.66 / 378.95 | 6.22 / 44.77 / 358.51 | 177 | 387 |
| long1p3on | 290 | 94.0 / 74 | 97.0 / 97 | 939 / 1402 | 348.3393 | 348.578 | 32.8082 | 1657 | 25.67 / 101.94 / 304.98 | 7.62 / 55.24 / 310.40 | 206 | 387 |
| long1p3off | 285 | 93.0 / 74 | 97.0 / 96 | 964 / 1459 | 294.9573 | 294.9647 | 6.9029 | 0 | — | — | 189 | 387 |
| cpu | 228 | 93.0 / 74 | 99.0 / 74 | 2407 / 139 | 87.8952 | 87.8989 | 0.6396 | 0 | — | — | 0 | 4 |

Medianas sem / com GUI e diferença relativa. Frequências em médias por condição, com desvio pela razão maior/menor menos um. Em cada bloco há três pares.

| Bloco | Whisper s | Total s | CPU Python s | CPU MHz | GPU MHz | Condição térmica |
| --- | --- | --- | --- | --- | --- | --- |
| short1 | 10.087 / 9.686 (-3.98%) | 10.090 / 9.879 (-2.10%) | 0.122 / 0.686 (+462.43%) | 2217.438 / 2278.537 (+2.76%) | 1664.167 / 1615.273 (+3.03%) | dentro da faixa |
| long1 | 371.607 / 338.037 (-9.03%) | 371.615 / 338.304 (-8.96%) | 8.293 / 31.809 (+283.58%) | 955.139 / 976.442 (+2.23%) | 1308.860 / 1386.787 (+5.95%) | inconclusivo |

### Integridade e diagnóstico

- **short** 6 execuções, 6 inicializações. CUDA0 com VAD. Último segmento em 119.84 s. Progresso monotônico até o único 100% final em 6 execuções.
  - text_sha256 `be6db6e4c764eb9aef6d9fdbdeae21d5ca1b8f17a86d7487f51ffe5ce014f303`
  - srt `7de50de8cf516793c8547c2b0f8176c5889dac1ceea53941a555962952268920`
  - segments_sha `30904d26bfaa3c0e1702a080f19b51de3a834fc61e36e4dda5d4623708265b22`
  - SM mediano e máximo de 80 e 87 %. VRAM máxima de 774 MiB.
- **long** 6 execuções, 36 inicializações. CUDA0 com VAD. Último segmento em 1538.795 s. Progresso monotônico até o único 100% final em 6 execuções.
  - text_sha256 `072987647862e7bca28e0c4dab5dc0684009b8fe48d642294a7fd351ffc3c7ff`
  - srt `467ff05c19acfa49d3dfca4d48a8444cd9abd0cd206dd7eaee59662a56d5d038`
  - segments_sha `928326d4be2175686d9549fed229d61d2eec440a18eda2157958c7d8feff174b`
  - SM mediano e máximo de 22.0 e 86 %. VRAM máxima de 774 MiB.
- **warm** Uma execução, uma inicialização. CUDA0 com VAD. Último segmento em 14.96 s. Progresso monotônico até o único 100% final em uma execução.
  - text_sha256 `00227b8060002bfb56585057216cd3cac2d84ed3201532835b4a4fe50966b304`
  - srt `dfe09d0bfba417ac30f50e451e30ea810d129b838dc5a552f3ecf05f7dc2e49f`
  - segments_sha `4fc4ba8a604188a518698b1afb666c3961de1b81f794ba333ff5993b368a6c24`
  - SM mediano e máximo de 18 e 18 %. VRAM máxima de 774 MiB.
- **cpu** Uma execução, uma inicialização. CPU com VAD. Último segmento em 15.01 s. Progresso monotônico até o único 100% final em uma execução.
  - text_sha256 `00227b8060002bfb56585057216cd3cac2d84ed3201532835b4a4fe50966b304`
  - srt `2cc21f397675d9c7d4d9ba490305e79d1f006ac5dc85033a51bad7aeb57477f9`
  - segments_sha `b7eb4f76fdff9ea445c138801768ab55459ec7767bc6946e948b9cd557a6d50a`

Os blocos curtos ficaram dentro da meta de acréscimo mediano de até 5%, com amostra pequena e uma ocorrência de p95 de 18,06 ms no ciclo sintetizado. Nos integrais, o timer p95 ficou abaixo de 100 ms, mas houve picos acima de 350 ms. A dispersão de 285 a 410 s, a limitação térmica e a partida fora da faixa impedem conclusão sobre a meta de duração longa. Os 9,1062 s sem GUI e 62,9868 s com GUI de CPU Python da [linha de base](gui-performance-before.md) eram um único par. Nesta sessão foram 8,2925 s e 31,8086 s de mediana. Não há estimativa causal de ganho entre sessões.

A indicação de CUDA exigiu a carga do modelo em CUDA0, a seleção desse backend e os quatro buffers de cálculo antes do VAD. A preferência e a enumeração de placas são insuficientes. A amostra de 15 s foi executada com CUDA e com CPU imposta. O texto coincidiu, mas a temporização do SRT variou. Em sondagem adicional de 15 s, a ocupação global amostrada foi de 40,9 a 74,8%, o Whisper registrou 13,7 a 18,5% da capacidade total e o Python da transcrição consumiu 0,0612 s de CPU. Os valores têm origens e janelas de amostragem distintas.

## Tk real sob Xvfb e persistência

O cronômetro envolveu o método _poll_job antes de _begin_job_watch. O reagendamento ficou com o próprio aplicativo. O timer foi agendado com after(50). A coluna de ociosidade mede do início do callback até after_idle e pode incluir outras tarefas. Valores em ms, mediana / p95 / máximo.

| Cenário | N | Poll | Até ociosidade | Atraso do timer |
| --- | ---: | --- | --- | --- |
| Antiga, normal | 200 | 4,96 / 10,23 / 18,79 | 6,26 / 13,49 / 22,90 | 0,19 / 5,72 / 18,06 |
| Atual, normal | 200 | 1,77 / 5,22 / 7,39 | 3,65 / 10,03 / 25,46 | 0,19 / 1,75 / 9,31 |
| Antiga, arquivo local | 502 | 31,56 / 88,30 / 226,68 | 40,19 / 104,35 / 238,17 | 1,50 / 51,80 / 215,09 |
| Atual, arquivo local | 830 | 20,33 / 75,25 / 134,85 | 41,39 / 140,83 / 268,15 | 3,37 / 36,73 / 134,52 |

Uma conexão independente executou BEGIN IMMEDIATE durante 300 ms. Com o mainloop ativo e join só depois da liberação, a antiga fez um poll de 334,26 ms e teve atraso de 333,94 ms. A atual fez dois polls de 1,81 e 1,85 ms. O maior atraso nos seis primeiros ticks foi 0,33 ms. Mesmo incluindo o restante do acompanhamento, o atraso máximo foi 12,16 ms.

O ensaio de carga usou start_local_file em 640 s do mesmo WAV, sem comparação de duração entre versões. A finalidade era testar o callback sob inferência, fora dos pares térmicos. O SHA-256 da entrada foi `8f5baf5fdf12e6403289785f6be5b45ba1bd1a1df0613a8a32e561bbad063266`. Cada versão adicionou uma transcrição à cópia e produziu os mesmos hashes TXT e SRT. A atual indicou CUDA0, zero bytes baixados e 30.119 bytes gerados, confirmados por stat. A carga ultrapassou a referência de 16 ms do ciclo normal em ambas as versões. O atraso sob carga cumpriu a meta específica de p95 abaixo de 100 ms.

### Produtor controlado pela ponte real

Com a ponte _run_one_job → _default_process_job → TranscriberWorker, apenas processar_lista foi substituído por um produtor controlado. Foram rastreados os verbos SQL das conexões do produtor durante 100 atualizações e 100 linhas. A antiga fez 200 UPDATE e 400 COMMIT em 1.189,93 ms. Na atual, 0,60 ms e nenhuma instrução na rajada. A atualização inicial, a periódica e a terminal ficaram fora da contagem. A renovação gravou o estado em um UPDATE com um COMMIT. O leitor local viu 99 imediatamente e a GUI em 220,84 ms. Outra conexão de leitura viu 99 em 10.007,51 ms, compatível com o intervalo de 10 s mais a gravação e a consulta a cada 25 ms.

O leitor atual entregou uma vez o marcador final e a conclusão. Na antiga faltaram os dois, mesmo com progresso final de 100. O teste independente com dois JobLogReader comprovou avanço apesar do mesmo conteúdo e comprimento em uma janela de 12.000 caracteres. Também foram testados Unicode, perda de janela, heartbeat antigo, exceção e cancelamento.

| Versão após 20 jobs | RSS inicial → final em MiB | Threads | Widgets | Callbacks do ensaio e da GUI | Buffers retidos |
| --- | --- | --- | --- | --- | --- |
| Antiga | 71,38 → 71,45 | 1 → 1 | 254 → 254 | 2 → 2 | sem buffer ativo |
| Atual | 71,73 → 71,85 | 1 → 1 | 264 → 264 | 2 → 2 | 0 em todos os términos |

Não houve crescimento das contagens. A pequena variação de RSS em 20 trabalhos não exclui vazamentos em sessões maiores.

## Mídia e cancelamento

Os ensaios usaram yt-dlp e FFmpeg reais com servidor HTTP em loopback, além de entradas locais. A coluna de bytes gerados coincidiu com stat. O ffprobe identificou PCM s16le mono a 16 kHz. Cada lote produziu um único resumo.

| Entrada | Baixado em bytes | Gerado em bytes | Resultado |
| --- | ---: | ---: | --- |
| MP4 com extração | 169332 | 651460 | 15,04 s, transcrição salva |
| M4A tradicional | 145747 | 482128 | 15,04 s, transcrição salva |
| M4A em streaming, índice no fim | N/D | 78 | Conversão marcou 100%, zero amostras, falha no Whisper |
| M4A em streaming, índice no início | N/D | 482128 | 15,04 s, 240640 amostras, transcrição salva |
| WAV local | 0 | 480848 | 15 s, sem etapa de download |
| Cancelamento após confirmação CUDA | 0 | 3840078 | Cancelado sem transcrição, WAV preservado conforme configuração |

## Suíte e escopo

Dois HOME novos em ext4, 297 aprovados por execução (291 existentes e seis novos), em 51,19 s e 49,61 s. Houve 15 avisos por execução sobre TestClient/httpx e on_event do FastAPI. Nenhuma falha ou intermitência de pytest. A primeira rodada focal passou com cinco casos, as duas seguintes com seis. Nos ensaios externos à suíte, os defeitos reproduzidos estão na tabela a seguir. A falha de identificação Git das cópias sem .git foi compensada pelo manifesto na origem.

- GUI-PERF-002 a 004 cobrem bootstrap, concorrência, recuperação, erros, persistência, CLI, API e log. A leitura por posição exige dados de um produtor atualizado.
- GUI-PERF-005 cobre a retirada de varreduras, inclusive com dez mil arquivos. **Suspensos** a comparação por campo, o desenho adiado do painel NERD e as demais otimizações de redesenho dos achados 05 e 06.
- GUI-PERF-006 contempla resolução de entradas, fila de mil itens, bloqueio simulado de rede, cancelamento da resolução e fechamento durante confirmação.
- GUI-PERF-007 cobre a transação de preferências, a recusa de restauração com fila ou trabalho ativo e restauração isolada. **Suspensas** as otimizações de busca, exportação, chat, histórico e abertura das abas.
- GUI-PERF-008 a 010 e 012 cobrem CPU, threads, rede, duas faixas, retomada simulada, arquivos, backend, progresso ponderado, conversão, ganho removido e resumo. GUI-PERF-013 cobre publicação concorrente de Config e isolamento do rastreamento SQL.

## Ocorrências ESAA

| Evento | Origem | Issue | Reprodução e comparação |
| --- | --- | --- | --- |
| 824 | 003 | ISS-GUI-CANCEL-FINAL | Intercalar cancel_job antes do UPDATE final. True e cancelled passam a done em ambas. |
| 825 | 004 | ISS-GUI-LEGACY-TAIL | Produtor sem posição, janela cheia e linha nova de mesmo comprimento total. Linha ausente nas duas versões. |
| 826 | 010 | ISS-GUI-HQ-CONVERSION | Após download simulado de M4A inválido, FFmpeg falha e ambas registram erro_download. Hoje a conversão é ocultada. |
| 827 | 010 | ISS-GUI-STREAM-EMPTY | M4A com moov após mdat gera WAV de 78 bytes e zero amostras aceito nas duas versões. O controle com +faststart funcionou. |
| 828 | 008 | ISS-GUI-CANCEL-DOWNLOAD | Pedido a 1% aceito e arquivo de 172737 bytes transferido integralmente nas duas versões. |
| 829 | 001 | ISS-GUI-BENCH-JOIN | O join na thread Tk infla o atraso do timer. |
| 830 | 001 | ISS-GUI-BENCH-LOG | Comprimento não comprova entrega por cursor. |
| 831 | 001 | ISS-GUI-BENCH-BURST | A rajada direta ignora o buffer do executor. |
| 832 | 001 | ISS-GUI-BENCH-POLL | O ciclo sintético não chama _poll_job. |

O script de medição não existia em 97c634c. As quatro limitações da ferramenta se aplicam à cópia usada nesta sessão. Os cinco defeitos funcionais já existiam na versão antiga. As tarefas de origem permanecem encerradas.

## Validação manual no desktop

O operador devolveu o roteiro com os oito campos em branco. Os resultados abaixo se referem exclusivamente à validação manual de 16/12/2026.

| Item | Resultado |
| --- | --- |
| Versão instalada | não verificado |
| A. Janela | não verificado |
| B. Transcrição | não verificado |
| C. Cancelamento | não verificado |
| D. YouTube | não verificado |
| E. Backup | não verificado |
| F. Fechar durante o trabalho | não verificado |
| G. Reabrir | não verificado |

No ensaio automatizado em Xvfb, o executável indicado por Exec no atalho instalado e a cópia avaliada abriram janelas com a classe esperada. O atalho aponta para down-youtube-app. O ensaio encerrou os processos de teste após localizar as janelas.

Na conferência após o retorno do operador, às 14h02 de 16/12/2026, o SHA-256 do banco real permaneceu igual ao registrado antes e depois dos ensaios automáticos.

## Reprodução

O pacote local de evidências GUI-PERF-011-f5E4wU6b.zip inclui logs completos, dados brutos e os auxiliares externos usados para instrumentação. Os auxiliares não fazem parte do aplicativo. Para repetir, extraia o pacote em uma pasta separada e indique a pasta dos auxiliares em QA_AUX. Na raiz da revisão que corresponde aos hashes abaixo, execute em Bash nesta máquina. O script original também aceita --skip-long para testes curtos sem controle térmico. Os pares aqui registrados usam a função do script diretamente para controlar as partidas.

```bash
set -eu
umask 077
export R=$PWD PYTHONDONTWRITEBYTECODE=1
export T=$(mktemp -d "$HOME/.cache/down-youtube-bench/qa011.XXXXXXXX")
mkdir -p "$T"/{old,new,logs,work,tmp,home}
cp "$QA_AUX"/* "$T/"
source "$T/env"
test "$(findmnt -T "$T" -n -o FSTYPE)" = ext4
sha256sum "$DB" > "$T/logs/before"
git archive 97c634c | tar -xf - -C "$T/old"
cp tests/bench_gui_jobs.py "$T/old/tests/"
git ls-files -co --exclude-standard -z | grep -zvE '^(\.roadmap|\.claude)/' |
  tar -cf - --null -T - | tar -xf - -C "$T/new"
cd "$T/new"
PYTHONPATH=.:tests "$V" -B "$T/init_bench.py"
for n in 1 2 3; do
  for m in old new; do
    cd "$T/$m"
    xvfb-run -a "$V" -B tests/bench_gui_jobs.py --work-root "$T/work" \
      --skip-whisper --cycles 200 --json-out "$T/logs/$m$n.json"
  done
done
cd "$T/new"
"$V" -B "$T/therm.py"
PYTHONPATH=.:tests xvfb-run -a "$V" -B "$T/block.py" warm short long cpu
bash "$T/pytest.sh" suite1 tests
bash "$T/pytest.sh" suite2 tests
bash "$T/launch.sh"
bash "$T/more.sh"
cd "$T/new"
PYTHONPATH=.:tests "$V" -B "$T/cpumetrics.py"
"$V" -B "$T/table.py"
sha256sum -c "$T/logs/before"
```

A coleta original executou as duas suítes durante a espera anterior ao controle de CPU forçada, após o término dos pares. Para reprodução, os comandos acima as serializam após esse controle. Os auxiliares gravam apenas no diretório de ensaio. O último passo é preservar os logs e remover a pasta temporária após encerrar as janelas.

## SHA-256 dos arquivos locais no início

Inclui os 24 arquivos rastreados com modificações e os oito não rastreados fora do store, inclusive a documentação preexistente. Os recibos administrativos em .roadmap/write-requests não são carregados pelas cópias de teste. Seus hashes constam do manifesto bruto. Os dois alvos da 011 ainda não existiam na origem.



```text
4209cc94088f621ba483e54a5c3eed7aded28ccb1b55ba33d3307846608d548b  app/input_resolution.py
82d8571b60c81fca6600fb90912dadb1d6be471606b3ffaf7687f6f5ca972faf  app/jobs.py
8ca40c5ca054f11f2da01d7844faa4b2e7762098e38572d8507a156bb48b1552  app/models.py
f6f3436ac20a5e9a0e8c08efd3a798e7b7309451452a11880bafd59d15dfeec6  config.py
878a8272f0fe52effd546950fea59b6dfc34c47784e9a2da15adfa56fedd4b34  core/audio.py
2c90fb79295d709993b549e5472c5df0f3c092a054518774f71b19c74dae8a32  core/downloader.py
bea0b31560d9c6bf99198f6c35003bd4b629f80db5e65b477c8535d32a3b209c  core/streaming_downloader.py
f04c90b267c3dd53d93028435aa4165c632112fa1991b6ce85ae5e06256ebb72  core/transcriber.py
ff44ce5e586e6e03f495fc567e637cb48cbe0ba93fbbebac48321a2833c5e95f  core/url_resolver.py
c3508f45ea7264da892019d2e633041b2c702bf64d2ce5c6a02007e9b24dd801  core/worker.py
4ea24ccef4eb02b87231617f0e6648381d674853d5b1005afff23d98a975434b  database.py
ccb3cf087f19c91f1bebcc36deb6ed9e8f0577240b2c4e781577f73cb36fceee  docs/qa/relatorio-tecnico-parada-codex-security-e-esaa-security.md
d4f3db17ba12bddebd6d9f82afb15498d2537423fc244e6755558ab37d78ff6d  gui/app.py
2c838913fc2c89222e079de6d10ad537bab0757fe01bf8bf69bd92f272730c18  gui/tabs/download_tab.py
925455acc3f1419c8fa93443a10829769dce558e86704312c5a0bab5ef9a7b8b  gui/tabs/queue_tab.py
cb2c7f765cb548e5a5b767666ab62bf8dcc0c4fd4e269a6b4833e7af1bf1b39f  gui/tabs/settings_tab.py
4bdc6079921b2279196cc343b15553f28758dc8aae31fbca6bfdd2a732ab1518  gui/widgets/nerd_panel.py
f98e9757085ba80f2cef0ee57f92a5833cd3019fecc54d14b931db63fb7848fb  gui/widgets/stage_progress_panel.py
551a4ca3e9064c03671d9140ad5199e72516fe1ddb1506e59c086ae25c1468c8  gui/widgets/stats_panel.py
bf27d766742fe05fa4f9343aec5e0119322d201edb2ff4d1e3e32aef94127774  tests/bench_gui_jobs.py
d8b0a7658bc379147742fa63e998a7e8145773105dbf05adf9bd1a7bd84b1b3d  tests/test_app_jobs.py
668a5723d09742898a2b3ec891a5ccb76b2866c626d41e6741d86dae0e677c10  tests/test_app_worker_bridge.py
322448885e8ad3a4c223c062d8f7f450bd9301f22e520e804ca1c599ddfbc9e7  tests/test_config_concurrency.py
215a2ed2b8bfd6ba3895184356f676c02bc372784a21fb5b4bcab8c842724315  tests/test_gui_app_jobs.py
87f7961dad53554eb521365681642ed756e899354ba5aff2f969014e189a9166  tests/test_gui_queue_perf.py
5c9857c25d332bf018f9a5bc15da3bfbc3d7ed9a8f707e8b4abd46e1206e4b54  tests/test_gui_tabs_perf.py
8e6cb559a5627a6ec3e82bfc03c1e498d096d55364fa60adf257f069c842af1a  tests/test_input_resolution.py
aa3d414d9d1736f6b749ee10b082c52b89fe031beeae96cb3cdf5e19cb306c5c  tests/test_runtime_stats.py
9f74268164d5153f339e4035c9d65074466dbd76822cc8443a4a44d026d974ac  tests/test_transcriber_chunk.py
f63fbf41ef15efc18ba571e492d5a91bd934fdf9491ecc588ca002ed58861370  tests/test_transcriber_env.py
9bde817652d947e4729e97cfec8fb28b849010379beec1fa480fb38131ca8dbf  tests/test_worker_metrics.py
b326bf40e612fdc2d13e1166ee1110efc5239192311516b4390b777273fa0440  utils/runtime_stats.py
```
