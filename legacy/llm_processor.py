"""
Livello di elaborazione LLM di AInterpelli: qui vivono i prompt e le funzioni che
trasformano una pagina HTML o un PDF nei dati strutturati dell'interpello.

Tutta la comunicazione con il modello passa da llm_client.LLMClient (creato da
config.setup_llm()): qui non c'è nessuna chiamata HTTP e nessun parsing JSON
artigianale. Google Gemini non è più usato in nessuna forma.

Ogni funzione riceve come primo parametro il client (`client`) e non solleva mai
eccezioni verso i worker: in caso di problema logga e restituisce [] o None.
"""

import json
from urllib.parse import urljoin

import llm_client

# --- CARICAMENTO DELLA BASE DI CONOSCENZA DELLE CLASSI DI CONCORSO ---
try:
    with open('classi_concorso.json', 'r', encoding='utf-8') as f:
        CDC_DATA = json.load(f)
    # Convertiamo la lista di oggetti in una stringa JSON formattata per il prompt
    CDC_CONTEXT_JSON = json.dumps(CDC_DATA, indent=2, ensure_ascii=False)
except FileNotFoundError:
    print("ERRORE CRITICO: Il file 'classi_concorso.json' non è stato trovato. Assicurati che sia nella stessa cartella.")
    CDC_CONTEXT_JSON = "[]"
except json.JSONDecodeError:
    print("ERRORE CRITICO: Il file 'classi_concorso.json' contiene un errore di formattazione.")
    CDC_CONTEXT_JSON = "[]"

# Limite di sicurezza sull'HTML inviato al modello. Le pagine degli USP sono
# piccole, ma un portale scolastico può restituire centinaia di KB di markup:
# oltre questa soglia stiamo solo bruciando contesto (e, sui modelli a pagamento, soldi).
MAX_HTML_CHARS = 200000


# --- PROMPT ---

# La regola "solo JSON" va ripetuta in modo esplicito e ridondante: il solo
# response_format non basta con tutti i modelli, e DeepSeek V4 Flash tende comunque
# ad avvolgere la risposta in un blocco markdown. Questo blocco va aggiunto in coda
# a ogni prompt.
# ATTENZIONE: contiene graffe singole, quindi va concatenato DOPO l'eventuale
# .format(), mai prima (vedi _prompt_con_regole).
REGOLE_JSON = """

### REGOLE DI FORMATO (OBBLIGATORIE) ###
- Rispondi ESCLUSIVAMENTE con il JSON richiesto, nient'altro.
- NIENTE testo introduttivo, NIENTE commenti, NIENTE spiegazioni prima o dopo il JSON.
- NIENTE blocchi markdown: non scrivere ```json e non scrivere ```.
- Il primo carattere della risposta deve essere `{` (oppure `[` se il formato richiesto è una lista)
  e l'ultimo deve essere la parentesi che lo chiude.
- Usa sempre le virgolette doppie per chiavi e valori e `null` (non "N/D", non "non disponibile")
  per le informazioni che non trovi.
"""

LINK_EXTRACTION_PROMPT = """
Sei un assistente specializzato nell'analizzare i siti della pubblica amministrazione italiana, in particolare quelli degli Uffici Scolastici Provinciali.
Il tuo unico compito è analizzare il seguente HTML di una pagina di elenco e estrarre TUTTI i link `<a>` che puntano a pagine di dettaglio di singoli "interpelli", "avvisi per supplenze", "convocazioni" o "posti disponibili".

**REGOLA DI ESCLUSIONE IMPORTANTE**: Ignora e non includere nell'output i link il cui testo è ESATTAMENTE "Interpelli ricerca supplenti" o "Interpelli-ricerca-supplenti", perché sono link di categoria e non avvisi specifici.

Restituisci i risultati in un oggetto JSON con questo esatto formato:
{{"article_links": ["url_completo_1", "url_completo_2"]}}

Ogni elemento di `article_links` deve essere una STRINGA con l'URL, non un oggetto.
**COPIA L'URL ESATTAMENTE come compare nell'attributo `href`, senza modificarlo e senza tentare di
completarlo**: se è relativo (es. `/2026/01/avviso/`) lascialo relativo, ci pensa il programma a
renderlo assoluto. Per riferimento, l'URL di base di questa pagina è: {base_url}
Se non trovi nessun link ad articoli restituisci comunque l'oggetto, con la lista vuota: {{"article_links": []}}
"""

UNIVERSAL_DATA_FINDER_PROMPT = """
Sei un assistente esperto nell'analisi di avvisi scolastici italiani.
Il tuo compito è analizzare il seguente HTML di una pagina di avviso e trovare le informazioni di un interpello.

**SEGUI QUESTA LOGICA ESATTA:**
1.  **CERCA PRIMA I LINK**: Analizza l'HTML e cerca link `<a>` che puntano a documenti o portali esterni.
2.  **CATEGORIZZA I LINK**:
    - Se un link finisce con `.pdf`, `.doc`, `.docx`, mettilo nella lista `file_links`.
    - Se un link punta a `drive.google.com`, mettilo nella lista `gdrive_links`.
    - Se un link punta a portali noti come `axioscloud.it`, `nuvola.madisoft.it`, `argo.net`, `spaggiari.eu`, mettilo nella lista `portal_links`.
3.  **SE TROVI QUALSIASI TIPO DI LINK**: Restituisci un oggetto JSON con le liste di link che hai trovato. `extracted_data` deve essere `null`.
4.  **SE E SOLO SE NON TROVI NESSUN LINK**: Allora analizza il testo dell'HTML per estrarre direttamente i dati dell'interpello e mettili in `extracted_data`.

**Formato JSON di risposta OBBLIGATORIO** (le tre chiavi delle liste devono esserci sempre, anche vuote):
`{{"file_links": [], "gdrive_links": [], "portal_links": [], "extracted_data": OGGETTO_DATI_O_NULL}}`

Ogni link deve essere una STRINGA, non un oggetto.
**COPIA OGNI URL ESATTAMENTE come compare nell'attributo `href`, senza modificarlo e senza tentare di
completarlo**: se è relativo lascialo relativo, ci pensa il programma a renderlo assoluto.
Per riferimento, l'URL di base di questa pagina è: {base_url}

Formato per `extracted_data` (se presente):
`{{"nome_scuola": "Nome...", "indirizzo": "Indirizzo...", "citta": "Città...", "data_fine_incarico": "DD/MM/YYYY", "classe_di_concorso": "Codice...", "numero_di_ore": 18, "tipo_cattedra": "Tipo..."}}`
"""

# --- PROMPT DI ESTRAZIONE DATI DINAMICO ---
#
# NOTA SUL PESO DEL PROMPT: qui dentro viene iniettato CDC_CONTEXT_JSON, cioè
# l'intero classi_concorso.json (~6 KB, all'incirca 2.000 token) a ogni chiamata.
# Scelta mantenuta di proposito: è proprio quella lista che permette di dedurre la
# classe di concorso quando l'avviso non scrive il codice ma solo la materia, ed è
# il valore aggiunto principale di questa funzione. Il costo è sostenibile perché i
# modelli predefiniti hanno un contesto enorme (DeepSeek V4 Flash: 1,31 M token) e
# un prezzo in ingresso molto basso (~0,08 $ per milione di token su OpenRouter).
# Se in futuro si passasse a un modello con contesto piccolo, la cosa da fare è
# ridurre QUESTA lista (solo codice + alias, senza descrizioni), non toglierla.
DATA_EXTRACTION_PROMPT_TEMPLATE = f"""
Sei un esperto del sistema scolastico italiano. Il tuo compito è analizzare il documento o il testo HTML fornito e estrarre le seguenti informazioni in formato JSON.

### CONTESTO E CODICI DI RIFERIMENTO ###
Usa la seguente lista JSON come riferimento per dedurre la Classe di Concorso (CDC) corretta, anche se il codice non è scritto esplicitamente.
Cerca nel testo una delle descrizioni o degli "alias" e restituisci il "codice" corrispondente. Se trovi un codice esplicito (es. A041), usa quello.

**LISTA DI RIFERIMENTO CDC:**
{CDC_CONTEXT_JSON}

### FORMATO JSON RICHIESTO ###
{{
  "nome_scuola": "Nome completo dell'istituto scolastico",
  "indirizzo": "Indirizzo completo della scuola (via, numero civico)",
  "citta": "Città della scuola",
  "data_fine_incarico": "Data di fine dell'incarico (formato DD/MM/YYYY)",
  "classe_di_concorso": "Codice della classe di concorso dedotto o trovato",
  "numero_di_ore": "Numero intero di ore settimanali",
  "tipo_cattedra": "Descrizione del tipo di cattedra (es. Cattedra Interna, Spezzone, COE)"
}}

Analizza attentamente il documento per trovare tutti i dati. Se un'informazione non è presente, lascia il campo come null.
Se il documento contiene PIÙ interpelli distinti, restituisci una lista JSON di oggetti con quel formato.
"""

# Il template non viene mai passato a .format(): le regole si possono concatenare subito.
DATA_EXTRACTION_PROMPT = DATA_EXTRACTION_PROMPT_TEMPLATE + REGOLE_JSON


# --- FUNZIONI DI SUPPORTO ---

def _prompt_con_regole(template, base_url):
    """
    Compila un prompt che contiene il segnaposto {base_url} e gli aggiunge in coda
    le regole di formato. L'ordine conta: REGOLE_JSON contiene graffe singole,
    quindi va concatenato DOPO .format(), altrimenti andrebbero raddoppiate.
    """
    return template.format(base_url=base_url) + REGOLE_JSON


def _tronca_html(html_content, logger):
    """Taglia l'HTML troppo lungo prima di spedirlo al modello."""
    if html_content and len(html_content) > MAX_HTML_CHARS:
        logger.warning(f"HTML troppo lungo ({len(html_content)} caratteri): "
                       f"lo tronco a {MAX_HTML_CHARS} per non saturare il contesto del modello.")
        return html_content[:MAX_HTML_CHARS]
    return html_content


def _assolutizza(link_list, base_url):
    """
    Normalizza una lista di link restituita dal modello: scarta le voci vuote,
    accetta anche gli oggetti tipo {"url": "..."} (i modelli meno bravi ogni tanto
    li producono al posto della stringa nuda) e rende tutti gli URL assoluti.
    """
    risultato = []
    for voce in link_list or []:
        url = None
        if isinstance(voce, str):
            url = voce
        elif isinstance(voce, dict):
            url = voce.get("url") or voce.get("href") or voce.get("link")
        if url and str(url).strip():
            risultato.append(urljoin(base_url, str(url).strip()))
    return risultato


# --- FUNZIONI PUBBLICHE ---

async def extract_page_links(client, html_content, base_url, logger):
    """
    Fase 1: dall'HTML di una pagina di elenco ricava i link ai singoli avvisi.
    Restituisce una lista di URL assoluti (vuota in caso di errore).
    """
    logger.info(f"Invio HTML da {base_url} al modello veloce per l'estrazione dei link agli articoli...")
    prompt = _prompt_con_regole(LINK_EXTRACTION_PROMPT, base_url)

    try:
        dati = await client.chat_json(prompt, _tronca_html(html_content, logger),
                                      model='fast', logger=logger)
    except llm_client.LLMError as e:
        logger.error(f"Estrazione dei link fallita per {base_url}: {e}")
        return []

    # Il modello può rispondere con l'oggetto atteso oppure con la sola lista.
    if isinstance(dati, dict):
        article_links = dati.get("article_links", [])
    elif isinstance(dati, list):
        article_links = dati
    else:
        logger.warning(f"Risposta di formato inatteso per {base_url}: {type(dati).__name__}.")
        return []

    article_links = _assolutizza(article_links, base_url)
    logger.info(f"Trovati {len(article_links)} link di articoli.")
    return article_links


async def analyze_article_page_and_get_data_or_links(client, html_content, base_url, logger):
    """
    Fase 2: analizza la pagina di un avviso e restituisce il dizionario con i link
    trovati (file/gdrive/portali) oppure i dati estratti direttamente.
    Restituisce None in caso di errore.
    """
    logger.info(f"Invio HTML da {base_url} al modello veloce per l'analisi universale...")
    prompt = _prompt_con_regole(UNIVERSAL_DATA_FINDER_PROMPT, base_url)

    try:
        dati = await client.chat_json(prompt, _tronca_html(html_content, logger),
                                      model='fast', logger=logger)
    except llm_client.LLMError as e:
        logger.error(f"Analisi universale fallita per {base_url}: {e}")
        return None

    if not isinstance(dati, dict):
        logger.warning(f"L'analisi universale di {base_url} non ha prodotto un oggetto JSON "
                       f"ma un {type(dati).__name__}: scarto la risposta.")
        return None

    for key in ["file_links", "gdrive_links", "portal_links"]:
        if dati.get(key):
            dati[key] = _assolutizza(dati[key], base_url)

    logger.info(f"Analisi di {base_url} completata: "
                f"{len(dati.get('file_links') or [])} file, "
                f"{len(dati.get('gdrive_links') or [])} link Drive, "
                f"{len(dati.get('portal_links') or [])} portali, "
                f"dati diretti: {'sì' if dati.get('extracted_data') else 'no'}.")
    return dati


async def extract_data_from_html(client, html_content, logger):
    """
    Estrae i dati dell'interpello direttamente da una pagina HTML (tipicamente il
    portale esterno di una scuola). Restituisce un dizionario, una lista di
    dizionari, oppure None in caso di errore.
    """
    logger.info("Invio HTML al modello potente per l'estrazione dati diretta...")
    try:
        dati = await client.chat_json(DATA_EXTRACTION_PROMPT, _tronca_html(html_content, logger),
                                      model='powerful', logger=logger)
    except llm_client.LLMError as e:
        logger.error(f"Estrazione dati da HTML fallita: {e}")
        return None

    if not isinstance(dati, (dict, list)):
        logger.warning(f"Estrazione da HTML: il modello non ha restituito un oggetto o una lista "
                       f"ma un {type(dati).__name__}: scarto la risposta.")
        return None

    logger.info("Dati estratti con successo da HTML.")
    return dati


async def process_pdf(client, pdf_path, logger):
    """
    Estrae i dati dell'interpello da un PDF già scaricato in locale.

    Il client legge il PDF con pypdf e ne invia il TESTO al modello: è l'unico
    modo che funziona con tutti i provider, perché su zen non esistono allegati.
    Se il PDF è scansionato (nessun testo estraibile) il client tenta l'OCR
    gratuito solo su OpenRouter; con gli altri provider il documento non è
    leggibile e qui ci limitiamo a segnalarlo.

    Restituisce un dizionario, una lista di dizionari, oppure None.
    Nota: il file su disco resta di competenza del chiamante (os.remove).
    """
    logger.info(f"Invio del file '{pdf_path}' al modello potente per l'analisi dei dati...")
    try:
        raw_text = await client.chat_with_pdf(pdf_path, DATA_EXTRACTION_PROMPT,
                                              model='powerful', json_mode=True, logger=logger)
    except llm_client.LLMError as e:
        # Il PDF scansionato senza OCR disponibile non è un guasto del programma:
        # è un documento che non possiamo leggere, quindi lo segnaliamo come avviso.
        if "scansionat" in str(e).lower():
            logger.warning(f"PDF non leggibile: {e}")
        else:
            logger.error(f"Errore durante l'elaborazione del PDF '{pdf_path}': {e}")
        return None

    extracted_data = llm_client.parse_json_response(raw_text)
    if not isinstance(extracted_data, (dict, list)):
        logger.warning(f"Nessun blocco JSON valido nella risposta del modello per {pdf_path}. "
                       f"Risposta ricevuta: {raw_text[:500]}")
        return None

    logger.info(f"Dati estratti con successo dal PDF '{pdf_path}'.")
    return extracted_data
