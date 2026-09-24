# interpelli_a041

Script Python **in un solo file** (`interpelli_a041.py`) che cerca gli **interpelli per la
classe di concorso A041** (A-41, *Scienze e tecnologie informatiche*) e manda un report via
email. Gira su Linux e su Windows e va avviato dal pianificatore del sistema (cron o
Utilità di pianificazione).

Il programma precedente, a 10 moduli, è in `legacy/`: resta solo come riferimento e non
viene usato.

## Cosa cerca

- Interpelli **A041** da **almeno 16 ore settimanali**.
- Solo posti **fino al 31/08** (anno completo) o **fino al 30/06** (termine delle lezioni).
  Le supplenze **temporanee** (malattia, maternità, "fino al rientro del titolare", altre
  date di fine) **non vengono mai riportate**.
- Negli Uffici scolastici provinciali di Milano, Monza e Brianza, Bergamo, Pavia, Lodi,
  Varese, Piacenza, Reggio Emilia, Parma, Modena, Rimini, Ancona e Pescara.
- **Solo siti ufficiali**: USP/USR/MIM e i portali delle scuole linkati da lì
  (Spaggiari, Argo, Axios, Trasparenza Scuole, Nuvola, siti `.edu.it`, Google Drive/Docs).
- **Solo l'anno scolastico corrente**: dal 1° luglio vale già quello nuovo (oggi 2026/27).
- Non si ferma alle pagine di elenco: apre gli avvisi, i PDF e i documenti allegati e le
  pagine dei portali delle scuole, perché i dati (ore, durata, scadenza) stanno spesso lì.
- Lo stesso interpello ripubblicato dalla stessa scuola compare **una volta sola**
  (deduplica, con l'etichetta RIPUBBLICATO se torna con una nuova scadenza).
- Per ogni interpello dice se è **ancora valido o scaduto** (in base alla scadenza per la
  candidatura; se la scadenza non è scritta, lo considera valido per 5 giorni dalla
  pubblicazione e lo segnala).

Il testo degli avvisi viene letto da un modello linguistico (LLM); ore, durata, classe e
date vengono poi **ricontrollate in Python** sul testo originale, e i casi dubbi finiscono
nella sezione "Da verificare" invece di essere scartati.

## Fonti per provincia

| Provincia | Fonte ufficiale | Come viene letta |
|---|---|---|
| Milano, Monza e Brianza, Bergamo, Pavia, Lodi, Varese | `www.mim.gov.it/web/<provincia>/interpelli-ricerca-supplenti` (portale MIM, Liferay) | viste per mese, articoli, allegati e portali delle scuole linkati |
| Piacenza | `pc.istruzioneer.gov.it/interpelli/` | tabella dell'a.s. corrente (solo la prima), poi il portale linkato |
| Parma | `pr.istruzioneer.gov.it` pagina "Interpelli docenti" (cercata con l'API di WordPress, lo slug cambia negli anni) | tabella, poi il portale linkato |
| Reggio Emilia | `re.istruzioneer.gov.it`, categoria "Interpello" | API REST di WordPress, PDF allegati |
| Modena | `mo.istruzioneer.gov.it`, categoria "Interpelli personale docente" dell'a.s. (più quella dell'anno prima per i post di settembre etichettati male) | API REST, portale della scuola e PDF di riepilogo |
| Rimini | `rn.istruzioneer.gov.it`, categoria dell'a.s. sotto "Personale docente" | API REST, dati solo nei PDF (`media?parent`) |
| Ancona | `www.istruzione-ancona.it`, categoria interpelli | API REST, testo e PDF. **Dominio `.it`, non `.gov.it`**: è il sito dell'Ufficio III - Ambito territoriale di Ancona (il MIM non ha una pagina interpelli per Ancona) |
| Pescara | `www.istruzionechietipescara.it` | API REST (categoria "interpelli provinciali" più ricerca), solo avvisi di Pescara, esclusi gli "Interpelli nazionali". **Dominio `.it`, non `.gov.it`**: ufficio accorpato Chieti-Pescara, linkato dalla pagina ufficiale `mim.gov.it/web/abruzzo/uffici-e-servizi`. Il sito `istruzionepescara.it` NON è ufficiale e non viene mai usato |

Il report ricorda sempre che, per Ancona e Pescara, il sito ufficiale è su dominio `.it`.

**Limite del portale MIM (Lombardia).** Ogni vista del portale mostra al massimo 200
articoli e non esiste paginazione (verificato: i parametri `_cur` e `_delta` non servono).
Nei mesi "pieni" (Milano a settembre ne pubblica più di 200) l'elenco completo viene preso
dalla **sitemap** del sito. Se la sitemap non fosse disponibile, lo script ripiega sulla
ricerca interna del sito e il report dichiara la **copertura parziale** della provincia.

Il browser usato è il Chromium di Playwright con il suo **User-Agent vero** (nessun
travestimento). Se un sito mostra una pagina di blocco o un captcha, lo script **non prova
ad aggirarlo**: segna la fonte come bloccata e lo scrive nel report. Verso ogni sito fa al
massimo 2 richieste contemporanee, con piccole pause fra una e l'altra.

## Installazione

Serve Python 3.10 o successivo.

### Linux

```sh
cd /percorso/ainterpelli
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# il browser va installato COME UTENTE (quello che poi avvia lo script da cron), non con sudo:
.venv/bin/python -m playwright install chromium
# le librerie di sistema che servono a Chromium, invece, con sudo:
sudo .venv/bin/python -m playwright install-deps chromium
```

### Windows (PowerShell o prompt dei comandi)

```bat
cd C:\percorso\ainterpelli
py -3 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python -m playwright install chromium
```

Controllo finale (su tutti e due): `python interpelli_a041.py --autotest` esegue i
controlli interni senza rete, LLM né email.

## Primo avvio e configurazione

```sh
.venv/bin/python interpelli_a041.py --configura      # Linux
.venv\Scripts\python interpelli_a041.py --configura  # Windows
```

Il primo avvio da terminale apre comunque la configurazione guidata, che chiede:

1. dove conservare i segreti (`keyring` o `file`, vedi sotto);
2. provider LLM (`openrouter` oppure `zen` di opencode) e **chiave API** (obbligatoria);
   modello predefinito `deepseek/deepseek-v4.1-flash` su OpenRouter,
   `deepseek-v4.1-flash` su zen;
3. destinatari del report, server SMTP, porta, sicurezza (STARTTLS o SSL), utente,
   password SMTP e mittente (per Gmail serve una "password per le app");
4. periodicità (per esempio `24`, `12h`, `1g`), province, giorni per cui mostrare gli
   interpelli appena scaduti, invio anche senza novità, sezione "da verificare".

Niente di tutto questo è scritto nel codice. Alla fine la configurazione stampa la riga di
crontab e i comandi per l'Utilità di pianificazione con i percorsi reali. Poi conviene
provare:

```sh
python interpelli_a041.py --verifica     # dipendenze, browser, chiave e modello LLM (anche la visione)
python interpelli_a041.py --test-email   # un'email di prova ai destinatari
```

Se il comando non ha un terminale (per esempio sotto cron) e manca la configurazione, lo
script non resta in attesa: esce con codice 3 e dice quale comando lanciare.

## Dove finiscono i dati

Tutto lo stato locale sta nella cartella **`dati_locali/` accanto allo script** (calcolata
dal percorso dello script, mai dalla cartella corrente, che sotto cron è casuale):

```
dati_locali/
  config.json          configurazione (senza segreti)
  secrets.json         segreti, solo con il backend "file"
  interpelli.sqlite    database: esecuzioni, cache delle fonti già analizzate, interpelli
  cache/               file temporanei dell'esecuzione
  logs/                log a rotazione (interpelli_a041.log)
  report/              ultimi 60 report (.html, .txt e il messaggio .eml)
```

La cartella si può spostare con `--home DIR` o con la variabile d'ambiente
`INTERPELLI_A041_HOME`. **`dati_locali/` è escluso dal `.gitignore`** (come database,
log, report, cache, `secrets.json`, `.env`) e non va mai versionato; se si usa un'altra
cartella, lo script ci scrive dentro un `.gitignore` che esclude tutto.

Su Linux la cartella è creata con permessi 0700 e i file privati con 0600. Su Windows lo
script toglie i permessi ereditati e lascia l'accesso solo all'utente corrente e a SYSTEM
(`--verifica` lo controlla).

## Segreti (chiave API e password SMTP)

Ordine in cui lo script li cerca:

1. **variabili d'ambiente** dell'app: `INTERPELLI_A041_API_KEY` e
   `INTERPELLI_A041_SMTP_PASSWORD` (una eventuale `OPENROUTER_API_KEY` globale viene
   ignorata di proposito);
2. il **backend** scelto nella configurazione:
   - `keyring` (predefinito su **Windows**): Gestione credenziali di Windows, cifrato per
     il tuo utente;
   - `file` (predefinito su **Linux**): `dati_locali/secrets.json` con permessi 0600 in una
     cartella 0700. È **protetto dai permessi, non cifrato**. Si usa su Linux perché sotto
     cron il portachiavi del desktop (Secret Service) di solito non è raggiungibile.
   Non c'è mai un passaggio automatico da un backend all'altro;
3. se non li trova esce con codice 3 e spiega cosa fare.

I segreti non compaiono mai a schermo, nei log, nei report o nei messaggi d'errore: la
chiave è mostrata mascherata (`sk-or-v1-...abcd`), la password sempre come `****`.

## Pianificazione (ogni ora, con la guardia)

Lo script **non si registra da solo** nel pianificatore. Si consiglia di avviarlo **ogni
ora**: la **guardia di periodicità** (per esempio 24 ore) lo fa uscire subito, con una
sola riga di log e codice 0, finché dall'ultima esecuzione riuscita non è passato
l'intervallo configurato. Così, se il computer era spento, la ricerca parte alla prima ora
utile. Dopo un'esecuzione non riuscita si riprova dopo 30 minuti; dopo una parziale per
un guasto passeggero (tempo o budget esauriti, sito irraggiungibile) si fa un solo
recupero dopo 2 ore. `--forza` ignora la guardia.

### Linux (cron)

`crontab -e` e aggiungere (i percorsi esatti li stampa `--configura`):

```cron
7 * * * * /home/utente/ainterpelli/.venv/bin/python /home/utente/ainterpelli/interpelli_a041.py >/dev/null 2>&1
```

Usare il `python` del venv senza risolvere il link simbolico, altrimenti si perdono le
dipendenze. Se si preferiscono le variabili d'ambiente per i segreti, vanno definite nella
crontab (cron non legge `.bashrc`).

### Windows (Utilità di pianificazione)

Da un prompt dei comandi:

```bat
schtasks /Create /TN interpelli_a041 /SC HOURLY /F /TR "\"C:\percorso\ainterpelli\.venv\Scripts\pythonw.exe\" \"C:\percorso\ainterpelli\interpelli_a041.py\""
```

`pythonw.exe` evita la finestra nera a ogni avvio. `schtasks` lascia attive le opzioni
"avvia solo se alimentato a corrente alternata" e "arresta se passa a batteria": su un
portatile vanno tolte nell'Utilità di pianificazione, oppure si crea l'attività da
PowerShell con il comando `Register-ScheduledTask` che `--configura` stampa già pronto
(parte anche a batteria, recupera gli avvii persi, limite di 2 ore).

## Opzioni

| Opzione | Effetto |
|---|---|
| (nessuna) | esecuzione normale: guardia, ricerca, report via email |
| `--configura` | configurazione guidata (provider, chiave, email, SMTP, periodicità) |
| `--mostra-config` | configurazione, percorsi e origine dei segreti (mascherati) |
| `--verifica` | controlla dipendenze, permessi della cartella, browser, chiave, modello e visione |
| `--test-email` | manda un'email di prova |
| `--solo-report` | nessuna ricerca: rimanda il report con i dati già raccolti |
| `--analizza-url URL` | analizza un solo avviso o documento e stampa il risultato |
| `--analizza-file FILE` | come sopra, per un file locale (PDF, immagine, HTML, DOCX, ODT) |
| `--autotest` | controlli interni offline (niente rete, LLM o email) |
| `--forza` | ignora la guardia di periodicità |
| `--dry-run` | cerca ma non manda email: il report va in `dati_locali/report` |
| `--provincia SIGLA` | limita la ricerca a una provincia (sigla o nome, ripetibile) |
| `--max-avvisi N` | al massimo N avvisi per provincia (per le prove) |
| `--rianalizza` | ignora la cache delle fonti già analizzate |
| `--no-visione` | non manda immagini al modello (PDF scansionati, schermate) |
| `--home DIR` | cartella dei dati locali (anche `INTERPELLI_A041_HOME`) |
| `-v`, `-vv` | più dettagli a schermo |
| `--version` | versione |

## Codici di uscita

| Codice | Significato |
|---|---|
| 0 | tutto bene, oppure esecuzione saltata dalla guardia |
| 1 | errore imprevisto |
| 2 | errore negli argomenti |
| 3 | configurazione, segreti o dipendenze mancanti |
| 4 | email non inviata |
| 5 | nessuna fonte leggibile, oppure LLM inutilizzabile (chiave, credito, modello) |
| 6 | un'altra esecuzione è già in corso (lock) |

Prima di aprire il browser lo script fa una chiamata minima al modello: se la chiave non
va o il credito è finito non scansiona nulla, esce con 5 e manda ai destinatari una breve
email "ATTENZIONE: ricerca interpelli A041 non eseguita" (al massimo una ogni 24 ore).

## Cosa contiene l'email

Oggetto del tipo `[interpelli_a041] A041 2026/27: 2 al 31/08, 1 al 30/06 (2 nuovi), 1 da
verificare`, con l'aggiunta "ATTENZIONE: fonti con problemi" se una fonte non è stata letta
del tutto. Il messaggio (HTML più versione solo testo) contiene, in quest'ordine:

1. **Fino al 31/08 (anno completo)**;
2. **Fino al 30/06 (termine lezioni)**;
3. **Scaduti di recente** (degli ultimi giorni, per completezza);
4. **Da verificare**: dati incompleti o incerti (ore non scritte, durata non chiara,
   possibile supplenza su assenza con fine al 31/08 o al 30/06), con il motivo.

Per ogni interpello: etichette (NUOVO, RIPUBBLICATO, SCADE ENTRO 24H), scuola e provincia,
ore e tipo di posto, durata con la frase originale, scadenza e validità, come candidarsi,
link all'avviso e al documento, data di pubblicazione. Le supplenze temporanee e i posti
sotto le 16 ore non compaiono mai.

In fondo: **stato delle fonti** per provincia (ok, parziale, bloccata, errore, con il
motivo e la nota sul dominio `.it` per Ancona e Pescara), eventuali problemi, e le
**statistiche** (fonti lette, interpelli trovati, chiamate al modello, token e costo). Una
copia del report resta in `dati_locali/report`.

## Costi indicativi

L'unico costo è il modello linguistico. Grazie a un pre-filtro gratuito (titoli e testi
che non nominano la A041 non vengono mandati al modello) e alla cache delle fonti già
analizzate, nelle prove ogni avviso A041 ha richiesto **una o due chiamate da circa
3.000-4.000 token**. Ordini di grandezza:

- **prima esecuzione** (tutte le 13 province, da luglio in poi): qualche decina di chiamate,
  al massimo 150 per esecuzione (limite interno), cioè da 0,1 a 0,5 milioni di token;
- **esecuzioni successive** (una al giorno): solo gli avvisi nuovi, di solito poche chiamate;
- le pagine lette come immagini (PDF scansionati) costano di più: al massimo 40 per
  esecuzione.

Moltiplicando per il prezzo del modello scelto (vedi la pagina del provider) si ottiene la
spesa: con i modelli "flash" si tratta di pochi centesimi a esecuzione. Il costo reale di
ogni esecuzione è scritto nel report quando il provider lo comunica (OpenRouter sì).

## Limiti noti

- I dati sono estratti automaticamente: **prima di candidarti verifica sempre l'avviso
  originale** (il link è nel report).
- Portale MIM: nessuna paginazione, l'elenco completo dipende dalla sitemap del sito
  (vedi sopra); senza sitemap la copertura delle province lombarde è parziale e il report
  lo dice.
- I portali delle scuole (Spaggiari, Argo, Axios, Nuvola...) cambiano spesso: sono letti
  con il browser in modo generico, e un portale nuovo o molto diverso può non essere letto
  (finisce tra i problemi del report e viene riprovato).
- I PDF scansionati si leggono solo con la visione del modello. Su OpenRouter è verificata;
  su zen va rilevata con `--verifica` e, se non funziona, viene disattivata con un avviso.
- Pescara: il sito è condiviso con Chieti e l'etichettatura è incoerente; si tengono gli
  avvisi che nominano Pescara o "(PE)".
- Limiti per esecuzione: 150 chiamate al modello, 40 pagine come immagini, 45 minuti. Se
  si esauriscono, il report dichiara la copertura parziale e la guardia concede un
  recupero dopo 2 ore.
- La deduplica unisce le ripubblicazioni della stessa scuola anche con il nome scritto in
  modo diverso, ma in casi rari due posti simili della stessa scuola potrebbero essere
  fusi (o uno stesso posto comparire due volte).
- Siti con captcha o pagine di blocco non vengono aggirati.
- Su Windows il backend `file` è protetto solo dai permessi (ACL) della cartella: meglio
  `keyring`.
