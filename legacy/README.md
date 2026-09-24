# AInterpelli - Scraper Cognitivo
![Screenshot dell'applicazione](esempio.png)

`AInterpelli` è uno scraper intelligente basato su LLM progettato per raccogliere, analizzare e archiviare gli interpelli per le supplenze scolastiche degli Uffici Scolastici Territoriali (UST) della Lombardia.

Lo script naviga le pagine dell'archivio, interpreta il contenuto HTML per trovare i link corretti, analizza i documenti PDF per estrarre le informazioni chiave e le salva in un database locale SQLite.

> **Il progetto non usa più Google Gemini**, in nessuna forma: la vecchia variabile `GEMINI_API_KEY` non viene più letta da nessuna parte e la dipendenza `google-generativeai` non è più installata. Ora funziona con **qualsiasi API compatibile con lo standard OpenAI** (`POST /chat/completions`). Di serie sono supportati e verificati due provider: **OpenRouter** e **opencode zen**.

## Serve obbligatoriamente una chiave API

Non esiste una modalità anonima e non si usano modelli gratuiti: **il programma non parte senza chiave**. Ti serve un account presso **uno** dei due provider, a tua scelta:

| Provider | Endpoint | Dove si crea la chiave |
| --- | --- | --- |
| `openrouter` | `https://openrouter.ai/api/v1` | https://openrouter.ai/keys (le chiavi iniziano per `sk-or-`) |
| `zen` | `https://opencode.ai/zen/v1` | https://opencode.ai/zen |

Entrambi rispondono `401` a una chiave non valida, e OpenRouter non consente in nessun caso l'accesso anonimo. Se non trova nessuna chiave, il programma te la chiede all'avvio con un prompt nascosto (vedi sotto); se non c'è un terminale interattivo (CI, cron, pipe) non resta appeso ad aspettare: stampa quale variabile d'ambiente impostare ed esce.

## Il modello usato: DeepSeek V4 Flash

Entrambi i ruoli del programma (modello "veloce" per l'HTML, modello "potente" per l'estrazione dei dati) usano DeepSeek V4 Flash: ha un contesto enorme (1,31 M token) e costa poco abbastanza da reggere anche il ruolo potente. Gli id **verificati** sono questi, e vanno copiati **esattamente**:

| Provider | Id del modello | Note |
| --- | --- | --- |
| `zen` | `deepseek-v4-flash` | **unico id disponibile**: su zen la versione NON è fissabile |
| `openrouter` (default) | `~deepseek/deepseek-v4-flash-latest` | **la tilde iniziale fa parte dell'id**; alias verso la build `0731` |
| `openrouter` (versione fissata) | `deepseek/deepseek-v4-flash-0731` | build fissata, **costa circa il doppio** |

### Pinning della versione: si può solo su OpenRouter

-   **Su opencode zen non esiste il pinning.** Il catalogo espone solo `deepseek-v4-flash`: non esistono varianti `-latest` né `-0731`, quindi il provider può cambiare la build sotto lo stesso nome senza che tu te ne accorga. (Zen espone anche `deepseek-v4-pro` e `deepseek-v4-flash-free`, che il programma non usa.)
-   **Su OpenRouter il pinning c'è, ma si paga.** Curiosità verificata e controintuitiva: l'alias `latest`, pur puntando alla stessa build `0731`, **costa quasi la metà** dell'id fissato.

    | Id | Ingresso | Uscita |
    | --- | --- | --- |
    | `~deepseek/deepseek-v4-flash-latest` | 0,0786 $/M token | 0,157 $/M token |
    | `deepseek/deepseek-v4-flash-0731` | 0,14 $/M token | 0,28 $/M token |

    Per questo il default è l'alias. Se vuoi risultati riproducibili nel tempo e accetti il costo doppio, metti nel `.env`:
    ```
    LLM_FAST_MODEL=deepseek/deepseek-v4-flash-0731
    LLM_POWERFUL_MODEL=deepseek/deepseek-v4-flash-0731
    ```
    (Esiste anche `deepseek/deepseek-v4-flash` senza suffisso: è la build precedente `0423`, da non usare come default.)

## Quanto costa una scansione

Una scansione completa delle 12 province su più mesi può consumare **qualche milione di token in ingresso**. Con i modelli predefiniti e i prezzi di OpenRouter, una scansione da ~3 milioni di token in ingresso e ~100.000 in uscita costa **circa 0,25 $**. Il programma **non impone nessun tetto di spesa**: se configuri a mano un modello più costoso, ricalcola.

Le voci che più incidono sul consumo sono il numero di province selezionate e il numero di mesi richiesti.

## Dove finisce la chiave API

La chiave è gestita da `credentials.py`, che la cerca in **quattro** posti, **in quest'ordine**:

1.  **variabile d'ambiente** `OPENROUTER_API_KEY` / `OPENCODE_ZEN_API_KEY` — pensata per CI e automazioni;
2.  **portachiavi di sistema** (pacchetto `keyring`) — **è il canale consigliato**: su Windows è il Credential Manager, cifrato con DPAPI e legato al tuo utente; su macOS il Portachiavi; su Linux il Secret Service di GNOME/KDE;
3.  **file `.env`** — solo retrocompatibilità: **è testo in chiaro su disco**, quindi il metodo meno sicuro (chiunque legga il file legge la chiave, e basta una distrazione con `git add` per pubblicarla; `.env` è in `.gitignore` proprio per questo). Quando la chiave arriva da qui il programma te lo dice e ti consiglia di spostarla nel portachiavi;
4.  **prompt interattivo** con `getpass` — l'inserimento non compare a schermo e non finisce nella cronologia della shell; dopo l'inserimento il programma ti propone di memorizzare la chiave nel portachiavi.

Il livello ha priorità sul provider: una chiave `zen` nell'ambiente batte una chiave `openrouter` nel portachiavi. Per imporre il provider quando ne hai configurati due, usa `LLM_PROVIDER`.

La chiave non viene **mai** stampata, scritta nei log o inserita in un messaggio d'errore: dove serve mostrarla si vede solo mascherata, per esempio `sk-or-v1-...ab12`.

### Comandi per gestirla

```bash
# Memorizza la chiave nel portachiavi di sistema (chiede provider e chiave)
python credentials.py --imposta
python credentials.py --imposta openrouter    # saltando la domanda sul provider

# Mostra dove si trova una chiave, per ogni provider (in forma mascherata)
python credentials.py --mostra

# Revoca: rimuove la chiave dal portachiavi e la riga dal file .env
python credentials.py --cancella
python credentials.py --cancella zen
```

`--cancella` non può rimuovere una chiave esportata come variabile d'ambiente (quella la controlla la tua shell): in quel caso te lo segnala e ti dice di toglierla a mano.

Se il pacchetto `keyring` non è installato o non ha un backend utilizzabile, il programma lo dice e ripiega sugli altri livelli: l'import è **opzionale** apposta, perché su alcuni Linux headless il Secret Service non c'è.

## Da dove arrivano i dati: il MIM, 12 province

La fonte è la **pagina indice regionale del MIM**:

```
https://www.mim.gov.it/web/usr-lombardia/interpelli-ricerca-supplenti
```

Nel codice **non esiste nessun elenco di province scritto a mano**: questi siti cambiano spesso, quindi a ogni esecuzione il programma legge quella pagina e ne ricava i link ai singoli UST (`scraper.scopri_province`). Al 17/08/2026 se ne trovano **12**: Bergamo, Brescia, Como, Cremona, Lecco, Lodi, Mantova, Milano, Monza e Brianza, Pavia, Sondrio, Varese.

Solo se la scoperta fallisce (rete giù, pagina ristrutturata) si usa l'elenco di riserva `config.PROVINCE_DI_RISERVA`, ed è una fotografia del 17/08/2026: quando succede il programma avvisa che potrebbe essere obsoleto.

### L'archivio si sfoglia per mese, non per pagina

Le pagine del MIM sono portlet Liferay e **non hanno la paginazione `/page/N/`**: l'elenco si filtra per mese con il parametro `p_r_p_categoryIds`. Per questo il programma ti chiede **quanti mesi** scansionare, e non più un "numero massimo di pagine".

> **Non è un guasto se non trova niente.** Al 17/08/2026 i due mesi più recenti (agosto e luglio 2026) sono **vuoti su tutte le province**, perché gli interpelli si concentrano nei mesi di attività scolastica. Chi chiede 2 mesi non troverà nulla: indica un numero di mesi più alto (5-6) per vedere risultati. Il messaggio "Nessun nuovo articolo" lo suggerisce esplicitamente.

### La vecchia fonte non esiste più

Fino al 17/08/2026 il programma leggeva i siti dei singoli UST su `https://<provincia>.istruzionelombardia.gov.it/argomento/interpelli-ricerca-supplenti/`. **Non vanno più usati**, e alla stessa data risultavano:

-   `404` su **tutte** le province per il percorso `/argomento/interpelli-ricerca-supplenti/`;
-   la sola `/` risponde `200` con una pagina **"Site Maintenance"** di USR Lombardia;
-   **certificato TLS self-signed e scaduto** (CN `k-csi-fe01`, scaduto il 29/11/2018), che obbligava a disattivare la verifica dei certificati;
-   mancava del tutto **Brescia**, che sul MIM invece c'è.

Gli indirizzi restano solo come commento storico in `config.py`. Il MIM ha un certificato regolare: **`VERIFY_SSL=true` (il default) va benissimo** e non va cambiato.

## Come vengono letti i PDF

Il testo dei PDF viene **estratto in locale con `pypdf`** e inviato al modello come testo: è la strada che funziona con tutti i provider e tutti i modelli (su zen gli allegati non esistono).

Se il PDF è scansionato (immagini senza testo) e il provider è OpenRouter, il file viene inviato in base64 al plugin gratuito `file-parser` (motore OCR `cloudflare-ai`). Su zen, in quel caso, l'operazione fallisce con un messaggio esplicito: quel documento non è leggibile.

## Funzionalità Principali

-   **Scoperta dinamica delle fonti**: province e mesi disponibili si leggono dal sito a ogni esecuzione, non da costanti nel codice.
-   **Scraping Cognitivo**: il modello "veloce" analizza l'HTML delle pagine per trovare i link agli articoli e ai PDF, rendendo lo script resiliente ai cambiamenti di layout.
-   **Analisi PDF**: il testo dei documenti viene estratto con `pypdf` e inviato al modello "potente" per ricavare dati strutturati (scuola, classe di concorso, ore, ecc.), usando `classi_concorso.json` per dedurre la classe di concorso anche quando l'avviso cita solo la materia.
-   **Esecuzione Concorrente**: con asyncio le richieste vengono eseguite in parallelo (10 pagine e 50 articoli per volta, configurabili), con una barra di avanzamento in console.
-   **Database Locale**: salva tutti i dati raccolti in un database SQLite (`interpelli.sqlite`).
-   **Interfaccia Interattiva**: permette di scegliere se avviare una nuova scansione o interrogare il database esistente.
-   **Filtri e Esportazione**: menu per filtrare i risultati salvati (per classe di concorso, ore) e per esportare la vista corrente in un file PDF.

## Setup del Progetto

1.  **Clona il Repository** (o scarica i file in una cartella).

2.  **Crea e Attiva l'Ambiente Virtuale**:
    ```bash
    # Crea l'ambiente (solo la prima volta)
    python -m venv venv

    # Attiva l'ambiente (ogni volta che inizi a lavorare)
    # Su Windows PowerShell:
    .\venv\Scripts\Activate.ps1
    # Su macOS/Linux:
    source venv/bin/activate
    ```
    *Se PowerShell dà un errore di sicurezza, esegui prima: `Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope Process`*

3.  **Installa le Dipendenze**:
    ```bash
    pip install -r requirements.txt
    ```
    Il pacchetto `keyring` serve a memorizzare la chiave nel portachiavi di sistema. Se nel tuo ambiente non è installabile il programma funziona lo stesso, con gli altri metodi.

4.  **Memorizza la chiave API** (obbligatoria):
    ```bash
    python credentials.py --imposta
    ```

5.  **(Facoltativo) Crea il file di ambiente**:
    Solo se vuoi cambiare provider, modello, concorrenza o timeout: copia `.env.example` in `.env` e modifica le righe che ti servono.

## Variabili del file `.env`

Tutte le variabili sono facoltative: un valore vuoto equivale alla variabile assente. La descrizione estesa di ognuna è in `.env.example`.

| Variabile | Default | Descrizione |
| --- | --- | --- |
| `OPENROUTER_API_KEY` | assente | Chiave OpenRouter. Meglio usare il portachiavi: qui resta in chiaro. |
| `OPENCODE_ZEN_API_KEY` | assente | Chiave opencode zen. Meglio usare il portachiavi: qui resta in chiaro. |
| `LLM_PROVIDER` | (nessuna preferenza) | `openrouter` \| `zen`. Se assente decide la chiave trovata. `auto` è accettato e vale come "nessuna preferenza". |
| `LLM_FAST_MODEL` | dipende dal provider | Modello per l'analisi veloce dell'HTML. |
| `LLM_POWERFUL_MODEL` | dipende dal provider | Modello per l'estrazione dei dati da PDF e pagine di dettaglio. |
| `LLM_BASE_URL` | URL del provider | Endpoint OpenAI-compatibile alternativo (proxy aziendale, server locale). |
| `LLM_MAX_RETRIES` | `4` | Tentativi per chiamata, con backoff esponenziale su `429` e `5xx`. |
| `LLM_TIMEOUT` | `120` | Timeout totale in secondi di una singola chiamata HTTP. |
| `LLM_MAX_PDF_CHARS` | `120000` | Caratteri massimi di testo estratto dal PDF e inviati al modello. |
| `LLM_REASONING_EFFORT` | `low` | Sforzo di ragionamento (`low`/`medium`/`high`). Vale solo per OpenRouter. |
| `OPENROUTER_SITE_URL` | assente | Header `HTTP-Referer` per l'attribuzione nelle classifiche OpenRouter. |
| `OPENROUTER_APP_NAME` | `AInterpelli` | Header `X-Title` per l'attribuzione nelle classifiche OpenRouter. |
| `LINK_COLLECTION_CONCURRENCY` | `10` | Pagine elenco analizzate in parallelo (Fase 1). |
| `ARTICLE_ANALYSIS_CONCURRENCY` | `50` | Articoli analizzati in parallelo (Fase 2). |
| `VERIFY_SSL` | `true` | Verifica dei certificati TLS. Lasciala a `true`: il MIM ha un certificato regolare. |

Non esistono più `GEMINI_API_KEY` né `LLM_FREE_ONLY`: nessuna delle due viene letta da nessuna parte.

## Come Eseguire lo Script

Con l'ambiente virtuale attivo:

```bash
python ainterpelli.py
```

Per verificare provider, modelli e stato del sito su una singola provincia:

```bash
python simple_diagnostic.py
```

La diagnostica scopre le province dal MIM, ti fa scegliere quale provare ed esegue le fasi una alla volta, partendo da un controllo di raggiungibilità che distingue `200`, `404` ed errore di certificato prima ancora di chiamare l'LLM. L'esito dettagliato viene scritto nel file `simple_diagnostics.log`.
