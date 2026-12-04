# Synapse KB

**Trova la regola. Segui l'eccezione. Interroga la tabella. Conserva la prova.**

Motore locale di navigazione documentale, query tabellari SQL in streaming,
isolamento per ruoli e calibrazione offline per agenti LLM e harness custom
(`CLI`, server `MCP stdio` e client Python in-process) — senza database
vettoriali, senza embedding obbligatori e senza chiamate LLM durante
l'indicizzazione.

**Versione `0.5.0`** · Solo Python 3.11+ standard library, SQLite/FTS5 e
`pypdf` / `xlrd` opzionali. Zero dipendenze ML, zero chiamate di rete del motore,
zero CDN.

[English](README.md) · [Setup guidato](docs/ONBOARDING.md) ·
[Comandi](docs/CLI.md) · [Specifica v0.5](docs/DESIGN_V05.md) ·
[Vista dall'alto](docs/OVERVIEW.md) · [Architettura](docs/ARCHITECTURE.md) ·
[Limiti](docs/LIMITATIONS.md) · [Sicurezza](SECURITY.md)

---

## Perché Synapse KB al posto di un RAG vettoriale a chunk piatti?

Un RAG standard spezza i documenti in chunk piatti e restituisce i top-K vicini.
Questo fallisce strutturalmente quando la risposta dipende da un'**eccezione in
un altro file**, da un **conteggio sull'intera raccolta**, da **filtri/join
esatti su tabelle da milioni di righe** o dall'**isolamento riservato tra ruoli**.

Benchmark offline riproducibile (`python scripts/benchmark_rag.py --rows 5000 --markdown`, `llm_calls: 0`, 41 documenti + 15.500 righe CSV relazionali):

| Compito | Synapse KB v0.5 | RAG a chunk piatti (top-3) | Motivo |
|---|---|---|---|
| 1. Eccezioni in altri file (20 query) | **100%** (134 ms) | 0% | Il grafo dipendenze antepone le eccezioni prima del testo |
| 2. Conteggio sull'insieme (reale = 6) | **6** esatti + verificati (56 ms) | visti 3 / non certificabile | Census + righe verificate via hash + copertura `completeness` |
| 3. Filtri/statistiche SQL su tabelle (reale = 252) | **252** esatti + `outside_filter` (9 ms) | N/D (3 chunk di testo) | Motore streaming `_atlas/tables.sqlite` vs chunking del CSV |
| 4. Isolamento per ruolo (leak canarino) | **0 / 2** leak | 2 / 2 leak | `[visibility]` e `[exposure]` applicati dal motore |
| 5. Sinonimo non presente (prima -> dopo bridge) | False -> **True** (147 ms) | Dipende dagli embedding | Limite lessicale esplicito prima del bridge; deterministico dopo `calibrate` |

**Confine onesto — dove vince ancora il RAG semantico:** su sinonimi o query
multilingua *zero-shot* mai visti prima, quando non c'è sovrapposizione
lessicale né un `bridge` confermato. Synapse KB sceglie **evidenza verificabile
per uguaglianza**, SQL esatto sulle tabelle, zero-leak per ruolo e calibrazione
auditabile approvata da un umano.

---

## Avvio guidato con l'agente (zero configurazione manuale)

Dai questo prompt a qualsiasi agente con accesso a terminale e file:

> Configura Synapse KB per i miei documenti:
> https://github.com/TizianoCarpentieri/synapse-kb
> Leggi AGENTS.md e seguilo un passo alla volta.

L'agente esegue tutto una domanda alla volta:
1. Clona lo strumento e controlla Python 3.11+ / FTS5 (`doctor`).
2. Ti chiede la cartella dei documenti, verifica con `doctor --source "CARTELLA"`
   se ci sono `.pdf` o `.xls` legacy e **installa `pypdf==6.21.1` / `xlrd==2.0.1`
   solo se servono** (senza che debba ricordartelo tu).
3. Crea un **workspace separato** accanto ai documenti, senza mai spostarli né
   modificarli.
4. Indicizza prosa + tabelle grandi in streaming (`tables.sqlite`), segnala
   gemelli PDF/TXT e avvisi inline (mai eseguiti automaticamente).
5. Con una sola domanda (*uso personale*, *team interno*, *utenti esterni /
   multi-ruolo*) configura `RULES.md`, eventuali `roles/*.toml` + `role preview`
   e `guide` per ramo, poi verifica su una domanda reale.

---

## Prova immediata in 30 secondi

```sh
git clone https://github.com/TizianoCarpentieri/synapse-kb.git
cd synapse-kb
python atlas.py doctor
python atlas.py init --demo --workspace workspaces/demo
python atlas.py consulta "Posso fare il reso Orion dopo 20 giorni?" --workspace workspaces/demo
python atlas.py panorama --workspace workspaces/demo
```

Apri `workspaces/demo/_atlas/visuals/graph.html` nel browser per la **console
offline di governance e grafo di conoscenza** (Overview & Coverage, Ego-Graph
1-hop/2-hop + PageRank Hubs & Cluster, Catalogo Tabellare, Role Security
switcher), oppure `workspaces/demo/_atlas/visuals/obsidian/` in Obsidian.

---

## Novità principali della v0.5.0

- **Motore tabellare streaming (`tabella`/`table`)**: `.csv`, `.tsv` e `.xlsx`
  grandi vanno in `_atlas/tables.sqlite` con testo verbatim, colonne numeriche e
  date validate, FTS5 filter-aware, join inferiti, ancoraggi su singola riga
  (`table:NOME#CHIAVE=VALORE`) e controllo onesto `outside_filter` (*0 nel
  filtro -> N altrove consentiti*).
- **Ruoli di consultazione (`ruolo`/`role`) & `export --role`**: profili
  `external`, `team`, `admin` in `roles/*.toml`, blocco di tutte le mutazioni in
  `readonly`, filtro preventivo degli archi cross-boundary, errori `Not found`
  uniformi ed export HTML/JSON/Obsidian fisicamente filtrato.
- **Bridge lessicali (`ponte`/`bridge`), telemetria redatta e `calibra`/`calibrate`**:
  bridge confermati (`terms`, `path`, `section`, `table_filter`) con etichetta
  `via: bridge #<id>`, tracciamento strutturale su `update`, log opt-in
  `_atlas/usage.jsonl` con redazione PII deterministica, coda inerte
  `_atlas/review_queue.jsonl` (`flag`/`segnala` e `flag_for_review` anche in
  `readonly`), e flusso `calibrate inspect` / `--since-update` / `approve` /
  `apply` con approvazione umana esplicita (`--author NOME`, rifiutando `agent`)
  e skill portabile in [examples/skills/synapse-calibrate/SKILL.md](examples/skills/synapse-calibrate/SKILL.md).
- **Integrazione a bassa latenza per harness custom e voce (`STT -> LLM -> TTS`)**:
  server MCP persistente `python atlas.py serve --workspace PATH --role customer`
  oppure client Python in-process (`atlas_core.client.SynapseClient`) con
  latenza motore di decine/centinaia di millisecondi, zero cold-start e
  perimetro ruolo immutabile.

```python
from atlas_core.client import SynapseClient

kb = SynapseClient("workspaces/main", role="customer", session_id="chiamata-42")
system_prompt = "Rispondi in modo breve per sintesi vocale TTS.\n\n" + kb.system_guidance()
tools = kb.tools_schema()
risultato = kb.call_tool("consult", {"query": "come funziona il reso entro 30 giorni"})
```

---

## Verifica locale

```sh
python pack.py
python -m unittest discover -v
python scripts/evaluate_demo.py
python scripts/benchmark_rag.py --markdown
python scripts/audit_public.py
python -m build
```

Licenza MIT · Avvisi terze parti in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
I documenti indicizzati restano di proprietà dei rispettivi titolari.
Per workspace portabili tra più PC, mantieni i sorgenti in `WORKSPACE/documents/`
(`source = "documents"`) e imposta `SYNAPSE_KB_DIR` sulla cartella `synapse-kb`
o su `dist/atlas.pyz` (che include motore e `pypdf`; per vecchi `.xls` resta
necessario `xlrd`).
