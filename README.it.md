# Synapse KB

**Trova la regola. Segui l'eccezione. Conserva la prova.**

Una cartella di documenti diventa consultabile da un agente LLM attraverso
struttura, ricerca locale, collegamenti candidati, conteggi sull'intera
raccolta e appunti condivisi. L'agente ti guida nella configurazione:
documenti già esistenti o nuova raccolta, regole personalizzate oppure
comportamento predefinito.

Versione **alpha 0.4.0a1**. Il progetto funziona come strumento locale; il vantaggio
sulla qualità delle risposte richiede ancora un confronto indipendente.

## Avvio con l'agente

Basta dare il link a un agente che può eseguire comandi sul tuo computer:

> Configura Synapse KB per i miei documenti:
> https://github.com/TizianoCarpentieri/synapse-kb
> Segui il suo AGENTS.md un passo alla volta.

L'agente scarica lo strumento, ti chiede dove sono i documenti, crea accanto una
cartella di lavoro separata, raccoglie le tue regole e le istruzioni per ciascun
ramo della documentazione (cosa stabilire prima di rispondere, quale cartella
serve quale caso) e verifica tutto con una domanda reale.

Serve un agente con accesso a file e terminale. La repo non installa un modello
e non avvia una chat. Il caricamento automatico di AGENTS.md dipende dall'host;
il prompt esplicito resta il percorso di riserva.

## Prova immediata

```sh
python atlas.py doctor
python atlas.py init --demo --workspace workspaces/demo
python atlas.py cerca "Orion return window" --workspace workspaces/demo
```

Copia un riferimento completo del risultato e leggilo con
`python atlas.py leggi RIFERIMENTO --workspace workspaces/demo --vicini 1`.
Apri `workspaces/demo/_atlas/visuals/graph.html` per vedere il grafo offline.

## Domande sull'insieme: la vista dall'alto

Una ricerca restituisce i passaggi che contengono le parole. «Quanti», «quali»,
«tutti quelli che», «cosa manca» non hanno un passaggio che risponde: la
risposta è una proprietà dell'intera raccolta.

```sh
python atlas.py panorama --workspace workspaces/demo
python atlas.py panorama relazioni exception --workspace workspaces/demo
python atlas.py consulta "how many products have exceptions" --workspace workspaces/demo
```

- `panorama` è la mappa: cartelle, titoli, i metadati, i collegamenti e le
  date che i documenti dichiarano, nomi e formule di eccezione candidati. Ogni
  conteggio è un numero di righe, ogni riga si rilegge nella fonte, e ogni
  risposta inizia dicendo su cosa è stato contato e cosa non è stato letto.
  La mappa è anche in `_atlas/panorama.md`.
- `studia LENTE` serve a ciò che nessun documento dichiara a parole (chi sono
  le persone di un diario, cosa ritorna, cosa è cambiato negli anni). Una
  lente dice cosa estrarre; l'agente legge i passaggi nell'ordine in cui lo
  strumento li consegna e registra i fatti con le parole esatte del testo. Una
  citazione che non è nel passaggio viene rifiutata. Lo strumento ricorda
  cosa è stato letto: un conteggio su una lettura parziale è dichiarato
  parziale.
- `sintesi` conserva una conclusione insieme ai fatti che la sostengono, a
  quelli che la contraddicono, a come è stato cercato il contrario e alla
  risposta della persona che riguarda. È una lettura datata e firmata, non
  una verità sulla persona.

I tre livelli e ciò che ciascuno può garantire sono descritti in
[docs/OVERVIEW.md](docs/OVERVIEW.md). Lenti di esempio in `examples/lenses/`.

## I tuoi documenti

```sh
python atlas.py init --source "D:\Documentazione" --workspace workspaces/main
```

Puoi aggiungere `--rules-file "D:\Regole.md"` o usare `--empty` per una raccolta
vuota. I documenti restano dove sono; il workspace contiene configurazione,
indice e memoria. Apri quel workspace nelle sessioni successive.

Il motore usa Python 3.11+ e SQLite FTS5. Per i PDF testuali:
`python -m pip install "pypdf==6.21.1"`. Scansioni e geometria delle tabelle non
sono interpretate automaticamente.

## Promesse verificabili

Nessuna chiamata LLM durante l'indicizzazione; nessun embedding richiesto;
nessuna riscrittura dell'intero corpus tramite modello. Il motore crea comunque
testi normalizzati e passaggi: **“zero-ingest” e “senza chunking” non descrivono
correttamente questa implementazione**.

Il grafo suggerisce collegamenti; la prova resta la fonte letta. Gli appunti
hanno autore, stato e data, possono scadere o essere revocati e non diventano
automaticamente regole autorevoli. Il modello scelto può ricevere i testi letti
dai tool: indicizzazione locale e conversazione interamente locale sono cose diverse.

I conteggi di campi, collegamenti e date sono esatti: contano ciò che è
scritto. Nomi e formule di relazione sono riconosciuti da schemi e sono
indicati come candidati. I fatti registrati con una lente sono la lettura di
chi li ha registrati: lo strumento verifica che le parole citate siano nel
passaggio, non che il fatto ne discenda, né che nulla sia stato tralasciato.
Una lettura di documenti personali o professionali non è il parere di un
professionista.

Per i dettagli: [comandi](docs/CLI.md), [vista dall'alto](docs/OVERVIEW.md),
[limiti](docs/LIMITATIONS.md), [verifiche](docs/EVALUATION.md),
[passi prima del push](docs/PUBLISHING.md).
