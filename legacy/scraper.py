"""
Livello di rete di AInterpelli: scarica pagine e allegati, e ricava dalla struttura
del sito MIM le due cose che prima erano scritte a mano nel codice:

  - l'elenco delle province (scopri_province), letto dalla pagina indice regionale
    https://www.mim.gov.it/web/usr-lombardia/interpelli-ricerca-supplenti
  - l'elenco dei mesi disponibili per una provincia (scopri_mesi), perché sul MIM
    NON esiste la paginazione /page/N/: l'elenco si sfoglia filtrando per mese con
    il parametro Liferay p_r_p_categoryIds.

Qui non c'è nessuna chiamata all'LLM: solo HTTP e parsing con BeautifulSoup.
"""

import aiohttp
import os
import time
import re
import ssl
from urllib.parse import urljoin, urlparse, parse_qs
from bs4 import BeautifulSoup

import config

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
}

# Sentinella: serve a distinguere "parametro non passato" da "ssl=None",
# perché per aiohttp None significa "verifica dei certificati attiva".
_SSL_NON_SPECIFICATO = object()

# Messaggi ricorrenti, tenuti qui per non ripeterli in ogni funzione.
_SUGGERIMENTO_404 = ("La pagina non esiste (più) a questo indirizzo. Se succede su "
                     "www.mim.gov.it il sito è stato ristrutturato e va aggiornata la "
                     "scoperta dei link in scraper.py: non è un problema dell'LLM né dei prompt.")
_SUGGERIMENTO_TLS = ("Il certificato TLS del server non è valido. www.mim.gov.it ha un "
                     "certificato regolare, quindi se l'errore riguarda il MIM è un problema "
                     "della rete locale (proxy che ispeziona il traffico) o dei certificati di "
                     "sistema. Per i portali delle singole scuole si può procedere comunque "
                     "impostando VERIFY_SSL=false nel file .env (connessione non verificata).")

def _log(messaggio, logger=None, livello='info'):
    """Scrive sul logger se ne riceve uno, altrimenti stampa a schermo come il resto del file."""
    if logger:
        getattr(logger, livello)(messaggio)
    else:
        print(messaggio)


def _suggerimento_tls():
    """Il consiglio di disattivare la verifica ha senso solo se è ancora attiva."""
    if config.VERIFY_SSL:
        return _SUGGERIMENTO_TLS
    return ("La verifica dei certificati è già disattivata (VERIFY_SSL=false): "
            "l'errore riguarda l'handshake TLS del server.")


def _ssl_da_usare(ssl_param):
    """Restituisce il valore da passare ad aiohttp: quello richiesto dal chiamante
    oppure, se non specificato, quello configurato nel .env (VERIFY_SSL)."""
    if ssl_param is _SSL_NON_SPECIFICATO:
        return config.get_ssl_param()
    return ssl_param


async def get_page_html(session, url, logger=None, ssl_param=_SSL_NON_SPECIFICATO):
    """
    Scarica l'HTML di una pagina.

    Restituisce None in caso di errore. Ogni esito è sempre tracciato e i tre casi
    che contano si distinguono a colpo d'occhio nel log: 'OK 200' con la dimensione
    della pagina, '404' con la spiegazione, 'ERRORE TLS' con il rimedio.
    """
    _log(f"Recupero HTML da: {url}", logger)
    try:
        async with session.get(url, headers=HEADERS, timeout=20,
                               ssl=_ssl_da_usare(ssl_param)) as response:
            if response.status == 404:
                _log(f"ATTENZIONE: 404 (pagina non trovata) per {url}. {_SUGGERIMENTO_404}",
                     logger, 'warning')
                return None
            if response.status >= 400:
                _log(f"ATTENZIONE: il server ha risposto {response.status} "
                     f"({response.reason}) per {url}.", logger, 'warning')
                return None
            html = await response.text()
            _log(f"OK {response.status}: {len(html)} caratteri da {url}", logger)
            return html
    except (aiohttp.ClientSSLError, ssl.SSLError) as e:
        _log(f"ERRORE TLS (certificato non valido) durante il recupero di {url}: {e}. "
             f"{_suggerimento_tls()}", logger, 'error')
        return None
    except Exception as e:
        _log(f"Errore durante il recupero dell'HTML da {url}: {e}", logger, 'error')
        return None

# --- SCOPERTA DELLE PROVINCE DALLA PAGINA INDICE REGIONALE ---

# Percorso comune a tutte le pagine "Interpelli - ricerca supplenti" degli UST.
_PERCORSO_INTERPELLI = "interpelli-ricerca-supplenti"

# Nomi di provincia che NON si ottengono capitalizzando lo slug. La mappa è esplicita
# apposta: se il MIM cambia uno slug o ne aggiunge uno scritto in modo strano basta
# aggiungere una riga qui, senza toccare la logica. In Lombardia l'unico caso è Monza
# (lo slug attuale è 'monza-brianza'); per tutti gli altri vale la capitalizzazione.
NOMI_PROVINCE = {
    "monza-brianza": "Monza e Brianza",
    "monza-e-brianza": "Monza e Brianza",
}

# Mesi in italiano, come compaiono nel testo dei link di categoria del MIM.
MESI = {
    "gennaio": 1, "febbraio": 2, "marzo": 3, "aprile": 4, "maggio": 5, "giugno": 6,
    "luglio": 7, "agosto": 8, "settembre": 9, "ottobre": 10, "novembre": 11, "dicembre": 12,
}

# Il testo del link di categoria è un anno a quattro cifre (2023, 2026...).
_ANNO = re.compile(r'^(19|20)\d{2}$')


def nome_provincia_da_slug(slug):
    """
    Trasforma lo slug dell'URL nel nome leggibile della provincia:
    'monza-brianza' -> 'Monza e Brianza', 'bergamo' -> 'Bergamo'.
    """
    slug = (slug or "").strip().lower()
    if slug in NOMI_PROVINCE:
        return NOMI_PROVINCE[slug]
    # Ripiego: ogni pezzo separato da trattino con l'iniziale maiuscola.
    return "-".join(pezzo.capitalize() for pezzo in slug.split("-") if pezzo) or slug


def _slug_provincia(href):
    """
    Se l'href punta a una pagina interpelli di un UST provinciale restituisce il suo
    slug, altrimenti None. Scarta le varianti in altra lingua (/en/web/...), che
    sono la stessa pagina tradotta e raddoppierebbero l'elenco.
    """
    if not href:
        return None
    percorso = urlparse(href).path.strip("/")
    if not percorso:
        return None
    pezzi = percorso.split("/")
    # Forma attesa: web/<slug>/interpelli-ricerca-supplenti
    if len(pezzi) != 3:
        return None
    if pezzi[0] != "web" or pezzi[2].lower() != _PERCORSO_INTERPELLI:
        return None
    return pezzi[1].lower()


def estrai_province(html, url_indice):
    """
    Ricava dall'HTML della pagina indice regionale la lista delle province come
    coppie (nome_leggibile, url_assoluto), nell'ordine in cui compaiono e senza
    duplicati. Esclude la pagina indice stessa e le versioni in altra lingua.
    """
    if not html:
        return []

    soup = BeautifulSoup(html, 'html.parser')
    province = []
    slug_visti = set()

    for a in soup.find_all('a', href=True):
        slug = _slug_provincia(a['href'])
        if not slug or slug == config.MIM_SLUG_INDICE or slug in slug_visti:
            continue
        slug_visti.add(slug)
        # Gli href della pagina indice sono RELATIVI: vanno resi assoluti.
        province.append((nome_provincia_da_slug(slug), urljoin(url_indice, a['href'])))

    return province


async def scopri_province(session, url_indice=None, logger=None, ssl_param=_SSL_NON_SPECIFICATO):
    """
    Scarica la pagina indice regionale e ne ricava l'elenco delle province.

    Restituisce una lista di coppie (nome, url). Se la pagina non è raggiungibile o
    non contiene nessun link riconoscibile restituisce una lista vuota: sta al
    chiamante decidere se ripiegare su config.PROVINCE_DI_RISERVA.
    """
    url_indice = url_indice or config.MIM_INDICE_REGIONALE
    _log(f"Scoperta delle province dalla pagina indice: {url_indice}", logger)

    html = await get_page_html(session, url_indice, logger=logger, ssl_param=ssl_param)
    if not html:
        _log("Impossibile leggere la pagina indice regionale: nessuna provincia scoperta.",
             logger, 'warning')
        return []

    province = estrai_province(html, url_indice)
    if not province:
        _log(f"La pagina indice {url_indice} non contiene nessun link "
             f"/web/<provincia>/{_PERCORSO_INTERPELLI}: forse il sito è stato ristrutturato.",
             logger, 'warning')
    else:
        _log(f"Province scoperte: {len(province)} ({', '.join(n for n, _ in province)}).", logger)
    return province


# --- SCOPERTA DEI MESI DISPONIBILI PER UNA PROVINCIA ---

def _categoria_id(href):
    """Estrae il valore di p_r_p_categoryIds dall'href, oppure None."""
    if not href or 'p_r_p_categoryIds' not in href:
        return None
    valori = parse_qs(urlparse(href).query).get('p_r_p_categoryIds')
    if not valori:
        return None
    valore = valori[0].strip()
    return valore or None


def costruisci_url_mese(url_provincia, categoria_id):
    """
    URL della pagina elenco filtrata su una categoria (un mese).

    Serve solo come ripiego: normalmente si usa direttamente l'href trovato nella
    pagina, che contiene già tutti i parametri del portlet Liferay.
    """
    return (f"{url_provincia}?p_p_id=1_WAR_miurmulticategoriesnavigator100SNAPSHOT"
            f"&p_p_lifecycle=1&p_p_state=normal&p_p_mode=view"
            f"&p_r_p_categoryIds={categoria_id}")


def estrai_mesi(html, url_provincia):
    """
    Ricava i mesi disponibili dall'HTML della pagina elenco di una provincia.

    Sul MIM la navigazione per data è un albero di categorie Liferay: i link con
    p_r_p_categoryIds hanno come testo o un anno ('2026') o un mese ('Agosto'), e
    l'anno precede sempre i mesi che gli appartengono. Qui si scorre la pagina
    nell'ordine del documento tenendo memoria dell'ultimo anno incontrato.

    Restituisce una lista di tuple (anno, nome_mese, categoria_id, url_completo)
    ordinata dal più recente al più vecchio.
    """
    if not html:
        return []

    soup = BeautifulSoup(html, 'html.parser')
    mesi = []
    id_visti = set()
    anno_corrente = None

    for a in soup.find_all('a', href=True):
        categoria = _categoria_id(a['href'])
        if not categoria:
            continue

        testo = a.get_text(strip=True)
        if _ANNO.match(testo):
            anno_corrente = int(testo)
            continue

        numero_mese = MESI.get(testo.lower())
        if numero_mese is None:
            continue
        # Un mese senza anno che lo precede non è collocabile nel tempo: lo saltiamo.
        if anno_corrente is None or categoria in id_visti:
            continue

        id_visti.add(categoria)
        url = urljoin(url_provincia, a['href'])
        mesi.append((anno_corrente, numero_mese, testo.capitalize(), categoria, url))

    # Dal più recente al più vecchio: prima l'anno, poi il numero del mese.
    mesi.sort(key=lambda m: (m[0], m[1]), reverse=True)
    return [(anno, nome, categoria, url) for anno, _, nome, categoria, url in mesi]


async def scopri_mesi(session, url_provincia, logger=None, ssl_param=_SSL_NON_SPECIFICATO):
    """
    Scarica la pagina elenco di una provincia e ne ricava i mesi disponibili,
    dal più recente al più vecchio.

    Restituisce una lista di (anno, nome_mese, categoria_id, url_completo), vuota
    se la pagina non è leggibile o non ha la navigazione per data.
    """
    html = await get_page_html(session, url_provincia, logger=logger, ssl_param=ssl_param)
    if not html:
        return []

    mesi = estrai_mesi(html, url_provincia)
    if not mesi:
        _log(f"Nessun mese trovato in {url_provincia}: la pagina non ha la navigazione "
             f"per data (p_r_p_categoryIds) oppure la struttura è cambiata.", logger, 'warning')
    return mesi


def _create_safe_filepath(url, folder):
    if not os.path.exists(folder):
        os.makedirs(folder)
    safe_filename_base = re.sub(r'[^a-zA-Z0-9.]', '_', url.replace("https://", "").replace("http://", ""))
    safe_filename = (safe_filename_base[:150] + '.pdf')
    return os.path.join(folder, safe_filename)

async def download_direct_file(session, url, folder="downloads", logger=None,
                               ssl_param=_SSL_NON_SPECIFICATO):
    """Scarica un allegato (PDF, DOC...) in `folder` e ne restituisce il percorso.

    Il logger va passato SEMPRE dai worker: durante la scansione la barra di
    avanzamento occupa la console, e una print() qui la spezzerebbe a metà.
    """
    final_filepath = _create_safe_filepath(url, folder)
    try:
        _log(f"Tentativo di download diretto da: {url}", logger)
        # Anche gli allegati stanno sui siti scolastici: vale la stessa politica TLS.
        async with session.get(url, headers=HEADERS, timeout=60,
                               ssl=_ssl_da_usare(ssl_param)) as response:
            response.raise_for_status()
            with open(final_filepath, 'wb') as f:
                while True:
                    chunk = await response.content.read(8192)
                    if not chunk:
                        break
                    f.write(chunk)
        _log(f"File scaricato con successo in: {final_filepath}", logger)
        return final_filepath
    except (aiohttp.ClientSSLError, ssl.SSLError) as e:
        _log(f"ERRORE TLS (certificato non valido) durante il download di {url}: {e}. "
             f"{_suggerimento_tls()}", logger, 'error')
        return None
    except Exception as e:
        _log(f"Errore durante il download diretto di {url}: {e}", logger, 'error')
        return None

async def download_google_drive_file(session, url, folder="downloads", logger=None):
    """Scarica un file condiviso su Google Drive, gestendo la pagina di conferma."""
    final_filepath = _create_safe_filepath(url, folder)

    try:
        match = re.search(r'/file/d/([^/]+)', url)
        if not match:
            _log(f"URL Google Drive non valido, ID non trovato: {url}", logger, 'warning')
            return None

        file_id = match.group(1)
        download_url = f'https://drive.google.com/uc?export=download&id={file_id}'
        _log(f"Rilevato link Google Drive. URL di download impostato a: {download_url}", logger)

        async with session.get(download_url, timeout=60) as response:
            response.raise_for_status()

            content_type = response.headers.get('Content-Type', '')
            if "text/html" in content_type:
                _log("Rilevata pagina di conferma di Google Drive. Cerco il link di download finale...",
                     logger)
                html = await response.text()
                soup = BeautifulSoup(html, 'html.parser')
                confirm_link_tag = soup.find('a', {'id': 'uc-download-link'})
                if confirm_link_tag and confirm_link_tag.get('href'):
                    confirm_url = confirm_link_tag.get('href')
                    _log(f"Trovato link di conferma. Eseguo il download finale da: {confirm_url}", logger)
                    async with session.get(confirm_url, timeout=60) as final_response:
                        final_response.raise_for_status()
                        content = await final_response.read()
                else:
                    _log(f"ERRORE: impossibile trovare il link di download di conferma per {url}.",
                         logger, 'error')
                    return None
            else:
                content = await response.read()

        with open(final_filepath, 'wb') as f:
            f.write(content)

        _log(f"File Google Drive scaricato con successo in: {final_filepath}", logger)
        return final_filepath

    except Exception as e:
        _log(f"Errore durante il download da Google Drive {url}: {e}", logger, 'error')
        return None