# Linha de base de desempenho da GUI — YouTube Transcriber (Antes)

- **Tarefa ESAA:** `GUI-PERF-001` (depende de `GUI-PERF-000`)
- **Data (UTC):** `2026-12-15T16:46:31Z`
- **Protocolo:** [docs/plans/PLAN-gui-performance.md](../plans/PLAN-gui-performance.md) + revisão aprovada na descrição de `GUI-PERF-001` (ensaio em dois níveis, `ext4` em vez de `tmpfs`).
- **Script reproduzível:** `tests/bench_gui_jobs.py`

---

## 1. Revisão Git, Pré-requisitos e Ambiente

| Item | Valor observado |
|---|---|
| **Revisão Git / Branch** | `97c634c` (`gui-perf`) |
| **Pré-requisito 1 — Worktree limpo de mudanças de produto** | ✅ Atendido (nenhum arquivo de produto modificado; apenas relatório QA untracked anterior) |
| **Pré-requisito 2 — Atalho instalado desvinculado do worktree** | ✅ Atendido (`~/.local/bin/youtube-transcriber` aponta para `APP_DIR="/home/elzobrito/.local/opt/down-youtube-app"`) |
| **Python da execução (instalado)** | `/home/elzobrito/.local/opt/down-youtube-venv/bin/python` (`Python 3.14.4`) |
| **Python da `.venv` do repo** | `.venv/bin/python` (`Python 3.14.4`) |
| **Sistema Operacional** | `Linux-7.0.0-48-generic-x86_64` (glibc 2.43), execução sob `xvfb-run -a` |
| **CPU** | `Intel(R) Core(TM) i7-7700HQ CPU @ 2.80GHz` (8 threads lógicas) |
| **GPU / Driver** | `NVIDIA GeForce GTX 1050 Ti` (4096 MiB, driver `580.196.07`) |
| **Filesystem do banco real / sandbox** | `ext4` / `ext4` (`~/.cache/down-youtube-bench`, **não** `tmpfs`) |
| **Banco real (somente leitura / cópia)** | `11.668,0 KB` (~11,4 MB), `journal_mode=delete`, 186 vídeos, 150 transcrições, 208 históricos, 59 jobs, 2 itens na fila, 44 settings |
| **Tema da GUI** | `Light (Custom)` |
| **Configuração Whisper** | `ggml-small.bin`, `vad_enabled=1` (`for-tests-silero-v6.2.0-ggml.bin`), `language=portuguese`, `threads=0`, `use_gpu=1`, `chunk_threshold=600s`, `chunk_seconds=300s`, `chunk_overlap=5s` |

---

## 2. Demonstração de Isolamento

Todas as execuções ocorreram dentro de um diretório temporário em `ext4` (`~/.cache/down-youtube-bench/gui_perf_001_*`), removido automaticamente ao final:

- **Banco de dados:** `database._connect` redirecionado para cópia temporária em `ext4`. Verificação de integridade do banco real antes vs. depois:
  - `real_db_unchanged_sha256`: **`true`** (`16b55b3255d3f2a85193fc63c1e11fd2089ee1c0da7143924becd55d70a8ed06`).
- **Sanitização e fila:** na cópia temporária, a tabela `queue` foi esvaziada, jobs históricos foram neutralizados para `done`, textos/URLs/títulos foram substituídos por placeholders sintéticos e `cookies_path=""`, `notifications_enabled=0`, `rag_enabled=0`, `output_dir=<sandbox>/output`.
- **Processos e dados pessoais:** nenhum trabalho real da fila foi iniciado; nenhum texto transcrito, título, URL privada, cookie ou token consta neste relatório.

---

## 3. Rastreamento SQL e Desempenho por Volume de Banco (`ext4`)

### 3.1 Contagem exata de instruções SQL (`sqlite3.set_trace_callback`)

Idêntica nos três cenários (`empty`, `sanitized_copy`, `synthetic_1000_videos`):

| Operação | Total SQL | Detalhamento por verbo |
|---|---:|---|
| `init_database()` | **84** | 42 `INSERT`, 22 `CREATE`, 17 `PRAGMA`, 1 `SELECT`, 1 `BEGIN`, 1 `COMMIT` |
| `get_job()` (poll GUI) | **85** | 42 `INSERT`, 22 `CREATE`, 17 `PRAGMA`, 2 `SELECT`, 1 `BEGIN`, 1 `COMMIT` |
| `get_job_row()` (leitura direta) | **1** | 1 `SELECT` |
| `update_progress()` | **88** | 42 `INSERT`, 22 `CREATE`, 17 `PRAGMA`, 2 `SELECT`, 2 `BEGIN`, 2 `COMMIT`, 1 `UPDATE` |
| `append_log()` | **88** | 42 `INSERT`, 22 `CREATE`, 17 `PRAGMA`, 2 `SELECT`, 2 `BEGIN`, 2 `COMMIT`, 1 `UPDATE` |

### 3.2 Latência por cenário (200 ciclos para `get_job`/`get_job_row`; 100 para escritas)

| Cenário (`ext4`) | `init_database` wall med / p95 / max | `get_job` wall med / p95 / max | `get_job_row` wall med / p95 / max | `update_progress` wall med / p95 / max | `append_log` wall med / p95 / max | Rajada 100× `update_progress` |
|---|---|---|---|---|---|---|
| **Banco vazio** | 1,94 / 3,21 / 3,69 ms | 2,90 / 4,15 / 4,38 ms | 0,58 / 0,71 / 0,86 ms | 2,66 / 4,30 / 8,76 ms | 4,48 / 6,18 / 8,38 ms | 474,4–529,6 ms |
| **Cópia sanitizada (186 vídeos)** | 2,60 / 4,61 / 5,12 ms | 3,91 / 5,26 / 7,92 ms | 0,37 / 0,66 / 0,81 ms | 3,17 / 5,69 / 8,61 ms | 5,07 / 7,70 / 9,26 ms | 531,5–550,4 ms |
| **Sintético (1.000 vídeos)** | 3,23 / 6,24 / 7,24 ms | 3,67 / 7,86 / 8,12 ms | 0,36 / 0,58 / 0,64 ms | 4,13 / 6,74 / 10,14 ms | 5,87 / 9,91 / 10,27 ms | 686,9–936,6 ms |

> **Observação:** o crescimento monotônico de `init_database()` e da rajada de 100 eventos entre banco vazio, 186 vídeos e 1.000 vídeos confirma o custo `O(N_videos)` do full table scan `SELECT id, url, source_site FROM videos` em `database.py` a cada consulta/gravação.

### 3.3 Disputa controlada (`BEGIN IMMEDIATE` por 300 ms) e Bug do Log (`GUI-08`)

| Verificação | Vazio | Cópia sanitizada | Sintético (1.000 vídeos) | Meta pós-correção |
|---|---:|---:|---:|---|
| `get_job_row()` durante lock 300 ms | 0,72 ms | 0,64 ms | 0,42 ms | < 250 ms |
| `get_job()` durante lock 300 ms | **332,20 ms** | **333,14 ms** | **335,27 ms** | < 250 ms (❌ falha hoje) |
| Log > 12.000 chars gravado no DB | ✅ `True` | ✅ `True` | ✅ `True` | ✅ |
| Log > 12.000 chars detectado por `len(tail) > _poll_log_len` | ❌ `False` | ❌ `False` | ❌ `False` | ✅ (❌ falha hoje) |

---

## 4. Suíte GUI Tkinter sob Xvfb (Cópia Sanitizada, 200 Ciclos)

| Métrica | Mediana | p95 | Máximo | Meta proposta |
|---|---:|---:|---:|---|
| Inicialização `YouTubeTranscriberApp` (5 abas) | — | — | 817,82 ms | — |
| Ciclo completo de poll (parede) | 9,77 ms | **29,10 ms** | 120,23 ms | p95 ≤ 16 ms (❌ falha hoje) |
| Ciclo completo de poll (CPU Python) | 8,62 ms | 33,08 ms | 129,00 ms | — |
| Parcela SQL (`get_job`) no ciclo | 4,20 ms | 16,49 ms | 114,70 ms | — |
| Parcela desenho Tk (`_apply_progress_state` + stats + `update_idletasks`) | 5,04 ms | 9,60 ms | 24,17 ms | — |
| Atraso do timer Tk de 50 ms (carga normal, `n=46`) | 3,56 ms | 7,33 ms | 11,20 ms | p95 < 100 ms |
| Ciclo GUI sob lock `BEGIN IMMEDIATE` de 300 ms | — | — | **340,18 ms** | < 250 ms (❌ falha hoje) |
| Atraso do timer Tk de 50 ms durante lock de 300 ms | — | — | **325,99 ms** | < 250 ms (❌ falha hoje) |
| `library_tab.refresh()` (150 transcrições, `n=10`) | 5,09 ms | 6,39 ms | 6,39 ms | — |
| `history_tab.refresh()` (208 registros, `n=10`) | 2,62 ms | 4,66 ms | 4,66 ms | — |
| Memória / threads após 20 jobs sequenciais | RSS `94,50 → 94,52 MB` (`+0,02 MB`), threads `2 → 2` | — | — | sem vazamento contínuo |

---

## 5. Protocolo em Dois Níveis com Whisper Real (CUDA + `ggml-small.bin` + VAD)

Aquecimento prévio de 15 s executado fora das amostras. Todas as execuções usaram o mesmo `Transcriber`, persistência via `app.jobs` e WAV 16 kHz mono gerado no sandbox `ext4`.

### 5.1 Nível 1 — 3 pares alternados em amostra curta (`120,0 s`)

- **Amostra curta:** `duration = 120.000 s`, `sha256 = 1f35700759309bc56ece7f67fd191ce0001dac875946cfe1bb18bfbbe5ed03e4`
- **Igualdade de saída:** ✅ todas as 6 execuções produziram exatamente o mesmo conteúdo (`text_sha256 = be6db6e4c764eb9aef6d9fdbdeae21d5ca1b8f17a86d7487f51ffe5ce014f303`, `2.388` chars, `32` segmentos).

| Execução | GUI Tk | Whisper parede (s) | Total parede (s) | CPU Python total (s) | Polls Tk | Poll med / p95 / max (ms) | Lag Tk 50 ms med / p95 / max (ms) |
|---|---|---:|---:|---:|---:|---|---|
| `short_p1_off` | OFF | 10,2574 | 10,2604 | 0,1997 | 0 | — | — |
| `short_p1_on` | ON | 10,3103 | 10,6146 | 1,1399 | 50 | 8,52 / **29,98** / 90,52 | 2,66 / 10,44 / 46,31 |
| `short_p2_on` | ON | 10,2820 | 10,5530 | 1,1424 | 51 | 7,94 / **19,35** / 128,89 | 2,65 / 10,45 / 84,15 |
| `short_p2_off` | OFF | 13,5207 | 13,5246 | 0,3400 | 0 | — | — |
| `short_p3_off` | OFF | 13,6053 | 13,6095 | 0,4463 | 0 | — | — |
| `short_p3_on` | ON | 11,3005 | 11,5522 | 1,3039 | 55 | 7,32 / **40,52** / 82,01 | 2,60 / 10,16 / 45,83 |

**Resumo dos pares curtos (meta proposta: acréscimo mediano ≤ +5% com GUI):**
- Mediana Whisper: `13,5207 s` (OFF) vs. `10,3103 s` (ON) → **`-23,74%`** (alta dispersão natural de inferência entre execuções de ~10,3–13,6 s, sem evidência de degradação mediana do Whisper nesta amostra curta).
- Mediana Total: `13,5246 s` (OFF) vs. `10,6146 s` (ON) → **`-21,52%`**.
- **Overhead real observado na GUI:** o consumo de **CPU Python saltou de 0,20–0,45 s (OFF) para 1,14–1,30 s (ON)** (~3–5×), e o **p95 do ciclo de poll ficou entre 19,35 e 40,52 ms** (acima da meta de 16 ms em todas as 3 execuções ON).

### 5.2 Nível 2 — 1 par individual na mídia longa (`1.538,88 s`, chunking > 600 s)

- **Amostra longa:** `duration = 1538.880 s`, `sha256 = 5bae06ae124d767a6e1b7c2e89425b2bd04b989a0ea8064a08406e7cacf5897b` (dividida automaticamente em pedaços de 300 s com 5 s de sobreposição).
- **Igualdade de saída:** ✅ ambas as execuções produziram exatamente o mesmo conteúdo (`text_sha256 = 072987647862e7bca28e0c4dab5dc0684009b8fe48d642294a7fd351ffc3c7ff`, `27.817` chars, `387` segmentos).
- **Nota metodológica:** conforme critério de aceitação, este par longo (`N=1`) é informado individualmente, **sem inferência estatística**.

| Execução | GUI Tk | Whisper parede (s) | Total parede (s) | CPU Python total (s) | Polls Tk | Poll med / p95 / max (ms) | Lag Tk 50 ms med / p95 / max (ms) |
|---|---|---:|---:|---:|---:|---|---|
| `long_off` | OFF | 191,3254 | 191,3328 | **9,1062** | 0 | — | — |
| `long_on` | ON | 346,0241 | 346,9054 | **62,9868** | 1.647 | **44,98 / 172,76 / 347,69** | 8,58 / **105,10** / **342,58** |

**Leitura técnica do par longo:**
- Sob carga prolongada com `1.647` polls (`~140.000` instruções SQL só do poll) competindo com as gravações de progresso do Whisper no SQLite em `ext4` (`journal_mode=delete`), o processo Python consumiu **62,99 s de CPU** (vs. `9,11 s` com GUI desligada — **6,9× mais**).
- O ciclo de poll degradou para **mediana 44,98 ms / p95 172,76 ms / max 347,69 ms** e o atraso do evento Tk de 50 ms atingiu **p95 105,10 ms / max 342,58 ms** (violando tanto a meta de p95 ≤ 16 ms do ciclo quanto p95 < 100 ms sob carga).
- A diferença no tempo total de parede (`191,33 s` → `346,91 s`) pode incluir componente de contenção térmica/CPU do notebook após execução longa contínua; será reavaliada de forma alternada na etapa `GUI-PERF-011`.

---

## 6. Comando Reproduzível

```bash
xvfb-run -a ~/.local/opt/down-youtube-venv/bin/python -B tests/bench_gui_jobs.py \
  --cycles 200 --short-pairs 3 --short-seconds 120 \
  --json-out /tmp/gui-perf-before.json
```
