# QT-10: a interface Qt passa a ser a padrão

**Data:** 22/12/2026. **Executor:** claude-code (agent-impl).

**Aprovação do operador (21/12/2026):** "execute as 3 até done, você deve fazer tudo", sobre QT-09, QT-09R e QT-10. O plano pedia a aprovação depois de um período de uso diário. O operador testou as telas durante o desenvolvimento, mas o app instalado só está em uso desde 21/12/2026: o período foi curto, e a troca foi pedida mesmo assim.

## O que muda

| Comando | Antes | Agora |
|---|---|---|
| `python main.py` | Tkinter | Qt; sem PySide6, avisa e abre a Tkinter |
| `python main.py --antiga` | não existia | Tkinter, com os mesmos dados |
| `python main.py --qt` | Qt | Qt; sem PySide6, termina com erro (código 2) |
| `python main.py URL` | linha de comando | igual |

- `requirements.txt` passa a incluir `PySide6-Essentials`. `requirements-qt.txt` continua valendo.
- O README descreve a interface nova, o preparo dos dados e a volta. Correções de passagem: a versão mínima do Python é 3.10, não 3.8 (o código usa `X | None` em tempo de execução), e Windows deixou de constar como plataforma testada.

## Volta à Tkinter, em cópia dos dados reais

Aberturas em sequência, com contagens iguais em todas: 187 vídeos, 151 transcrições, 209 itens de histórico, 60 trabalhos, 3 revisões e 3.021.875 caracteres de texto. `integrity_check`: ok.

| Passo | Abriu |
|---|---|
| Padrão | Qt |
| `--antiga` | Tkinter |
| Ambiente sem PySide6 | aviso e Tkinter |
| Padrão, de novo | Qt |

A versão ativa trocada na Qt apareceu na Tkinter, e o contrário também. A volta ao app anterior à migração abriu com o banco antigo idêntico.

## Suíte completa

Rodada no código final desta entrega, em dados isolados:

| Configuração | Aprovados | Ignorados | Falhas |
|---|---|---|---|
| Com PySide6 | 1068 | 0 | 2 |
| Sem PySide6 | 790 | 274 (telas Qt) | 0 |

- As duas falhas são da intermitência já registrada na QT-09, em `test_data_upgrade`: o preparo recusa quando não consegue inspecionar um processo Python passageiro do relator de falhas do sistema (`apport`). As duas citam o mesmo processo alheio. O arquivo rodado sozinho passa 12 de 12 nas duas configurações.
- Nenhuma falha nova. O teste da entrada `--qt` sem PySide6 foi atualizado para o novo comportamento, e um caso novo confere o padrão. Projeto e bancos reais com os mesmos hashes antes e depois.

## Volta

Uma vez: `python main.py --antiga`. De forma permanente: desfazer a mudança de `main.py`; os dados não mudam. No app instalado: `~/.local/opt/down-youtube-volta/instalar.sh --versao-anterior`.

## Limites

- Windows não testado.
- Período de uso diário curto, como dito acima.
- `scripts/memory_smoke.sh` ainda procura a memória na pasta anterior à 4.0; o README mostra como indicar a nova.
