#!/usr/bin/env python3
"""
interpelli_a041.py - cerca gli interpelli per la classe di concorso A041 (A-41,
Scienze e tecnologie informatiche) a 16 o più ore settimanali, fino al termine
delle lezioni (30/06) o ad anno completo (31/08), negli Uffici Scolastici
Provinciali di Milano, Monza e Brianza, Bergamo, Pavia, Lodi, Varese, Piacenza,
Reggio Emilia, Parma, Modena, Rimini, Ancona e Pescara, e manda un report via
email: PRIMA gli interpelli al 31/08, POI quelli al 30/06. Le supplenze
temporanee non vengono mai riportate.

Regole:
  - solo siti ufficiali (USP/USR/MIM e i portali delle scuole linkati da lì);
  - solo l'anno scolastico corrente (il nuovo a.s. comincia il 1 luglio);
  - lo stesso interpello ripubblicato dalla stessa scuola compare una volta sola;
  - per ogni interpello si dice se è ancora valido o già scaduto.

Tutto è in QUESTO file: niente moduli aggiuntivi. Lo stato locale (config.json,
segreti su file, database SQLite, cache, log, report) sta nella cartella
"dati_locali" accanto allo script (mai nella directory corrente, che sotto cron è
arbitraria). Si cambia con --home DIR o con la variabile INTERPELLI_A041_HOME.
La cartella dati_locali/ è esclusa dal .gitignore: non va MAI versionata.

INSTALLAZIONE (Python 3.10 o successivo)
  (dettagli in README.md)
  Linux:
    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt
    .venv/bin/python -m playwright install chromium            # come utente, NON con sudo
    sudo .venv/bin/python -m playwright install-deps chromium  # librerie di sistema
    .venv/bin/python interpelli_a041.py --configura
  Windows (PowerShell o cmd):
    py -3 -m venv .venv
    .venv\\Scripts\\pip install -r requirements.txt
    .venv\\Scripts\\python -m playwright install chromium
    .venv\\Scripts\\python interpelli_a041.py --configura

  Il primo avvio da terminale apre la configurazione guidata: provider LLM e chiave
  API, destinatari email, server SMTP, periodicità. Si rifà con --configura.

PIANIFICAZIONE (lo script NON si registra da solo nel pianificatore)
  Si consiglia di avviarlo OGNI ORA: la "guardia di periodicità" configurata
  (per esempio 24 ore) lo fa uscire subito, con una riga di log, finché non è
  passato l'intervallo dall'ultima esecuzione riuscita. --forza la ignora.
  Linux, con "crontab -e":
    7 * * * * /percorso/.venv/bin/python /percorso/interpelli_a041.py >/dev/null 2>&1
  Windows (Utilità di pianificazione), da un prompt:
    schtasks /Create /TN interpelli_a041 /SC HOURLY /F /TR "\\"C:\\percorso\\.venv\\Scripts\\pythonw.exe\\" \\"C:\\percorso\\interpelli_a041.py\\""
  --configura stampa queste righe già complete dei percorsi reali.

ALTRI COMANDI
  --mostra-config        configurazione attuale (segreti mascherati) e percorsi
  --verifica             controlla dipendenze, browser, chiave e modello LLM
  --test-email           manda un messaggio di prova ai destinatari
  --dry-run              cerca ma non manda email (salva il report in dati_locali/report)
  --solo-report          nessuna ricerca: rimanda il report con i dati già raccolti
  --provincia MI         limita la ricerca (ripetibile, sigla o nome)
  --analizza-url URL     analizza un solo avviso/documento e stampa il risultato
  --analizza-file FILE   come sopra, per un file locale (PDF, immagine, HTML)
  --rianalizza           ignora la cache delle fonti già viste
  --no-visione           non usa la lettura di immagini/PDF scansionati
  --autotest             controlli interni offline (non usa rete, LLM o email)

CODICI DI USCITA
  0 tutto bene (o esecuzione saltata dalla guardia di periodicità)
  1 errore imprevisto
  2 errore negli argomenti della riga di comando
  3 configurazione, segreti o dipendenze mancanti
  4 email non inviata
  5 nessuna fonte leggibile, oppure LLM inutilizzabile
  6 un'altra esecuzione è già in corso (lock)
"""

# =============================================================================
# SEZIONE 0 - IMPORT
# =============================================================================
# Solo libreria standard qui. Le librerie di terze parti (aiohttp, bs4,
# playwright, pypdf, pypdfium2, keyring) si importano in modo PIGRO con
# importa(): --help, --configura e --autotest funzionano anche senza.

import argparse
import asyncio
import base64
import contextlib
import datetime as dt
import getpass
import hashlib
import html
import importlib
import io
import json
import logging
import logging.handlers
import os
import random
import re
import shlex
import smtplib
import socket
import sqlite3
import ssl
import struct
import sys
import tempfile
import threading
import time
import unicodedata
import warnings
import zipfile
import zlib
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover - Python < 3.9 non è supportato
    ZoneInfo = None
    ZoneInfoNotFoundError = Exception


# =============================================================================
# SEZIONE 1 - COSTANTI
# =============================================================================

APP = "interpelli_a041"
VERSIONE = "1.0"
VERSIONE_SCHEMA_CONFIG = 1

ORE_MIN = 16                      # soglia minima di ore settimanali
FUSO = "Europe/Rome"

# Cartella dello script: base di TUTTI i percorsi predefiniti (mai os.getcwd()).
DIR_SCRIPT = Path(__file__).resolve().parent
NOME_CARTELLA_DATI = "dati_locali"
ENV_HOME = "INTERPELLI_A041_HOME"

# Segreti: SOLO variabili d'ambiente specifiche di questa app. OPENROUTER_API_KEY
# non viene letta di proposito: può essere globale e appartenere ad altri strumenti.
ENV_API_KEY = "INTERPELLI_A041_API_KEY"
ENV_SMTP_PASSWORD = "INTERPELLI_A041_SMTP_PASSWORD"
SEGRETI = {
    "api_key": {"env": ENV_API_KEY, "descrizione": "chiave API del provider LLM"},
    "smtp_password": {"env": ENV_SMTP_PASSWORD, "descrizione": "password SMTP"},
}
KEYRING_SERVICE = APP

# Provider LLM (API compatibili OpenAI, POST {base_url}/chat/completions).
PROVIDERS = {
    "openrouter": {
        "nome": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "modello": "deepseek/deepseek-v4.1-flash",
        "url_chiavi": "https://openrouter.ai/keys",
        "prefissi": ("sk-or-",),
        # OpenRouter accetta {"reasoning": {"effort": "low"}}.
        "reasoning_effort": "low",
        # Visione verificata: input_modalities text+image.
        "visione_verificata": True,
    },
    "zen": {
        "nome": "opencode zen",
        "base_url": "https://opencode.ai/zen/v1",
        "modello": "deepseek-v4.1-flash",
        "url_chiavi": "https://opencode.ai/zen",
        "prefissi": (),
        "reasoning_effort": None,
        # Da rilevare con --verifica: se non funziona la visione si disattiva.
        "visione_verificata": False,
        # Note: la risposta può contenere reasoning_content (si usa solo content);
        # il 429 non porta Retry-After.
    },
}
PROVIDER_PREDEFINITO = "openrouter"

# Codici di uscita.
EXIT_OK = 0
EXIT_IMPREVISTO = 1
EXIT_CLI = 2
EXIT_CONFIG = 3
EXIT_EMAIL = 4
EXIT_FONTI = 5
EXIT_LOCK = 6

# Budget e limiti di una singola esecuzione.
MAX_CHIAMATE_LLM = 150            # chiamate al modello per esecuzione
MAX_PAGINE_VISIONE = 40           # pagine (PDF scansionati o screenshot) mandate come immagini
MAX_PAGINE_PDF_TESTO = 30         # pagine di testo lette da un singolo PDF
MAX_BYTE_DOCUMENTO = 25 * 1024 * 1024
TIMEOUT_GLOBALE_S = 45 * 60       # oltre questo tempo la ricerca si ferma e si fa il report
TIMEOUT_PAGINA_S = 45             # singola pagina nel browser
TIMEOUT_HTTP_S = 30               # singola richiesta HTTP
MAX_RICHIESTE_PER_HOST = 2        # cortesia: richieste contemporanee verso lo stesso host
PAUSA_MIN_S = 0.6                 # pausa fra due richieste verso lo stesso host
PAUSA_MAX_S = 1.5
DURATA_LOCK_S = 3 * 3600          # un lock più vecchio di così è considerato orfano
ATTESA_DOPO_ERRORE_S = 30 * 60    # dopo un'esecuzione fallita si riprova non prima di così
ATTESA_RECUPERO_S = 2 * 3600      # dopo un'esecuzione parziale per guasto passeggero: un recupero
PERIODICITA_MIN_ORE = 1
PERIODICITA_PREDEFINITA_ORE = 24

# Durate riconosciute di un interpello.
DURATA_31_08 = "31/08"
DURATA_30_06 = "30/06"
DURATA_TEMPORANEA = "temporanea"
DURATA_SCONOSCIUTA = "sconosciuta"
DURATE = (DURATA_31_08, DURATA_30_06, DURATA_TEMPORANEA, DURATA_SCONOSCIUTA)

# Classe di concorso cercata. classi_concorso.json (accanto allo script) si LEGGE
# soltanto: non va mai modificato né spostato. Se manca si usa questo ripiego.
FILE_CLASSI_CONCORSO = DIR_SCRIPT / "classi_concorso.json"
CLASSE_A041 = {
    "codice": "A-41",
    "descrizione": "Scienze e tecnologie informatiche",
    "alias": ["informatica", "scienze e tecnologie informatiche", "a41", "a-41"],
}
# Classi facili da confondere con A041: servono ai prompt e ai filtri.
CLASSI_CONFONDIBILI = {
    "B-16": "Laboratori di scienze e tecnologie informatiche",
    "A-40": "Scienze e tecnologie elettriche ed elettroniche",
    "A-66": "Trattamento testi, dati ed applicazioni. Informatica (ad esaurimento)",
}
# Forme con cui A041 compare nei documenti (dopo normalizza_testo).
RE_A041 = re.compile(r"(?<![a-z0-9])a\s?-?\s?0?\s?4\s?1(?![0-9])")

# Siti: solo fonti ufficiali. Gli uffici di Ancona e Pescara sono su domini .it
# (non gov.it) ma sono ufficiali: l'Ufficio III di Ancona e l'ufficio accorpato
# Chieti-Pescara, linkato da https://www.mim.gov.it/web/abruzzo/uffici-e-servizi.
DOMINI_UFFICIALI = (".gov.it", ".edu.it", "istruzione-ancona.it", "istruzionechietipescara.it")
# Portali usati dalle scuole per l'albo e gli interpelli: accettati solo se il
# link parte da una fonte ufficiale.
DOMINI_PORTALI_SCUOLE = (
    "spaggiari.eu", "portaleargo.it", "argofamiglia.it", "axioscloud.it", "axiositalia.it",
    "trasparenzascuole.it", "madisoft.it", "nuvola.madisoft.it", "docs.google.com",
    "drive.google.com", "forms.gle", "sites.google.com", "scuolanext.it", "halleyweb.com",
    "gov.it", "edu.it",
)
# Mai usare: sito NON ufficiale con nome simile.
DOMINI_VIETATI = ("istruzionepescara.it",)

MIM_BASE = "https://www.mim.gov.it"
# Parametri Liferay del navigatore per categorie (filtro per mese/anno).
MIM_PORTLET = "1_WAR_miurmulticategoriesnavigator100SNAPSHOT"
MIM_PARAMETRI_CATEGORIA = ("p_p_id=" + MIM_PORTLET + "&p_p_lifecycle=1&p_p_state=normal"
                           "&p_p_mode=view&p_r_p_categoryIds={id}")
MIM_MAX_ARTICOLI_VISTA = 200      # oltre questo numero la vista non mostra gli articoli più vecchi


def _mim(slug, nome, sigla):
    return {
        "sigla": sigla, "nome": nome, "regione": "Lombardia", "adattatore": "mim_liferay",
        "parametri": {"url": f"{MIM_BASE}/web/{slug}/interpelli-ricerca-supplenti", "slug": slug},
        "dominio_non_gov": None,
        "nota": ("Portale MIM (Liferay): la vista mostra al massimo 200 articoli; "
                 "i dati sono spesso nei portali delle scuole linkati dall'articolo."),
    }


# Le 13 province. "adattatore" dice COME si legge la fonte (vedi ADATTATORI, sezione 11).
PROVINCE = [
    _mim("milano", "Milano", "MI"),
    _mim("monza-brianza", "Monza e Brianza", "MB"),
    _mim("bergamo", "Bergamo", "BG"),
    _mim("pavia", "Pavia", "PV"),
    _mim("lodi", "Lodi", "LO"),
    _mim("varese", "Varese", "VA"),
    {
        "sigla": "PC", "nome": "Piacenza", "regione": "Emilia-Romagna",
        "adattatore": "wp_pagina_tabella",
        "parametri": {
            "base": "https://pc.istruzioneer.gov.it",
            "url_pagina": "https://pc.istruzioneer.gov.it/interpelli/",
            "pagina_id": 10051,
            "ricerca_pagina": None,
            # La pagina ha 3 tabelle (una per a.s.): si usa SOLO la prima.
            "solo_prima_tabella": True,
            "colonne": ["data", "scuola", "cdc", "tipo_posto", "link"],
        },
        "dominio_non_gov": None,
        "nota": "Tabella con data, scuola e classe; ore, scadenza e durata sono sul portale linkato.",
    },
    {
        "sigla": "RE", "nome": "Reggio Emilia", "regione": "Emilia-Romagna",
        "adattatore": "wp_categoria",
        "parametri": {
            "base": "https://re.istruzioneer.gov.it",
            "categoria": 261,           # "Interpello", unica per tutti gli anni
            "dati_nel_pdf": True,
        },
        "dominio_non_gov": None,
        "nota": "Post con riassunto; i dati completi sono nel PDF allegato.",
    },
    {
        "sigla": "PR", "nome": "Parma", "regione": "Emilia-Romagna",
        "adattatore": "wp_pagina_tabella",
        "parametri": {
            "base": "https://pr.istruzioneer.gov.it",
            "url_pagina": "https://pr.istruzioneer.gov.it/interpelli-docenti/",
            "pagina_id": 18939,
            # Lo slug cambia negli anni: si cerca la pagina più recente ("modified").
            "ricerca_pagina": "interpell",
            "solo_prima_tabella": True,
            "colonne": ["data", "scuola", "cdc", "tipo_posto", "link"],
        },
        "dominio_non_gov": None,
        "nota": "Tabella con data, scuola e classe; i dettagli sono sul portale linkato.",
    },
    {
        "sigla": "MO", "nome": "Modena", "regione": "Emilia-Romagna",
        "adattatore": "wp_categoria_annuale",
        "parametri": {
            "base": "https://mo.istruzioneer.gov.it",
            "ricerca_categoria": "interpell",
            "modello_slug": r"interpelli-personale-docente-(\d{4})-(\d{2})",
            "categorie_note": {"2026/27": 2470, "2025/26": 2120},
            # Alcuni post di settembre sono etichettati solo con la categoria
            # dell'anno precedente: si interroga anche quella, con after=1 luglio.
            "anche_categoria_precedente": True,
        },
        "dominio_non_gov": None,
        "nota": "Una categoria per anno scolastico; link al portale della scuola e PDF di riepilogo.",
    },
    {
        "sigla": "RN", "nome": "Rimini", "regione": "Emilia-Romagna",
        "adattatore": "wp_categoria_annuale",
        "parametri": {
            "base": "https://rn.istruzioneer.gov.it",
            "categoria_padre": 115,     # "Personale docente"
            "categorie_note": {"2026/27": 452},
            "cerca_per_nome": True,     # slug incoerenti fra gli anni
            "dati_nel_pdf": True,       # allegati via /wp-json/wp/v2/media?parent=<id>
        },
        "dominio_non_gov": None,
        "nota": "I dati sono solo nei PDF allegati.",
    },
    {
        "sigla": "AN", "nome": "Ancona", "regione": "Marche",
        "adattatore": "wp_categoria",
        "parametri": {
            "base": "https://www.istruzione-ancona.it",
            "categoria": 434,
            "pausa_extra_s": 3.0,       # WordPress con Wordfence: frequenza bassa
        },
        "dominio_non_gov": "www.istruzione-ancona.it (Ufficio III - Ambito territoriale di Ancona)",
        "nota": "Titoli già strutturati (classe, ore, scadenza); PDF negli allegati.",
    },
    {
        "sigla": "PE", "nome": "Pescara", "regione": "Abruzzo",
        "adattatore": "wp_ricerca",
        "parametri": {
            "base": "https://www.istruzionechietipescara.it",
            "categoria": 239,           # "interpelli provinciali", etichettatura incoerente
            "escludi_categorie": [125], # "Interpelli Nazionali" (altre regioni)
            "ricerca": "interpell",
            "filtro_testo": ["pescara", "(pe)"],
            "dati_nel_pdf": True,
        },
        "dominio_non_gov": ("www.istruzionechietipescara.it (ufficio accorpato Chieti-Pescara, "
                            "linkato da mim.gov.it/web/abruzzo/uffici-e-servizi)"),
        "nota": "Ufficio accorpato con Chieti: si tengono solo gli avvisi di Pescara.",
    },
]
SIGLE_PROVINCE = [p["sigla"] for p in PROVINCE]


# =============================================================================
# ECCEZIONI
# =============================================================================

class ErroreApp(Exception):
    """Errore previsto: il messaggio è per l'utente e NON contiene segreti."""
    codice = EXIT_IMPREVISTO

    def __init__(self, messaggio, codice=None):
        super().__init__(messaggio)
        if codice is not None:
            self.codice = codice


class ErroreConfig(ErroreApp):
    codice = EXIT_CONFIG


class ErroreSegreti(ErroreApp):
    codice = EXIT_CONFIG


class ErroreDipendenza(ErroreApp):
    codice = EXIT_CONFIG


class ErroreEmail(ErroreApp):
    codice = EXIT_EMAIL


class ErroreFonti(ErroreApp):
    codice = EXIT_FONTI


class ErroreLock(ErroreApp):
    codice = EXIT_LOCK


_home_attiva = None                # impostata da _main: la home usata da questa esecuzione


def interprete_con_console():
    """sys.executable, ma python.exe al posto di pythonw.exe (che non ha console e
    non può fare domande)."""
    eseguibile = Path(os.path.abspath(sys.executable))
    if eseguibile.name.lower() == "pythonw.exe" and eseguibile.with_name("python.exe").exists():
        eseguibile = eseguibile.with_name("python.exe")
    return str(eseguibile)


def comando_configura():
    """Comando completo (con i percorsi reali, e --home se la cartella dei dati non è
    quella predefinita) per rifare la configurazione da un terminale."""
    comando = f'"{interprete_con_console()}" "{Path(__file__).resolve()}" --configura'
    if _home_attiva is not None and Path(_home_attiva).resolve() != (DIR_SCRIPT / NOME_CARTELLA_DATI).resolve():
        comando += f' --home "{_home_attiva}"'
    return comando


class InputNonDisponibile(ErroreConfig):
    """La lettura da tastiera ha incontrato la fine del flusso (EOF).

    sys.stdin.isatty() non basta: su Windows il dispositivo NUL ('python x.py < NUL',
    subprocess con stdin=DEVNULL) è un device di carattere e risponde True. L'unico
    segnale affidabile è l'EOF alla prima lettura.
    """

    def __init__(self, messaggio=None):
        super().__init__(messaggio or (
            "Input non interattivo: impossibile fare domande. Esegui "
            f"{comando_configura()} da un terminale."))


# Moduli di terze parti: nome da importare -> pacchetto da installare con pip.
DIPENDENZE = {
    "aiohttp": "aiohttp",
    "bs4": "beautifulsoup4",
    "playwright": "playwright",
    "pypdf": "pypdf",
    "pypdfium2": "pypdfium2",
    "keyring": "keyring",
}
_moduli_importati = {}


def importa(nome, obbligatorio=True):
    """Import pigro e protetto. Se il modulo manca e serve, solleva ErroreDipendenza
    (uscita 3) con il comando pip da eseguire; altrimenti restituisce None."""
    if nome in _moduli_importati:
        return _moduli_importati[nome]
    try:
        modulo = importlib.import_module(nome)
    except Exception as e:  # ImportError, ma anche errori interni del pacchetto
        if not obbligatorio:
            return None
        pacchetto = DIPENDENZE.get(nome.split(".")[0], nome.split(".")[0])
        raise ErroreDipendenza(
            f"Manca il modulo Python '{nome}' ({e.__class__.__name__}). Installalo con:\n"
            f"  \"{sys.executable}\" -m pip install {pacchetto}"
            + ("\n  e poi: \"" + sys.executable + "\" -m playwright install chromium"
               if pacchetto == "playwright" else ""))
    _moduli_importati[nome] = modulo
    return modulo


def stato_dipendenze():
    """Dizionario pacchetto -> versione (o None se non importabile). Non solleva."""
    stato = {}
    for nome, pacchetto in DIPENDENZE.items():
        mod = importa(nome, obbligatorio=False)
        if mod is None:
            stato[pacchetto] = None
            continue
        versione = getattr(mod, "__version__", None)
        if versione is None:
            try:
                from importlib.metadata import version
                versione = version(pacchetto)
            except Exception:
                versione = "?"
        stato[pacchetto] = str(versione)
    return stato


# =============================================================================
# SEZIONE 2 - UTILITÀ
# =============================================================================

# --- Date e anno scolastico ---------------------------------------------------

_fuso_cache = []


def _fuso():
    """Fuso Europe/Rome; su Windows serve il pacchetto tzdata. Senza, ora locale."""
    if not _fuso_cache:
        tz = None
        if ZoneInfo is not None:
            try:
                tz = ZoneInfo(FUSO)
            except (ZoneInfoNotFoundError, ValueError, OSError):
                tz = None
        _fuso_cache.append(tz)
    return _fuso_cache[0]


def adesso():
    """Data e ora correnti, consapevoli del fuso (Europe/Rome se disponibile)."""
    tz = _fuso()
    if tz is None:
        return dt.datetime.now().astimezone()
    return dt.datetime.now(tz)


def oggi():
    return adesso().date()


def anno_scolastico_corrente(giorno=None):
    """Anno scolastico come coppia (inizio, fine), per esempio (2026, 2027).
    Il nuovo anno scolastico comincia il 1 luglio: gli interpelli di luglio e
    agosto riguardano già l'anno che parte a settembre."""
    giorno = giorno or oggi()
    if isinstance(giorno, dt.datetime):
        giorno = giorno.date()
    if giorno.month >= 7:
        return (giorno.year, giorno.year + 1)
    return (giorno.year - 1, giorno.year)


def etichetta_anno_scolastico(anno):
    """(2026, 2027) -> '2026/27'."""
    return f"{anno[0]}/{str(anno[1])[-2:]}"


def _anno_da_etichetta(etichetta):
    """'2026/27' -> (2026, 2027); None se non è un'etichetta valida."""
    m = re.fullmatch(r"(\d{4})/(\d{2})", str(etichetta or "").strip())
    if not m:
        return None
    inizio = int(m.group(1))
    return (inizio, inizio + 1) if str(inizio + 1)[-2:] == m.group(2) else None


def inizio_periodo_anno(anno):
    """Primo giorno in cui un avviso può riguardare l'a.s. `anno` (1 luglio)."""
    return dt.date(anno[0], 7, 1)


def fine_lezioni(anno):
    return dt.date(anno[1], 6, 30)


def fine_anno_scolastico(anno):
    return dt.date(anno[1], 8, 31)


MESI = {
    "gennaio": 1, "febbraio": 2, "marzo": 3, "aprile": 4, "maggio": 5, "giugno": 6,
    "luglio": 7, "agosto": 8, "settembre": 9, "ottobre": 10, "novembre": 11, "dicembre": 12,
}
_MESI_BREVI = {m[:3]: n for m, n in MESI.items()}
_RE_DATA_NUMERICA = re.compile(
    r"(?<!\d)(\d{1,2})\s?([/.\-])\s?(\d{1,2})\s?\2\s?(\d{4}|\d{2})(?!\d)")
_RE_DATA_ISO = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
_RE_DATA_TESTUALE = re.compile(
    r"(?<![0-9a-z])(\d{1,2})\s*(?:°|º)?\s+(" + "|".join(sorted(
        list(MESI) + list(_MESI_BREVI), key=len, reverse=True)) + r")\.?\s+(\d{4}|\d{2})(?!\d)",
    re.IGNORECASE)


def _anno_pieno(testo_anno):
    anno = int(testo_anno)
    if len(testo_anno) == 2:
        anno += 2000
    return anno


def _crea_data(anno, mese, giorno):
    try:
        return dt.date(anno, mese, giorno)
    except (ValueError, TypeError):
        return None


def trova_date(testo):
    """Tutte le date riconoscibili nel testo, nell'ordine in cui compaiono.
    Formati: gg/mm/aaaa, gg.mm.aaaa, gg-mm-aa, aaaa-mm-gg, '23 settembre 2026',
    '1° set 2026'. Anni a 2 cifre -> 20aa. Le date impossibili si scartano."""
    if not testo:
        return []
    testo = ripara_spazi_pdf(str(testo))
    trovate = []
    for m in _RE_DATA_NUMERICA.finditer(testo):
        d = _crea_data(_anno_pieno(m.group(4)), int(m.group(3)), int(m.group(1)))
        if d:
            trovate.append((m.start(), d))
    for m in _RE_DATA_ISO.finditer(testo):
        d = _crea_data(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if d:
            trovate.append((m.start(), d))
    for m in _RE_DATA_TESTUALE.finditer(testo):
        nome_mese = m.group(2).lower()
        mese = MESI.get(nome_mese) or _MESI_BREVI.get(nome_mese[:3])
        d = _crea_data(_anno_pieno(m.group(3)), mese, int(m.group(1)))
        if d:
            trovate.append((m.start(), d))
    trovate.sort(key=lambda x: x[0])
    return [d for _, d in trovate]


def parse_data_it(testo):
    """Prima data riconoscibile in `testo` (vedi trova_date), oppure None.
    Accetta anche oggetti date/datetime, restituiti come date."""
    if testo is None:
        return None
    if isinstance(testo, dt.datetime):
        return testo.date()
    if isinstance(testo, dt.date):
        return testo
    date = trova_date(testo)
    return date[0] if date else None


def data_iso(d):
    return d.isoformat() if d else None


def da_iso(testo):
    if not testo:
        return None
    try:
        return dt.date.fromisoformat(str(testo)[:10])
    except ValueError:
        return None


# --- Testo --------------------------------------------------------------------

def normalizza_testo(testo):
    """Minuscole, senza accenti (NFKD), spazi compressi. Per confronti e ricerche."""
    if not testo:
        return ""
    s = unicodedata.normalize("NFKD", str(testo))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace(" ", " ").lower()
    return re.sub(r"\s+", " ", s).strip()


# Parole che pypdf spezza con spazi spuri ("INFO RMATICHE"). Si ricuciono SOLO
# queste: ricucire a caso unirebbe parole vere.
PAROLE_DA_RICUCIRE = (
    "informatiche", "informatica", "informatici", "tecnologie", "scienze", "interpello",
    "interpelli", "settimanali", "scadenza", "candidatura", "candidature", "supplenza",
    "concorso", "cattedra", "spezzone", "istituto", "superiore", "disponibilità",
    "disponibilita", "sostegno", "termine", "lezioni", "didattiche", "docente",
)
_RE_PAROLE_SPEZZATE = [
    re.compile(r"(?<![^\W\d_])" + "[ ]?".join(re.escape(c) for c in p) + r"(?![^\W\d_])",
               re.IGNORECASE)
    for p in PAROLE_DA_RICUCIRE
]
# Anno spezzato: "10/10/202 6" -> "10/10/2026" (solo anni che iniziano per 20).
_RE_ANNO_SPEZZATO = re.compile(
    r"(?<!\d)(\d{1,2}\s?[/.\-]\s?\d{1,2}\s?[/.\-]\s?)(2 ?0 ?\d ?\d)(?!\d)")
# Codice di classe spezzato: "A0 41", "A 041", "A04 1" -> "A041" (A o B, poi 0 e
# due cifre, al più uno spazio fra un carattere e l'altro).
_RE_CODICE_SPEZZATO = re.compile(r"(?<![A-Za-z0-9])([AB])( ?0 ?\d ?\d)(?![\d])")


def ripara_spazi_pdf(testo):
    """Ricuce gli spazi spuri che pypdf inserisce dentro anni, codici di classe e
    parole note, senza toccare il resto. Idempotente."""
    if not testo:
        return testo or ""
    s = str(testo)
    s = _RE_ANNO_SPEZZATO.sub(lambda m: m.group(1) + m.group(2).replace(" ", ""), s)
    s = _RE_CODICE_SPEZZATO.sub(lambda m: m.group(1) + m.group(2).replace(" ", ""), s)
    for regex in _RE_PAROLE_SPEZZATE:
        s = regex.sub(lambda m: m.group(0).replace(" ", ""), s)
    return s


_RE_CODICE_CON_O = re.compile(r"(?<![a-z0-9])([ab])o(\d{2})(?![0-9])")


def testo_per_codici(testo):
    """Testo minuscolo, senza accenti e con gli spazi dei PDF ricuciti, in cui il refuso
    con la lettera O al posto dello zero ('AO41', 'Ao42') diventa 'a041', 'a042'.
    Base comune di pre-filtro, riconoscimento e normalizzazione dei codici."""
    t = normalizza_testo(ripara_spazi_pdf(str(testo or "")))
    return _RE_CODICE_CON_O.sub(r"\g<1>0\2", t)


def hash_testo(dati):
    """SHA-256 esadecimale di testo o bytes (per la cache delle fonti)."""
    if isinstance(dati, str):
        dati = dati.encode("utf-8", "replace")
    return hashlib.sha256(dati or b"").hexdigest()


def tronca(testo, n=300):
    testo = "" if testo is None else str(testo)
    return testo if len(testo) <= n else testo[: n - 1] + "…"


# --- Siti ufficiali -----------------------------------------------------------

def classifica_url(url):
    """'ufficiale' (USP/USR/MIM/scuole .edu.it), 'portale_scuola' (Spaggiari, Argo,
    Axios, ...: validi solo se linkati da una fonte ufficiale), 'vietato' (siti non
    ufficiali con nomi simili) o 'esterno'."""
    try:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return "esterno"
    if not host:
        return "esterno"

    def corrisponde(dominio):
        dominio = dominio.lstrip(".")
        return host == dominio or host.endswith("." + dominio)

    if any(corrisponde(d) for d in DOMINI_VIETATI):
        return "vietato"
    if any(corrisponde(d) for d in DOMINI_UFFICIALI):
        return "ufficiale"
    if any(corrisponde(d) for d in DOMINI_PORTALI_SCUOLE):
        return "portale_scuola"
    return "esterno"


def carica_classi_concorso():
    """Legge (SOLO in lettura) classi_concorso.json accanto allo script.
    Restituisce la lista delle classi; se il file manca o è illeggibile, un ripiego
    interno con A-41 e le classi confondibili."""
    try:
        with open(FILE_CLASSI_CONCORSO, "r", encoding="utf-8") as f:
            dati = json.load(f)
        if isinstance(dati, list) and dati:
            return dati
    except (OSError, ValueError):
        pass
    ripiego = [dict(CLASSE_A041)]
    for codice, descrizione in CLASSI_CONFONDIBILI.items():
        ripiego.append({"codice": codice, "descrizione": descrizione,
                        "alias": [codice.lower().replace("-", ""), codice.lower()]})
    return ripiego


# --- Input da tastiera (mai appeso) -------------------------------------------

_RISPOSTE_SI = ("s", "si", "sì", "y", "yes")
_RISPOSTE_NO = ("n", "no")


def stdin_interattivo():
    """True se stdin SEMBRA un terminale. Non basta (vedi InputNonDisponibile): la
    prima lettura può comunque dare EOF, che chiedi() trasforma in eccezione."""
    try:
        return bool(sys.stdin) and sys.stdin.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def chiedi(messaggio, default=None):
    """input() che non resta mai appeso: EOF -> InputNonDisponibile.
    Invio vuoto -> default (se dato). Ctrl-C si propaga come KeyboardInterrupt."""
    suffisso = f" [{default}]" if default not in (None, "") else ""
    try:
        risposta = input(f"{messaggio}{suffisso}: ")
    except EOFError:
        print(flush=True)  # chiude la riga della domanda rimasta senza risposta
        raise InputNonDisponibile()
    risposta = risposta.strip()
    if not risposta and default is not None:
        return str(default)
    return risposta


def chiedi_si_no(messaggio, default=True):
    suffisso = "S/n" if default else "s/N"
    for _ in range(5):
        r = chiedi(f"{messaggio} [{suffisso}]").lower()
        if not r:
            return default
        if r in _RISPOSTE_SI:
            return True
        if r in _RISPOSTE_NO:
            return False
        print("Rispondi 's' oppure 'n'.")
    return default


def chiedi_segreto(messaggio, nome_env=None):
    """Lettura nascosta con getpass. getpass NON solleva quando non riesce a
    nascondere l'input: ripiega su input() CON ECO ed emette solo GetPassWarning.
    Lo intercettiamo per dirlo all'utente invece di promettere un inserimento
    nascosto che non c'è stato. EOF -> InputNonDisponibile."""
    try:
        with warnings.catch_warnings(record=True) as avvisi:
            warnings.simplefilter("always", getpass.GetPassWarning)
            valore = getpass.getpass(f"{messaggio}: ")
    except EOFError:
        raise InputNonDisponibile()
    if any(issubclass(a.category, getpass.GetPassWarning) for a in avvisi):
        print("ATTENZIONE: questo terminale non consente l'inserimento nascosto: quanto")
        print("hai digitato è comparso a schermo. Pulisci la console e la cronologia.")
        if nome_env:
            print(f"Per evitarlo puoi impostare la variabile d'ambiente {nome_env}.")
    return (valore or "").strip()


# --- Segreti: maschera e oscuramento --------------------------------------------

_PREFISSI_NOTI = ("sk-or-v1-", "sk-or-", "sk-ant-", "sk-proj-", "sk-")


def mask_key(chiave):
    """Rappresentazione sicura di una CHIAVE API: prefisso riconosciuto (o primi 4
    caratteri) + '...' + ultimi 4. Sotto i 24 caratteri diventa '****' (con 16 ne
    mostrerebbe 8, la metà). Per le password si usa mask_password."""
    if not chiave:
        return "(nessuna chiave)"
    c = str(chiave).strip()
    if len(c) < 24:
        return "****"
    prefisso = ""
    for p in _PREFISSI_NOTI:
        if c.startswith(p):
            prefisso = p
            break
    if not prefisso:
        prefisso = c[:4]
    return f"{prefisso}...{c[-4:]}"


def mask_password(password):
    """Le password non mostrano MAI caratteri: una password per le app di Gmail ha
    16 lettere e mask_key ne mostrerebbe 8 (metà)."""
    return "****" if password else "(nessuna password)"


def maschera_segreto(nome, valore):
    """Maschera adatta al tipo di segreto (nome come in SEGRETI)."""
    return mask_password(valore) if nome == "smtp_password" else mask_key(valore)


_segreti_da_oscurare = {}          # valore -> "chiave" | "password"


def registra_segreto(valore, tipo="chiave"):
    """Ogni segreto caricato va registrato qui: log e messaggi lo oscureranno.
    tipo="password": oscurato con '****', senza nessun carattere."""
    if valore and len(str(valore)) >= 4:
        if _segreti_da_oscurare.get(str(valore)) != "password":
            _segreti_da_oscurare[str(valore)] = tipo


def oscura(testo):
    """Sostituisce ogni segreto registrato con la sua forma mascherata."""
    if not testo or not _segreti_da_oscurare:
        return testo
    s = str(testo)
    for segreto in sorted(_segreti_da_oscurare, key=len, reverse=True):
        if segreto in s:
            tipo = _segreti_da_oscurare[segreto]
            s = s.replace(segreto, mask_password(segreto) if tipo == "password" else mask_key(segreto))
    return s


class FiltroSegreti(logging.Filter):
    """Oscura i segreti nel messaggio di ogni record (argomenti compresi)."""

    def filter(self, record):
        if _segreti_da_oscurare:
            try:
                messaggio = record.getMessage()
            except Exception:
                messaggio = str(record.msg)
            record.msg = oscura(messaggio)
            record.args = None
        return True


_LIVELLI_IT = {logging.DEBUG: "DEBUG", logging.INFO: "INFO", logging.WARNING: "AVVISO",
               logging.ERROR: "ERRORE", logging.CRITICAL: "CRITICO"}


class FormatterSicuro(logging.Formatter):
    """Oscura i segreti anche nei traceback, che il Formatter produce DOPO i filtri.
    Mette a disposizione %(livello)s, il nome del livello in italiano."""

    def format(self, record):
        record.livello = _LIVELLI_IT.get(record.levelno, record.levelname)
        return oscura(super().format(record))


# --- File privati e scrittura atomica ---------------------------------------------

def _restringi_permessi(percorso, modo=0o600):
    """Permessi solo per il proprietario. Su Windows os.chmod agisce solo sul bit
    di sola lettura: lì conta la cartella del profilo utente."""
    try:
        os.chmod(percorso, modo)
    except OSError:
        pass


def _apri_privato(percorso, binario=False):
    """Apre in scrittura un file con permessi 0600 GIÀ al momento della creazione:
    con "scrivo e poi chmod" ci sarebbe una finestra in cui il file, creato con la
    umask (di solito 0644), contiene il segreto ed è leggibile da tutti."""
    percorso = str(percorso)
    if os.path.exists(percorso):
        _restringi_permessi(percorso)
    flag = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    fd = os.open(percorso, flag, 0o600)
    if binario:
        return os.fdopen(fd, "wb")
    return os.fdopen(fd, "w", encoding="utf-8", newline="\n")


def scrivi_atomico(percorso, contenuto, privato=True):
    """Scrive in un file temporaneo nella stessa cartella e poi os.replace: chi legge
    vede il file vecchio o quello nuovo, mai uno a metà (anche con Ctrl-C)."""
    percorso = Path(percorso)
    temporaneo = percorso.with_name(f".{percorso.name}.{os.getpid()}.tmp")
    binario = isinstance(contenuto, (bytes, bytearray))
    try:
        if privato:
            f = _apri_privato(temporaneo, binario=binario)
        elif binario:
            f = open(temporaneo, "wb")
        else:
            f = open(temporaneo, "w", encoding="utf-8", newline="\n")
        with f:
            f.write(contenuto)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporaneo, percorso)
    finally:
        with contextlib.suppress(OSError):
            if temporaneo.exists():
                temporaneo.unlink()
    if privato:
        _restringi_permessi(percorso)


# --- Lock (una sola esecuzione alla volta) ---------------------------------------

def processo_attivo(pid):
    """True se esiste un processo con questo PID. Su Windows NON si usa os.kill(pid, 0):
    lì il segnale 0 è CTRL_C_EVENT e interromperebbe davvero il processo."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.restype = ctypes.c_void_p
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                codice = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(codice)):
                    return True
                return codice.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(ctypes.c_void_p(handle))
        except Exception:
            return True  # nel dubbio il lock resta valido fino alla scadenza
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class LockFile:
    """Lock su file con PID e ora di inizio. Un lock più vecchio di `durata_s`
    (3 ore) o di un processo che non esiste più è orfano e viene rimosso."""

    def __init__(self, percorso, durata_s=DURATA_LOCK_S):
        self.percorso = Path(percorso)
        self.durata_s = durata_s
        self.acquisito = False

    def _leggi(self):
        try:
            return json.loads(self.percorso.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def acquisisci(self):
        for _ in range(4):
            try:
                fd = os.open(str(self.percorso), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                info = self._leggi()
                if info:
                    eta = time.time() - float(info.get("inizio_ts") or 0)
                    if eta < self.durata_s and processo_attivo(int(info.get("pid") or 0)):
                        raise ErroreLock(
                            f"Un'altra esecuzione è in corso (PID {info.get('pid')}, iniziata "
                            f"{info.get('inizio', '?')}). Se non è così, cancella {self.percorso}.")
                else:
                    # Illeggibile: se è appena nato forse l'altro processo lo sta
                    # ancora scrivendo, quindi si attende un attimo prima di toglierlo.
                    try:
                        eta_file = time.time() - self.percorso.stat().st_mtime
                    except OSError:
                        eta_file = self.durata_s
                    if eta_file < 5:
                        time.sleep(1.5)
                        continue
                with contextlib.suppress(OSError):
                    self.percorso.unlink()
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"pid": os.getpid(), "inizio_ts": time.time(),
                           "inizio": adesso().isoformat(timespec="seconds"),
                           "host": socket.gethostname()}, f)
            self.acquisito = True
            return self
        raise ErroreLock(f"Impossibile acquisire il lock {self.percorso}.")

    def rilascia(self):
        if not self.acquisito:
            return
        info = self._leggi() or {}
        if int(info.get("pid") or 0) == os.getpid():
            with contextlib.suppress(OSError):
                self.percorso.unlink()
        self.acquisito = False

    def __enter__(self):
        return self.acquisisci()

    def __exit__(self, *exc):
        self.rilascia()
        return False


# =============================================================================
# SEZIONE 3 - PERCORSI E CONFIGURAZIONE
# =============================================================================

@dataclass
class Percorsi:
    """Tutti i file dello stato locale, dentro un'unica cartella "home"."""
    home: Path

    @property
    def config(self):
        return self.home / "config.json"

    @property
    def segreti(self):
        return self.home / "secrets.json"

    @property
    def database(self):
        return self.home / "interpelli.sqlite"

    @property
    def lock(self):
        return self.home / "esecuzione.lock"

    @property
    def logs(self):
        return self.home / "logs"

    @property
    def file_log(self):
        return self.logs / f"{APP}.log"

    @property
    def report(self):
        return self.home / "report"

    @property
    def cache(self):
        return self.home / "cache"

    @property
    def temporanei(self):
        return self.home / "cache" / "tmp"


def risolvi_home(argomento=None):
    """--home DIR, poi INTERPELLI_A041_HOME, poi <cartella dello script>/dati_locali.
    Mai la directory corrente: sotto cron o il pianificatore è arbitraria."""
    if argomento:
        return Path(argomento).expanduser().resolve()
    da_env = (os.environ.get(ENV_HOME) or "").strip()
    if da_env:
        return Path(da_env).expanduser().resolve()
    return DIR_SCRIPT / NOME_CARTELLA_DATI


FILE_ACL_RISTRETTA = ".acl_ristretta"      # segna che la home ha già l'ACL solo-utente (Windows)
SID_SYSTEM = "S-1-5-18"


def _sid_utente_corrente():
    """SID dell'utente corrente (Windows), letto con whoami; None se non si riesce."""
    import subprocess
    try:
        uscita = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True,
                                timeout=20, check=False).stdout.decode("ascii", "replace")
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r'"(S-1-[0-9-]+)"', uscita)
    return m.group(1) if m else None


def restringi_acl_windows(cartella):
    """Windows: toglie l'ereditarietà dalla cartella e concede il controllo solo
    all'utente corrente e a SYSTEM (i file creati dentro ereditano questa ACL).
    Serve perché la home predefinita sta accanto allo script, spesso fuori dal
    profilo utente (per esempio in D:, dove 'Authenticated Users' può modificare).
    (ok, dettaglio)."""
    import subprocess
    sid = _sid_utente_corrente()
    if not sid:
        return False, "utente corrente non determinato (whoami)"
    try:
        esito = subprocess.run(
            ["icacls", str(cartella), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F",
             "/grant:r", f"*{SID_SYSTEM}:(OI)(CI)F"],
            capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"icacls non eseguito ({e.__class__.__name__})"
    if esito.returncode != 0:
        return False, f"icacls ha restituito {esito.returncode}"
    return True, "ereditarietà tolta, accesso solo all'utente corrente e a SYSTEM"


# Nomi (inglesi e italiani) dei gruppi larghi che non devono avere accesso alla home.
_GRUPPI_LARGHI = ("authenticated users", "utenti autenticati", "builtin\\users", "builtin\\utenti",
                  "everyone", "\\tutti")


def acl_larghe_windows(cartella):
    """Righe di icacls che danno accesso alla cartella a gruppi larghi (Users,
    Authenticated Users, Everyone): [] se nessuna, None se non verificabile."""
    import subprocess
    try:
        esito = subprocess.run(["icacls", str(cartella)], capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if esito.returncode != 0:
        return None
    righe = esito.stdout.decode("mbcs" if os.name == "nt" else "utf-8", "replace").splitlines()
    return [r.strip() for r in righe if any(g in r.lower() for g in _GRUPPI_LARGHI)]


def prepara_cartelle(percorsi):
    """Crea home e sottocartelle. Linux/macOS: permessi 0700 (solo proprietario).
    Windows: ACL solo per l'utente corrente e SYSTEM, senza ereditarietà (una volta
    sola, poi segnata con un file). In ogni caso scrive <home>/.gitignore con '*':
    la home non è mai versionabile, ovunque si trovi.

    I permessi della home si toccano SOLO se la cartella è nostra: creata adesso,
    vuota, o già segnata da una restrizione precedente. Con --home puntato su una
    cartella esistente (es. il profilo utente) non si modificano ACL o permessi altrui."""
    home_nostra = (not percorsi.home.exists()
                   or not any(percorsi.home.iterdir())
                   or (percorsi.home / FILE_ACL_RISTRETTA).exists()
                   or (percorsi.home / "config.json").exists())
    for cartella in (percorsi.home, percorsi.logs, percorsi.report, percorsi.cache,
                     percorsi.temporanei):
        cartella.mkdir(parents=True, exist_ok=True)
        if os.name != "nt" and (cartella != percorsi.home or home_nostra):
            _restringi_permessi(cartella, 0o700)
    if os.name == "nt" and not home_nostra:
        logging.getLogger(APP).warning(
            "La cartella dei dati %s esisteva già con altri contenuti: permessi NON modificati. "
            "Usa una cartella dedicata per --home.", percorsi.home)
    elif os.name == "nt":
        segno = percorsi.home / FILE_ACL_RISTRETTA
        if not segno.exists():
            ok, dettaglio = restringi_acl_windows(percorsi.home)
            if ok:
                with contextlib.suppress(OSError):
                    segno.write_text(dettaglio + "\n", encoding="utf-8")
            else:
                logging.getLogger(APP).warning(
                    "Permessi della cartella dei dati %s NON ristretti: %s. Altri utenti del PC "
                    "potrebbero leggerla.", percorsi.home, dettaglio)
    ignora = percorsi.home / ".gitignore"
    if not ignora.exists():
        with contextlib.suppress(OSError):
            ignora.write_text("# Dati locali di interpelli_a041: mai versionare.\n*\n", encoding="utf-8")
    return percorsi


def config_predefinita():
    """Valori predefiniti. Nessun dato personale e nessun segreto qui."""
    return {
        "versione_schema": VERSIONE_SCHEMA_CONFIG,
        "llm": {
            "provider": PROVIDER_PREDEFINITO,
            "modello": PROVIDERS[PROVIDER_PREDEFINITO]["modello"],
            # "auto": si usa se il provider la supporta (zen: si rileva con --verifica).
            "visione": "auto",
        },
        "email": {
            "destinatari": [],
            "mittente": "",
            "smtp_host": "",
            "smtp_porta": 587,
            "smtp_sicurezza": "starttls",
            "smtp_utente": "",
        },
        "periodicita_ore": PERIODICITA_PREDEFINITA_ORE,
        "province": list(SIGLE_PROVINCE),
        "report": {
            "giorni_scaduti_recenti": 7,
            "invia_se_vuoto": True,
            "sezione_da_verificare": True,
        },
        "segreti": {"backend": backend_segreti_predefinito()},
    }


def backend_segreti_predefinito():
    """Windows: Credential Manager tramite keyring. Linux: file 0600, perché sotto
    cron il Secret Service di keyring di solito non è raggiungibile."""
    return "keyring" if os.name == "nt" else "file"


# Chiavi che non devono MAI finire in config.json (controllo difensivo).
_CHIAVI_VIETATE_IN_CONFIG = re.compile(r"(password|passwd|secret|segreto|api_key|apikey|token)",
                                       re.IGNORECASE)


def _unisci(base, sopra):
    """Unione ricorsiva di dizionari: i valori di `sopra` vincono."""
    risultato = dict(base)
    for k, v in (sopra or {}).items():
        if isinstance(v, dict) and isinstance(risultato.get(k), dict):
            risultato[k] = _unisci(risultato[k], v)
        else:
            risultato[k] = v
    return risultato


def _cerca_chiavi_vietate(dati, prefisso=""):
    trovate = []
    if isinstance(dati, dict):
        for k, v in dati.items():
            percorso = f"{prefisso}.{k}" if prefisso else str(k)
            if _CHIAVI_VIETATE_IN_CONFIG.search(str(k)) and k != "backend":
                trovate.append(percorso)
            trovate.extend(_cerca_chiavi_vietate(v, percorso))
    return trovate


def carica_config(percorsi):
    """config.json unito ai predefiniti, oppure None se il file non esiste.
    Solleva ErroreConfig se è illeggibile o scritto con uno schema più recente."""
    if not percorsi.config.exists():
        return None
    try:
        dati = json.loads(percorsi.config.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ErroreConfig(f"{percorsi.config} non è leggibile ({e.__class__.__name__}). "
                           "Correggilo o rifai la configurazione con --configura.")
    if not isinstance(dati, dict):
        raise ErroreConfig(f"{percorsi.config} non contiene un oggetto JSON: usa --configura.")
    versione = int(dati.get("versione_schema") or 0)
    if versione > VERSIONE_SCHEMA_CONFIG:
        raise ErroreConfig(f"{percorsi.config} è stato scritto da una versione più recente "
                           f"(schema {versione}): aggiorna lo script o rifai --configura.")
    cfg = _unisci(config_predefinita(), dati)
    cfg["versione_schema"] = VERSIONE_SCHEMA_CONFIG
    return cfg


def salva_config(percorsi, cfg):
    """Scrittura atomica (tmp + os.replace), permessi 0600. Rifiuta i segreti."""
    vietate = _cerca_chiavi_vietate(cfg)
    if vietate:
        raise ErroreConfig("Rifiuto di scrivere segreti in config.json: " + ", ".join(vietate))
    dati = dict(cfg)
    dati["versione_schema"] = VERSIONE_SCHEMA_CONFIG
    dati["aggiornato_il"] = adesso().isoformat(timespec="seconds")
    scrivi_atomico(percorsi.config, json.dumps(dati, indent=2, ensure_ascii=False) + "\n")


def valida_config(cfg):
    """Elenco dei problemi (vuoto se la configurazione è utilizzabile)."""
    problemi = []
    llm = cfg.get("llm") or {}
    if llm.get("provider") not in PROVIDERS:
        problemi.append(f"provider LLM non valido: {llm.get('provider')!r}")
    if not llm.get("modello"):
        problemi.append("modello LLM mancante")
    email = cfg.get("email") or {}
    if not email.get("destinatari"):
        problemi.append("nessun destinatario email")
    for indirizzo in email.get("destinatari") or []:
        if not indirizzo_valido(indirizzo):
            problemi.append(f"destinatario non valido: {indirizzo!r}")
    if not email.get("smtp_host"):
        problemi.append("server SMTP mancante")
    if email.get("smtp_sicurezza") not in ("starttls", "ssl", "nessuna"):
        problemi.append(f"sicurezza SMTP non valida: {email.get('smtp_sicurezza')!r}")
    if email.get("smtp_sicurezza") == "nessuna" and not host_locale(email.get("smtp_host")):
        problemi.append("SMTP senza cifratura ammesso solo verso localhost")
    if not indirizzo_valido(email.get("mittente") or ""):
        problemi.append("mittente email mancante o non valido")
    try:
        if float(cfg.get("periodicita_ore")) < PERIODICITA_MIN_ORE:
            problemi.append(f"periodicità sotto il minimo di {PERIODICITA_MIN_ORE} ora")
    except (TypeError, ValueError):
        problemi.append("periodicità non valida")
    province = cfg.get("province") or []
    if not province:
        problemi.append("nessuna provincia selezionata")
    for p in province:
        if p not in SIGLE_PROVINCE:
            problemi.append(f"provincia sconosciuta: {p!r}")
    if (cfg.get("segreti") or {}).get("backend") not in ("keyring", "file"):
        problemi.append("backend dei segreti non valido (keyring o file)")
    if llm.get("base_url"):
        problemi.extend(problemi_base_url(llm["base_url"]))
    return problemi


def problemi_base_url(base_url):
    """llm.base_url (non chiesto dal wizard) riceve la chiave API nell'header: ammesso
    solo https verso gli host dei provider noti, oppure http/https verso localhost (test)."""
    u = urlparse(str(base_url))
    host = (u.hostname or "").lower()
    if host_locale(host) and u.scheme in ("http", "https"):
        return []
    ammessi = {urlparse(info["base_url"]).hostname for info in PROVIDERS.values()}
    if u.scheme != "https" or host not in ammessi:
        return [f"llm.base_url non ammesso ({tronca(str(base_url), 80)}): la chiave API può andare "
                f"solo in https a {', '.join(sorted(ammessi))}"]
    return []


def indirizzo_valido(indirizzo):
    _, email = parseaddr(str(indirizzo or ""))
    return bool(re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", email or ""))


def host_locale(host):
    return str(host or "").strip().lower() in ("localhost", "127.0.0.1", "::1")


def provincia_da_testo(testo):
    """Sigla della provincia da sigla o nome ('mi', 'Milano', 'monza') o None."""
    t = normalizza_testo(testo)
    if not t:
        return None
    for p in PROVINCE:
        if t == p["sigla"].lower() or t == normalizza_testo(p["nome"]):
            return p["sigla"]
    candidati = [p["sigla"] for p in PROVINCE if normalizza_testo(p["nome"]).startswith(t)]
    return candidati[0] if len(candidati) == 1 else None


def provincia_per_sigla(sigla):
    for p in PROVINCE:
        if p["sigla"] == sigla:
            return p
    return None


# =============================================================================
# SEZIONE 4 - SEGRETI
# =============================================================================
# Ordine di risoluzione, SENZA passaggi silenziosi da un backend all'altro:
#   1) variabile d'ambiente dell'app (INTERPELLI_A041_API_KEY / _SMTP_PASSWORD);
#   2) backend dichiarato in config: "keyring" (Credential Manager su Windows,
#      Portachiavi su macOS, Secret Service su Linux) oppure "file"
#      (<home>/secrets.json, 0600 in cartella 0700: protetto dai permessi, NON cifrato);
#   3) niente -> ErroreSegreti (uscita 3) con le istruzioni.

ORIGINE_AMBIENTE = "variabile d'ambiente"
ORIGINE_KEYRING = "portachiavi di sistema"
ORIGINE_FILE = "file secrets.json"


class ArchivioSegreti:
    """Lettura/scrittura dei segreti sul backend dichiarato ("keyring" o "file")."""

    def __init__(self, percorsi, backend):
        if backend not in ("keyring", "file"):
            raise ErroreConfig(f"Backend dei segreti non valido: {backend!r} (keyring o file).")
        self.percorsi = percorsi
        self.backend = backend

    # --- file ---
    def _leggi_file(self):
        percorso = self.percorsi.segreti
        if not percorso.exists():
            return {}
        try:
            dati = json.loads(percorso.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise ErroreSegreti(f"{percorso} non è leggibile ({e.__class__.__name__}): "
                                "rifai --configura oppure usa le variabili d'ambiente.")
        return dati if isinstance(dati, dict) else {}

    def _scrivi_file(self, dati):
        prepara_cartelle(self.percorsi)
        scrivi_atomico(self.percorsi.segreti, json.dumps(dati, indent=2) + "\n", privato=True)

    # --- keyring ---
    def _keyring(self):
        try:
            modulo = importa("keyring")
        except ErroreDipendenza as e:
            raise ErroreSegreti(
                f"{e}\nIn alternativa rifai --configura scegliendo il backend 'file', "
                "oppure imposta le variabili d'ambiente "
                f"{ENV_API_KEY} e {ENV_SMTP_PASSWORD}.")
        return modulo

    def keyring_utilizzabile(self):
        """(True, nome_backend) oppure (False, motivo)."""
        modulo = importa("keyring", obbligatorio=False)
        if modulo is None:
            return False, "pacchetto keyring non installato"
        try:
            backend = modulo.get_keyring()
        except Exception as e:
            return False, f"nessun backend ({e.__class__.__name__})"
        nome = f"{backend.__class__.__module__}.{backend.__class__.__name__}"
        if "fail" in nome.lower() or "null" in nome.lower():
            return False, f"nessun portachiavi utilizzabile ({nome})"
        return True, nome

    # --- operazioni ---
    def leggi(self, nome):
        """Valore dal backend dichiarato, oppure None. Non guarda l'ambiente."""
        if self.backend == "file":
            valore = self._leggi_file().get(nome)
        else:
            modulo = self._keyring()
            try:
                valore = modulo.get_password(KEYRING_SERVICE, nome)
            except Exception as e:
                raise ErroreSegreti(
                    f"Portachiavi di sistema non leggibile ({e.__class__.__name__}). Sotto cron "
                    "su Linux di solito non è raggiungibile: rifai --configura scegliendo "
                    f"il backend 'file', oppure imposta {SEGRETI[nome]['env']}.")
        valore = (valore or "").strip()
        return valore or None

    def scrivi(self, nome, valore):
        if nome not in SEGRETI:
            raise ValueError(nome)
        if self.backend == "file":
            dati = self._leggi_file()
            dati[nome] = valore
            self._scrivi_file(dati)
            return
        modulo = self._keyring()
        try:
            modulo.set_password(KEYRING_SERVICE, nome, valore)
        except Exception as e:
            raise ErroreSegreti(f"Impossibile scrivere nel portachiavi ({e.__class__.__name__}).")

    def cancella(self, nome):
        if self.backend == "file":
            dati = self._leggi_file()
            if dati.pop(nome, None) is not None:
                self._scrivi_file(dati)
            return
        modulo = self._keyring()
        with contextlib.suppress(Exception):
            modulo.delete_password(KEYRING_SERVICE, nome)

    def prova_andata_ritorno(self):
        """Scrive, rilegge e cancella un valore di prova. (True, dettaglio) o (False, motivo).
        Usata dal wizard PRIMA di affidare i segreti veri al backend."""
        if self.backend == "keyring":
            ok, dettaglio = self.keyring_utilizzabile()
            if not ok:
                return False, dettaglio
        else:
            dettaglio = str(self.percorsi.segreti)
        nome_prova = "prova_andata_ritorno"
        valore = "prova-" + hashlib.sha256(os.urandom(16)).hexdigest()[:16]
        try:
            if self.backend == "file":
                dati = self._leggi_file()
                dati[nome_prova] = valore
                self._scrivi_file(dati)
                letto = self._leggi_file().get(nome_prova)
                dati.pop(nome_prova, None)
                self._scrivi_file(dati)
            else:
                modulo = self._keyring()
                modulo.set_password(KEYRING_SERVICE, nome_prova, valore)
                letto = modulo.get_password(KEYRING_SERVICE, nome_prova)
                with contextlib.suppress(Exception):
                    modulo.delete_password(KEYRING_SERVICE, nome_prova)
        except ErroreApp as e:
            return False, str(e)
        except Exception as e:
            return False, f"{e.__class__.__name__}"
        if letto != valore:
            return False, "il valore riletto non coincide con quello scritto"
        return True, dettaglio


def archivio_da_config(percorsi, cfg):
    backend = (cfg.get("segreti") or {}).get("backend") or backend_segreti_predefinito()
    return ArchivioSegreti(percorsi, backend)


def risolvi_segreto(nome, cfg, percorsi, obbligatorio=True):
    """(valore, origine) secondo l'ordine ambiente -> backend dichiarato.
    Se manca e `obbligatorio`, ErroreSegreti (uscita 3) con cosa fare.
    Il valore trovato viene registrato per l'oscuramento nei log."""
    info = SEGRETI[nome]
    tipo = "password" if nome == "smtp_password" else "chiave"
    valore = (os.environ.get(info["env"]) or "").strip()
    if valore:
        registra_segreto(valore, tipo)
        return valore, ORIGINE_AMBIENTE
    archivio = archivio_da_config(percorsi, cfg)
    valore = archivio.leggi(nome)
    if valore:
        registra_segreto(valore, tipo)
        return valore, ORIGINE_KEYRING if archivio.backend == "keyring" else ORIGINE_FILE
    if not obbligatorio:
        return None, None
    dove = ("nel portachiavi di sistema" if archivio.backend == "keyring"
            else f"in {percorsi.segreti}")
    raise ErroreSegreti(
        f"Manca la {info['descrizione']}: non è nella variabile d'ambiente {info['env']} "
        f"né {dove}. Esegui {comando_configura()} "
        f"da un terminale, oppure imposta {info['env']}.")


def descrivi_segreto(nome, cfg, percorsi):
    """Per --mostra-config: dove si trova il segreto e la sua forma mascherata."""
    try:
        valore, origine = risolvi_segreto(nome, cfg, percorsi, obbligatorio=False)
    except ErroreApp as e:
        return f"non leggibile: {e}"
    if not valore:
        return "(assente)"
    return f"{maschera_segreto(nome, valore)} ({origine})"


# =============================================================================
# SEZIONE 5 - CONFIGURAZIONE GUIDATA (--configura)
# =============================================================================

def interpreta_periodicita(testo):
    """'24', '12h', '1g', '2 giorni', '90m' -> ore (float). ValueError se non valida
    o sotto il minimo di un'ora."""
    t = normalizza_testo(testo).replace(",", ".")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(h|ore|ora|g|gg|giorni|giorno|d|m|min|minuti)?", t)
    if not m:
        raise ValueError("formato non riconosciuto (esempi: 24, 12h, 1g)")
    numero = float(m.group(1))
    unita = m.group(2) or "h"
    if unita in ("g", "gg", "giorni", "giorno", "d"):
        ore = numero * 24
    elif unita in ("m", "min", "minuti"):
        ore = numero / 60
    else:
        ore = numero
    if ore < PERIODICITA_MIN_ORE:
        raise ValueError(f"il minimo è {PERIODICITA_MIN_ORE} ora")
    return int(ore) if ore == int(ore) else round(ore, 2)


def sicurezza_da_porta(porta):
    return "ssl" if int(porta) == 465 else "starttls"


def _chiedi_valido(messaggio, default, controllo, errore="Valore non valido."):
    for _ in range(5):
        valore = chiedi(messaggio, default)
        esito = controllo(valore)
        if esito is True:
            return valore
        print(esito if isinstance(esito, str) else errore)
    raise ErroreConfig("Troppi tentativi non validi: configurazione annullata, nessun file scritto.")


def _chiedi_segreto_wizard(nome, descrizione, attuale, pulisci_spazi=False, nome_env=None):
    """Segreto con getpass. Invio vuoto = mantieni quello attuale (se c'è)."""
    for _ in range(3):
        if attuale:
            messaggio = f"{descrizione} (Invio = mantieni {maschera_segreto(nome, attuale)})"
        else:
            messaggio = descrizione
        valore = chiedi_segreto(messaggio, nome_env=nome_env)
        if pulisci_spazi:
            valore = re.sub(r"\s+", "", valore)
        if not valore and attuale:
            return attuale
        if valore:
            return valore
        print("Valore obbligatorio.")
    raise ErroreConfig(f"{descrizione}: nessun valore inserito, configurazione annullata.")


def righe_pianificazione(percorsi, cfg=None):
    """Riga di crontab e comando schtasks con i percorsi reali. NON li esegue."""
    script = str(Path(__file__).resolve())
    # NON resolve(): su Linux .venv/bin/python è un link simbolico all'interprete di
    # sistema e seguirlo farebbe perdere il venv (e le dipendenze) sotto cron.
    python = os.path.abspath(sys.executable)
    extra = ""
    if percorsi.home.resolve() != (DIR_SCRIPT / NOME_CARTELLA_DATI).resolve():
        extra = f" --home {percorsi.home}"
    cron = (f"7 * * * * {shlex.quote(python)} {shlex.quote(script)}"
            + (f" --home {shlex.quote(str(percorsi.home))}" if extra else "")
            + " >/dev/null 2>&1")
    # Su Windows pythonw.exe evita la finestra nera a ogni avvio.
    pythonw = Path(python).with_name("pythonw.exe")
    eseguibile_win = str(pythonw if pythonw.exists() else python)
    tr = f'\\"{eseguibile_win}\\" \\"{script}\\"'
    if extra:
        tr += f' --home \\"{percorsi.home}\\"'
    schtasks = f'schtasks /Create /TN {APP} /SC HOURLY /F /TR "{tr}"'
    return cron, schtasks


def comando_powershell_pianificazione(percorsi):
    """Comando PowerShell equivalente a schtasks, ma che parte anche a batteria e non
    si ferma se si stacca l'alimentatore (schtasks non ha queste opzioni)."""
    script = str(Path(__file__).resolve())
    python = os.path.abspath(sys.executable)
    pythonw = Path(python).with_name("pythonw.exe")
    eseguibile = str(pythonw if pythonw.exists() else python)
    argomenti = f'"{script}"'
    if percorsi.home.resolve() != (DIR_SCRIPT / NOME_CARTELLA_DATI).resolve():
        argomenti += f' --home "{percorsi.home}"'
    argomenti = argomenti.replace("'", "''")
    return (f"Register-ScheduledTask -TaskName {APP} -Force "
            f"-Action (New-ScheduledTaskAction -Execute '{eseguibile}' -Argument '{argomenti}') "
            "-Trigger (New-ScheduledTaskTrigger -Once -At (Get-Date) "
            "-RepetitionInterval (New-TimeSpan -Hours 1)) "
            "-Settings (New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries "
            "-DontStopIfGoingOnBatteries -StartWhenAvailable "
            "-ExecutionTimeLimit (New-TimeSpan -Hours 2))")


def stampa_pianificazione(percorsi, cfg):
    cron, schtasks = righe_pianificazione(percorsi, cfg)
    ore = cfg.get("periodicita_ore", PERIODICITA_PREDEFINITA_ORE)
    print("\nPIANIFICAZIONE (lo script non si registra da solo: copia la riga adatta)")
    print(f"Consiglio: avvio ogni ora; la guardia fa lavorare davvero lo script ogni {ore} ore.")
    print("  Linux, aggiungi con 'crontab -e':")
    print(f"    {cron}")
    print("  Windows, da un prompt dei comandi:")
    print(f"    {schtasks}")
    print("    schtasks lascia attive 'solo se alimentato a corrente alternata' e 'arresta se passa")
    print("    a batteria': su un portatile togli le spunte nell'Utilità di pianificazione, oppure")
    print("    crea l'attività da PowerShell con questo comando, che parte anche a batteria:")
    print(f"    {comando_powershell_pianificazione(percorsi)}")


def configura_interattivo(percorsi, args=None):
    """Wizard. Richiede un terminale; se l'input non è interattivo -> ErroreConfig (3).
    Tutto (segreti e config.json) viene scritto SOLO alla fine, dopo la conferma:
    Ctrl-C o un EOF a metà non lasciano file a metà."""
    if not stdin_interattivo():
        raise InputNonDisponibile(
            "La configurazione guidata richiede un terminale interattivo. Esegui "
            f"{comando_configura()} da una console.")
    try:
        return _configura(percorsi)
    except KeyboardInterrupt:
        print()
        raise ErroreConfig("Configurazione interrotta: nessun file è stato scritto.")


def _configura(percorsi):
    esistente = None
    try:
        esistente = carica_config(percorsi)
    except ErroreConfig as e:
        print(f"Attenzione: {e}\nRiparto dai valori predefiniti.")
    cfg = _unisci(config_predefinita(), esistente or {})
    print(f"\n=== Configurazione di {APP} ===")
    print(f"Cartella dei dati locali: {percorsi.home}")
    print("Premi Invio per mantenere il valore fra parentesi quadre.\n")

    # --- backend dei segreti (serve per leggere i valori attuali) ---
    backend_attuale = (cfg.get("segreti") or {}).get("backend") or backend_segreti_predefinito()
    print("Dove conservare chiave API e password SMTP?")
    print("  keyring = portachiavi di sistema (Windows: Credential Manager, cifrato per il tuo utente)")
    print("  file    = file secrets.json nella cartella dei dati, protetto dai permessi della")
    print("            cartella (Linux: 0700/0600; Windows: ACL solo per il tuo utente), NON")
    print("            cifrato. Consigliato su Linux con cron; su Windows meglio keyring.")
    backend = _chiedi_valido("Backend dei segreti (keyring/file)", backend_attuale,
                             lambda v: v in ("keyring", "file") or "Scrivi 'keyring' o 'file'.")
    archivio = ArchivioSegreti(percorsi, backend)
    ok, dettaglio = archivio.prova_andata_ritorno()
    if not ok:
        raise ErroreConfig(
            f"Il backend '{backend}' non funziona qui: {dettaglio}. Rifai --configura "
            "scegliendo l'altro backend, oppure usa le variabili d'ambiente "
            f"{ENV_API_KEY} e {ENV_SMTP_PASSWORD}.")
    print(f"Prova di scrittura e rilettura riuscita ({dettaglio}).")
    if backend == "file" and os.name == "nt":
        larghe = acl_larghe_windows(percorsi.home) if percorsi.home.exists() else None
        if larghe:
            print(f"ATTENZIONE: la cartella {percorsi.home} è accessibile ad altri utenti del PC: "
                  "il file dei segreti NON sarebbe protetto. Usa keyring.")
        else:
            print("Nota: su Windows il file è protetto solo dall'ACL della cartella dei dati "
                  "(solo il tuo utente e SYSTEM), non da cifratura. Il portachiavi (keyring) è più sicuro.")

    def attuale(nome):
        with contextlib.suppress(ErroreApp):
            return archivio.leggi(nome)
        return None

    # --- LLM ---
    print("\n--- Modello linguistico (obbligatorio) ---")
    for nome, info in PROVIDERS.items():
        print(f"  {nome:<10} {info['nome']} - modello predefinito {info['modello']}; "
              f"chiave su {info['url_chiavi']}")
    llm = dict(cfg["llm"])
    provider_prima = llm.get("provider")
    provider = _chiedi_valido("Provider (openrouter/zen)", provider_prima or PROVIDER_PREDEFINITO,
                              lambda v: v in PROVIDERS or "Scrivi 'openrouter' o 'zen'.")
    chiave_attuale = attuale("api_key") if provider == provider_prima else None
    if os.environ.get(ENV_API_KEY):
        print(f"Nota: {ENV_API_KEY} è impostata e ha la precedenza su quanto salvi qui.")
    chiave = _chiedi_segreto_wizard("api_key", f"Chiave API di {PROVIDERS[provider]['nome']}",
                                    chiave_attuale, pulisci_spazi=True, nome_env=ENV_API_KEY)
    prefissi = PROVIDERS[provider]["prefissi"]
    if prefissi and not chiave.startswith(prefissi):
        print(f"Attenzione: le chiavi di {PROVIDERS[provider]['nome']} di solito iniziano per "
              f"'{prefissi[0]}'. Controlla il provider scelto (la salvo comunque).")
    modello_default = (llm.get("modello") if provider == provider_prima and llm.get("modello")
                       else PROVIDERS[provider]["modello"])
    modello = _chiedi_valido("Modello", modello_default, lambda v: bool(v.strip()))
    llm.update({"provider": provider, "modello": modello.strip()})

    # --- email ---
    print("\n--- Email del report ---")
    email = dict(cfg["email"])

    def controlla_destinatari(testo):
        elenco = [x.strip() for x in re.split(r"[,;\s]+", testo) if x.strip()]
        if not elenco:
            return "Serve almeno un destinatario."
        errati = [x for x in elenco if not indirizzo_valido(x)]
        return True if not errati else "Indirizzi non validi: " + ", ".join(errati)

    testo_dest = _chiedi_valido("Destinatari (separati da virgola)",
                                ", ".join(email.get("destinatari") or []) or None,
                                controlla_destinatari)
    email["destinatari"] = [x.strip() for x in re.split(r"[,;\s]+", testo_dest) if x.strip()]

    print("\n--- Server SMTP per l'invio ---")
    print("Esempio Gmail: smtp.gmail.com, porta 587, con una 'password per le app'.")
    host = _chiedi_valido("Server SMTP", email.get("smtp_host") or None,
                          lambda v: bool(re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", v))
                          or "Nome host non valido.")
    porta_txt = _chiedi_valido("Porta", str(email.get("smtp_porta") or 587),
                               lambda v: (v.isdigit() and 0 < int(v) < 65536) or "Porta non valida.")
    porta = int(porta_txt)
    sicurezza_default = (email.get("smtp_sicurezza")
                         if host == email.get("smtp_host") and porta == email.get("smtp_porta")
                         else sicurezza_da_porta(porta))
    ammesse = ("starttls", "ssl", "nessuna") if host_locale(host) else ("starttls", "ssl")
    sicurezza = _chiedi_valido(f"Sicurezza ({'/'.join(ammesse)})", sicurezza_default,
                               lambda v: v in ammesse or "Valore non ammesso.")
    utente = _chiedi_valido("Utente SMTP (di solito l'indirizzo email)",
                            email.get("smtp_utente") or email["destinatari"][0],
                            lambda v: bool(v.strip()))
    stesso_account = host == email.get("smtp_host") and utente == email.get("smtp_utente")
    if os.environ.get(ENV_SMTP_PASSWORD):
        print(f"Nota: {ENV_SMTP_PASSWORD} è impostata e ha la precedenza su quanto salvi qui.")
    if "gmail" in host.lower():
        print("Gmail: serve una 'password per le app' (16 lettere); gli spazi vengono tolti.")
    password = _chiedi_segreto_wizard(
        "smtp_password", "Password SMTP", attuale("smtp_password") if stesso_account else None,
        pulisci_spazi="gmail" in host.lower() or "google" in host.lower(),
        nome_env=ENV_SMTP_PASSWORD)
    mittente = _chiedi_valido("Mittente", email.get("mittente") or utente,
                              lambda v: indirizzo_valido(v) or "Indirizzo non valido.")
    email.update({"smtp_host": host, "smtp_porta": porta, "smtp_sicurezza": sicurezza,
                  "smtp_utente": utente.strip(), "mittente": mittente.strip()})

    # --- periodicità ---
    print("\n--- Periodicità ---")
    print("Lo script va avviato spesso (per esempio ogni ora) dal pianificatore: lavora davvero")
    print("solo se dall'ultima esecuzione riuscita è passato questo intervallo.")

    def controlla_periodicita(v):
        try:
            interpreta_periodicita(v)
            return True
        except ValueError as e:
            return f"Periodicità non valida: {e}."

    periodicita = interpreta_periodicita(_chiedi_valido(
        "Ogni quanto (es. 24, 12h, 1g)", str(cfg.get("periodicita_ore") or 24),
        controlla_periodicita))

    # --- province ---
    print("\n--- Province ---")
    print("  " + ", ".join(f"{p['sigla']}={p['nome']}" for p in PROVINCE))

    def leggi_province(testo):
        if normalizza_testo(testo) in ("tutte", "tutto", "*"):
            return list(SIGLE_PROVINCE)
        scelte = []
        for pezzo in re.split(r"[,;]+", testo):
            if not pezzo.strip():
                continue
            sigla = provincia_da_testo(pezzo)
            if not sigla:
                raise ValueError(pezzo.strip())
            if sigla not in scelte:
                scelte.append(sigla)
        return scelte

    def controlla_province(v):
        try:
            return bool(leggi_province(v)) or "Serve almeno una provincia."
        except ValueError as e:
            return f"Provincia sconosciuta: {e}"

    attuali = cfg.get("province") or SIGLE_PROVINCE
    default_prov = "tutte" if set(attuali) == set(SIGLE_PROVINCE) else ", ".join(attuali)
    province = leggi_province(_chiedi_valido("Province (sigle o 'tutte')", default_prov,
                                             controlla_province))

    # --- report ---
    print("\n--- Report ---")
    rep = dict(cfg["report"])
    giorni = _chiedi_valido("Per quanti giorni mostrare gli interpelli appena scaduti",
                            str(rep.get("giorni_scaduti_recenti", 7)),
                            lambda v: (v.isdigit() and int(v) <= 60) or "Numero da 0 a 60.")
    rep["giorni_scaduti_recenti"] = int(giorni)
    rep["invia_se_vuoto"] = chiedi_si_no("Mandare il report anche quando non c'è nulla di nuovo?",
                                         bool(rep.get("invia_se_vuoto", True)))
    rep["sezione_da_verificare"] = chiedi_si_no(
        "Includere la sezione 'da verificare' (dati incompleti o incerti)?",
        bool(rep.get("sezione_da_verificare", True)))

    # --- riepilogo e scrittura ---
    nuova = dict(cfg)
    nuova.update({"llm": llm, "email": email, "periodicita_ore": periodicita,
                  "province": province, "report": rep, "segreti": {"backend": backend}})
    nuova.setdefault("creato_il", adesso().isoformat(timespec="seconds"))
    problemi = valida_config(nuova)
    print("\n--- Riepilogo ---")
    print(f"  LLM: {provider} / {llm['modello']} - chiave {mask_key(chiave)}")
    print(f"  Destinatari: {', '.join(email['destinatari'])}")
    print(f"  SMTP: {host}:{porta} ({sicurezza}), utente {utente}, password {mask_password(password)}")
    print(f"  Mittente: {mittente}")
    print(f"  Periodicità: {periodicita} ore")
    print(f"  Province: {', '.join(province)}")
    print(f"  Segreti: backend {backend}")
    if problemi:
        print("Problemi: " + "; ".join(problemi))
        raise ErroreConfig("Configurazione non valida: nessun file scritto. Rifai --configura.")
    if not chiedi_si_no("Salvo?", True):
        raise ErroreConfig("Configurazione annullata: nessun file scritto.")

    registra_segreto(chiave)
    registra_segreto(password, "password")
    prepara_cartelle(percorsi)
    archivio.scrivi("api_key", chiave)
    archivio.scrivi("smtp_password", password)
    salva_config(percorsi, nuova)
    print(f"\nConfigurazione salvata in {percorsi.config}")
    if backend == "file":
        print(f"Segreti salvati in {percorsi.segreti} (protetti dai permessi, NON cifrati).")
    else:
        print(f"Segreti salvati nel portachiavi di sistema (servizio '{KEYRING_SERVICE}').")
    print(f"Database: {percorsi.database}")
    print(f"Log:      {percorsi.file_log}")
    print(f"Report:   {percorsi.report}")
    stampa_pianificazione(percorsi, nuova)
    print("\nProssimi passi consigliati: --verifica, poi --test-email.")
    return nuova


# =============================================================================
# SEZIONE 6 - DATABASE SQLITE
# =============================================================================
# <home>/interpelli.sqlite, versione dello schema in PRAGMA user_version.
# Tabelle:
#   esecuzioni        una riga per ogni avvio che lavora davvero (non per quelli
#                     fermati dalla guardia di periodicità, che scrivono solo nel log)
#   fonti_viste       cache delle pagine/documenti già analizzati
#   interpelli        un interpello deduplicato per chiave_dedup
#   interpelli_fonti  ogni pubblicazione (o ripubblicazione) di un interpello

VERSIONE_SCHEMA_DB = 1

ESITI_ESECUZIONE = ("in_corso", "ok", "parziale", "errore", "errore_email", "interrotta")
ESITI_FONTE = ("irrilevante", "estratto", "errore", "illeggibile", "bloccato")
METODI_ESTRAZIONE = ("testo", "visione_pdf", "visione_pagina", "tabella")   # visione_pdf: anche immagini

_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS esecuzioni (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inizio TEXT NOT NULL,
    fine TEXT,
    esito TEXT NOT NULL DEFAULT 'in_corso',
    forzata INTEGER NOT NULL DEFAULT 0,
    dry_run INTEGER NOT NULL DEFAULT 0,
    prova INTEGER NOT NULL DEFAULT 0,
    pid INTEGER,
    province TEXT,
    conteggi TEXT,
    chiamate_llm INTEGER DEFAULT 0,
    token_ingresso INTEGER DEFAULT 0,
    token_uscita INTEGER DEFAULT 0,
    costo REAL DEFAULT 0,
    email_inviata INTEGER NOT NULL DEFAULT 0,
    percorso_report TEXT,
    problemi TEXT
);
CREATE INDEX IF NOT EXISTS idx_esecuzioni_fine ON esecuzioni(fine);

CREATE TABLE IF NOT EXISTS fonti_viste (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL UNIQUE,
    tipo TEXT,
    hash TEXT,
    provincia TEXT,
    esito TEXT,
    dettaglio TEXT,
    url_padre TEXT,
    data_pubblicazione TEXT,
    tentativi INTEGER NOT NULL DEFAULT 0,
    prima_vista TEXT,
    ultima_vista TEXT,
    ultimo_tentativo TEXT,
    esecuzione_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_fonti_provincia ON fonti_viste(provincia);

CREATE TABLE IF NOT EXISTS interpelli (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chiave_dedup TEXT NOT NULL UNIQUE,
    anno_scolastico TEXT,
    regione TEXT,
    provincia TEXT,
    codice_meccanografico TEXT,
    nome_scuola TEXT,
    nome_scuola_norm TEXT,
    comune TEXT,
    classe_concorso TEXT,
    cdc_testo TEXT,
    cdc_dedotta INTEGER DEFAULT 0,
    ore_settimanali REAL,
    ore_dedotte INTEGER DEFAULT 0,
    tipo_posto TEXT,
    posti INTEGER,
    durata TEXT,
    durata_testo TEXT,
    data_inizio TEXT,
    data_fine TEXT,
    scadenza_candidatura TEXT,
    scadenza_testo TEXT,
    scadenza_relativa INTEGER DEFAULT 0,
    data_pubblicazione TEXT,
    modalita_candidatura TEXT,
    contatto_candidatura TEXT,
    link_candidatura TEXT,
    url_avviso TEXT,
    url_documento TEXT,
    metodo_estrazione TEXT,
    motivo_esclusione TEXT,
    prima_vista TEXT,
    ultima_vista TEXT,
    n_pubblicazioni INTEGER NOT NULL DEFAULT 1,
    notificato_il TEXT,
    ripubblicato_dopo_notifica INTEGER NOT NULL DEFAULT 0,
    json_grezzo TEXT
);
CREATE INDEX IF NOT EXISTS idx_interpelli_anno ON interpelli(anno_scolastico, provincia);

CREATE TABLE IF NOT EXISTS interpelli_fonti (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    interpello_id INTEGER NOT NULL REFERENCES interpelli(id) ON DELETE CASCADE,
    url_avviso TEXT NOT NULL DEFAULT '',
    url_documento TEXT NOT NULL DEFAULT '',
    data_pubblicazione TEXT,
    scadenza_candidatura TEXT,
    vista_il TEXT,
    esecuzione_id INTEGER,
    UNIQUE (interpello_id, url_avviso, url_documento)
);
"""

# Migrazioni: indice = versione di partenza. Per aggiungere uno schema v2:
# scrivere la funzione/SQL e appenderla qui, poi alzare VERSIONE_SCHEMA_DB.
_MIGRAZIONI = [_SCHEMA_V1]


def apri_database(percorsi):
    """Connessione con migrazioni applicate. row_factory = sqlite3.Row."""
    prepara_cartelle(percorsi)
    nuovo = not percorsi.database.exists()
    try:
        conn = sqlite3.connect(str(percorsi.database), timeout=30)
    except sqlite3.Error as e:
        raise ErroreConfig(f"Database {percorsi.database} non apribile: {e}")
    if nuovo:
        _restringi_permessi(percorsi.database)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    migra_database(conn)
    return conn


def migra_database(conn):
    versione = conn.execute("PRAGMA user_version").fetchone()[0]
    if versione > VERSIONE_SCHEMA_DB:
        raise ErroreConfig(f"Il database ha lo schema {versione}, più recente di questo script "
                           f"({VERSIONE_SCHEMA_DB}): aggiorna lo script.")
    while versione < VERSIONE_SCHEMA_DB:
        passo = _MIGRAZIONI[versione]
        with conn:
            if callable(passo):
                passo(conn)
            else:
                conn.executescript(passo)
            versione += 1
            conn.execute(f"PRAGMA user_version = {versione}")
    return versione


def _ora_iso(ora=None):
    return (ora or adesso()).isoformat(timespec="seconds")


def _da_iso_dt(testo):
    if not testo:
        return None
    try:
        valore = dt.datetime.fromisoformat(str(testo))
    except ValueError:
        return None
    if valore.tzinfo is None:
        valore = valore.replace(tzinfo=_fuso() or adesso().tzinfo)
    return valore


# --- esecuzioni -----------------------------------------------------------------

def inizia_esecuzione(conn, forzata=False, dry_run=False, prova=False, province=None, ora=None):
    with conn:
        cur = conn.execute(
            "INSERT INTO esecuzioni (inizio, esito, forzata, dry_run, prova, pid, province) "
            "VALUES (?, 'in_corso', ?, ?, ?, ?, ?)",
            (_ora_iso(ora), int(bool(forzata)), int(bool(dry_run)), int(bool(prova)),
             os.getpid(), ",".join(province or [])))
    return cur.lastrowid


def chiudi_esecuzione(conn, esecuzione_id, esito, conteggi=None, chiamate_llm=0,
                      token_ingresso=0, token_uscita=0, costo=0.0, email_inviata=False,
                      percorso_report=None, problemi=None, ora=None):
    if esito not in ESITI_ESECUZIONE:
        raise ValueError(esito)
    with conn:
        conn.execute(
            "UPDATE esecuzioni SET fine=?, esito=?, conteggi=?, chiamate_llm=?, token_ingresso=?, "
            "token_uscita=?, costo=?, email_inviata=?, percorso_report=?, problemi=? WHERE id=?",
            (_ora_iso(ora), esito, json.dumps(conteggi or {}, ensure_ascii=False),
             int(chiamate_llm or 0), int(token_ingresso or 0), int(token_uscita or 0),
             float(costo or 0), int(bool(email_inviata)),
             str(percorso_report) if percorso_report else None,
             oscura(json.dumps(problemi or [], ensure_ascii=False)), esecuzione_id))


def chiudi_esecuzioni_appese(conn, ora=None, max_s=DURATA_LOCK_S):
    """Le righe 'in_corso' più vecchie di 3 ore (processo ucciso, PC spento)
    diventano 'interrotta'. Restituisce quante ne ha chiuse."""
    ora = ora or adesso()
    chiuse = 0
    for riga in conn.execute("SELECT id, inizio FROM esecuzioni WHERE esito='in_corso'").fetchall():
        inizio = _da_iso_dt(riga["inizio"])
        if inizio is None or (ora - inizio).total_seconds() > max_s:
            with conn:
                conn.execute("UPDATE esecuzioni SET esito='interrotta', fine=? WHERE id=?",
                             (_ora_iso(ora), riga["id"]))
            chiuse += 1
    return chiuse


def controlla_guardia(conn, periodicita_ore, ora=None):
    """Guardia di periodicità. (esegui, motivo).
    - Si conta solo l'ultima esecuzione RIUSCITA (ok o parziale), non dry-run né prova.
    - Dopo un'esecuzione fallita più recente si aspetta almeno 30 minuti.
    - Un orologio tornato indietro (fine nel futuro) non blocca per sempre."""
    ora = ora or adesso()
    intervallo = dt.timedelta(hours=float(periodicita_ore))
    riga = conn.execute(
        "SELECT fine, esito, conteggi FROM esecuzioni WHERE esito IN ('ok','parziale') AND dry_run=0 "
        "AND prova=0 AND fine IS NOT NULL ORDER BY fine DESC LIMIT 1").fetchone()
    ultima_ok = _da_iso_dt(riga["fine"]) if riga else None
    if ultima_ok is not None:
        trascorso = ora - ultima_ok
        conteggi = {}
        with contextlib.suppress(ValueError, TypeError):
            conteggi = json.loads(riga["conteggi"] or "{}") or {}
        recupero = (riga["esito"] == "parziale" and conteggi.get("da_recuperare")
                    and not conteggi.get("recupero"))
        attesa_recupero = dt.timedelta(seconds=ATTESA_RECUPERO_S)
        if recupero and attesa_recupero < intervallo and trascorso >= attesa_recupero:
            # Parziale per un guasto passeggero (tempo, budget, LLM, elenco di una provincia):
            # UN solo recupero anticipato, poi di nuovo la periodicità normale.
            return True, (f"recupero: l'esecuzione del {ultima_ok:%d/%m/%Y %H:%M} è rimasta "
                          "parziale per un guasto passeggero")
        if dt.timedelta(0) <= trascorso < intervallo:
            prossima = ultima_ok + intervallo
            return False, (f"ultima esecuzione riuscita {ultima_ok:%d/%m/%Y %H:%M}; periodicità "
                           f"{periodicita_ore} ore: prossima non prima di {prossima:%d/%m/%Y %H:%M}")
    riga = conn.execute(
        "SELECT fine, esito FROM esecuzioni WHERE esito IN ('errore','errore_email','interrotta') "
        "AND dry_run=0 AND prova=0 AND fine IS NOT NULL ORDER BY fine DESC LIMIT 1").fetchone()
    ultimo_errore = _da_iso_dt(riga["fine"]) if riga else None
    if ultimo_errore is not None and (ultima_ok is None or ultimo_errore > ultima_ok):
        trascorso = ora - ultimo_errore
        if dt.timedelta(0) <= trascorso < dt.timedelta(seconds=ATTESA_DOPO_ERRORE_S):
            return False, (f"ultima esecuzione fallita ({riga['esito']}) alle "
                           f"{ultimo_errore:%H:%M}: nuovo tentativo dopo "
                           f"{ATTESA_DOPO_ERRORE_S // 60} minuti")
    if ultima_ok is None:
        return True, "nessuna esecuzione riuscita finora"
    return True, f"ultima esecuzione riuscita {ultima_ok:%d/%m/%Y %H:%M}"


def ultime_esecuzioni(conn, quante=5):
    return conn.execute("SELECT * FROM esecuzioni ORDER BY id DESC LIMIT ?", (quante,)).fetchall()


# --- cache delle fonti ------------------------------------------------------------

def fonte_vista(conn, url):
    """Riga di fonti_viste per questo URL, oppure None."""
    return conn.execute("SELECT * FROM fonti_viste WHERE url=?", (url,)).fetchone()


RIPROVA_FONTI_IN_ERRORE_S = 20 * 3600   # fonte in errore da 3 tentativi: al massimo un tentativo al giorno
ESITI_FONTE_ERRORE = ("errore", "illeggibile", "bloccato")


def fonte_da_saltare(conn, url, hash_contenuto=None, max_tentativi=3, ora=None, visione=False):
    """True se la fonte è già stata analizzata con esito definitivo (irrilevante o
    estratto) e, quando si conosce l'hash, il contenuto non è cambiato. Le fonti in
    errore si riprovano a ogni esecuzione fino a `max_tentativi` volte, poi una volta
    ogni RIPROVA_FONTI_IN_ERRORE_S (mai abbandonate per sempre). Le 'illeggibile'
    (servirebbe la visione) si riprovano subito se ora la visione è attiva."""
    riga = fonte_vista(conn, url)
    if riga is None:
        return False
    if riga["esito"] in ("irrilevante", "estratto"):
        return hash_contenuto is None or hash_contenuto == riga["hash"]
    if riga["esito"] in ESITI_FONTE_ERRORE:
        if hash_contenuto is not None and hash_contenuto != riga["hash"]:
            return False
        if riga["esito"] == "illeggibile" and visione:
            return False
        if int(riga["tentativi"] or 0) < max_tentativi:
            return False
        ultimo = _da_iso_dt(riga["ultimo_tentativo"])
        ora = ora or adesso()
        return ultimo is not None and dt.timedelta(0) <= ora - ultimo < \
            dt.timedelta(seconds=RIPROVA_FONTI_IN_ERRORE_S)
    return False


def registra_fonte(conn, url, esito, tipo=None, provincia=None, hash_contenuto=None,
                   dettaglio=None, url_padre=None, data_pubblicazione=None, esecuzione_id=None,
                   ora=None):
    """Inserisce o aggiorna la cache. Un esito di errore incrementa i tentativi;
    un esito definitivo li azzera."""
    if esito not in ESITI_FONTE:
        raise ValueError(esito)
    adesso_iso = _ora_iso(ora)
    errore = esito in ("errore", "illeggibile", "bloccato")
    with conn:
        riga = fonte_vista(conn, url)
        if riga is None:
            conn.execute(
                "INSERT INTO fonti_viste (url, tipo, hash, provincia, esito, dettaglio, url_padre, "
                "data_pubblicazione, tentativi, prima_vista, ultima_vista, ultimo_tentativo, "
                "esecuzione_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (url, tipo, hash_contenuto, provincia, esito, oscura(tronca(dettaglio, 1000)),
                 url_padre, data_pubblicazione, 1 if errore else 0, adesso_iso, adesso_iso,
                 adesso_iso, esecuzione_id))
        else:
            tentativi = (int(riga["tentativi"] or 0) + 1) if errore else 0
            conn.execute(
                "UPDATE fonti_viste SET tipo=COALESCE(?, tipo), hash=COALESCE(?, hash), "
                "provincia=COALESCE(?, provincia), esito=?, dettaglio=?, "
                "url_padre=COALESCE(?, url_padre), data_pubblicazione=COALESCE(?, data_pubblicazione), "
                "tentativi=?, ultima_vista=?, ultimo_tentativo=?, esecuzione_id=? WHERE url=?",
                (tipo, hash_contenuto, provincia, esito, oscura(tronca(dettaglio, 1000)), url_padre,
                 data_pubblicazione, tentativi, adesso_iso, adesso_iso, esecuzione_id, url))


# --- interpelli -------------------------------------------------------------------

# Parole che non distinguono una scuola dall'altra (tipo di istituto, sigle,
# preposizioni): si tolgono per confrontare i nomi scritti in modi diversi.
_PAROLE_VUOTE_SCUOLA = frozenset("""
    istituto istituti istruzione superiore statale scuola polo sede presso c o
    tecnico tecnica tecnologico industriale economico commerciale professionale
    comprensivo liceo scientifico classico linguistico artistico
    iis iiss isiss isis is itis itt iti ite itc itet ipsia ipsc ips ipseoa ic
    di d del dello della dei degli delle e ed
""".split())


def normalizza_nome_scuola(nome):
    """Forma per confronti: 'I.I.S. "Silvio D'Arzo"' e 'Istituto di Istruzione
    Superiore Silvio D'Arzo' diventano entrambi 'silvio arzo'."""
    s = normalizza_testo(nome)
    # Sigle puntate: "i.i.s." -> "iis", "i. t. i. s." -> "itis".
    s = re.sub(r"(?<![a-z0-9])((?:[a-z]\.\s?){2,})",
               lambda m: re.sub(r"[.\s]", "", m.group(1)) + " ", s)
    parole = re.split(r"[^a-z0-9]+", s)
    return " ".join(p for p in parole if p and p not in _PAROLE_VUOTE_SCUOLA)


def normalizza_classe(testo):
    """'A041', 'a-41', 'A41' -> 'A-41'; codici non riconosciuti restano come sono (maiuscoli)."""
    t = normalizza_testo(testo).replace(" ", "")
    m = re.fullmatch(r"([ab])-?0?(\d{2})", t)
    if m:
        return f"{m.group(1).upper()}-{m.group(2)}"
    return str(testo or "").strip().upper() or None


def id_scuola(dati):
    """Identità della scuola per la deduplica: il codice meccanografico se ben formato
    (4 lettere, 5 cifre, 1 carattere), altrimenti comune + token del nome normalizzati."""
    codice = re.sub(r"\s+", "", str(dati.get("codice_meccanografico") or "")).upper()
    if re.fullmatch(r"[A-Z]{4}\d{5}[A-Z0-9]", codice):
        return codice
    comune = normalizza_nome_scuola(dati.get("comune"))
    nome = dati.get("nome_scuola_norm") or normalizza_nome_scuola(dati.get("nome_scuola"))
    return f"{comune}:{nome}" if (comune or nome) else "?"


def calcola_chiave_dedup(dati):
    """Chiave con cui due pubblicazioni dello stesso interpello coincidono:
    sha1(anno | scuola | classe | ore | data di fine), più il marcatore 'temporanea'
    perché una supplenza temporanea non si confonda mai con un posto annuale.
    La scadenza NON fa parte della chiave: una scuola che ripubblica l'avviso con
    una nuova scadenza pubblica lo stesso interpello. Le varianti non esatte
    (nome scritto diversamente, comune mancante) le unisce trova_interpello_simile."""
    ore = dati.get("ore_settimanali")
    try:
        ore = f"{float(ore):g}" if ore not in (None, "") else "?"
    except (TypeError, ValueError):
        ore = "?"
    fine = parse_data_it(dati.get("data_fine"))
    parti = [
        str(dati.get("anno_scolastico") or "?"),
        id_scuola(dati),
        normalizza_classe(dati.get("classe_concorso")) or "?",
        ore,
        fine.isoformat() if fine else "?",
        "temporanea" if dati.get("durata") == DURATA_TEMPORANEA else "",
    ]
    return hashlib.sha1("|".join(parti).encode("utf-8")).hexdigest()


_COLONNE_INTERPELLO = (
    "anno_scolastico", "regione", "provincia", "codice_meccanografico", "nome_scuola",
    "nome_scuola_norm", "comune", "classe_concorso", "cdc_testo", "cdc_dedotta",
    "ore_settimanali", "ore_dedotte", "tipo_posto", "posti", "durata", "durata_testo",
    "data_inizio", "data_fine", "scadenza_candidatura", "scadenza_testo", "scadenza_relativa",
    "data_pubblicazione", "modalita_candidatura", "contatto_candidatura", "link_candidatura",
    "url_avviso", "url_documento", "metodo_estrazione", "motivo_esclusione", "json_grezzo",
)


def _valore_sql(v):
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return v


def salva_interpello(conn, dati, esecuzione_id=None, ora=None):
    """Inserisce o aggiorna un interpello deduplicato. `dati` è un dizionario con le
    colonne di _COLONNE_INTERPELLO (quelle mancanti restano vuote).
    Restituisce (id, stato) con stato 'nuovo', 'visto' (stessa pubblicazione già
    nota) o 'ripubblicato' (nuova pubblicazione dello stesso interpello)."""
    dati = dict(dati)
    dati["classe_concorso"] = normalizza_classe(dati.get("classe_concorso"))
    if not dati.get("nome_scuola_norm"):
        dati["nome_scuola_norm"] = normalizza_nome_scuola(dati.get("nome_scuola"))
    if dati.get("durata") not in DURATE:
        dati["durata"] = DURATA_SCONOSCIUTA
    chiave = dati.get("chiave_dedup") or calcola_chiave_dedup(dati)
    adesso_iso = _ora_iso(ora)
    valori = {c: _valore_sql(dati.get(c)) for c in _COLONNE_INTERPELLO}
    with conn:
        riga = conn.execute("SELECT * FROM interpelli WHERE chiave_dedup=?", (chiave,)).fetchone()
        if riga is None:
            colonne = ["chiave_dedup", *valori, "prima_vista", "ultima_vista", "n_pubblicazioni"]
            cur = conn.execute(
                f"INSERT INTO interpelli ({', '.join(colonne)}) VALUES "
                f"({', '.join('?' for _ in colonne)})",
                (chiave, *valori.values(), adesso_iso, adesso_iso, 1))
            interpello_id = cur.lastrowid
            stato = "nuovo"
        else:
            interpello_id = riga["id"]
            gia_nota = conn.execute(
                "SELECT 1 FROM interpelli_fonti WHERE interpello_id=? AND url_avviso=? "
                "AND url_documento=?",
                (interpello_id, valori["url_avviso"] or "", valori["url_documento"] or "")
            ).fetchone()
            stato = "visto" if gia_nota else "ripubblicato"
            # La pubblicazione più recente aggiorna i campi che ha valorizzati
            # (scadenza, data, url...); i campi vuoti non cancellano quelli già noti,
            # e una durata "sconosciuta" non cancella una durata già accertata.
            # motivo_esclusione si ricalcola qui sotto sul record fuso.
            piu_recente = (valori["data_pubblicazione"] or "") >= (riga["data_pubblicazione"] or "")
            aggiornamenti = {}
            for c, v in valori.items():
                if c == "motivo_esclusione":
                    if piu_recente and v != riga[c]:
                        aggiornamenti[c] = v
                    continue
                if v in (None, ""):
                    continue
                if c == "durata" and v == DURATA_SCONOSCIUTA and riga[c] in DURATE:
                    continue
                if piu_recente or riga[c] in (None, ""):
                    aggiornamenti[c] = v
            # I filtri vanno rifatti sul record FUSO: una pubblicazione con le ore
            # (12, esclusa) e una senza ore ma con la durata (30/06, non esclusa)
            # darebbero altrimenti un posto da 12 ore fra quelli al 30/06.
            fuso = {**dict(riga), **aggiornamenti}
            anno_fuso = _anno_da_etichetta(fuso.get("anno_scolastico"))
            if anno_fuso:
                try:
                    ore_fuse = (float(fuso["ore_settimanali"])
                                if fuso.get("ore_settimanali") not in (None, "") else None)
                except (TypeError, ValueError):
                    ore_fuse = None
                motivo = motivo_esclusione(fuso.get("durata"), ore_fuse, da_iso(fuso.get("data_fine")),
                                           da_iso(fuso.get("data_pubblicazione")), anno_fuso)
                if motivo != riga["motivo_esclusione"]:
                    aggiornamenti["motivo_esclusione"] = motivo
                else:
                    aggiornamenti.pop("motivo_esclusione", None)
            aggiornamenti["ultima_vista"] = adesso_iso
            if stato == "ripubblicato":
                aggiornamenti["n_pubblicazioni"] = int(riga["n_pubblicazioni"] or 1) + 1
                # RIPUBBLICATO: già notificato e ora con una scadenza più tarda.
                nuova = scadenza_come_datetime(valori["scadenza_candidatura"])
                vecchia = scadenza_come_datetime(riga["scadenza_candidatura"])
                if riga["notificato_il"] and nuova and (vecchia is None or nuova > vecchia):
                    aggiornamenti["ripubblicato_dopo_notifica"] = 1
            conn.execute(
                f"UPDATE interpelli SET {', '.join(f'{c}=?' for c in aggiornamenti)} WHERE id=?",
                (*aggiornamenti.values(), interpello_id))
        conn.execute(
            "INSERT OR IGNORE INTO interpelli_fonti (interpello_id, url_avviso, url_documento, "
            "data_pubblicazione, scadenza_candidatura, vista_il, esecuzione_id) "
            "VALUES (?,?,?,?,?,?,?)",
            # Stringa vuota e non NULL: in SQLite i NULL non collidono mai nei vincoli
            # UNIQUE, e la stessa pubblicazione verrebbe contata più volte.
            (interpello_id, valori["url_avviso"] or "", valori["url_documento"] or "",
             valori["data_pubblicazione"], valori["scadenza_candidatura"], adesso_iso,
             esecuzione_id))
    return interpello_id, stato


def interpelli_anno(conn, anno_scolastico, province=None):
    """Tutti gli interpelli dell'anno scolastico (etichetta '2026/27')."""
    sql = "SELECT * FROM interpelli WHERE anno_scolastico=?"
    parametri = [anno_scolastico]
    if province:
        sql += f" AND provincia IN ({', '.join('?' for _ in province)})"
        parametri.extend(province)
    return conn.execute(sql + " ORDER BY provincia, nome_scuola", parametri).fetchall()


def fonti_interpello(conn, interpello_id):
    return conn.execute("SELECT * FROM interpelli_fonti WHERE interpello_id=? ORDER BY vista_il",
                        (interpello_id,)).fetchall()


def segna_notificati(conn, ids, ora=None):
    if not ids:
        return
    with conn:
        conn.executemany(
            "UPDATE interpelli SET notificato_il=?, ripubblicato_dopo_notifica=0 WHERE id=?",
            [(_ora_iso(ora), i) for i in ids])


# =============================================================================
# SEZIONE 7 - EMAIL (SMTP)
# =============================================================================

def componi_email(cfg, oggetto, testo, html=None, allegati=None):
    """EmailMessage con parte testo e alternativa HTML, Message-ID e Date.
    allegati: lista di (nome_file, bytes, tipo_mime)."""
    email_cfg = cfg["email"]
    msg = EmailMessage()
    msg["Subject"] = oggetto
    msg["From"] = email_cfg["mittente"]
    msg["To"] = ", ".join(email_cfg["destinatari"])
    msg["Date"] = formatdate(localtime=True)
    dominio = (parseaddr(email_cfg["mittente"])[1].rpartition("@")[2] or None)
    msg["Message-ID"] = make_msgid(idstring=APP, domain=dominio)
    msg.set_content(testo, charset="utf-8")
    if html:
        msg.add_alternative(html, subtype="html", charset="utf-8")
    for nome, dati, tipo in allegati or []:
        principale, _, secondario = (tipo or "application/octet-stream").partition("/")
        msg.add_attachment(dati, maintype=principale, subtype=secondario or "octet-stream",
                           filename=nome)
    return msg


def salva_eml(percorsi, msg, prefisso="report"):
    """Copia del messaggio in <home>/report (utile con --dry-run)."""
    prepara_cartelle(percorsi)
    percorso = percorsi.report / f"{prefisso}_{adesso():%Y%m%d_%H%M%S}.eml"
    scrivi_atomico(percorso, bytes(msg), privato=True)
    return percorso


_ERRORI_RETE = (socket.timeout, TimeoutError, ConnectionError, smtplib.SMTPServerDisconnected,
                smtplib.SMTPConnectError, socket.gaierror)


def invia_email(cfg, password, msg, tentativi=3, pausa_s=5):
    """Invio con smtplib. Ritenta solo sugli errori di rete; su autenticazione o
    destinatari rifiutati si ferma subito. Solleva ErroreEmail (uscita 4) con un
    messaggio chiaro e senza segreti."""
    e_cfg = cfg["email"]
    host = e_cfg["smtp_host"]
    porta = int(e_cfg.get("smtp_porta") or 587)
    sicurezza = e_cfg.get("smtp_sicurezza") or sicurezza_da_porta(porta)
    if sicurezza == "nessuna" and not host_locale(host):
        raise ErroreEmail("SMTP senza cifratura ammesso solo verso localhost.")
    contesto = ssl.create_default_context()
    ultimo = None
    for tentativo in range(1, tentativi + 1):
        try:
            if sicurezza == "ssl":
                server = smtplib.SMTP_SSL(host, porta, timeout=30, context=contesto)
            else:
                server = smtplib.SMTP(host, porta, timeout=30)
            # MAI > 0: il debug di smtplib stampa AUTH PLAIN con la password in base64.
            server.set_debuglevel(0)
            with server:
                server.ehlo()
                if sicurezza == "starttls":
                    server.starttls(context=contesto)
                    server.ehlo()
                if e_cfg.get("smtp_utente") and password:
                    server.login(e_cfg["smtp_utente"], password)
                rifiutati = server.send_message(msg)
            if rifiutati:
                raise ErroreEmail("Alcuni destinatari sono stati rifiutati: "
                                  + ", ".join(sorted(rifiutati)))
            return True
        except smtplib.SMTPAuthenticationError as e:
            suggerimento = ""
            if "gmail" in host.lower() or "google" in host.lower():
                suggerimento = (" Con Gmail serve una 'password per le app' "
                                "(https://myaccount.google.com/apppasswords), non la password "
                                "dell'account; la verifica in due passaggi deve essere attiva.")
            raise ErroreEmail(f"Autenticazione SMTP rifiutata da {host} (codice {e.smtp_code})."
                              + suggerimento + " Correggi con --configura.")
        except smtplib.SMTPRecipientsRefused as e:
            raise ErroreEmail("Destinatari rifiutati dal server: "
                              + ", ".join(sorted(e.recipients)))
        except smtplib.SMTPSenderRefused as e:
            raise ErroreEmail(f"Mittente rifiutato dal server (codice {e.smtp_code}): "
                              "il mittente deve di solito coincidere con l'utente SMTP.")
        except smtplib.SMTPNotSupportedError:
            raise ErroreEmail(f"Il server {host}:{porta} non supporta STARTTLS o AUTH: prova "
                              "la porta 465 con sicurezza 'ssl'.")
        except ssl.SSLError as e:
            raise ErroreEmail(f"Errore TLS con {host}:{porta} ({e.__class__.__name__}): controlla "
                              "porta e sicurezza (587 = starttls, 465 = ssl).")
        except ErroreEmail:
            raise
        except _ERRORI_RETE as e:
            ultimo = e
            logging.getLogger(APP).warning("Invio email: errore di rete (%s), tentativo %d/%d",
                                           e.__class__.__name__, tentativo, tentativi)
            if tentativo < tentativi:
                time.sleep(pausa_s * tentativo)
        except smtplib.SMTPException as e:
            raise ErroreEmail(f"Errore SMTP: {e.__class__.__name__}: {oscura(tronca(str(e), 200))}")
        except OSError as e:
            ultimo = e
            if tentativo < tentativi:
                time.sleep(pausa_s * tentativo)
    raise ErroreEmail(f"Impossibile contattare {host}:{porta} dopo {tentativi} tentativi "
                      f"({ultimo.__class__.__name__ if ultimo else '?'}).")


def comando_test_email(cfg, percorsi):
    password, _ = risolvi_segreto("smtp_password", cfg, percorsi)
    testo = (f"Messaggio di prova di {APP}.\n\nSe lo leggi, l'invio del report funziona.\n"
             f"Inviato il {adesso():%d/%m/%Y alle %H:%M} da {socket.gethostname()}.\n")
    html = (f"<p>Messaggio di prova di <b>{APP}</b>.</p><p>Se lo leggi, l'invio del report "
            f"funziona.</p><p>Inviato il {adesso():%d/%m/%Y alle %H:%M}.</p>")
    msg = componi_email(cfg, f"[{APP}] Email di prova", testo, html)
    invia_email(cfg, password, msg)
    print(f"Email di prova inviata a {', '.join(cfg['email']['destinatari'])}.")
    return EXIT_OK


# =============================================================================
# TIPI CONDIVISI FRA INFRASTRUTTURA, RICERCA E REPORT
# =============================================================================

@dataclass
class Contesto:
    """Tutto ciò che serve a una esecuzione. Creato da crea_contesto()."""
    args: object
    cfg: dict
    percorsi: Percorsi
    conn: object = None                 # sqlite3.Connection
    esecuzione_id: int = None
    api_key: str = None                 # MAI stampare: usare mask_key()
    province: list = field(default_factory=list)   # dizionari presi da PROVINCE
    anno: tuple = None                  # (2026, 2027)
    etichetta_anno: str = ""            # "2026/27"
    oggi: dt.date = None
    scadenza_monotonic: float = 0.0     # time.monotonic() oltre il quale ci si ferma
    visione: bool = True
    rianalizza: bool = False
    dry_run: bool = False
    max_avvisi: int = None
    log: logging.Logger = None
    llm: object = None                  # ClienteLLM aperto (async with), impostato da chi analizza

    def secondi_rimasti(self):
        return max(0.0, self.scadenza_monotonic - time.monotonic())

    def tempo_scaduto(self):
        return time.monotonic() >= self.scadenza_monotonic

    @property
    def provider(self):
        return self.cfg["llm"]["provider"]

    @property
    def modello(self):
        return self.cfg["llm"]["modello"]

    @property
    def base_url(self):
        return self.cfg["llm"].get("base_url") or PROVIDERS[self.provider]["base_url"]


@dataclass
class RisultatoScansione:
    """Esito della ricerca (riempito da scansiona_fonti/analizza_avviso, letto da main e dal report)."""
    fonti_lette: int = 0                # pagine/documenti letti con successo (anche da cache)
    fonti_saltate_cache: int = 0
    fonti_errore: int = 0
    fonti_bloccate: list = field(default_factory=list)       # (sigla, url, motivo)
    coperture_parziali: list = field(default_factory=list)   # (sigla, motivo)
    province_lette: list = field(default_factory=list)       # sigle con almeno una fonte letta
    province_fallite: list = field(default_factory=list)     # (sigla, motivo)
    interpelli_trovati: int = 0
    interpelli_nuovi: int = 0
    interpelli_ripubblicati: int = 0
    chiamate_llm: int = 0
    pagine_visione: int = 0
    token_ingresso: int = 0
    token_uscita: int = 0
    costo: float = 0.0
    llm_inutilizzabile: bool = False
    llm_interrotto: bool = False        # LLM guasto a metà ricerca (dopo chiamate riuscite)
    budget_esaurito: bool = False
    recupero: bool = False              # esecuzione di recupero permessa dalla guardia
    fonti_abbandonate: list = field(default_factory=list)   # (sigla, url, dettaglio) in errore da giorni
    tempo_scaduto: bool = False
    problemi: list = field(default_factory=list)             # frasi per il report e il DB
    note_fonti: list = field(default_factory=list)           # (sigla, nota) informative, non errori
    statistiche_province: dict = field(default_factory=dict) # sigla -> contatori dell'adattatore

    def parziale(self):
        return bool(self.fonti_bloccate or self.coperture_parziali or self.province_fallite
                    or self.tempo_scaduto or self.fonti_errore)

    def da_recuperare(self):
        """Parziale per un guasto passeggero dell'esecuzione (tempo, budget, LLM, elenco
        di una provincia): la guardia permette un recupero prima della periodicità."""
        return bool(self.tempo_scaduto or self.province_fallite or self.budget_esaurito
                    or self.llm_interrotto)

    def conteggi(self):
        return {
            "fonti_lette": self.fonti_lette, "fonti_saltate_cache": self.fonti_saltate_cache,
            "fonti_errore": self.fonti_errore, "fonti_bloccate": len(self.fonti_bloccate),
            "interpelli_trovati": self.interpelli_trovati,
            "interpelli_nuovi": self.interpelli_nuovi,
            "interpelli_ripubblicati": self.interpelli_ripubblicati,
            "pagine_visione": self.pagine_visione, "province_lette": list(self.province_lette),
            "province_fallite": [s for s, _ in self.province_fallite],
            "tempo_scaduto": self.tempo_scaduto,
            "da_recuperare": self.da_recuperare(), "recupero": self.recupero,
            "fonti_abbandonate": len(self.fonti_abbandonate),
            "province": self.statistiche_province,
        }


@dataclass
class Report:
    """Report pronto per l'invio (costruito da costruisci_report)."""
    oggetto: str
    testo: str
    html: str
    n_31_08: int = 0
    n_30_06: int = 0
    n_da_verificare: int = 0
    vuoto: bool = True                  # nessun interpello valido da segnalare
    ids_notificati: list = field(default_factory=list)


# =============================================================================
# SEZIONE 10 - CLIENT LLM
# =============================================================================
# Client aiohttp per API compatibili OpenAI (POST {base_url}/chat/completions),
# portato da legacy/llm_client.py. La chiave compare SOLO nell'header costruito da
# _intestazioni(): mai in log, eccezioni o report (e comunque è registrata per
# l'oscuramento). Si legge solo message.content, mai reasoning_content.

LLM_TIMEOUT_S = 120               # singola richiesta al modello
LLM_MAX_TENTATIVI = 4             # errori di rete e 5xx
LLM_BACKOFF_BASE_S = 2.0          # attesa = base * 2**tentativo (+ jitter)
LLM_BACKOFF_MAX_S = 60.0
LLM_ATTESA_429_S = 8.0            # dopo un 429 un SOLO breve nuovo tentativo (zen non manda Retry-After)
LLM_MAX_TOKEN_RISPOSTA = 8000
MAX_CARATTERI_LLM = 60000         # testo massimo mandato in una chiamata
MAX_PAGINE_VISIONE_DOCUMENTO = 4  # pagine di un singolo documento mandate come immagini
LATO_MAX_IMMAGINE = 1600          # pixel, lato lungo delle pagine renderizzate


class ErroreLLM(ErroreApp):
    """Errore definitivo nel dialogo con il modello (dopo i tentativi previsti)."""
    codice = EXIT_FONTI


class ModelloNonDisponibile(ErroreLLM):
    """L'id del modello non esiste (più) presso il provider."""


class AutenticazioneLLM(ErroreLLM):
    """Chiave rifiutata (401/403): inutile insistere."""


class QuotaEsaurita(ErroreLLM):
    """429 ripetuto o credito finito (402)."""


class RispostaNonValida(ErroreLLM):
    """Risposta del modello senza JSON utilizzabile, o richiesta rifiutata per il suo
    contenuto (HTTP 400): dipende dall'avviso, non dal servizio."""


class RispostaVuota(ErroreLLM):
    """200 senza contenuto utile (solo reasoning o risposta troncata)."""


class BudgetEsaurito(ErroreLLM):
    """Raggiunto MAX_CHIAMATE_LLM o MAX_PAGINE_VISIONE in questa esecuzione."""


class VisioneNonSupportata(ErroreLLM):
    """Il modello/provider non accetta immagini in ingresso."""


def _scan_json(testo, inizio):
    """Scansiona `testo` da `inizio` ('{' o '[') bilanciando le parentesi e
    ignorando quelle dentro le stringhe. (frammento, completo, chiusure_mancanti)."""
    pila = []
    in_stringa = False
    escape = False
    for i in range(inizio, len(testo)):
        c = testo[i]
        if in_stringa:
            if escape:
                escape = False
            elif c == "\\":
                escape = True
            elif c == '"':
                in_stringa = False
            continue
        if c == '"':
            in_stringa = True
        elif c == "{":
            pila.append("}")
        elif c == "[":
            pila.append("]")
        elif c in "}]":
            if not pila or pila[-1] != c:
                break
            pila.pop()
            if not pila:
                return testo[inizio:i + 1], True, ""
    chiusure = ('"' if in_stringa else "") + "".join(reversed(pila))
    return testo[inizio:], False, chiusure


def parse_json_response(testo_grezzo):
    """Primo oggetto {...} o array [...] JSON valido nella risposta del modello.
    Tollera recinti ```json, testo di cortesia prima/dopo e risposte troncate
    (richiude le parentesi rimaste aperte). None se non trova nulla."""
    if not testo_grezzo or not isinstance(testo_grezzo, str):
        return None
    testo = testo_grezzo.strip()
    if testo.startswith("```"):
        testo = re.sub(r"^```[a-zA-Z0-9_-]*[ \t]*\r?\n?", "", testo)
        if testo.rstrip().endswith("```"):
            testo = testo.rstrip()[:-3]
        testo = testo.strip()
    try:
        return json.loads(testo)
    except ValueError:
        pass
    for i, c in enumerate(testo):
        if c not in "{[":
            continue
        frammento, completo, chiusure = _scan_json(testo, i)
        try:
            return json.loads(frammento)
        except ValueError:
            pass
        if not completo:
            riparato = re.sub(r"[\s,]+$", "", frammento) + chiusure
            try:
                return json.loads(riparato)
            except ValueError:
                pass
    return None


def tipo_immagine(dati):
    """Tipo MIME di un'immagine dai magic bytes (png, jpeg, gif, webp) o None."""
    if not dati:
        return None
    if dati[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if dati[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if dati[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if dati[:4] == b"RIFF" and dati[8:12] == b"WEBP":
        return "image/webp"
    return None


class ClienteLLM:
    """Client asincrono OpenAI-compatibile con retry, budget e conteggio dei consumi.
    Da usare con `async with ClienteLLM(...) as llm:` (chiude la sessione HTTP).

    Contatori pubblici: chiamate (richieste logiche tentate), chiamate_riuscite,
    token_ingresso, token_uscita, costo (se il provider lo comunica: OpenRouter),
    pagine_visione. `inutilizzabile` contiene il motivo dopo un errore definitivo di
    chiave, modello o quota: da lì in poi ogni chiamata fallisce subito."""

    def __init__(self, provider, api_key, modello=None, base_url=None, log=None,
                 max_chiamate=MAX_CHIAMATE_LLM, max_pagine_visione=MAX_PAGINE_VISIONE,
                 timeout_s=LLM_TIMEOUT_S, max_tentativi=LLM_MAX_TENTATIVI):
        if provider not in PROVIDERS:
            raise ErroreConfig(f"Provider LLM sconosciuto: {provider!r}")
        info = PROVIDERS[provider]
        self.provider = provider
        self.api_key = (api_key or "").strip()
        if not self.api_key:
            raise ErroreSegreti(
                f"Chiave API del provider {info['nome']} mancante: è obbligatoria. Imposta "
                f"{ENV_API_KEY} oppure esegui {comando_configura()}.")
        registra_segreto(self.api_key)
        self.modello = modello or info["modello"]
        self.base_url = (base_url or info["base_url"]).rstrip("/")
        self.reasoning_effort = info.get("reasoning_effort")
        self.log = log or logging.getLogger(APP)
        self.max_chiamate = max_chiamate
        self.max_pagine_visione = max_pagine_visione
        self.timeout_s = timeout_s
        self.max_tentativi = max(1, int(max_tentativi))
        self.chiamate = 0
        self.chiamate_riuscite = 0
        self.token_ingresso = 0
        self.token_uscita = 0
        self.costo = 0.0
        self.pagine_visione = 0
        self.inutilizzabile = None
        self._sessione = None

    # -- ciclo di vita --

    async def _apri_sessione(self):
        if self._sessione is None or self._sessione.closed:
            aiohttp = importa("aiohttp")
            self._sessione = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout_s))
        return self._sessione

    async def chiudi(self):
        if self._sessione is not None and not self._sessione.closed:
            await self._sessione.close()
        self._sessione = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.chiudi()
        return False

    # -- interno --

    def _intestazioni(self):
        """UNICO punto in cui si usa la chiave: questo dizionario non va mai loggato."""
        intestazioni = {"Content-Type": "application/json",
                        "Authorization": f"Bearer {self.api_key}"}
        if self.provider == "openrouter":
            intestazioni["X-Title"] = APP
        return intestazioni

    @staticmethod
    def _messaggio_errore(corpo):
        try:
            dati = json.loads(corpo)
        except (ValueError, TypeError):
            return oscura(tronca((corpo or "").strip(), 300))
        errore = dati.get("error") if isinstance(dati, dict) else None
        if isinstance(errore, dict):
            testo = str(errore.get("message") or errore)
        elif errore:
            testo = str(errore)
        else:
            testo = str(dati)
        return oscura(tronca(testo, 300))

    @staticmethod
    def _attesa_retry_after(valore):
        if not valore:
            return None
        try:
            return max(0.0, float(valore.strip()))
        except (TypeError, ValueError):
            pass
        try:
            quando = parsedate_to_datetime(valore)
            if quando.tzinfo is None:
                quando = quando.replace(tzinfo=dt.timezone.utc)
            return max(0.0, (quando - dt.datetime.now(dt.timezone.utc)).total_seconds())
        except Exception:
            return None

    def _modello_mancante(self, stato, messaggio):
        """zen risponde 401 (non 404) per un modello sconosciuto: in quel caso si
        pretende che il messaggio citi il modello, per non confonderlo con una chiave errata."""
        if stato not in (400, 401, 403, 404):
            return False
        m = (messaggio or "").lower()
        indizi = ("not found", "not exist", "unknown", "invalid model", "not supported",
                  "unsupported", "no endpoints", "no longer", "unavailable", "not available",
                  "deprecated")
        if not any(i in m for i in indizi):
            return False
        if self.modello.lower() in m:
            return True
        if stato == 401:
            return False
        return "model" in m

    @staticmethod
    def _visione_rifiutata(stato, messaggio):
        m = (messaggio or "").lower()
        return stato in (400, 404, 415, 422) and any(
            p in m for p in ("image", "vision", "modalit", "multimodal", "immagin"))

    def _payload(self, sistema, contenuto, json_mode, max_token):
        payload = {
            "model": self.modello,
            "messages": [{"role": "system", "content": sistema},
                         {"role": "user", "content": contenuto}],
            "temperature": 0,
            "max_tokens": max_token,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if self.provider == "openrouter":
            if self.reasoning_effort:
                payload["reasoning"] = {"effort": self.reasoning_effort}
            payload["usage"] = {"include": True}     # token e costo nella risposta
        return payload

    def _registra_uso(self, dati):
        uso = (dati or {}).get("usage") or {}
        try:
            self.token_ingresso += int(uso.get("prompt_tokens") or 0)
            self.token_uscita += int(uso.get("completion_tokens") or 0)
            self.costo += float(uso.get("cost") or 0)
        except (TypeError, ValueError):
            pass

    @staticmethod
    def _contenuto(dati):
        if isinstance(dati, dict) and dati.get("error"):
            raise ErroreLLM("Il provider ha risposto con un errore: "
                            + ClienteLLM._messaggio_errore(json.dumps(dati)))
        scelte = (dati or {}).get("choices") or []
        if not scelte:
            raise RispostaVuota("Risposta del modello senza 'choices'.")
        messaggio = scelte[0].get("message") or {}
        contenuto = messaggio.get("content")      # MAI reasoning_content
        if isinstance(contenuto, list):
            contenuto = "".join(p.get("text", "") for p in contenuto if isinstance(p, dict))
        if not contenuto or not str(contenuto).strip():
            raise RispostaVuota("Il modello ha restituito un contenuto vuoto "
                                "(solo reasoning o risposta troncata).")
        return str(contenuto)

    async def _richiesta(self, payload, con_immagini=False):
        aiohttp = importa("aiohttp")
        sessione = await self._apri_sessione()
        url = f"{self.base_url}/chat/completions"
        ultimo = "errore sconosciuto"
        gia_429 = False
        vuote = 0
        tentativo = 0
        while tentativo < self.max_tentativi:
            tentativo += 1
            try:
                async with sessione.post(url, headers=self._intestazioni(), json=payload) as r:
                    corpo = await r.text()
                    stato = r.status
                    retry_after = r.headers.get("Retry-After")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                ultimo = f"errore di rete ({e.__class__.__name__})"
                if tentativo < self.max_tentativi:
                    attesa = min(LLM_BACKOFF_MAX_S, LLM_BACKOFF_BASE_S * 2 ** (tentativo - 1))
                    self.log.warning("LLM %s: %s, nuovo tentativo fra %.0fs.", self.provider,
                                     ultimo, attesa)
                    await asyncio.sleep(attesa + random.uniform(0, 0.5))
                continue
            if stato == 200:
                try:
                    dati = json.loads(corpo)
                except ValueError:
                    raise RispostaNonValida(f"Risposta non JSON da {self.provider}: "
                                    f"{oscura(tronca(corpo, 200))}")
                self._registra_uso(dati)
                try:
                    return self._contenuto(dati)
                except RispostaVuota as e:
                    vuote += 1
                    ultimo = str(e)
                    if vuote >= 2:
                        raise
                    await asyncio.sleep(LLM_BACKOFF_BASE_S + random.uniform(0, 0.5))
                    tentativo -= 1          # una risposta vuota non consuma i tentativi di rete
                    continue
            messaggio = self._messaggio_errore(corpo)
            # zen risponde 400 "Upstream request failed: Model is unavailable" quando il
            # fornitore a monte è giù: è un guasto temporaneo, non un modello inesistente.
            if "upstream" in messaggio.lower() and stato < 500:
                stato = 503
            if con_immagini and self._visione_rifiutata(stato, messaggio):
                raise VisioneNonSupportata(
                    f"{self.provider}/{self.modello} non accetta immagini (HTTP {stato}: {messaggio}).")
            if self._modello_mancante(stato, messaggio):
                self.inutilizzabile = f"modello {self.modello} non disponibile"
                raise ModelloNonDisponibile(
                    f"Il modello '{self.modello}' non è disponibile su {self.provider} "
                    f"(HTTP {stato}: {messaggio}). Correggi con {comando_configura()}.")
            if stato == 402:
                self.inutilizzabile = "credito esaurito"
                raise QuotaEsaurita(f"Credito esaurito su {self.provider} (HTTP 402): {messaggio}")
            if stato == 429:
                if gia_429:
                    self.inutilizzabile = "quota o limite di frequenza esauriti"
                    raise QuotaEsaurita(f"Quota o limite di frequenza esauriti su {self.provider} "
                                        f"(HTTP 429 ripetuto): {messaggio}")
                gia_429 = True
                attesa = self._attesa_retry_after(retry_after)
                attesa = LLM_ATTESA_429_S if attesa is None else min(attesa, 30.0)
                self.log.warning("LLM %s: HTTP 429, un solo nuovo tentativo fra %.0fs.",
                                 self.provider, attesa)
                await asyncio.sleep(attesa + random.uniform(0, 0.5))
                tentativo -= 1
                continue
            if stato >= 500:
                ultimo = f"HTTP {stato}: {messaggio}"
                if tentativo < self.max_tentativi:
                    attesa = min(LLM_BACKOFF_MAX_S, LLM_BACKOFF_BASE_S * 2 ** (tentativo - 1))
                    self.log.warning("LLM %s: %s, nuovo tentativo fra %.0fs.", self.provider,
                                     ultimo, attesa)
                    await asyncio.sleep(attesa + random.uniform(0, 0.5))
                continue
            if stato in (401, 403):
                self.inutilizzabile = "chiave API rifiutata"
                raise AutenticazioneLLM(
                    f"Chiave API rifiutata da {self.provider} (HTTP {stato}): {messaggio}. "
                    f"Reimpostala con {comando_configura()}.")
            raise RispostaNonValida(f"Richiesta rifiutata da {self.provider} (HTTP {stato}): {messaggio}")
        if self.chiamate_riuscite == 0:
            # Mai una risposta buona in questa esecuzione: inutile insistere su ogni avviso.
            self.inutilizzabile = f"provider non raggiungibile ({ultimo})"
        raise ErroreLLM(f"Chiamata a {self.provider}/{self.modello} fallita dopo "
                        f"{self.max_tentativi} tentativi ({ultimo}).")

    def _controlla_budget(self, pagine=0):
        if self.inutilizzabile:
            raise ErroreLLM(f"LLM non utilizzabile in questa esecuzione: {self.inutilizzabile}.")
        if self.chiamate >= self.max_chiamate:
            raise BudgetEsaurito(f"raggiunto il limite di {self.max_chiamate} chiamate al modello")
        if pagine and self.pagine_visione + pagine > self.max_pagine_visione:
            raise BudgetEsaurito(f"raggiunto il limite di {self.max_pagine_visione} pagine "
                                 "lette come immagini")

    # -- API pubblica --

    async def chat(self, sistema, contenuto, json_mode=True, max_token=LLM_MAX_TOKEN_RISPOSTA,
                   pagine=0):
        """Una chat completion: restituisce la stringa di contenuto."""
        self._controlla_budget(pagine)
        self.chiamate += 1
        payload = self._payload(sistema, contenuto, json_mode, max_token)
        testo = await self._richiesta(payload, con_immagini=bool(pagine))
        self.chiamate_riuscite += 1
        self.pagine_visione += pagine
        return testo

    async def chat_json(self, sistema, testo):
        """Come chat() ma restituisce l'oggetto JSON (dict o list)."""
        risposta = await self.chat(sistema, testo)
        dati = parse_json_response(risposta)
        if dati is None:
            raise RispostaNonValida("Nessun JSON valido nella risposta del modello: "
                            + oscura(tronca(risposta, 200)))
        return dati

    async def chat_json_immagini(self, sistema, testo, immagini_png):
        """Testo + immagini (bytes PNG, oppure JPEG/GIF/WEBP riconosciuti dai magic
        bytes) come parti image_url con URL data:...;base64. Restituisce il JSON."""
        parti = [{"type": "text", "text": testo}]
        for dati in immagini_png:
            mime = tipo_immagine(dati) or "image/png"
            parti.append({"type": "image_url", "image_url": {
                "url": f"data:{mime};base64," + base64.b64encode(dati).decode("ascii")}})
        risposta = await self.chat(sistema, parti, pagine=len(immagini_png))
        dati = parse_json_response(risposta)
        if dati is None:
            raise RispostaNonValida("Nessun JSON valido nella risposta del modello (visione): "
                            + oscura(tronca(risposta, 200)))
        return dati

    async def elenco_modelli(self):
        """GET /models: (True, lista di dizionari) oppure (False, messaggio). Non solleva."""
        aiohttp = importa("aiohttp")
        try:
            sessione = await self._apri_sessione()
            async with sessione.get(f"{self.base_url}/models", headers=self._intestazioni()) as r:
                corpo = await r.text()
                if r.status != 200:
                    return False, f"HTTP {r.status}: {self._messaggio_errore(corpo)}"
            dati = json.loads(corpo)
            return True, [m for m in (dati.get("data") or []) if isinstance(m, dict)]
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            return False, f"{e.__class__.__name__}"

    # alias con il nome usato in legacy/llm_client.py
    list_models = elenco_modelli

    def riepilogo(self):
        costo = f", costo {self.costo:.4f} $" if self.costo else ""
        return (f"{self.chiamate} chiamate ({self.chiamate_riuscite} riuscite), token "
                f"{self.token_ingresso} in / {self.token_uscita} out, "
                f"{self.pagine_visione} pagine come immagini{costo}")


def crea_cliente_llm(ctx):
    """ClienteLLM configurato dal contesto (provider, modello, base_url, chiave)."""
    return ClienteLLM(ctx.provider, ctx.api_key, modello=ctx.modello, base_url=ctx.base_url,
                      log=ctx.log)


def sincronizza_uso_llm(risultato, llm):
    """Copia i contatori del client nel RisultatoScansione."""
    if risultato is None or llm is None:
        return
    risultato.chiamate_llm = llm.chiamate
    risultato.pagine_visione = llm.pagine_visione
    risultato.token_ingresso = llm.token_ingresso
    risultato.token_uscita = llm.token_uscita
    risultato.costo = llm.costo


def immagine_di_prova():
    """PNG 96x48 in scala di grigi: metà sinistra nera, metà destra bianca."""
    larghezza, altezza = 96, 48
    riga = bytes([0] * (larghezza // 2) + [255] * (larghezza - larghezza // 2))
    return codifica_png(larghezza, altezza, riga * altezza)


def verifica_llm(ctx):
    """Prova catalogo, chiave e modello, e la visione. Lista di (voce, ok, dettaglio).
    L'esito della visione viene salvato in config (llm.visione_verificata): con
    visione "auto", se non funziona si disattiva con un avviso."""
    return asyncio.run(_verifica_llm(ctx))


async def _verifica_llm(ctx):
    voci = []
    info_provider = PROVIDERS[ctx.provider]
    async with crea_cliente_llm(ctx) as llm:
        ok, modelli = await llm.elenco_modelli()
        modalita = None
        if ok:
            info = next((m for m in modelli if m.get("id") == ctx.modello), None)
            voci.append(("modello nel catalogo", info is not None,
                         f"{ctx.modello} su {info_provider['nome']}" if info else
                         f"{ctx.modello} non compare fra i {len(modelli)} modelli di "
                         f"{info_provider['nome']}"))
            modalita = ((info or {}).get("architecture") or {}).get("input_modalities")
        else:
            voci.append(("catalogo modelli", False, f"non leggibile ({modelli})"))
        try:
            dati = await llm.chat_json("Rispondi solo con JSON.",
                                       'Restituisci esattamente questo oggetto: {"ok": true}')
            voci.append(("chiave e chiamata di prova", isinstance(dati, dict) and dati.get("ok") is True,
                         f"risposta {tronca(json.dumps(dati, ensure_ascii=False), 80)}"))
        except ErroreLLM as e:
            voci.append(("chiave e chiamata di prova", False, str(e)))
            return voci
        # Visione: immagine metà nera e metà bianca, domanda sul lato nero.
        visione_ok = False
        try:
            dati = await llm.chat_json_immagini(
                "Rispondi solo con JSON.",
                'L\'immagine è divisa in due metà, una nera e una bianca. Quale metà è nera? '
                'Rispondi {"nera": "sinistra"} oppure {"nera": "destra"}.',
                [immagine_di_prova()])
            visione_ok = isinstance(dati, dict) and str(dati.get("nera", "")).lower() == "sinistra"
            dettaglio = ("il modello legge le immagini" if visione_ok else
                         f"risposta errata: {tronca(json.dumps(dati, ensure_ascii=False), 80)}")
        except VisioneNonSupportata as e:
            dettaglio = str(e)
        except ErroreLLM as e:
            dettaglio = f"prova non riuscita: {e}"
        if modalita is not None:
            dettaglio += f" (catalogo: input {', '.join(map(str, modalita))})"
        cfg_llm = ctx.cfg.setdefault("llm", {})
        if cfg_llm.get("visione", "auto") == "auto" and not visione_ok:
            dettaglio += "; visione DISATTIVATA per le prossime esecuzioni"
        voci.append(("visione (PDF scansionati, screenshot)", visione_ok, dettaglio))
        if cfg_llm.get("visione_verificata") != visione_ok:
            cfg_llm["visione_verificata"] = visione_ok
            with contextlib.suppress(ErroreApp, OSError):
                salva_config(ctx.percorsi, ctx.cfg)
        voci.append(("consumo della verifica", True, llm.riepilogo()))
    return voci


# =============================================================================
# SEZIONE 11 - BROWSER, FONTI E ADATTATORI
# =============================================================================
# Un solo Chromium headless (quello di Playwright) per esecuzione, con il SUO
# User-Agent ("HeadlessChrome/..."): nessun travestimento. Cortesia: al massimo
# MAX_PAGINE_BROWSER schede aperte, MAX_RICHIESTE_PER_HOST richieste contemporanee
# per host e una pausa fra due richieste allo stesso host. Una pagina di blocco o
# un captcha NON si aggira: la fonte diventa "bloccata" e il report lo dice.
#
# Adattatori (uno per tipo di sito, vedi PROVINCE[...]["adattatore"]):
#   mim_liferay          FonteMIM: viste mensili del portale MIM + ricerca del sito
#   wp_categoria, wp_categoria_annuale, wp_ricerca
#                        FontePostWP: API REST di WordPress (/wp-json/wp/v2/posts)
#   wp_pagina_tabella    FonteTabellaWP: pagina WordPress con la tabella degli
#                        interpelli (una riga per interpello, link al portale)
# Ogni adattatore elenca gli avvisi dell'a.s. SENZA LLM (titolo, data, riassunto),
# il pre-filtro sul titolo scarta quelli di altre classi, poi apri_avviso() legge
# testo renderizzato, allegati e pagine dei portali collegati, e analizza_avviso()
# (sezione 12d) fa il resto.

MAX_PAGINE_BROWSER = 3               # schede aperte contemporaneamente
ATTESA_RETE_S = 8                    # dopo il caricamento, attesa breve che la rete si fermi (SPA)
MAX_ALLEGATI_PER_AVVISO = 10         # documenti scaricati per un singolo avviso
MAX_PAGINE_COLLEGATE = 3             # pagine di portali seguite da un singolo avviso
MAX_DOCUMENTI_SENZA_INDIZI = 3       # documenti presi da una pagina che non nomina A041 accanto ai link
MAX_CARATTERI_PAGINA_COLLEGATA = 15000
MAX_CARATTERI_PAGINA_AVVISO = 7000   # testo della pagina dell'avviso (il modello ne riceve 8000)
MAX_BYTE_JSON = 8 * 1024 * 1024
WP_PER_PAGINA = 100
WP_MAX_PAGINE = 10                   # pagine dell'API REST (da 100 post) lette per categoria
MIM_SELETTORE_ARTICOLO = ".asset-full-content"
MIM_QUERY_RICERCA = ("A041", "A41", "informatica")
MIM_MAX_PAGINE_RICERCA = 8           # pagine (da 10 risultati) della ricerca del sito per query
PROVINCE_IN_PARALLELO = 3

# Link che non si seguono mai (social, mappe, servizi generici).
_DOMINI_DA_NON_SEGUIRE = (
    "facebook.com", "instagram.com", "twitter.com", "x.com", "youtube.com", "youtu.be",
    "linkedin.com", "whatsapp.com", "wa.me", "t.me", "telegram.me", "maps.google.com",
    "goo.gl", "wikipedia.org", "spid.gov.it", "pagopa.gov.it", "normattiva.it",
    "gazzettaufficiale.it", "adobe.com", "get.adobe.com", "wordpress.org",
)
# Link che puntano (probabilmente) a un documento da scaricare.
_RE_LINK_DOCUMENTO = re.compile(
    r"\.(pdf|docx?|odt|rtf|p7m)(?:$|[?#])|/documents/|[?&]download=|/wp-content/uploads/"
    r"|drive\.google\.com/(?:file/|uc\?)|docs\.google\.com/document/|act=downloadFile"
    r"|/sdg2?/Documenti/|view_documento\.php|/download(?:/|$|\?)|[?&]dl=1",
    re.IGNORECASE)
_RE_ARGO_ATTO = re.compile(r"portaleargo\.it/albopretorio/online/#/([A-Za-z0-9]+)/atti/(\d+)")
ARGO_API = "https://generale.portaleargo.it/albopretorio/api/public/atti"


class FonteBloccata(ErroreFonti):
    """Pagina di blocco, captcha o accesso negato: si registra e NON si aggira."""

    def __init__(self, url, motivo):
        super().__init__(f"{url}: {motivo} (non aggirato)")
        self.url = url
        self.motivo = motivo


# Titoli e frasi tipici delle pagine di blocco (WAF, anti-bot, captcha).
def errore_permanente(e):
    """True se riprovare non serve: link rimosso (HTTP 404/410 e altri 4xx), URL non
    valido o non ufficiale, documento troppo grande. Rete, timeout, 5xx, 408/429 e
    blocchi sono invece passeggeri: l'avviso che li subisce va riletto."""
    if isinstance(e, FonteBloccata):
        return False
    testo = str(e)
    m = re.search(r"HTTP (\d{3})\b", testo)
    if m:
        codice = int(m.group(1))
        return 400 <= codice < 500 and codice not in (408, 425, 429)
    return any(x in testo for x in ("URL non valido", "non è un sito ufficiale", "troppo grande"))


_TITOLI_BLOCCO = ("just a moment", "attention required", "access denied", "accesso negato",
                  "403 forbidden", "request rejected", "richiesta respinta", "are you a robot",
                  "security check", "ddos-guard", "captcha", "too many requests")
_FRASI_BLOCCO = ("verify you are human", "verifica di essere umano", "verifica di non essere un robot",
                 "checking your browser", "your access to this site has been limited",
                 "enable javascript and cookies to continue", "request unsuccessful. incapsula",
                 "the requested url was rejected", "sorry, you have been blocked",
                 "please complete the security check", "unusual traffic from your computer",
                 "why have i been blocked", "sei un robot")


def motivo_blocco(status, titolo="", testo=""):
    """Motivo se la risposta è una pagina di blocco/captcha/accesso negato, altrimenti None."""
    if status in (401, 403, 429):
        return {401: "accesso negato (HTTP 401)", 403: "accesso negato (HTTP 403)",
                429: "troppe richieste (HTTP 429)"}[status]
    t = normalizza_testo(titolo)
    if t and any(x in t for x in _TITOLI_BLOCCO):
        return f"pagina di blocco ({tronca(titolo, 60)})"
    corpo = normalizza_testo((testo or "")[:4000])
    if corpo and len(corpo) < 3000 and any(x in corpo for x in _FRASI_BLOCCO):
        return "pagina di verifica anti-robot (captcha)"
    return None


def messaggio_chromium_mancante():
    righe = ["Il browser Chromium di Playwright non è disponibile. Installalo con:",
             f'  "{sys.executable}" -m playwright install chromium']
    if os.name != "nt":
        righe.append(f'e le librerie di sistema che servono (Linux): sudo "{sys.executable}" '
                     "-m playwright install-deps chromium")
    return "\n".join(righe)


@dataclass
class PaginaAperta:
    """Risultato di Browser.apri(): una pagina renderizzata oppure un documento."""
    url: str
    url_finale: str = ""
    status: int = 0
    titolo: str = ""
    html: str = ""
    testo: str = ""                     # testo visibile del contenitore principale
    link: list = field(default_factory=list)     # (testo, href, contesto) nel contenitore
    dati: bytes = None                  # l'URL era un documento (download): i suoi bytes
    content_type: str = ""
    screenshot: bytes = None            # PNG, solo se richiesta e la pagina è quasi vuota


# Testo e link del contenitore principale. Il "contesto" di un link è il testo del
# più grande antenato che contiene al massimo 2 link (la riga della tabella o la
# voce dell'elenco): serve a capire se un allegato riguarda A041.
_JS_ESTRAI_PAGINA = r"""(selettore) => {
  const lung = el => (el && el.innerText ? el.innerText.trim().length : 0);
  let radice = null;
  if (selettore) radice = document.querySelector(selettore);
  if (!radice) {
    const articoli = document.querySelectorAll('article');
    const candidati = [];
    if (articoli.length === 1) candidati.push(articoli[0]);
    for (const s of ['main', '[role=main]', '#main-content', '#content', '.entry-content'])
      candidati.push(document.querySelector(s));
    radice = candidati.find(el => lung(el) >= 150) || document.body;
  }
  const pulisci = t => (t || '').replace(/\s+/g, ' ').trim();
  const contesto = a => {
    let scelto = '';
    let el = a.parentElement;
    for (let i = 0; el && i < 8; i++, el = el.parentElement) {
      if (el.querySelectorAll('a[href]').length > 2) break;
      const t = pulisci(el.innerText);
      if (t.length > 400) break;
      scelto = t;
    }
    return scelto;
  };
  const link = radice ? Array.from(radice.querySelectorAll('a[href]')).map(a => [
    pulisci(a.innerText || a.getAttribute('title') || a.getAttribute('aria-label')).slice(0, 200),
    a.href, contesto(a).slice(0, 400)]) : [];
  return {testo: radice ? radice.innerText : '', link: link, titolo: document.title || ''};
}"""


class Browser:
    """Chromium headless di Playwright, condiviso da tutta l'esecuzione.
    Da usare con `async with Browser(log) as browser:`. Metodi:
      apri(url, selettore=None, schermata=False) -> PaginaAperta
      scarica(url, max_byte) -> (bytes, content_type, url_finale)
      json(url) -> (dati, intestazioni)          (API REST, via context.request)
      screenshot(url) -> PNG
    FonteBloccata per pagine di blocco/captcha/401/403/429, ErroreFonti per gli
    altri errori, ErroreDipendenza (uscita 3) se mancano Playwright o Chromium."""

    def __init__(self, log=None, max_pagine=MAX_PAGINE_BROWSER, max_per_host=MAX_RICHIESTE_PER_HOST):
        self.log = log or logging.getLogger(APP)
        self.max_per_host = max_per_host
        self._semaforo_pagine = asyncio.Semaphore(max_pagine)
        self._semafori_host = {}
        self._lock_host = {}
        self._prossima = {}                 # host -> time.monotonic() della prossima richiesta
        self._pause_extra = {}              # host -> secondi in più (siti delicati)
        self._pw = None
        self._browser = None
        self._contesto = None
        self._Errore = Exception
        self.versione = None
        self.richieste = 0

    async def __aenter__(self):
        await self.avvia()
        return self

    async def __aexit__(self, *exc):
        await self.chiudi()
        return False

    async def avvia(self):
        modulo = importa("playwright.async_api")
        self._Errore = modulo.Error
        try:
            self._pw = await modulo.async_playwright().start()
            self._browser = await self._pw.chromium.launch(headless=True)
        except Exception as e:
            await self.chiudi()
            messaggio = str(e)
            if any(x in messaggio for x in ("Executable doesn't exist", "playwright install",
                                            "missing dependencies", "install-deps")):
                raise ErroreDipendenza(messaggio_chromium_mancante())
            raise ErroreDipendenza(f"Impossibile avviare Chromium ({e.__class__.__name__}: "
                                   f"{tronca(messaggio.strip().splitlines()[0] if messaggio.strip() else '', 200)}).\n"
                                   + messaggio_chromium_mancante())
        self.versione = self._browser.version
        self._contesto = await self._browser.new_context(
            locale="it-IT", timezone_id=FUSO, viewport={"width": 1366, "height": 900},
            accept_downloads=True, extra_http_headers={"Accept-Language": "it-IT,it;q=0.9"})
        self._contesto.set_default_timeout(TIMEOUT_PAGINA_S * 1000)
        await self._contesto.route("**/*", self._filtra_risorse)
        return self

    async def chiudi(self):
        for oggetto, metodo in ((self._contesto, "close"), (self._browser, "close"), (self._pw, "stop")):
            if oggetto is not None:
                with contextlib.suppress(Exception):
                    await getattr(oggetto, metodo)()
        self._contesto = self._browser = self._pw = None

    @staticmethod
    async def _filtra_risorse(route):
        # Si bloccano solo font e audio/video: il resto serve al rendering delle SPA.
        try:
            if route.request.resource_type in ("font", "media"):
                await route.abort()
            else:
                await route.continue_()
        except Exception:
            pass

    def imposta_pausa_extra(self, url_o_host, secondi):
        host = urlparse(url_o_host).hostname if "://" in url_o_host else url_o_host
        if host:
            self._pause_extra[host.lower()] = float(secondi)

    async def user_agent(self):
        pagina = await self._contesto.new_page()
        try:
            return await pagina.evaluate("navigator.userAgent")
        finally:
            await pagina.close()

    @contextlib.asynccontextmanager
    async def _turno(self, url):
        """Cortesia: max richieste per host e pausa fra due richieste allo stesso host."""
        host = (urlparse(url).hostname or "").lower()
        semaforo = self._semafori_host.setdefault(host, asyncio.Semaphore(self.max_per_host))
        lock = self._lock_host.setdefault(host, asyncio.Lock())
        async with semaforo:
            async with lock:
                attesa = self._prossima.get(host, 0) - time.monotonic()
                if attesa > 0:
                    await asyncio.sleep(attesa)
                self._prossima[host] = (time.monotonic() + random.uniform(PAUSA_MIN_S, PAUSA_MAX_S)
                                        + self._pause_extra.get(host, 0.0))
            self.richieste += 1
            yield

    @staticmethod
    def _controlla_url(url):
        if not re.match(r"^https?://", url or "", re.IGNORECASE):
            raise ErroreFonti(f"URL non valido: {tronca(url, 120)}")
        if classifica_url(url) == "vietato":
            raise ErroreFonti(f"{url} non è un sito ufficiale: non lo apro")

    def _errore_rete(self, url, e):
        prima_riga = (str(e).strip().splitlines() or [""])[0]
        return ErroreFonti(f"{url} non raggiungibile ({tronca(prima_riga, 160)})")

    async def _richiesta(self, url, max_byte):
        """GET via context.request (stessi cookie e User-Agent del browser)."""
        self._controlla_url(url)
        async with self._turno(url):
            try:
                r = await self._contesto.request.get(url, timeout=TIMEOUT_HTTP_S * 2000,
                                                     max_redirects=10, fail_on_status_code=False)
            except self._Errore as e:
                raise self._errore_rete(url, e)
            try:
                motivo = motivo_blocco(r.status)
                if motivo:
                    raise FonteBloccata(url, motivo)
                if r.status != 200:
                    raise ErroreFonti(f"HTTP {r.status} da {url}")
                intestazioni = {k.lower(): v for k, v in r.headers.items()}
                with contextlib.suppress(ValueError):
                    if int(intestazioni.get("content-length") or 0) > max_byte:
                        raise ErroreFonti(f"documento troppo grande: {url}")
                try:
                    corpo = await r.body()
                except self._Errore as e:
                    raise self._errore_rete(url, e)
                if len(corpo) > max_byte:
                    raise ErroreFonti(f"documento troppo grande: {url}")
                return corpo, intestazioni, r.url
            finally:
                with contextlib.suppress(Exception):
                    await r.dispose()

    async def scarica(self, url, max_byte=MAX_BYTE_DOCUMENTO):
        """(bytes, content-type, url finale). Segue i redirect (anche i ?download=ID
        di WordPress); Google Drive/Docs passano dall'URL di download diretto."""
        corpo, intestazioni, finale = await self._richiesta(url_scaricabile(url), max_byte)
        return corpo, intestazioni.get("content-type", ""), finale

    async def json(self, url):
        """(dati, intestazioni) di un'API JSON (per esempio /wp-json/wp/v2/...)."""
        corpo, intestazioni, _ = await self._richiesta(url, MAX_BYTE_JSON)
        try:
            return json.loads(decodifica_testo(corpo)), intestazioni
        except ValueError:
            raise ErroreFonti(f"risposta non JSON da {url}")

    async def testo_url(self, url):
        """HTML (o testo) di una pagina SENZA renderizzarla: per le pagine elenco
        generate dal server, più leggero di apri()."""
        corpo, intestazioni, _ = await self._richiesta(url, MAX_BYTE_JSON)
        return decodifica_testo(corpo)

    async def apri(self, url, selettore=None, schermata=False):
        """Apre la pagina nel browser (JavaScript compreso) e restituisce PaginaAperta.
        Se l'URL è un documento (download) restituisce i suoi bytes in .dati."""
        self._controlla_url(url)
        esito = await self._apri_pagina(url, selettore, schermata)
        if esito is None:               # era un download: lo si prende via context.request
            dati, tipo, finale = await self.scarica(url)
            return PaginaAperta(url=url, url_finale=finale, status=200, dati=dati, content_type=tipo)
        return esito

    async def _apri_pagina(self, url, selettore, schermata):
        async with self._semaforo_pagine:
            async with self._turno(url):
                pagina = await self._contesto.new_page()
                try:
                    try:
                        risposta = await pagina.goto(url, wait_until="domcontentloaded",
                                                     timeout=TIMEOUT_PAGINA_S * 1000)
                    except self._Errore as e:
                        if "Download is starting" in str(e):
                            return None
                        raise self._errore_rete(url, e)
                    status = risposta.status if risposta is not None else 0
                    tipo = (risposta.headers.get("content-type", "") if risposta is not None else "")
                    if tipo and not re.search(r"html|text/plain|xml", tipo, re.IGNORECASE):
                        return None     # PDF o altro file mostrato inline: si scarica a parte
                    with contextlib.suppress(Exception):
                        await pagina.wait_for_load_state("networkidle", timeout=ATTESA_RETE_S * 1000)
                    try:
                        estratto = await pagina.evaluate(_JS_ESTRAI_PAGINA, selettore)
                        sorgente = await pagina.content()
                    except self._Errore as e:
                        raise self._errore_rete(url, e)
                    testo = estratto.get("testo") or ""
                    titolo = estratto.get("titolo") or ""
                    motivo = motivo_blocco(status, titolo, testo)
                    if motivo:
                        raise FonteBloccata(url, motivo)
                    if status >= 400:
                        raise ErroreFonti(f"HTTP {status} da {url}")
                    immagine = None
                    if schermata and len(testo.strip()) < PAGINA_QUASI_VUOTA:
                        with contextlib.suppress(Exception):
                            immagine = await pagina.screenshot(type="png")
                    return PaginaAperta(
                        url=url, url_finale=pagina.url, status=status, titolo=titolo, html=sorgente,
                        testo=testo, link=[tuple(x) for x in estratto.get("link") or []],
                        content_type=tipo, screenshot=immagine)
                finally:
                    with contextlib.suppress(Exception):
                        await pagina.close()

    async def screenshot(self, url):
        """Schermata PNG (viewport 1366x900) di una pagina, per la visione."""
        self._controlla_url(url)
        async with self._semaforo_pagine:
            async with self._turno(url):
                pagina = await self._contesto.new_page()
                try:
                    try:
                        await pagina.goto(url, wait_until="domcontentloaded", timeout=TIMEOUT_PAGINA_S * 1000)
                        with contextlib.suppress(Exception):
                            await pagina.wait_for_load_state("networkidle", timeout=ATTESA_RETE_S * 1000)
                        return await pagina.screenshot(type="png")
                    except self._Errore as e:
                        raise self._errore_rete(url, e)
                finally:
                    with contextlib.suppress(Exception):
                        await pagina.close()


# --- Funzioni pure: link, pre-filtro, testo (provate da --autotest) ------------------

def pulisci_html(frammento):
    """Testo di un piccolo frammento HTML (titoli, celle): tag tolti, entità risolte."""
    testo = html.unescape(re.sub(r"<[^>]+>", " ", str(frammento or "")))
    return re.sub(r"\s+", " ", testo.replace("\xa0", " ")).strip()


def host_di(url):
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def tipo_link(href, host_origine=None):
    """'documento', 'pagina' da seguire, oppure None (da ignorare: social, mappe,
    siti vietati, navigazione dello stesso sito di origine)."""
    if not re.match(r"^https?://", href or "", re.IGNORECASE):
        return None
    host = host_di(href)
    if not host or any(host == d or host.endswith("." + d) for d in _DOMINI_DA_NON_SEGUIRE):
        return None
    if classifica_url(href) == "vietato":
        return None
    if _RE_ARGO_ATTO.search(href):
        return "pagina"
    if _RE_LINK_DOCUMENTO.search(href) or re.search(r"\.(jpe?g|png)(?:$|[?#])", href, re.IGNORECASE):
        return "documento"
    if host_origine and host == host_origine:
        return None
    return "pagina"


def priorita_link(testo, href, contesto=""):
    """0 = nomina A041, 1 = sembra un interpello/albo/allegato, 2 = altro."""
    insieme = f"{testo} {contesto} {href}"
    if contiene_a041(insieme):
        return 0
    if re.search(r"interpell|albo|avvis|supplen|bando|allegat|document|scarica|download|link|qui",
                 normalizza_testo(insieme)):
        return 1
    return 2


def documento_vecchio(href, dal):
    """True se l'URL contiene /AAAA/MM/ (upload di WordPress e simili) precedente al
    mese di `dal`: è di un anno scolastico passato."""
    m = re.search(r"/(20\d{2})/(0[1-9]|1[0-2])/", href or "")
    return bool(m and dt.date(int(m.group(1)), int(m.group(2)), 1) < dt.date(dal.year, dal.month, 1))


def estratto_rilevante(testo, massimo):
    """Testo lungo -> inizio della pagina più finestre attorno alle menzioni di A041
    (o di 'informatic'), per non perderle nel troncamento."""
    testo = testo or ""
    if len(testo) <= massimo:
        return testo
    finestre = [(0, 1200)]
    for m in re.finditer(r"(?i)(?<![a-z0-9])a\s*[-–/]?\s*0?\s*41(?![0-9])|informatic", testo):
        finestre.append((max(0, m.start() - 1500), m.end() + 1500))
    unite = []
    for inizio, fine in sorted(finestre):
        if unite and inizio <= unite[-1][1]:
            unite[-1] = (unite[-1][0], max(unite[-1][1], fine))
        else:
            unite.append((inizio, fine))
    return tronca("\n[...]\n".join(testo[a:b] for a, b in unite), massimo)


# Codici e parole che indicano posti di ALTRE classi (per il pre-filtro sul titolo).
_RE_ALTRE_CLASSI = re.compile(
    r"(?<![a-z0-9])(?:[ab](?:-?0?\d{2}|\s?-\s?0?\d{2}|\s0\d{2})|[ab][a-z]\d{2}|[ab][a-z]\d[a-z]"
    r"|[ab]\d[a-z]{2}|eeee|aaaa|adee|adaa|admm|adss|eeil|eehn|aahn)(?![a-z0-9])")
_PAROLE_ALTRI_POSTI = (
    # altri gradi e tipi di posto
    "infanzia", "primaria", "sostegno", "posto comune", "montessori",
    "personale ata", "collaborator scolastic", "assistente tecnico", "assistente amministrativ",
    "dsga", "d s g a", "educator", "direzione didattica", "circolo didattico", "paritari",
    # supplenze brevi (temporanee: escluse comunque) e annullamenti
    "supplenze brevi", "breve e saltuari", "brevi e saltuari", "sino a 10 giorni", "fino a 10 giorni",
    "annullament",
    # altre materie nominate per esteso
    "conversazione in lingua", "religione", "attivita alternativa", "materia alternativa",
    "strumento musicale", "musica", "matematica", "fisica", "chimica", "lettere", "italiano",
    "latino", "greco", "inglese", "francese", "tedesco", "spagnolo", "cinese", "lingua straniera",
    "filosofia", "diritto", "scienze motorie", "geografia", "disegno", "storia dell arte",
)
# Sigle di scuole del primo ciclo (niente A041): IC, DD, CPIA, ovunque nel titolo.
_RE_PRIMO_CICLO = re.compile(r"(?:^| )(?:ic|i c|d d|dd|cpia|c p i a)\d*(?: |$)|(?<!omni)comprensiv")
# Codice meccanografico di una scuola del primo ciclo o di un CPIA (MIIC8AR001, PCEE00400C...).
_RE_MECCANOGRAFICO_PRIMO_CICLO = re.compile(r"(?<![a-z0-9])[a-z]{2}(?:ic|ee|aa|mm|ct)[a-z0-9]{6}(?![a-z0-9])")


def esito_prefiltro(testo):
    """Pre-filtro sul titolo (più l'eventuale riassunto) di un avviso NON ancora aperto:
    'a041' se nomina A041 (o 'informatic'), 'altre_classi' se nomina solo altre
    classi o altri tipi di posto (primaria, sostegno, ATA, istituti comprensivi...),
    'generico' se non dice nulla. Solo 'altre_classi' evita l'apertura."""
    t = testo_per_codici(testo)                     # anche "AO41" -> "a041"
    if not t:
        return "generico"
    if contiene_a041(t):
        return "a041"
    parole = re.sub(r"[^a-z0-9]+", " ", t).strip()
    if _RE_ALTRE_CLASSI.search(t) or _RE_PRIMO_CICLO.search(parole):
        return "altre_classi"
    if any(p in parole for p in _PAROLE_ALTRI_POSTI):
        return "altre_classi"
    if "primo grado" in parole and "secondo grado" not in parole:
        return "altre_classi"
    if any(re.search(r"\d", m.group(0)) for m in _RE_MECCANOGRAFICO_PRIMO_CICLO.finditer(parole)):
        return "altre_classi"
    return "generico"


def riguarda_pescara(testo):
    """True se il testo riguarda la provincia di Pescara (l'ufficio è accorpato con
    Chieti: 'Chieti-Pescara' da solo non basta)."""
    t = normalizza_testo(testo)
    t = re.sub(r"chieti\s*(?:[-–/]|e|ed)\s*pescara", " ", t)
    return bool(re.search(r"(?<![a-z])pescara(?![a-z])|\(pe\)", t))


def altra_provincia_abruzzo(testo):
    t = normalizza_testo(testo)
    return bool(re.search(r"\((?:ch|aq|te)\)|(?<![a-z])(?:chieti|lanciano|vasto|ortona|l aquila|teramo)"
                          r"(?![a-z])", t)) and not riguarda_pescara(testo)


def testo_data_page(sorgente_html):
    """Dati strutturati dell'attributo data-page (portali Inertia, per esempio
    Spaggiari) come righe 'chiave: valore'. Stringa vuota se assente."""
    m = re.search(r'data-page="([^"]+)"', sorgente_html or "")
    if not m:
        return ""
    try:
        dati = json.loads(html.unescape(m.group(1)))
    except ValueError:
        return ""
    righe = []

    def visita(valore, chiave=""):
        if len(righe) > 3000:
            return
        if isinstance(valore, dict):
            for k, v in valore.items():
                if k not in ("auth", "errors", "csrf_token", "ziggy", "flash", "version", "url"):
                    visita(v, k)
        elif isinstance(valore, list):
            for v in valore:
                visita(v, chiave)
        elif isinstance(valore, (str, int, float)) and not isinstance(valore, bool):
            s = re.sub(r"\s+", " ", pulisci_html(valore) if isinstance(valore, str) else str(valore))
            if s:
                righe.append(f"{chiave}: {s}")
    visita(dati.get("props", dati) if isinstance(dati, dict) else dati)
    return tronca("\n".join(righe), 20000)


class _ParserTabelle(HTMLParser):
    """Tabelle di un frammento HTML (solo libreria standard): per ogni tabella il
    testo che la precede ("intestazione") e le righe come liste di celle
    {'testo', 'link'}. Le tabelle annidate finiscono nella cella che le contiene."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tabelle = []
        self._prima = []
        self._profondita = 0
        self._tabella = None
        self._riga = None
        self._cella = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._profondita += 1
            if self._profondita == 1:
                self._tabella = {"intestazione": re.sub(r"\s+", " ", " ".join(self._prima)).strip()[-300:],
                                 "righe": []}
                self._prima = []
            return
        if self._profondita != 1:
            if self._profondita == 0 and tag in ("p", "div", "h1", "h2", "h3", "h4", "br", "li"):
                self._prima.append(" ")
            if tag == "a" and self._cella is not None:
                href = dict(attrs).get("href")
                if href:
                    self._cella["link"].append(html.unescape(href))
            return
        if tag == "tr":
            self._riga = []
        elif tag in ("td", "th"):
            self._cella = {"testo": "", "link": []}
        elif tag == "a" and self._cella is not None:
            href = dict(attrs).get("href")
            if href:
                self._cella["link"].append(html.unescape(href))
        elif tag == "br" and self._cella is not None:
            self._cella["testo"] += " "

    def handle_endtag(self, tag):
        if tag == "table":
            if self._profondita == 1 and self._tabella is not None:
                self._chiudi_riga()
                self.tabelle.append(self._tabella)
                self._tabella = None
            self._profondita = max(0, self._profondita - 1)
            return
        if self._profondita != 1:
            return
        if tag in ("td", "th"):
            self._chiudi_cella()
        elif tag == "tr":
            self._chiudi_riga()

    def _chiudi_cella(self):
        if self._cella is not None and self._riga is not None:
            self._cella["testo"] = re.sub(r"\s+", " ", self._cella["testo"].replace("\xa0", " ")).strip()
            self._riga.append(self._cella)
        self._cella = None

    def _chiudi_riga(self):
        self._chiudi_cella()
        if self._riga is not None and self._tabella is not None and self._riga:
            self._tabella["righe"].append(self._riga)
        self._riga = None

    def handle_data(self, data):
        if self._profondita == 0:
            self._prima.append(data)
            if len(self._prima) > 400:
                self._prima = self._prima[-200:]
        elif self._cella is not None:
            self._cella["testo"] += data


def tabelle_html(frammento):
    parser = _ParserTabelle()
    parser.feed(frammento or "")
    parser.close()
    return parser.tabelle


def _colonna_da_intestazione(nome):
    n = normalizza_testo(nome)
    if n.startswith("data"):
        return "data"
    if "scuola" in n or "istituto" in n or "istituzione" in n:
        return "scuola"
    if "cdc" in n or "classe" in n or "concorso" in n:
        return "cdc"
    if "tipo" in n or "posto" in n:
        return "tipo_posto"
    if "link" in n or "collegament" in n or "avviso" in n:
        return "link"
    return None


def righe_interpelli(tabella, colonne_predefinite=None, base=None):
    """Righe della tabella USP come dizionari: data (date), data_testo, scuola, cdc,
    tipo_posto, link (primo link della colonna Link, o della riga), testo_riga.
    Le colonne si riconoscono dall'intestazione; in mancanza valgono quelle date."""
    righe = tabella.get("righe") or []
    mappa, inizio = None, 0
    for i, riga in enumerate(righe[:3]):
        nomi = [_colonna_da_intestazione(c["testo"]) for c in riga]
        if "data" in nomi and "scuola" in nomi:
            mappa = {}
            for j, nome in enumerate(nomi):
                if nome:
                    mappa.setdefault(nome, j)
            inizio = i + 1
            break
    if mappa is None:
        mappa = {nome: j for j, nome in enumerate(colonne_predefinite or [])}
    uscita = []
    for riga in righe[inizio:]:
        if not any(c["testo"] or c["link"] for c in riga):
            continue

        def cella(nome):
            j = mappa.get(nome)
            return riga[j] if j is not None and j < len(riga) else {"testo": "", "link": []}
        link = cella("link")["link"] or [h for c in riga for h in c["link"]]
        link = [_url_http(h, base) for h in link]
        link = [h for h in link if h]
        uscita.append({
            "data": parse_data_it(cella("data")["testo"]),
            "data_testo": cella("data")["testo"],
            "scuola": cella("scuola")["testo"],
            "cdc": cella("cdc")["testo"],
            "tipo_posto": cella("tipo_posto")["testo"],
            "link": link[0] if link else None,
            "testo_riga": " | ".join(c["testo"] for c in riga),
        })
    return uscita


def intestazione_dell_anno(intestazione, anno):
    """True se il testo prima della tabella nomina l'a.s. `anno` (2026/2027, 2026/27, 2026-27)."""
    t = normalizza_testo(intestazione)
    return bool(re.search(rf"{anno[0]}\s*[/\-–]\s*(?:{anno[1]}|{str(anno[1])[-2:]})(?!\d)", t))


def avvisi_da_righe(righe, provincia, dal, url_pagina):
    """Solo le righe A041 (pre-filtro sulla colonna CdC) dell'a.s. -> Avviso da aprire.
    La chiave della cache è la riga (lo stesso link può servire a più interpelli)."""
    avvisi = []
    for r in righe:
        codice, _ = normalizza_cdc(r["cdc"])
        if codice != CLASSE_A041["codice"]:
            continue
        if r["data"] and r["data"] < dal:
            continue
        contesto = (f"Riga della tabella degli interpelli dell'Ufficio scolastico di {provincia['nome']}: "
                    f"data {r['data_testo'] or 'non indicata'}, scuola {r['scuola'] or 'non indicata'}, "
                    f"classe di concorso {r['cdc']}"
                    + (f", tipo posto {r['tipo_posto']}" if r["tipo_posto"] else "") + ".")
        chiave = f"{url_pagina}#riga-{hash_testo(r['testo_riga'] + '|' + (r['link'] or ''))[:16]}"
        avvisi.append(Avviso(url=r["link"] or url_pagina, provincia=provincia["sigla"],
                             titolo=f"{r['scuola']} - {r['cdc']}".strip(" -"), contesto=contesto,
                             data_pubblicazione=r["data"], url_padre=url_pagina, metodo="tabella",
                             chiave_cache=chiave, riassunto=r["testo_riga"]))
    return avvisi


def scegli_categoria_anno(categorie, anno_inizio):
    """Id della categoria WordPress degli interpelli dell'a.s. che inizia in
    `anno_inizio` (slug o nome come 2026-27, 2026-2027, 202627), oppure None."""
    for c in categorie or []:
        testo = f"{c.get('slug', '')} {c.get('name', '')}"
        if "interpell" not in normalizza_testo(testo):
            continue
        for m in re.finditer(r"(20\d{2})\s*[-_/]?\s*(?:20)?(\d{2})(?!\d)", testo):
            if int(m.group(1)) == anno_inizio and int(m.group(2)) == (anno_inizio + 1) % 100:
                return c.get("id")
    return None


def scegli_pagina_interpelli(pagine):
    """Pagina WordPress 'Interpelli docenti' corrente: fra quelle che nominano
    interpelli e docenti, preferisce i titoli senza anno/data e la modifica più recente."""
    candidate = []
    for p in pagine or []:
        titolo = normalizza_testo(pulisci_html((p.get("title") or {}).get("rendered")))
        if "interpell" in titolo and "docent" in titolo:
            senza_anno = not re.search(r"20\d{2}", titolo)
            candidate.append((senza_anno, str(p.get("modified") or ""), p.get("id")))
    return max(candidate)[2] if candidate else None


def titolo_wp(oggetto):
    return pulisci_html(((oggetto or {}).get("title") or {}).get("rendered"))


class _ParserLink(HTMLParser):
    """Link di un frammento HTML con testo e contesto (il blocco che li contiene)."""
    _BLOCCHI = ("p", "li", "td", "th", "tr", "div", "h1", "h2", "h3", "h4", "h5", "h6", "figure")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.link = []
        self._blocchi = []          # [testo, indici dei link]
        self._aperto = None         # [href, testo]

    def handle_starttag(self, tag, attrs):
        if tag in self._BLOCCHI:
            self._blocchi.append(["", []])
        elif tag == "a":
            self._aperto = [dict(attrs).get("href"), ""]

    def handle_endtag(self, tag):
        if tag == "a" and self._aperto is not None:
            href, testo = self._aperto
            self._aperto = None
            if href:
                self.link.append([re.sub(r"\s+", " ", testo).strip(), html.unescape(href), ""])
                if self._blocchi:
                    self._blocchi[-1][1].append(len(self.link) - 1)
        elif tag in self._BLOCCHI and self._blocchi:
            testo, indici = self._blocchi.pop()
            contesto = re.sub(r"\s+", " ", testo).strip()
            senza_contesto = []
            for i in indici:
                if contesto:
                    self.link[i][2] = contesto[:400]
                else:
                    senza_contesto.append(i)
            if self._blocchi:
                self._blocchi[-1][0] += " " + testo
                self._blocchi[-1][1].extend(senza_contesto)

    def handle_data(self, data):
        if self._aperto is not None:
            self._aperto[1] += data
        if self._blocchi:
            self._blocchi[-1][0] += data


def link_da_html(frammento, base):
    """[(testo, href assoluto, contesto)] dei link di un frammento HTML (senza doppioni)."""
    parser = _ParserLink()
    parser.feed(frammento or "")
    parser.close()
    uscita, visti = [], set()
    for testo, href, contesto in parser.link:
        assoluto = _url_http(href, base)
        if assoluto and assoluto not in visti:
            visti.add(assoluto)
            uscita.append((testo, assoluto, contesto or testo))
    return uscita


# --- Portale MIM (Liferay) -----------------------------------------------------

_RE_MIM_ARTICOLO = re.compile(r'<article\b[^>]*class="[^"]*\barticle\b[^"]*"[^>]*>(.*?)</article>',
                              re.S | re.I)
_RE_MIM_MESE = re.compile(r'<a\b[^>]*href="([^"]*[?&](?:amp;)?p_r_p_categoryIds=(\d+)[^"]*)"[^>]*>(.*?)</a>',
                          re.S | re.I)


def normalizza_url_mim(url):
    """Gli URL '/asset_publisher/.../content/...' portano una lunga query di redirect:
    la si toglie (la pagina è la stessa) per avere una chiave stabile."""
    url = url.split("#")[0]
    if "/asset_publisher/" in url and "/content/" in url:
        return url.split("?")[0]
    return url


def estrai_mesi_mim(sorgente, base):
    """[(anno, mese, url)] dal filtro per data della pagina interpelli, dal più recente.
    Portato da legacy/scraper.py estrai_mesi: i link hanno come testo un anno o un
    mese e l'anno precede i suoi mesi."""
    anno, visti, mesi = None, set(), []
    for m in _RE_MIM_MESE.finditer(sorgente or ""):
        testo = pulisci_html(m.group(3)).lower()
        if re.fullmatch(r"(?:19|20)\d{2}", testo):
            anno = int(testo)
            continue
        numero = MESI.get(testo)
        if numero and anno and m.group(2) not in visti:
            visti.add(m.group(2))
            mesi.append((anno, numero, urljoin(base, html.unescape(m.group(1)))))
    mesi.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return mesi


def estrai_articoli_mim(sorgente, base):
    """Articoli di una vista elenco del MIM: [{url, titolo, riassunto, data}]."""
    articoli = []
    for blocco in _RE_MIM_ARTICOLO.findall(sorgente or ""):
        link = re.search(r'<h3[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', blocco, re.S | re.I)
        if not link:
            continue
        data = re.search(r'class="article_data"[^>]*>(.*?)<', blocco, re.S)
        riassunto = re.search(r"</h3>\s*<p[^>]*>(.*?)</p>", blocco, re.S | re.I)
        articoli.append({
            "url": normalizza_url_mim(urljoin(base, html.unescape(link.group(1)))),
            "titolo": pulisci_html(link.group(2)),
            "riassunto": pulisci_html(riassunto.group(1)) if riassunto else "",
            "data": parse_data_it(pulisci_html(data.group(1))) if data else None,
        })
    return articoli


def url_ricerca_mim(slug, query, inizio=0):
    """Risorsa JSON della ricerca del sito MIM (quella che la pagina /ricerca chiama via XHR)."""
    from urllib.parse import quote
    return (f"{MIM_BASE}/web/{slug}/ricerca?p_p_id=gsearchportlet&p_p_lifecycle=2&p_p_state=normal"
            f"&p_p_mode=view&p_p_resource_id=get_search_results&p_p_cacheability=cacheLevelPage"
            f"&q={quote(query)}&scope=this-site" + (f"&start={inizio}" if inizio else ""))


def articoli_da_ricerca_mim(dati, slug):
    """Voci della ricerca del sito MIM che sembrano interpelli della provincia `slug`."""
    uscita = []
    for voce in (dati or {}).get("items") or []:
        url = str(voce.get("link") or "")
        if f"/web/{slug}/" not in url or not ("/-/" in url or "/asset_publisher/" in url):
            continue
        titolo = pulisci_html(voce.get("title_raw") or voce.get("title"))
        riassunto = pulisci_html(voce.get("description"))
        testo = normalizza_testo(f"{titolo} {riassunto}")
        if not contiene_a041(testo) or not re.search(
                r"interpell|supplen|incaric|docent|posto|cattedr|cdc|classe di concorso|ore", testo):
            continue
        uscita.append({"url": normalizza_url_mim(url), "titolo": titolo, "riassunto": riassunto,
                       "data": parse_data_it(voce.get("date"))})
    return uscita


def articoli_da_sitemap(xml, slug, dal):
    """Articoli '/web/<slug>/-/...' (solo italiano) di una sitemap Liferay con lastmod
    >= dal. Titolo provvisorio ricavato dallo slug (serve al pre-filtro)."""
    articoli, visti = [], set()
    for blocco in re.findall(r"<url>(.*?)</url>", xml or "", re.S):
        loc = re.search(r"<loc>(.*?)</loc>", blocco, re.S)
        if not loc:
            continue
        url = normalizza_url_mim(html.unescape(loc.group(1).strip()))
        if f"/web/{slug}/-/" not in url or "/en/web/" in url or url in visti:
            continue
        modifica = re.search(r"<lastmod>(.*?)</lastmod>", blocco)
        data = da_iso(modifica.group(1)) if modifica else None
        if data and data < dal:
            continue
        visti.add(url)
        titolo = re.sub(r"[-_]+", " ", url.rsplit("/-/", 1)[-1]).strip()
        articoli.append({"url": url, "titolo": titolo, "riassunto": "", "data": data, "da_sitemap": True})
    return articoli


def data_articolo_mim(sorgente):
    """Data di pubblicazione dalla pagina di un articolo MIM (riga 'Giovedì, 24 settembre 2026')."""
    m = re.search(r'class="post-data-print"[^>]*>\s*<p[^>]*>(.*?)</p>', sorgente or "", re.S)
    return parse_data_it(pulisci_html(m.group(1))) if m else None


# --- Adattatori --------------------------------------------------------------------

LIMITE_DOCUMENTI_AVVISO = MAX_ALLEGATI_PER_AVVISO + 2 * MAX_PAGINE_COLLEGATE


@dataclass
class Collegamento:
    """Una pagina (o un documento) raggiunta da un link: testo renderizzato, allegati scelti."""
    url: str
    titolo: str = ""
    testo: str = ""
    html: str = ""
    documenti: list = field(default_factory=list)
    link: list = field(default_factory=list)
    screenshot: bytes = None


class Fonte:
    """Base degli adattatori di una provincia.
      elenca_avvisi(dal) -> [Avviso] dell'a.s. (titolo, data, riassunto) SENZA LLM
      da_aprire(avviso)  -> False se il pre-filtro sul titolo lo esclude
      apri_avviso(avviso) -> lo stesso Avviso con testo renderizzato, allegati e pagine
                             dei portali collegati; None se aperto risulta fuori ambito.
    Questa classe base sa aprire un URL qualunque (usata da --analizza-url)."""

    def __init__(self, ctx, provincia, browser, risultato):
        self.ctx = ctx
        self.provincia = provincia
        self.sigla = provincia.get("sigla") or "-"
        self.par = provincia.get("parametri") or {}
        self.browser = browser
        self.risultato = risultato
        self.log = ctx.log or logging.getLogger(APP)
        self.dal = inizio_periodo_anno(ctx.anno)
        self.statistiche = risultato.statistiche_province.setdefault(self.sigla, {})
        # Impostati da analizza_da_fonte per l'avviso in apertura (uno alla volta).
        self._mancanti = None           # lista Avviso.mancanti
        self._tempo_interrotto = False  # apertura interrotta dal tempo massimo
        if self.par.get("pausa_extra_s"):
            browser.imposta_pausa_extra(self.par.get("base") or self.par.get("url") or "",
                                        self.par["pausa_extra_s"])

    # -- contatori, note e blocchi --

    def conta(self, chiave, n=1):
        self.statistiche[chiave] = self.statistiche.get(chiave, 0) + n

    def nota(self, testo):
        voce = (self.sigla, testo)
        if voce not in self.risultato.note_fonti:
            self.risultato.note_fonti.append(voce)
            self.log.info("%s: %s", self.sigla, testo)

    def bloccata(self, errore):
        voce = (self.sigla, errore.url, errore.motivo)
        if voce not in self.risultato.fonti_bloccate:
            self.risultato.fonti_bloccate.append(voce)
        self.log.warning("%s: fonte BLOCCATA %s: %s (non la aggiro).", self.sigla, errore.url,
                         errore.motivo)
        if self.ctx.conn is not None:
            registra_fonte(self.ctx.conn, errore.url, "bloccato", tipo="pagina", provincia=self.sigla,
                           dettaglio=errore.motivo, esecuzione_id=self.ctx.esecuzione_id)

    def mancante(self, url, errore):
        """Un allegato o una pagina collegata non letti. Gli errori passeggeri e i
        blocchi finiscono in Avviso.mancanti (l'avviso sarà riletto); quelli permanenti
        (404, 410...) no."""
        motivo = errore.motivo if isinstance(errore, FonteBloccata) else str(errore)
        self.log.info("%s: non letto %s: %s", self.sigla, url, tronca(motivo, 200))
        if errore_permanente(errore) or self._mancanti is None:
            return
        voce = (url, tronca(motivo, 200))
        if voce not in self._mancanti:
            self._mancanti.append(voce)

    def interrotto_per_tempo(self):
        """True (e lo segna) se il tempo massimo è finito: l'apertura dell'avviso in
        corso resta incompleta e l'avviso non va registrato."""
        if self.ctx.tempo_scaduto():
            self._tempo_interrotto = True
            return True
        return False

    # -- interfaccia degli adattatori --

    async def elenca_avvisi(self, dal):
        raise NotImplementedError("questa fonte non sa elencare gli avvisi")

    def da_aprire(self, avviso):
        return esito_prefiltro(f"{avviso.titolo} {avviso.riassunto}") != "altre_classi"

    async def apri_avviso(self, avviso):
        col = await self.leggi_collegamento(avviso.url, schermata=True, tutti=True)
        self._riempi(avviso, col)
        host = host_di(avviso.url)
        await self.espandi(avviso, [l for l in col.link if tipo_link(l[1], host) == "pagina"])
        return avviso

    # -- strumenti comuni --

    def _riempi(self, avviso, col):
        """L'avviso prende testo, allegati e schermata della pagina letta."""
        avviso.testo = estratto_rilevante(col.testo, MAX_CARATTERI_PAGINA_AVVISO)
        avviso.titolo = avviso.titolo or col.titolo
        avviso.documenti.extend(col.documenti)
        avviso.screenshot = col.screenshot
        if not avviso.data_pubblicazione and col.html:
            avviso.data_pubblicazione = data_pubblicazione_da_html(col.html, avviso.url)

    async def documenti_da_link(self, link, limite, tutti=False, gia=None):
        """Scarica i documenti di una lista di link (testo, href, contesto).
        tutti=True: allegati dell'avviso stesso, presi tutti (prima quelli su A041).
        tutti=False: pagina di un portale/albo: solo quelli che nominano A041 accanto
        al link (o nel nome del file) e non di anni passati; se nessuno la nomina, tutti
        solo se sono pochi (MAX_DOCUMENTI_SENZA_INDIZI)."""
        candidati, visti = [], set()
        for testo, href, contesto in link:
            if href not in visti:
                visti.add(href)
                candidati.append((testo, href, contesto))
        if tutti:
            candidati.sort(key=lambda l: priorita_link(*l))
        else:
            candidati = [l for l in candidati if not documento_vecchio(l[1], self.dal)]

            def nome_file(href):
                return re.sub(r"[-_+]|%20", " ", Path(urlparse(href).path).name)
            indizi = [l for l in candidati if a041_esplicita(f"{l[0]} {l[2]} {nome_file(l[1])}")]
            candidati = indizi or (candidati if len(candidati) <= MAX_DOCUMENTI_SENZA_INDIZI else [])
        hash_visti = set(gia or [])
        documenti = []
        for testo, href, _ in candidati:
            if len(documenti) >= limite or self.interrotto_per_tempo():
                break
            try:
                dati, _, finale = await self.browser.scarica(href)
            except FonteBloccata as e:
                self.bloccata(e)
                self.mancante(href, e)
                continue
            except ErroreFonti as e:
                self.mancante(href, e)
                continue
            if tipo_da_magic(dati) == "html":
                continue            # il link portava a una pagina, non a un documento
            impronta = hash_testo(dati)
            if impronta in hash_visti:
                continue            # stesso file raggiunto da due link (?download=ID e URL diretto)
            hash_visti.add(impronta)
            nome = testo if testo and len(testo) <= 150 else Path(urlparse(finale or href).path).name
            documenti.append(Documento(url=href, dati=dati, nome=nome or "allegato"))
        return documenti

    async def leggi_collegamento(self, url, schermata=False, tutti=False, profondita=1):
        """Apre un link (portale della scuola, albo, pagina con allegati, documento) e
        restituisce un Collegamento. Albo Argo: API pubblica dell'atto. Portali
        Inertia (Spaggiari): anche i dati dell'attributo data-page. Con profondita=1
        segue fino a 2 pagine di dettaglio il cui link nomina A041."""
        m = _RE_ARGO_ATTO.search(url)
        if m:
            return await self._leggi_argo(url, m.group(2))
        pagina = await self.browser.apri(url, schermata=schermata)
        if pagina.dati is not None:
            nome = Path(urlparse(pagina.url_finale or url).path).name or "documento"
            return Collegamento(url=url, titolo=nome,
                                documenti=[Documento(url=url, dati=pagina.dati, nome=nome)])
        testo = pagina.testo or ""
        strutturati = testo_data_page(pagina.html)
        if strutturati and contiene_a041(strutturati) and not contiene_a041(testo):
            testo += "\n\n[dati strutturati del portale]\n" + strutturati
        col = Collegamento(url=url, titolo=pagina.titolo, testo=testo, html=pagina.html,
                           link=pagina.link, screenshot=pagina.screenshot)
        link_documenti = [l for l in pagina.link if tipo_link(l[1]) == "documento"]
        col.documenti = await self.documenti_da_link(link_documenti, MAX_ALLEGATI_PER_AVVISO, tutti=tutti)
        if profondita > 0:
            dettagli, visti = [], {url, pagina.url_finale}
            for testo_link, href, contesto in pagina.link:
                if (href not in visti and tipo_link(href) == "pagina"
                        and a041_esplicita(f"{testo_link} {contesto}")
                        and not documento_vecchio(href, self.dal)):
                    visti.add(href)
                    dettagli.append(href)
            for href in dettagli[:2]:
                sotto = await self._collegamento_sicuro(href, profondita=0)
                if sotto is not None:
                    self._aggiungi_collegamento_a(col.documenti, sotto)
        return col

    async def _leggi_argo(self, url, id_atto):
        """Albo pretorio Argo (SPA): dati dell'atto e allegati dall'API pubblica usata
        dalla pagina stessa."""
        dati, _ = await self.browser.json(f"{ARGO_API}/online/{id_atto}")
        if not isinstance(dati, dict):
            raise ErroreFonti(f"risposta inattesa dall'albo Argo per {url}")
        campi = (("Scuola", dati.get("enteDenominazione")), ("Oggetto", dati.get("descrizione")),
                 ("Numero", dati.get("numRegistroAnno")), ("Data di pubblicazione", dati.get("dataPubblicazione")),
                 ("Fine pubblicazione", dati.get("dataArchiviazioneEffettiva")
                  or dati.get("dataArchiviazioneOriginale")),
                 ("Protocollo", dati.get("protocollo")), ("Annullato", "sì" if dati.get("annullato") else None))
        testo = "Atto dell'albo pretorio (Argo)\n" + "\n".join(f"{k}: {v}" for k, v in campi if v)
        documenti = []
        for allegato in (dati.get("allegati") or [])[:MAX_ALLEGATI_PER_AVVISO]:
            uuid = allegato.get("uuid") if isinstance(allegato, dict) else None
            if not uuid:
                continue
            try:
                firmato, _ = await self.browser.json(f"{ARGO_API}/allegati/{uuid}")
                if not (isinstance(firmato, str) and firmato.startswith("https://")):
                    continue
                corpo, _, _ = await self.browser.scarica(firmato)
            except FonteBloccata as e:
                self.bloccata(e)
                self.mancante(f"{url} (allegato {allegato.get('nome') or uuid})", e)
                continue
            except ErroreFonti as e:
                self.mancante(f"{url} (allegato {allegato.get('nome') or uuid})", e)
                continue
            documenti.append(Documento(url=url, dati=corpo, nome=allegato.get("nome") or "allegato"))
        return Collegamento(url=url, titolo=dati.get("descrizione") or "", testo=testo, documenti=documenti)

    async def _collegamento_sicuro(self, url, **opzioni):
        """leggi_collegamento senza propagare gli errori della singola pagina."""
        try:
            return await self.leggi_collegamento(url, **opzioni)
        except FonteBloccata as e:
            self.bloccata(e)
            self.mancante(url, e)
        except (ErroreDipendenza, asyncio.CancelledError):
            raise
        except ErroreFonti as e:
            self.mancante(url, e)
        except Exception as e:
            self.log.warning("%s: collegamento %s non letto: %s: %s", self.sigla, url,
                             e.__class__.__name__, tronca(str(e), 200))
            self.mancante(url, ErroreFonti(f"{e.__class__.__name__}: {tronca(str(e), 150)}"))
        return None

    @staticmethod
    def _aggiungi_collegamento_a(documenti, col):
        """Aggiunge a `documenti` il testo della pagina collegata (come documento di
        testo) e i suoi allegati, senza doppioni e senza superare il limite."""
        visti = {d.hash or hash_testo(d.dati or b"") for d in documenti}
        nuovi = []
        if col.testo.strip():
            nuovi.append(Documento(url=col.url, tipo="testo",
                                   dati=estratto_rilevante(col.testo, MAX_CARATTERI_PAGINA_COLLEGATA).encode("utf-8"),
                                   nome=f"pagina collegata: {tronca(col.titolo or col.url, 100)}"))
        nuovi.extend(col.documenti)
        for d in nuovi:
            impronta = d.hash or hash_testo(d.dati or b"")
            if len(documenti) >= LIMITE_DOCUMENTI_AVVISO:
                break
            if impronta not in visti:
                visti.add(impronta)
                documenti.append(d)

    async def espandi(self, avviso, link):
        """Allegati dell'avviso e pagine dei portali collegate dal suo contenuto (non ci
        si ferma alla pagina di atterraggio). `link`: [(testo, href, contesto)]."""
        host = host_di(avviso.url)
        documenti, pagine, visti = [], [], {avviso.url}
        for testo, href, contesto in link:
            if href in visti:
                continue
            visti.add(href)
            tipo = tipo_link(href, host)
            if tipo == "documento":
                documenti.append((testo, href, contesto))
            elif tipo == "pagina":
                pagine.append((testo, href, contesto))
        spazio = MAX_ALLEGATI_PER_AVVISO - len(avviso.documenti)
        if documenti and spazio > 0:
            avviso.documenti.extend(await self.documenti_da_link(
                documenti, spazio, tutti=True, gia=[d.hash or hash_testo(d.dati or b"") for d in avviso.documenti]))
        pagine.sort(key=lambda l: priorita_link(*l))
        for testo, href, contesto in pagine[:MAX_PAGINE_COLLEGATE]:
            if self.interrotto_per_tempo():
                break
            col = await self._collegamento_sicuro(href)
            if col is not None:
                self.conta("pagine_collegate")
                self._aggiungi_collegamento_a(avviso.documenti, col)


class FonteMIM(Fonte):
    """Portale MIM (Liferay) degli uffici lombardi. Elenco: viste mensili (filtro per
    data) dal luglio dell'a.s., con titolo, data e riassunto. Ogni vista mostra al
    massimo 200 articoli e il portale NON ha paginazione (verificato il 24/09/2026: il
    parametro _cur dell'asset publisher è ignorato, _delta è tagliato a 200): per i mesi
    "pieni" l'elenco completo viene dalla sitemap Liferay della pagina (URL + data di
    modifica; il titolo si legge aprendo l'articolo). Se la sitemap manca si ripiega
    sulla ricerca del sito (parziale: non indicizza i riassunti) e la copertura è
    dichiarata PARZIALE. Apertura: contenuto dell'articolo, allegati /documents/ e
    pagine dei portali delle scuole collegate."""

    async def elenca_avvisi(self, dal):
        url = self.par["url"]
        indice = await self.browser.testo_url(url)
        mesi = [(a, n, u) for a, n, u in estrai_mesi_mim(indice, url)
                if dt.date(dal.year, dal.month, 1) <= dt.date(a, n, 1) <= self.ctx.oggi]
        trovati, sature = {}, []
        if mesi:
            for anno, mese, url_mese in mesi:
                articoli = estrai_articoli_mim(await self.browser.testo_url(url_mese), url)
                self.conta("viste_lette")
                if len(articoli) >= MIM_MAX_ARTICOLI_VISTA:
                    sature.append(f"{mese:02d}/{anno}")
                for a in articoli:
                    trovati.setdefault(a["url"], a)
        else:
            articoli = estrai_articoli_mim(indice, url)
            if not articoli:
                raise ErroreFonti(f"nessun articolo né filtro per mese in {url} (struttura cambiata?)")
            for a in articoli:
                trovati.setdefault(a["url"], a)
            date = [a["data"] for a in articoli if a["data"]]
            if len(articoli) >= MIM_MAX_ARTICOLI_VISTA and date and min(date) > dal:
                sature.append("pagina principale")
        if sature:
            self.statistiche["viste_sature"] = sature
            await self._completa(indice, sature, trovati, dal)
        avvisi = []
        for a in trovati.values():
            if a["data"] and a["data"] < dal:
                continue
            avvisi.append(Avviso(url=a["url"], provincia=self.sigla, titolo=a["titolo"],
                                 riassunto=a["riassunto"], data_pubblicazione=a["data"], url_padre=url,
                                 dati_fonte={"da_sitemap": True} if a.get("da_sitemap") else {}))
        avvisi.sort(key=lambda x: x.data_pubblicazione or dal, reverse=True)
        return avvisi

    async def _completa(self, indice, sature, trovati, dal):
        """Viste piene (200 articoli, nessuna paginazione): l'elenco completo degli
        articoli si prende dalla sitemap del sito; se non c'è, dalla ricerca del sito
        (parziale: legge il testo degli articoli, non i riassunti né gli allegati)."""
        viste = ", ".join(sature)
        metodo, extra = None, []
        for nome, funzione in (("sitemap", self._articoli_sitemap), ("ricerca", self._ricerca_sito)):
            try:
                extra = await funzione(indice, dal)
                metodo = nome
                break
            except FonteBloccata as e:
                self.bloccata(e)
            except ErroreFonti as e:
                self.log.info("%s: %s non disponibile: %s", self.sigla, nome, e)
        aggiunti = 0
        for a in extra:
            if a["url"] not in trovati:
                trovati[a["url"]] = a
                aggiunti += 1
        self.conta(f"da_{metodo or 'nessuno'}", aggiunti)
        limite = f"la vista {viste} mostra solo gli ultimi {MIM_MAX_ARTICOLI_VISTA} articoli (il portale non ha paginazione)"
        if metodo == "sitemap":
            self.nota(f"{limite}: elenco completato con la sitemap del sito ({aggiunti} articoli in più)")
        elif metodo == "ricerca":
            _copertura_parziale(self.risultato, self.sigla,
                                f"{limite} e la sitemap non è disponibile: gli articoli più vecchi sono "
                                f"cercati solo con la ricerca del sito ({', '.join(MIM_QUERY_RICERCA)}), che "
                                f"non legge riassunti e allegati ({aggiunti} articoli in più)")
        else:
            _copertura_parziale(self.risultato, self.sigla,
                                f"{limite}; sitemap e ricerca del sito non disponibili: gli articoli più "
                                "vecchi non sono stati letti")

    async def _articoli_sitemap(self, indice, dal):
        """Articoli della pagina interpelli dalla sitemap Liferay del sito
        (sitemap.xml?groupId=G -> sitemap della pagina p_l_id=P), con lastmod >= dal."""
        gruppo = re.search(r"getScopeGroupId:\s*function\(\)\s*\{\s*return\s*'(\d+)'", indice)
        plid = (re.search(r"getPlid:\s*function\(\)\s*\{\s*return\s*'(\d+)'", indice)
                or re.search(r"[?&]p_l_id=(\d+)", indice))
        if not (gruppo and plid):
            raise ErroreFonti("identificativi della pagina non trovati: sitemap non raggiungibile")
        elenco = await self.browser.testo_url(f"{MIM_BASE}/sitemap.xml?groupId={gruppo.group(1)}")
        indirizzi = [html.unescape(x.strip()) for x in re.findall(r"<loc>(.*?)</loc>", elenco, re.S)]
        pagina = next((u for u in indirizzi if re.search(rf"[?&]p_l_id={plid.group(1)}(?:&|$)", u)), None)
        if not pagina:
            raise ErroreFonti("la pagina degli interpelli non compare nella sitemap del sito")
        articoli = articoli_da_sitemap(await self.browser.testo_url(pagina), self.par["slug"], dal)
        if not articoli:
            raise ErroreFonti("sitemap senza articoli dell'anno scolastico")
        return articoli

    async def _ricerca_sito(self, indice, dal):
        slug = self.par["slug"]
        uscita = []
        for query in MIM_QUERY_RICERCA:
            inizio = 0
            for _ in range(MIM_MAX_PAGINE_RICERCA):
                dati, _ = await self.browser.json(url_ricerca_mim(slug, query, inizio))
                if not isinstance(dati, dict):
                    raise ErroreFonti("risposta inattesa dalla ricerca del sito")
                uscita += [a for a in articoli_da_ricerca_mim(dati, slug) if not a["data"] or a["data"] >= dal]
                totale = int(((dati.get("meta") or {}).get("totalHits")) or 0)
                inizio += 10
                if not dati.get("items") or inizio >= totale:
                    break
        return uscita

    async def apri_avviso(self, avviso):
        pagina = await self.browser.apri(avviso.url, selettore=MIM_SELETTORE_ARTICOLO, schermata=True)
        if pagina.dati is not None:
            avviso.documenti.append(Documento(url=avviso.url, dati=pagina.dati, nome="documento"))
            return avviso
        avviso.testo = estratto_rilevante(pagina.testo, MAX_CARATTERI_PAGINA_AVVISO)
        avviso.data_pubblicazione = data_articolo_mim(pagina.html) or avviso.data_pubblicazione
        avviso.screenshot = pagina.screenshot
        if avviso.dati_fonte.get("da_sitemap"):
            # Dalla sitemap si conoscevano solo URL e data di modifica.
            righe = [r.strip() for r in pagina.testo.splitlines() if r.strip()]
            avviso.titolo = righe[0] if righe else avviso.titolo
            if avviso.data_pubblicazione and avviso.data_pubblicazione < self.dal:
                avviso.dati_fonte["fuori_ambito"] = "articolo di un anno scolastico precedente"
                return None
        # Seconda passata del pre-filtro sul testo dell'articolo (titolo, riassunto):
        # se riguarda solo altre classi non si seguono i link ai portali.
        if esito_prefiltro(pagina.testo[:800]) == "altre_classi":
            self.conta("aperti_altre_classi")
            return avviso
        await self.espandi(avviso, pagina.link)
        return avviso


class FontePostWP(Fonte):
    """Uffici su WordPress (RE, MO, RN, AN, PE): API REST /wp-json/wp/v2/posts filtrata
    per categoria (fissa, oppure quella dell'a.s. trovata per nome) e/o per ricerca, con
    after=1 luglio; paginazione da X-WP-TotalPages. Apertura: content.rendered, allegati
    da /media?parent=<id> e dai link del contenuto, pagine dei portali collegate."""

    @property
    def base(self):
        return self.par["base"].rstrip("/")

    async def _elenco_post(self, filtro):
        post = []
        for numero in range(1, WP_MAX_PAGINE + 1):
            dati, intestazioni = await self.browser.json(
                f"{self.base}/wp-json/wp/v2/posts?{filtro}&per_page={WP_PER_PAGINA}&page={numero}"
                "&_fields=id,date,link,title,categories")
            if not isinstance(dati, list):
                raise ErroreFonti(f"risposta inattesa dall'API di {self.base}")
            post += [p for p in dati if isinstance(p, dict) and p.get("id") and p.get("link")]
            try:
                pagine = int(intestazioni.get("x-wp-totalpages") or 1)
            except ValueError:
                pagine = 1
            if numero >= pagine:
                return post
        _copertura_parziale(self.risultato, self.sigla,
                            f"più di {WP_MAX_PAGINE * WP_PER_PAGINA} avvisi: letti solo i più recenti")
        return post

    async def _categorie(self):
        adattatore = self.provincia["adattatore"]
        if adattatore in ("wp_categoria", "wp_ricerca"):
            return [self.par["categoria"]] if self.par.get("categoria") else []
        # wp_categoria_annuale: una categoria per a.s., cercata per nome/slug.
        if self.par.get("ricerca_categoria"):
            filtro = f"search={self.par['ricerca_categoria']}"
        else:
            filtro = f"parent={self.par['categoria_padre']}"
        categorie, _ = await self.browser.json(
            f"{self.base}/wp-json/wp/v2/categories?{filtro}&per_page=100&_fields=id,name,slug,parent,count")
        note = self.par.get("categorie_note") or {}
        anno, precedente = self.ctx.anno, (self.ctx.anno[0] - 1, self.ctx.anno[0])
        corrente = (scegli_categoria_anno(categorie, anno[0])
                    or note.get(etichetta_anno_scolastico(anno)))
        prima = (scegli_categoria_anno(categorie, precedente[0])
                 or note.get(etichetta_anno_scolastico(precedente)))
        ids = [corrente] if corrente else []
        if prima and (self.par.get("anche_categoria_precedente") or not corrente):
            ids.append(prima)       # con after=1 luglio: solo i post del nuovo a.s.
        if not corrente:
            self.nota(f"categoria dell'a.s. {self.ctx.etichetta_anno} non (ancora) presente: letti i "
                      "post dal 1 luglio della categoria dell'anno precedente")
        if not ids:
            raise ErroreFonti("categoria degli interpelli dell'a.s. non trovata")
        self.statistiche["categorie"] = ids
        return ids

    async def elenca_avvisi(self, dal):
        dopo = f"after={dal.isoformat()}T00:00:00"
        trovati = {}
        for categoria in await self._categorie():
            for p in await self._elenco_post(f"categories={categoria}&{dopo}"):
                trovati.setdefault(p["id"], p)
        if self.par.get("ricerca"):
            from urllib.parse import quote
            for p in await self._elenco_post(f"search={quote(self.par['ricerca'])}&{dopo}"):
                trovati.setdefault(p["id"], p)
        escluse = set(self.par.get("escludi_categorie") or [])
        avvisi = []
        for p in trovati.values():
            if escluse & set(p.get("categories") or []):
                self.conta("categorie_escluse")
                continue
            avvisi.append(Avviso(url=p["link"], provincia=self.sigla, titolo=titolo_wp(p),
                                 data_pubblicazione=parse_data_it(str(p.get("date") or "")[:10]),
                                 url_padre=self.base, dati_fonte={"id": p["id"]}))
        avvisi.sort(key=lambda x: x.data_pubblicazione or dal, reverse=True)
        return avvisi

    def da_aprire(self, avviso):
        if not super().da_aprire(avviso):
            return False
        if self.par.get("filtro_testo") and altra_provincia_abruzzo(avviso.titolo):
            self.conta("altra_provincia")
            return False
        return True

    async def apri_avviso(self, avviso):
        id_post = avviso.dati_fonte.get("id")
        if not id_post:             # --analizza-url: si cerca il post dallo slug
            from urllib.parse import quote
            parti = [p for p in urlparse(avviso.url).path.split("/") if p]
            trovati = []
            if parti:
                trovati, _ = await self.browser.json(
                    f"{self.base}/wp-json/wp/v2/posts?slug={quote(parti[-1])}&_fields=id")
            if not (isinstance(trovati, list) and trovati and isinstance(trovati[0], dict)):
                return await super().apri_avviso(avviso)
            id_post = trovati[0].get("id")
        post, _ = await self.browser.json(
            f"{self.base}/wp-json/wp/v2/posts/{id_post}?_fields=id,date,link,title,content")
        if not isinstance(post, dict):
            raise ErroreFonti(f"post {id_post} non leggibile")
        frammento = (post.get("content") or {}).get("rendered") or ""
        avviso.titolo = avviso.titolo or titolo_wp(post)
        avviso.data_pubblicazione = (avviso.data_pubblicazione
                                     or parse_data_it(str(post.get("date") or "")[:10]))
        avviso.testo = estratto_rilevante(testo_da_html(f"<article>{frammento}</article>")[0],
                                          MAX_CARATTERI_PAGINA_AVVISO)
        if self.par.get("filtro_testo") and not riguarda_pescara(f"{avviso.titolo}\n{avviso.testo}"):
            return None             # ufficio accorpato: avviso di un'altra provincia
        try:
            media, _ = await self.browser.json(
                f"{self.base}/wp-json/wp/v2/media?parent={id_post}&per_page=50&_fields=id,source_url,title")
        except FonteBloccata:
            raise
        except ErroreFonti as e:
            self.mancante(f"{self.base}/wp-json/wp/v2/media?parent={id_post}", e)
            media = []
        link = [(titolo_wp(m), m["source_url"], titolo_wp(m)) for m in media or []
                if isinstance(m, dict) and m.get("source_url")]
        await self.espandi(avviso, link + link_da_html(frammento, avviso.url))
        return avviso


class FonteTabellaWP(Fonte):
    """Uffici che pubblicano UNA pagina WordPress con la tabella degli interpelli
    (PC, PR): Data | Scuola | CdC | Tipo posto | Link. Pre-filtro sulla colonna CdC
    (solo righe A041); la riga dà scuola, data e classe, il link (portale della
    scuola, PDF, modulo Google) dà ore, durata e scadenza. Metodo "tabella"."""

    @property
    def base(self):
        return self.par["base"].rstrip("/")

    async def _id_pagina(self):
        if not self.par.get("ricerca_pagina"):
            return self.par["pagina_id"]
        from urllib.parse import quote
        try:
            pagine, _ = await self.browser.json(
                f"{self.base}/wp-json/wp/v2/pages?search={quote(self.par['ricerca_pagina'])}"
                "&per_page=100&_fields=id,modified,title,link")
            scelta = scegli_pagina_interpelli(pagine if isinstance(pagine, list) else [])
        except FonteBloccata:
            raise
        except ErroreFonti as e:
            self.log.info("%s: ricerca della pagina non riuscita (%s): uso la pagina nota.", self.sigla, e)
            scelta = None
        return scelta or self.par["pagina_id"]

    async def elenca_avvisi(self, dal):
        id_pagina = await self._id_pagina()
        pagina, _ = await self.browser.json(
            f"{self.base}/wp-json/wp/v2/pages/{id_pagina}?_fields=id,modified,title,link,content")
        if not isinstance(pagina, dict):
            raise ErroreFonti(f"pagina {id_pagina} non leggibile")
        url_pagina = pagina.get("link") or self.par.get("url_pagina")
        tabelle = tabelle_html((pagina.get("content") or {}).get("rendered") or "")
        if not tabelle:
            raise ErroreFonti(f"nessuna tabella nella pagina degli interpelli {url_pagina}")
        prima = tabelle[0]          # la prima tabella è quella dell'a.s. corrente
        if len(tabelle) > 1 and not intestazione_dell_anno(prima["intestazione"], self.ctx.anno):
            self.nota(f"la prima tabella di {url_pagina} non dichiara l'a.s. {self.ctx.etichetta_anno} "
                      "nell'intestazione: righe filtrate per data")
        righe = righe_interpelli(prima, self.par.get("colonne"), url_pagina)
        avvisi = avvisi_da_righe(righe, self.provincia, dal, url_pagina)
        self.statistiche.update({"pagina": id_pagina, "tabelle": len(tabelle),
                                 "righe_tabella": len(righe), "righe_a041": len(avvisi)})
        return avvisi

    def da_aprire(self, avviso):
        return True                 # il pre-filtro (colonna CdC) è già stato fatto

    async def apri_avviso(self, avviso):
        if avviso.url == avviso.url_padre or tipo_link(avviso.url) is None:
            return avviso           # riga senza link utilizzabile: si analizza la riga
        try:
            col = await self.leggi_collegamento(avviso.url, schermata=True, tutti=False)
        except FonteBloccata:
            raise
        except ErroreFonti as e:
            if not re.search(r"HTTP (404|410)\b", str(e)):
                raise               # errore temporaneo: si riprova alla prossima esecuzione
            # Link rimosso dalla scuola: resta la riga dell'USP (sarà "da verificare").
            avviso.testo = f"Il link indicato nella tabella non è più disponibile ({e})."
            self.conta("link_rimossi")
            return avviso
        self._riempi(avviso, col)
        return avviso


ADATTATORI = {
    "mim_liferay": FonteMIM,
    "wp_categoria": FontePostWP,
    "wp_categoria_annuale": FontePostWP,
    "wp_ricerca": FontePostWP,
    "wp_pagina_tabella": FonteTabellaWP,
}


def crea_fonte(ctx, provincia, browser, risultato):
    return ADATTATORI.get(provincia.get("adattatore"), Fonte)(ctx, provincia, browser, risultato)


def descrivi_statistiche_provincia(s):
    parti = []
    if "righe_tabella" in s:
        parti.append(f"tabella: {s['righe_tabella']} righe, {s.get('righe_a041', 0)} per A041")
    if "elencati" in s:
        parti.append(f"avvisi dell'a.s. elencati {s['elencati']}, scartati dal pre-filtro "
                     f"{s.get('scartati_prefiltro', 0)}, già analizzati {s.get('gia_analizzati', 0)}, "
                     f"letti ora {s.get('aperti', 0)}")
    if s.get("non_aperti"):
        parti.append(f"non aperti per limite o tempo {s['non_aperti']}")
    return "; ".join(parti)


# --- Orchestrazione ------------------------------------------------------------------

async def analizza_da_fonte(ctx, fonte, avviso, risultato):
    """Apre un avviso con il suo adattatore e lo analizza. Gli errori della singola
    fonte restano qui (fonti_viste, problemi); si propagano solo dipendenze e annullamento."""
    chiave = avviso.chiave_cache or avviso.url

    def registra(esito, dettaglio):
        if ctx.conn is not None:
            registra_fonte(ctx.conn, chiave, esito, tipo="riga_tabella" if avviso.chiave_cache else "avviso",
                           provincia=fonte.sigla, dettaglio=dettaglio, url_padre=avviso.url_padre,
                           data_pubblicazione=data_iso(parse_data_it(avviso.data_pubblicazione)),
                           esecuzione_id=ctx.esecuzione_id)
    fonte._mancanti, fonte._tempo_interrotto = avviso.mancanti, False
    try:
        aperto = await fonte.apri_avviso(avviso)
    except FonteBloccata as e:
        fonte.bloccata(e)
        if e.url != chiave:
            registra("bloccato", e.motivo)
        return []
    except (ErroreDipendenza, asyncio.CancelledError):
        raise
    except Exception as e:
        motivo = str(e) if isinstance(e, ErroreApp) else f"{e.__class__.__name__}: {e}"
        fonte.log.warning("%s: %s non letto: %s", fonte.sigla, avviso.url, tronca(motivo, 300))
        risultato.fonti_errore += 1
        registra("errore", motivo)
        _problema_unico(risultato, f"{fonte.sigla}: {avviso.url}: {tronca(motivo, 160)}")
        return []
    finally:
        fonte._mancanti = None
    if fonte._tempo_interrotto:
        # Come per il budget LLM esaurito: l'avviso non si registra (sarà letto per
        # intero alla prossima esecuzione) e la copertura è parziale.
        fonte._tempo_interrotto = False
        risultato.tempo_scaduto = True
        fonte.conta("non_aperti")
        _copertura_parziale(risultato, fonte.sigla, "tempo massimo esaurito durante l'apertura di "
                                                    f"{avviso.url}: sarà riletto")
        return []
    fonte.conta("aperti")
    if aperto is None:
        registra("irrilevante", avviso.dati_fonte.get("fuori_ambito") or "fuori ambito (altra provincia)")
        fonte.conta("fuori_ambito")
        risultato.fonti_lette += 1
        return []
    record = await analizza_avviso(ctx, aperto, risultato)
    if record:
        fonte.conta("record_a041", len(record))
    if chiave != avviso.url and ctx.conn is not None:
        riga = fonte_vista(ctx.conn, avviso.url)
        if riga is not None and riga["esecuzione_id"] == ctx.esecuzione_id \
                and riga["ultimo_tentativo"] and riga["esito"] in ESITI_FONTE:
            registra(riga["esito"], riga["dettaglio"])
    return record


async def scansiona_provincia(ctx, fonte, risultato):
    """Elenco -> pre-filtro sul titolo -> cache -> apertura e analisi, un avviso alla
    volta. Un errore di elenco rende la provincia "fallita" ma non ferma le altre."""
    log = fonte.log
    try:
        avvisi = await fonte.elenca_avvisi(fonte.dal)
    except FonteBloccata as e:
        fonte.bloccata(e)
        return
    except (ErroreDipendenza, asyncio.CancelledError):
        raise
    except Exception as e:
        motivo = str(e) if isinstance(e, ErroreApp) else f"{e.__class__.__name__}: {tronca(str(e), 200)}"
        risultato.province_fallite.append((fonte.sigla, f"elenco degli avvisi non leggibile: {motivo}"))
        log.warning("%s: elenco degli avvisi non leggibile: %s", fonte.sigla, motivo)
        return
    risultato.fonti_lette += 1
    if fonte.sigla not in risultato.province_lette:
        risultato.province_lette.append(fonte.sigla)
    fonte.conta("elencati", len(avvisi))
    da_aprire = []
    for avviso in avvisi:
        if fonte.da_aprire(avviso):
            da_aprire.append(avviso)
        else:
            fonte.conta("scartati_prefiltro")
    log.info("%s: %d avvisi dell'a.s. %s, %d da aprire dopo il pre-filtro.", fonte.sigla,
             len(avvisi), ctx.etichetta_anno, len(da_aprire))
    aperti = 0
    for n, avviso in enumerate(da_aprire):
        if ctx.tempo_scaduto():
            risultato.tempo_scaduto = True
            fonte.conta("non_aperti", len(da_aprire) - n)
            break
        if risultato.llm_inutilizzabile or getattr(ctx.llm, "inutilizzabile", None):
            break
        chiave = avviso.chiave_cache or avviso.url
        if ctx.conn is not None and not ctx.rianalizza and fonte_da_saltare(ctx.conn, chiave,
                                                                            visione=ctx.visione):
            riga = fonte_vista(ctx.conn, chiave)
            if riga is not None and riga["esito"] in ESITI_FONTE_ERRORE:
                # Non letta dopo più tentativi: si riprova fra un giorno, e intanto il
                # report lo dice (copertura parziale), non "già analizzata".
                fonte.conta("in_errore_da_riprovare")
                risultato.fonti_abbandonate.append((fonte.sigla, avviso.url, riga["dettaglio"]))
                _copertura_parziale(risultato, fonte.sigla,
                                    f"non letto dopo {riga['tentativi']} tentativi (nuovo tentativo "
                                    f"entro un giorno): {avviso.url} - {tronca(riga['dettaglio'], 150)}")
                continue
            fonte.conta("gia_analizzati")
            risultato.fonti_saltate_cache += 1
            risultato.fonti_lette += 1
            continue
        if ctx.max_avvisi and aperti >= ctx.max_avvisi:
            fonte.conta("non_aperti", len(da_aprire) - n)
            break
        aperti += 1
        await analizza_da_fonte(ctx, fonte, avviso, risultato)


async def llm_pronto(ctx, llm, risultato):
    """Chiamata minima al modello PRIMA di aprire il browser: con chiave rifiutata,
    credito finito, modello ritirato o provider irraggiungibile non ha senso leggere
    centinaia di pagine dei siti. False (e risultato.llm_inutilizzabile) se non va."""
    log = ctx.log or logging.getLogger(APP)
    try:
        await llm.chat("Rispondi solo con OK.", "OK?", json_mode=False, max_token=200)
    except RispostaVuota:
        pass                        # HTTP 200: chiave, credito e modello funzionano
    except ErroreLLM as e:
        risultato.llm_inutilizzabile = True
        _problema_unico(risultato, f"LLM: {tronca(str(e), 300)}")
        log.error("LLM non utilizzabile, ricerca non eseguita: %s", e)
        return False
    return True


async def _scansiona(ctx, browser=None):
    risultato = RisultatoScansione()
    log = ctx.log or logging.getLogger(APP)
    async with crea_cliente_llm(ctx) as llm:
        if not await llm_pronto(ctx, llm, risultato):
            sincronizza_uso_llm(risultato, llm)
            return risultato
        return await _scansiona_con_llm(ctx, llm, risultato, browser, log)


async def _scansiona_con_llm(ctx, llm, risultato, browser, log):
    proprio = browser is None
    if proprio:
        browser = await Browser(log).avvia()
    try:
        log.info("Chromium %s avviato; province: %s.", browser.versione,
                 ",".join(p["sigla"] for p in ctx.province))
        ctx.llm = llm
        try:
            semaforo = asyncio.Semaphore(PROVINCE_IN_PARALLELO)

            async def una_provincia(provincia):
                async with semaforo:
                    if ctx.tempo_scaduto():
                        risultato.tempo_scaduto = True
                        return
                    fonte = crea_fonte(ctx, provincia, browser, risultato)
                    inizio = time.monotonic()
                    try:
                        await scansiona_provincia(ctx, fonte, risultato)
                    finally:
                        fonte.statistiche["secondi"] = round(time.monotonic() - inizio)

            compiti = [asyncio.ensure_future(una_provincia(p)) for p in ctx.province]
            try:
                esiti = await asyncio.wait_for(asyncio.gather(*compiti, return_exceptions=True),
                                               timeout=ctx.secondi_rimasti() + 60)
            except asyncio.TimeoutError:
                risultato.tempo_scaduto = True
                log.warning("Tempo massimo esaurito: ricerca interrotta prima della fine.")
                esiti = []
            for provincia, esito in zip(ctx.province, esiti):
                if isinstance(esito, ErroreDipendenza):
                    raise esito
                if isinstance(esito, BaseException):
                    risultato.province_fallite.append(
                        (provincia["sigla"], f"errore imprevisto: {esito.__class__.__name__}: "
                                             f"{tronca(str(esito), 200)}"))
                    log.error("%s: errore imprevisto", provincia["sigla"], exc_info=esito)
        finally:
            sincronizza_uso_llm(risultato, llm)
            ctx.llm = None
            log.info("LLM: %s. Richieste al web: %d.", llm.riepilogo(), browser.richieste)
    finally:
        if proprio:
            await browser.chiudi()
    for sigla, numeri in risultato.statistiche_province.items():
        log.info("%s: %s", sigla, json.dumps(numeri, ensure_ascii=False))
    return risultato


def scansiona_fonti(ctx):
    """Cerca gli interpelli in tutte le province di ctx.province (un Chromium, un
    client LLM), li salva nel DB (deduplica compresa) e restituisce un
    RisultatoScansione. Rispetta ctx.tempo_scaduto(), ctx.max_avvisi, ctx.visione e
    ctx.rianalizza. Errori di una fonte non fermano le altre."""
    return asyncio.run(_scansiona(ctx))


def verifica_browser(ctx):
    """Avvia Chromium e apre la pagina interpelli del MIM di Milano. Lista di (voce, ok, dettaglio)."""
    return asyncio.run(_verifica_browser(ctx))


async def _verifica_browser(ctx):
    voci = []
    async with Browser(ctx.log) as browser:
        voci.append(("Chromium di Playwright", True, f"versione {browser.versione}"))
        ua = await browser.user_agent()
        voci.append(("User-Agent (quello vero del browser, non modificato)", "Chrome" in ua, ua))
        url = provincia_per_sigla("MI")["parametri"]["url"]
        try:
            pagina = await browser.apri(url)
            articoli = estrai_articoli_mim(pagina.html, url)
            mesi = estrai_mesi_mim(pagina.html, url)
            voci.append(("pagina interpelli MIM di Milano", pagina.status == 200 and bool(articoli),
                         f"HTTP {pagina.status}, \"{tronca(pagina.titolo, 60)}\", {len(articoli)} "
                         f"articoli, {len(mesi)} mesi nel filtro per data"))
        except FonteBloccata as e:
            voci.append(("pagina interpelli MIM di Milano", False, f"BLOCCATA: {e.motivo}"))
        except ErroreFonti as e:
            voci.append(("pagina interpelli MIM di Milano", False, str(e)))
    return voci


# =============================================================================
# SEZIONE 12 - DOCUMENTI (PDF, DOCX, ODT, HTML, IMMAGINI)
# =============================================================================
# Il tipo si riconosce dai magic bytes (gli allegati MIM non hanno l'estensione in
# fondo all'URL). PDF: testo PER PAGINA con pypdf + ripara_spazi_pdf; rendering
# con pypdfium2 in scala di grigi e PNG codificato con la sola libreria standard
# (zlib + struct), così Pillow non serve.

MIN_CARATTERI_PAGINA_TESTUALE = 40   # sotto questa soglia una pagina PDF è "senza testo"


@dataclass
class Documento:
    """Un allegato (o un file locale) da analizzare."""
    url: str
    dati: bytes = None
    nome: str = ""
    tipo: str = None                    # pdf, docx, odt, html, testo, immagine, sconosciuto
    pagine: list = field(default_factory=list)   # testo per pagina (un solo elemento se non PDF)
    n_pagine: int = 0
    senza_testo: bool = False           # PDF scansionato o immagine: serve la visione
    errore: str = None
    hash: str = None


@dataclass
class Avviso:
    """Una pagina di avviso con i suoi allegati: l'unità analizzata da analizza_avviso().
    Gli adattatori delle fonti (sezione 11) la riempiono con il testo RENDERIZZATO della
    pagina (solo il contenuto principale), gli allegati già scaricati, la data di
    pubblicazione nota e, per le pagine quasi vuote senza allegati, uno screenshot PNG."""
    url: str
    provincia: str = None               # sigla (MI, RE, ...)
    titolo: str = ""
    testo: str = ""
    data_pubblicazione: object = None   # dt.date o None
    documenti: list = field(default_factory=list)
    screenshot: bytes = None
    url_padre: str = None
    contesto: str = ""                  # righe extra dell'adattatore (es. riga della tabella USP)
    riassunto: str = ""                 # riassunto dell'elenco (prima di aprire l'avviso)
    metodo: str = "testo"               # "tabella" per le righe delle tabelle USP (PC, PR)
    chiave_cache: str = None            # chiave in fonti_viste se diversa dall'URL (righe di tabella)
    dati_fonte: dict = field(default_factory=dict)   # dati dell'adattatore (id del post WordPress...)
    # Allegati e pagine collegate NON letti per un errore passeggero o un blocco:
    # [(url, motivo)]. Se non è vuota l'avviso non va in cache come definitivo.
    mancanti: list = field(default_factory=list)


def tipo_da_magic(dati, nome=""):
    """Tipo di documento dai primi byte: pdf, docx, odt, immagine, html, doc (Word
    97, non supportato), testo o sconosciuto."""
    if not dati:
        return "sconosciuto"
    testa = dati[:1024]
    if b"%PDF-" in testa:
        return "pdf"
    if tipo_immagine(dati):
        return "immagine"
    if dati[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(dati)) as z:
                nomi = set(z.namelist())
                if "word/document.xml" in nomi:
                    return "docx"
                if "content.xml" in nomi:
                    mimetype = z.read("mimetype") if "mimetype" in nomi else b""
                    if b"opendocument.text" in mimetype or not mimetype:
                        return "odt"
        except (zipfile.BadZipFile, OSError, KeyError):
            pass
        return "sconosciuto"
    if dati[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return "doc"
    inizio = testa.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if inizio.startswith((b"<!doctype html", b"<html", b"<head", b"<body", b"<div", b"<?xml")):
        return "html"
    if b"<html" in testa.lower():
        return "html"
    try:
        dati[:4096].decode("utf-8")
        return "testo"
    except UnicodeDecodeError:
        return "sconosciuto"


def decodifica_testo(dati):
    for codifica in ("utf-8", "cp1252", "latin-1"):
        try:
            return dati.decode(codifica)
        except UnicodeDecodeError:
            continue
    return dati.decode("utf-8", "replace")


class _EstrattoreTesto(HTMLParser):
    """Ripiego senza BeautifulSoup: testo visibile e titolo di una pagina HTML."""
    _BLOCCHI = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table",
                "section", "article"}
    _SALTA = {"script", "style", "noscript", "template", "nav", "footer", "header"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.pezzi = []
        self.titolo = ""
        self._salta = 0
        self._in_titolo = False

    def handle_starttag(self, tag, attrs):
        if tag in self._SALTA:
            self._salta += 1
        elif tag == "title":
            self._in_titolo = True
        elif tag in self._BLOCCHI:
            self.pezzi.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SALTA and self._salta:
            self._salta -= 1
        elif tag == "title":
            self._in_titolo = False
        elif tag in ("td", "th"):
            self.pezzi.append(" | ")

    def handle_data(self, data):
        if self._in_titolo:
            self.titolo += data
        elif not self._salta:
            self.pezzi.append(data)


def testo_da_html(sorgente):
    """(testo, titolo) di una pagina HTML: il contenuto principale (article/main/
    entry-content) se c'è, altrimenti tutto il body. Righe vuote compresse."""
    bs4 = importa("bs4", obbligatorio=False)
    if bs4 is not None:
        zuppa = bs4.BeautifulSoup(sorgente, "html.parser")
        titolo = zuppa.title.get_text(" ", strip=True) if zuppa.title else ""
        for tag in zuppa(["script", "style", "noscript", "template", "nav", "footer", "header"]):
            tag.decompose()
        # Una riga di tabella per riga di testo, celle separate da " | ".
        for riga in zuppa.find_all("tr"):
            celle = [c.get_text(" ", strip=True) for c in riga.find_all(["td", "th"])]
            riga.replace_with(zuppa.new_string("\n" + " | ".join(celle) + "\n"))
        principale = (zuppa.find("article") or zuppa.find("main")
                      or zuppa.find(class_=re.compile(r"entry-content|journal-content|asset-content"))
                      or zuppa.body or zuppa)
        testo = principale.get_text("\n")
    else:
        estrattore = _EstrattoreTesto()
        estrattore.feed(sorgente)
        titolo, testo = estrattore.titolo.strip(), "".join(estrattore.pezzi)
    righe = [re.sub(r"[ \t\xa0]+", " ", r).strip().rstrip("| ").strip() for r in testo.splitlines()]
    return "\n".join(r for r in righe if r), titolo


def _testo_xml_ufficio(xml, fine_paragrafo, tabulazione):
    xml = re.sub(fine_paragrafo, "\n", xml)
    xml = re.sub(tabulazione, "\t", xml)
    xml = re.sub(r"<[^>]+>", "", xml)
    return html.unescape(xml)


def testo_docx(dati):
    with zipfile.ZipFile(io.BytesIO(dati)) as z:
        xml = z.read("word/document.xml").decode("utf-8", "replace")
    return _testo_xml_ufficio(xml, r"</w:p>|<w:br\s*/>|</w:tc>", r"<w:tab\s*/>")


def testo_odt(dati):
    with zipfile.ZipFile(io.BytesIO(dati)) as z:
        xml = z.read("content.xml").decode("utf-8", "replace")
    return _testo_xml_ufficio(xml, r"</text:p>|</text:h>|<text:line-break\s*/>|</table:table-cell>",
                              r"<text:tab\s*/>")


def pagine_pdf(dati, max_pagine=MAX_PAGINE_PDF_TESTO):
    """(testi per pagina, numero totale di pagine). Testo già passato da
    ripara_spazi_pdf. Solleva ErroreDipendenza se manca pypdf; ValueError se il PDF
    è illeggibile o protetto."""
    pypdf = importa("pypdf")
    try:
        lettore = pypdf.PdfReader(io.BytesIO(dati))
        if lettore.is_encrypted:
            lettore.decrypt("")          # molti PDF della PA sono cifrati con password vuota
        totale = len(lettore.pages)
        testi = []
        for i, pagina in enumerate(lettore.pages):
            if i >= max_pagine:
                break
            try:
                testi.append(ripara_spazi_pdf(pagina.extract_text() or ""))
            except Exception:
                testi.append("")
        return testi, totale
    except ErroreApp:
        raise
    except Exception as e:
        raise ValueError(f"PDF illeggibile ({e.__class__.__name__})")


def codifica_png(larghezza, altezza, pixel, canali=1):
    """PNG 8 bit (canali=1 scala di grigi, 3 RGB) da byte grezzi riga per riga, con la
    sola libreria standard: firma, IHDR, IDAT (zlib, filtro 0 su ogni riga), IEND."""
    riga = larghezza * canali
    if len(pixel) != riga * altezza:
        raise ValueError("dimensioni dei pixel incoerenti")
    grezzo = bytearray()
    for y in range(altezza):
        grezzo.append(0)
        grezzo += pixel[y * riga:(y + 1) * riga]

    def blocco(tipo, contenuto):
        return (struct.pack(">I", len(contenuto)) + tipo + contenuto
                + struct.pack(">I", zlib.crc32(tipo + contenuto) & 0xFFFFFFFF))

    tipo_colore = {1: 0, 3: 2}[canali]
    ihdr = struct.pack(">IIBBBBB", larghezza, altezza, 8, tipo_colore, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + blocco(b"IHDR", ihdr)
            + blocco(b"IDAT", zlib.compress(bytes(grezzo), 6)) + blocco(b"IEND", b""))


def renderizza_pagine_pdf(dati, indici, lato_max=LATO_MAX_IMMAGINE):
    """PNG in scala di grigi delle pagine `indici` (da 0), lato lungo <= lato_max."""
    pdfium = importa("pypdfium2")
    immagini = []
    documento = pdfium.PdfDocument(dati)
    try:
        for i in indici:
            if i < 0 or i >= len(documento):
                continue
            pagina = documento[i]
            try:
                larghezza_pt, altezza_pt = pagina.get_size()
                scala = min(lato_max / max(larghezza_pt, altezza_pt, 1), 3.0)
                bitmap = pagina.render(scale=scala, grayscale=True)
                try:
                    w, h, passo = bitmap.width, bitmap.height, bitmap.stride
                    canali = getattr(bitmap, "n_channels", 1) or 1
                    buffer = bytes(bitmap.buffer)
                finally:
                    with contextlib.suppress(Exception):
                        bitmap.close()
                grigi = bytearray()
                for y in range(h):
                    riga = buffer[y * passo:y * passo + w * canali]
                    # In scala di grigi i canali sono uguali: se ne tiene uno.
                    grigi += riga if canali == 1 else riga[1::canali]
                immagini.append(codifica_png(w, h, bytes(grigi)))
            finally:
                with contextlib.suppress(Exception):
                    pagina.close()
    finally:
        with contextlib.suppress(Exception):
            documento.close()
    return immagini


def pagine_senza_testo(doc):
    """Indici delle pagine di un PDF con (quasi) nessun testo estraibile."""
    return [i for i, t in enumerate(doc.pagine) if len((t or "").strip()) < MIN_CARATTERI_PAGINA_TESTUALE]


def leggi_documento(doc):
    """Riempie tipo, pagine, n_pagine, senza_testo, hash ed errore di un Documento.
    Non solleva (salvo dipendenze mancanti): gli errori finiscono in doc.errore."""
    if doc.pagine or doc.errore:
        return doc
    dati = doc.dati or b""
    doc.hash = hash_testo(dati)
    if not dati:
        doc.errore = "documento vuoto"
        return doc
    if len(dati) > MAX_BYTE_DOCUMENTO:
        doc.errore = f"documento troppo grande ({len(dati) // 1024} KB)"
        return doc
    doc.tipo = doc.tipo or tipo_da_magic(dati, doc.nome)
    try:
        if doc.tipo == "pdf":
            doc.pagine, doc.n_pagine = pagine_pdf(dati)
            # "Senza testo" (scansione) se almeno metà delle pagine lette è vuota.
            vuote = len(pagine_senza_testo(doc))
            doc.senza_testo = not doc.pagine or vuote * 2 >= len(doc.pagine)
        elif doc.tipo == "docx":
            doc.pagine, doc.n_pagine = [testo_docx(dati)], 1
        elif doc.tipo == "odt":
            doc.pagine, doc.n_pagine = [testo_odt(dati)], 1
        elif doc.tipo == "html":
            testo, titolo = testo_da_html(decodifica_testo(dati))
            doc.pagine, doc.n_pagine = [testo], 1
            doc.nome = doc.nome or titolo
        elif doc.tipo == "testo":
            doc.pagine, doc.n_pagine = [decodifica_testo(dati)], 1
        elif doc.tipo == "immagine":
            doc.pagine, doc.n_pagine, doc.senza_testo = [""], 1, True
        elif doc.tipo == "doc":
            doc.errore = "formato Word 97 (.doc) non supportato"
        else:
            doc.errore = "formato non riconosciuto"
    except ErroreDipendenza:
        raise
    except (ValueError, KeyError, zipfile.BadZipFile, OSError) as e:
        doc.errore = str(e) or e.__class__.__name__
    return doc


# =============================================================================
# SEZIONE 12b - PROMPT DI ESTRAZIONE
# =============================================================================

# Da legacy/llm_processor.py. Contiene graffe singole: va concatenato DOPO
# l'eventuale .format(), mai prima.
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

# Modello del prompt: passa da .format() (graffe JSON raddoppiate).
_MODELLO_PROMPT_ESTRAZIONE = """Sei un esperto del reclutamento dei docenti nella scuola italiana. Ricevi il contenuto di un avviso pubblicato da un Ufficio Scolastico o da una scuola (testo della pagina web e/o dei documenti allegati). Devi estrarre SOLO gli interpelli (avvisi per supplenze da conferire fuori graduatoria) per la classe di concorso A041.

### CLASSE CERCATA ###
A041 (scritta anche A-41, A41, A 041): "{descrizione_a041}".
NON sono A041 e vanno IGNORATE:
{confondibili}
- qualunque altra classe di concorso.
Attenzione: "Laboratori di scienze e tecnologie informatiche" è la B016, NON la A041.
Se l'avviso elenca più classi, riporta solo le righe A041. Se ci sono più posti A041 (scuole, sedi, spezzoni o durate diverse) restituisci una voce per ciascuno.

### CAMPI DI OGNI VOCE ###
- "fonte": "PAGINA" oppure "DOCUMENTO n" (il blocco da cui hai preso i dati);
- "nome_scuola", "codice_meccanografico" (10 caratteri, es. RNIS00300D, solo se scritto nel testo), "comune", "provincia" (sigla di 2 lettere);
- "classe_concorso": il codice come scritto (es. "A041");
- "cdc_testo": la frase che indica la classe, COPIATA dal testo (al massimo 120 caratteri);
- "ore_settimanali": numero di ore settimanali (la somma se è scritto "12+6"), null se non indicato;
- "ore_testo": la frase con le ore, COPIATA (es. "n. ore settimanali: 11", "18 ore", "12+6");
- "tipo_posto": "comune", "sostegno", "cattedra orario esterna", "spezzone" o come scritto;
- "posti": numero di posti;
- "durata": "31/08", "30/06", "temporanea" o "sconosciuta" secondo le REGOLE DURATA;
- "durata_testo": la frase sulla durata, COPIATA (es. "dal 25/09/2026 al 30/06/2027");
- "data_inizio", "data_fine": gg/mm/aaaa oppure null;
- "scadenza_candidatura": termine per candidarsi, "gg/mm/aaaa hh:mm" (solo "gg/mm/aaaa" se l'ora manca);
- "scadenza_testo": la frase sul termine, COPIATA;
- "scadenza_relativa": true se il termine è relativo e l'hai calcolato, altrimenti false;
- "data_pubblicazione": data dell'avviso (gg/mm/aaaa) oppure null;
- "modalita_candidatura": breve (es. "email", "PEC", "modulo online", "portale della scuola");
- "contatto_candidatura": indirizzo email/PEC o altro recapito per candidarsi;
- "link_candidatura": URL del modulo o del portale per candidarsi, se presente;
- "note": al massimo una frase.

### REGOLE DURATA ###
- "31/08": fino al 31 agosto, anno completo, "fino al termine dell'anno scolastico", posto vacante per l'intero anno.
- "30/06": fino al 30 giugno, "fino al termine delle attività didattiche", "fino al termine delle lezioni".
- "temporanea": qualsiasi altra data di fine; supplenza breve e saltuaria; sostituzione di personale assente (maternità, malattia, congedo, aspettativa, permesso); "fino al rientro del titolare"; "fino all'avente diritto"; "nelle more" (dell'individuazione, delle nomine...). È "temporanea" ANCHE SE nel testo compare 30/06 o 31/08.
- "sconosciuta": se la durata non si capisce. NON indovinare.

### REGOLE SCADENZA ###
- La scadenza è il termine ultimo per inviare la candidatura o la disponibilità, NON la data di presa di servizio né l'inizio del contratto.
- Se il termine è relativo (es. "entro 3 giorni dalla pubblicazione", "entro 24 ore"), calcolalo a partire dalla data di pubblicazione indicata nel CONTESTO (o scritta nell'avviso) e metti "scadenza_relativa": true.
- Se il termine non c'è, null.

### REGOLE GENERALI ###
- I campi che finiscono in "_testo" vanno COPIATI parola per parola dal contenuto, senza riformulare.
- Non inventare nulla: ciò che non trovi è null.
- Se non ci sono posti A041 rispondi {{"interpelli": []}}.

### FORMATO ###
{{"interpelli": [{{"fonte": "DOCUMENTO 1", "nome_scuola": "...", "codice_meccanografico": null, "comune": "...", "provincia": "RN", "classe_concorso": "A041", "cdc_testo": "...", "ore_settimanali": 18, "ore_testo": "...", "tipo_posto": "comune", "posti": 1, "durata": "31/08", "durata_testo": "...", "data_inizio": "gg/mm/aaaa", "data_fine": "gg/mm/aaaa", "scadenza_candidatura": "gg/mm/aaaa hh:mm", "scadenza_testo": "...", "scadenza_relativa": false, "data_pubblicazione": "gg/mm/aaaa", "modalita_candidatura": "email", "contatto_candidatura": "...", "link_candidatura": null, "note": null}}]}}
"""

_NOTA_PROMPT_VISIONE = """
### IMMAGINI ###
Il contenuto è fornito come IMMAGINI di pagine (scansioni o schermate). Leggile con attenzione e nei campi "_testo" trascrivi la frase che vedi. Se una cifra o una data non è leggibile con sicurezza, metti null.
"""


def _codice_compatto(codice):
    """'B-16' -> 'B016'."""
    m = re.fullmatch(r"([A-Z])-(\d{2})", str(codice or ""))
    return f"{m.group(1)}0{m.group(2)}" if m else str(codice or "")


def prompt_estrazione(visione=False):
    """PROMPT_ESTRAZIONE_A041: classi confondibili lette da classi_concorso.json
    (solo lettura), poi REGOLE_JSON concatenate DOPO .format()."""
    classi = {c.get("codice"): c for c in carica_classi_concorso() if isinstance(c, dict)}
    a041 = classi.get(CLASSE_A041["codice"]) or CLASSE_A041
    righe = []
    for codice, descrizione in CLASSI_CONFONDIBILI.items():
        descrizione = (classi.get(codice) or {}).get("descrizione") or descrizione
        righe.append(f'- {_codice_compatto(codice)} ({codice}) "{descrizione}";')
    testo = _MODELLO_PROMPT_ESTRAZIONE.format(descrizione_a041=a041.get("descrizione"),
                                              confondibili="\n".join(righe))
    if visione:
        testo += _NOTA_PROMPT_VISIONE
    return testo + REGOLE_JSON


# =============================================================================
# SEZIONE 12c - FILTRO DETERMINISTICO (non ci si fida solo del modello)
# =============================================================================

ORE_MAX_PLAUSIBILI = 40
GIORNI_VALIDITA_SENZA_SCADENZA = 5  # senza scadenza: valido se pubblicato da non più di così

# Pre-filtro gratuito (testo normalizzato): se nulla corrisponde, nessuna chiamata LLM.
RE_PREFILTRO_A041 = re.compile(r"(?<![a-z0-9])a\s*[-–/]?\s*0?\s*41(?![0-9])")
# Codici di classe esplicite: a041, a-41, a41, a 041, a/41, b016... (MAI "a 41" senza
# zero o trattino: "fino a 41" non è una classe).
_RE_CODICE_CDC = re.compile(r"(?<![a-z0-9])([ab])(?:\s?[-–/]\s?0?|\s?0|)(\d{2})(?![0-9])")
_RE_CODICE_MECCANOGRAFICO = re.compile(r"^[A-Z]{4}\d{5}[A-Z0-9]$")

_MARCATORI_TEMPORANEA = (
    "maternita", "paternita", "malattia", "congedo", "aspettativa", "rientro", "avente diritto",
    "aventi diritto", "nelle more", "supplenza breve", "breve e saltuaria", "sostituzione",
    "sostituire", "assente", "assenza", "astensione", "temporane", "infortunio",
    "fino a nomina", "fino alla nomina", "fino all individuazione", "fino alla individuazione",
)
_MARCATORI_31_08 = (
    "31/08", "31.08", "31 agosto", "termine dell anno scolastico", "termine anno scolastico",
    "fine dell anno scolastico", "fine anno scolastico", "anno completo", "intero anno",
    "tutto l anno", "posto vacante", "cattedra vacante", "vacante e disponibile",
    "supplenza annuale",
)
_MARCATORI_30_06 = (
    "30/06", "30.06", "30 giugno", "termine delle attivita didattiche", "termine attivita didattiche",
    "fine delle attivita didattiche", "termine delle lezioni", "fine delle lezioni", "termine lezioni",
)


def _pulisci_per_marcatori(testo):
    t = normalizza_testo(ripara_spazi_pdf(str(testo or "")))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9/.]+", " ", t)).strip()


def _compatta(testo):
    """Solo lettere e cifre minuscole: per cercare una frase ignorando spazi e punteggiatura."""
    return re.sub(r"[^a-z0-9]+", "", normalizza_testo(ripara_spazi_pdf(str(testo or ""))))


def frase_nel_testo(frase, sorgente_compatta):
    """True se `frase` compare nel testo sorgente (già passato da _compatta)."""
    f = _compatta(frase)
    return len(f) >= 3 and f in (sorgente_compatta or "")


def contiene_a041(testo):
    """Pre-filtro largo: A041 in qualunque forma, oppure 'informatic' (comprende
    'scienze e tecnologie informatiche'). Meglio un falso positivo (una chiamata)
    che un interpello perso."""
    t = testo_per_codici(testo)
    return bool(t) and (bool(RE_PREFILTRO_A041.search(t)) or "informatic" in t)


def a041_esplicita(testo):
    """True se il testo nomina A041 in modo esplicito: codice oppure 'scienze e
    tecnologie informatiche' NON preceduto da 'laboratori'."""
    t = testo_per_codici(testo)
    if any(m.group(1) == "a" and m.group(2) == "41" for m in _RE_CODICE_CDC.finditer(t)):
        return True
    for m in re.finditer(r"scienze e tecnologie informatiche", t):
        if "laborator" not in t[max(0, m.start() - 30):m.start()]:
            return True
    return False


def normalizza_cdc(testo):
    """(codice, dedotta). A041 = A-41 = A41 = A 041 = 'Scienze e tecnologie
    informatiche' (ma NON se preceduta da 'laboratori': è la B-16). Riconosce anche
    B-16, A-40, A-66 e gli altri codici espliciti. 'informatica' da sola -> A-41
    dedotta (da verificare). Nessuna indicazione -> (None, True)."""
    t = testo_per_codici(testo)
    if not t:
        return None, True
    codici = codici_cdc(t)
    if "A-41" in codici:
        return "A-41", False
    if codici:
        return codici[0], False
    parole = re.sub(r"\s+", " ", re.sub(r"[^a-z]+", " ", t))
    if "trattamento testi" in parole:
        return "A-66", False
    if re.search(r"laborator\w*( di)?( scienze e)? tecnologie informatiche", parole) or \
            re.search(r"laborator\w*( di)? informatica", parole):
        return "B-16", False
    if "scienze e tecnologie informatiche" in parole:
        return "A-41", False
    if "elettrotecnic" in parole or "elettronic" in parole:
        return "A-40", False
    if "informatic" in parole:
        return "A-41", True
    return None, True


def codici_cdc(testo):
    """Codici espliciti di classe di concorso nell'ordine in cui compaiono ('A-41', 'B-16')."""
    return [f"{m.group(1).upper()}-{m.group(2)}" for m in _RE_CODICE_CDC.finditer(testo_per_codici(testo))]


def _numero(testo):
    return float(str(testo).replace(",", "."))


_NUMERO_ORE = r"(\d{1,2}(?:[.,]\d+)?)"
_RE_NUMERO_CON_ORE = re.compile(r"(?<![\d/.])" + _NUMERO_ORE + r"\s*(?:ore\b|h\b|hh\b)"
                                r"|\bore\s*" + _NUMERO_ORE + r"(?![\d/])")


def _somma_ore(t):
    """Cattedra orario esterna con parole fra gli addendi ('12 ore c/o IIS Volta + 6 ore
    c/o ITIS...', '12 h + 6 h', 'ore 12 + ore 6'): per ogni '+' l'ultimo numero di ore
    prima e il primo dopo. None se non si riconosce una somma."""
    if "+" not in t:
        return None
    pezzi = t.split("+")

    def numeri(pezzo):
        return [_numero(a or b) for a, b in _RE_NUMERO_CON_ORE.findall(pezzo)]
    prima = numeri(pezzi[0])
    if not prima:
        m = re.search(_NUMERO_ORE + r"\s*$", pezzi[0])
        prima = [_numero(m.group(1))] if m else []
    if not prima:
        return None
    addendi = [prima[-1]]
    for pezzo in pezzi[1:]:
        m = re.match(r"\s*(?:ore\s*)?" + _NUMERO_ORE + r"(?![\d/])", pezzo)
        dopo = [_numero(m.group(1))] if m else numeri(pezzo)
        if not dopo:
            return None
        addendi.append(dopo[0])
    return sum(addendi)


def ricava_ore(ore_llm, ore_testo):
    """(ore, dedotte). Prima dalla frase originale ('18 ore', 'n. ore settimanali: 11',
    '12+6' e '12 ore c/o X + 6 ore c/o Y' -> 18, '12/18' -> 12); se non basta, dal numero del modello (dedotte=True).
    Valori fuori da 1..40 sono scartati. Niente ore -> (None, False)."""
    t = normalizza_testo(ripara_spazi_pdf(str(ore_testo or "")))
    valore = None
    if t:
        somma = re.search(r"\d{1,2}(?:[.,]\d+)?(?:\s*\+\s*\d{1,2}(?:[.,]\d+)?)+", t)
        if somma:
            valore = sum(_numero(x) for x in re.findall(r"\d{1,2}(?:[.,]\d+)?", somma.group(0)))
        elif _somma_ore(t) is not None:
            valore = _somma_ore(t)
        else:
            m = (re.search(r"(?<![\d/])(\d{1,2}(?:[.,]5)?)\s*/\s*18(?!\d)", t)
                 or re.search(r"(?<![\d/.])(\d{1,2}(?:[.,]\d)?)\s*(?:ore|h\b|hh\b)", t)
                 or re.search(r"\bore\b\D{0,30}?(?<![\d/.])(\d{1,2}(?:[.,]\d)?)(?![\d/])", t))
            if m:
                valore = _numero(m.group(1))
            else:
                numeri = re.findall(r"(?<![\d/.])\d{1,2}(?![\d/.])", t)
                if len(numeri) == 1:
                    valore = float(numeri[0])
    if valore is not None and 0 < valore <= ORE_MAX_PLAUSIBILI:
        return valore, False
    try:
        valore = _numero(ore_llm) if ore_llm not in (None, "") else None
    except (TypeError, ValueError):
        valore = None
    if valore is not None and 0 < valore <= ORE_MAX_PLAUSIBILI:
        return valore, True
    return None, False


_DATA_NUMERICA = r"\d{1,2}\s?[/.\-]\s?\d{1,2}\s?[/.\-]\s?\d{2,4}"
_RE_DATA_DI_INIZIO = re.compile(
    r"(?:\bdal|\bda|decorrere dal|decorrenza|\binizio|a partire dal|con decorrenza"
    r"|presa\s+(?:di\s+)?servizio(?:\s+(?:dal|il|entro\s+il))?\s*:?)\s+(?:il\s+|giorno\s+)?"
    + _DATA_NUMERICA, re.IGNORECASE)
_RE_DATA_DI_FINE = re.compile(
    r"(?:\bal|\bfino\s+a(?:l|\s+tutto\s+il)?|\bsino\s+al|\btermine\s+(?:del|il)?"
    r"|\bscadenza\s+(?:del\s+)?contratto)\s*:?\s+(?:il\s+|giorno\s+)?(" + _DATA_NUMERICA + ")",
    re.IGNORECASE)


def data_fine_da_testo(durata_testo):
    """Data di fine del servizio scritta nella frase della durata: quella dopo 'al',
    'fino al', 'sino al'...; altrimenti l'ultima data che non è un inizio ('dal',
    'decorrenza', 'presa di servizio'). None se non c'è."""
    if not durata_testo:
        return None
    testo = ripara_spazi_pdf(str(durata_testo))
    for m in _RE_DATA_DI_FINE.finditer(testo):
        fine = parse_data_it(m.group(1))
        if fine:
            return fine
    date = trova_date(_RE_DATA_DI_INIZIO.sub(" ", testo))
    return date[-1] if date else None


def fine_annuale(data):
    """True se la data è un 31/08 o un 30/06."""
    return data is not None and (data.month, data.day) in ((8, 31), (6, 30))


def possibile_supplenza_su_assenza(data_fine=None, durata_testo=None):
    """True se la frase ha marcatori di temporaneità (assenza, aspettativa, 'salvo
    rientro'...) ma la fine è un 31/08 o un 30/06: il posto può essere comunque ad anno
    completo, quindi non si esclude (va 'da verificare')."""
    t = _pulisci_per_marcatori(durata_testo)
    if not any(m in t for m in _MARCATORI_TEMPORANEA):
        return False
    fine = parse_data_it(data_fine) if data_fine else None
    return fine_annuale(fine or data_fine_da_testo(durata_testo))


def classifica_durata(data_fine=None, durata_testo=None):
    """Durata ricalcolata in Python: '31/08', '30/06', 'temporanea' o 'sconosciuta'.
    I marcatori di temporaneità (maternità, malattia, congedo, 'fino al rientro',
    'fino all'avente diritto', 'nelle more'...) rendono la supplenza temporanea, salvo
    quando la fine è esplicitamente 31/08 o 30/06: allora 'sconosciuta' (da
    verificare), mai esclusa. Ogni altra data di fine è temporanea."""
    t = _pulisci_per_marcatori(durata_testo)
    fine = parse_data_it(data_fine) if data_fine else None
    if fine is None:
        fine = data_fine_da_testo(durata_testo)
    if any(m in t for m in _MARCATORI_TEMPORANEA):
        return DURATA_SCONOSCIUTA if fine_annuale(fine) else DURATA_TEMPORANEA
    if fine is not None:
        if (fine.month, fine.day) == (8, 31):
            return DURATA_31_08
        if (fine.month, fine.day) == (6, 30):
            return DURATA_30_06
        return DURATA_TEMPORANEA
    if any(m in t for m in _MARCATORI_31_08):
        return DURATA_31_08
    if any(m in t for m in _MARCATORI_30_06):
        return DURATA_30_06
    return DURATA_SCONOSCIUTA


def normalizza_durata(valore):
    """Durata dichiarata dal modello ridotta a uno dei valori di DURATE."""
    t = normalizza_testo(valore)
    if not t:
        return DURATA_SCONOSCIUTA
    if "tempor" in t:
        return DURATA_TEMPORANEA
    if any(m in t for m in ("31/08", "31.08", "31 agosto")):
        return DURATA_31_08
    if any(m in t for m in ("30/06", "30.06", "30 giugno")):
        return DURATA_30_06
    return DURATA_SCONOSCIUTA


def durata_prudente(durata_python, durata_llm):
    """Se Python e modello concordano, quella; altrimenti la più prudente:
    temporanea se uno dei due la dice, poi sconosciuta."""
    llm = normalizza_durata(durata_llm)
    if durata_python == llm:
        return llm
    if DURATA_TEMPORANEA in (durata_python, llm):
        return DURATA_TEMPORANEA
    return DURATA_SCONOSCIUTA


_RE_ORA_SPEZZATA = re.compile(r"(?<![a-z])(?:ore|h)\.?\s*(\d)\s?(\d)?\s*[:.,]\s*(\d)\s?(\d)(?!\d)")
_RE_ORA_INTERA = re.compile(r"(?<![a-z])(?:ore|h)\.?\s*(\d{1,2})(?!\s*[:.,/]?\s*\d)")
_RE_ORA_SEMPLICE = re.compile(r"(?<![\d/.])(\d{1,2})[:.](\d{2})(?![\d/.])")


def estrai_ora(testo):
    """Ora del giorno in una frase ('ore 1 0:00', 'ore 8.00', 'ore 12', '09:00') o None."""
    t = normalizza_testo(testo)
    if not t:
        return None
    m = _RE_ORA_SPEZZATA.search(t)
    if m:
        ore, minuti = int(m.group(1) + (m.group(2) or "")), int(m.group(3) + m.group(4))
    else:
        m = _RE_ORA_INTERA.search(t)
        if m:
            ore, minuti = int(m.group(1)), 0
        else:
            m = _RE_ORA_SEMPLICE.search(t)
            if not m:
                return None
            ore, minuti = int(m.group(1)), int(m.group(2))
    if 0 <= ore <= 23 and 0 <= minuti <= 59:
        return dt.time(ore, minuti)
    return None


def _data_scadenza_da_testo(testo):
    """Data di scadenza in una frase. Con più date: quella dopo 'entro', 'scad...',
    'termine', 'non oltre'; altrimenti quella dopo 'al' ('dal 22/09 al 25/09');
    altrimenti l'ULTIMA (la prima, di solito, è l'apertura o la pubblicazione)."""
    date = trova_date(testo)
    if len(date) <= 1:
        return date[0] if date else None
    m = re.search(r"(entro|scad|termine|non oltre|perentori)", testo, re.IGNORECASE)
    if m:
        dopo = trova_date(testo[m.start():])
        if dopo:
            return dopo[0]
    m = re.search(r"(?:\bal|\bfino\s+al|\bsino\s+al)\s+(?:giorno\s+)?(" + _DATA_NUMERICA + ")",
                  testo, re.IGNORECASE)
    if m and parse_data_it(m.group(1)):
        return parse_data_it(m.group(1))
    return date[-1]


def _scadenza_iso(giorno, ora=None):
    return f"{giorno.isoformat()}T{ora:%H:%M}" if ora else giorno.isoformat()


_NUMERI_PAROLE = {"un": 1, "uno": 1, "una": 1, "due": 2, "tre": 3, "quattro": 4, "cinque": 5,
                  "sei": 6, "sette": 7, "dieci": 10, "quindici": 15}


def ricava_scadenza(scadenza_llm, scadenza_testo, data_pubblicazione, relativa_llm=False):
    """(scadenza ISO 'aaaa-mm-ggThh:mm' o 'aaaa-mm-gg', relativa). Prima dalla frase
    originale (data esplicita, poi 'entro N giorni/ore' dalla data di pubblicazione),
    infine dal valore calcolato dal modello."""
    testo = ripara_spazi_pdf(str(scadenza_testo or ""))
    t = normalizza_testo(testo)
    # Termine relativo ("entro 3 giorni dalla pubblicazione", "entro 48 ore dal 21/09/2026"):
    # si conta dalla data scritta dopo "dal/dalla", altrimenti dalla pubblicazione, ma
    # solo se la frase non contiene anche una data assoluta (che allora vince).
    numero = r"(\d{1,3}|" + "|".join(_NUMERI_PAROLE) + r")"
    relativo = (re.search(r"entro\s+(?:e non oltre\s+)?(?:i\s+)?" + numero + r"\s+(giorn)", t)
                or re.search(r"entro\s+(?:e non oltre\s+)?(?:le\s+)?" + numero + r"\s+(ore)\b", t))
    if relativo:
        n = _NUMERI_PAROLE.get(relativo.group(1)) or int(relativo.group(1))
        giorni = n if relativo.group(2) == "giorn" else max(1, -(-n // 24))
        m_base = re.search(r"\bdal(?:la|l)?\b[^0-9]{0,40}(\d{1,2}\s?[/.\-]\s?\d{1,2}\s?[/.\-]\s?\d{2,4})", t)
        if m_base:
            base = parse_data_it(m_base.group(1))
        else:
            base = None if trova_date(testo) else parse_data_it(data_pubblicazione)
        if base:
            return _scadenza_iso(base + dt.timedelta(days=giorni)), True
    giorno = _data_scadenza_da_testo(testo) if testo else None
    giorno_llm = parse_data_it(scadenza_llm)
    pubblicazione = parse_data_it(data_pubblicazione)
    if giorno and giorno_llm and pubblicazione and giorno < giorno_llm and giorno <= pubblicazione:
        # La data presa dalla frase non è dopo la pubblicazione (apertura delle
        # candidature, data dell'avviso): vale quella, più tarda, del modello.
        giorno = None
    if giorno:
        return _scadenza_iso(giorno, estrai_ora(testo)), False
    giorno = giorno_llm
    if giorno:
        return _scadenza_iso(giorno, estrai_ora(str(scadenza_llm))), bool(relativa_llm)
    return None, False


def scadenza_come_datetime(scadenza):
    """Scadenza (ISO, date o datetime) come datetime con fuso. Solo data -> 23:59:59."""
    if not scadenza:
        return None
    fuso = _fuso() or adesso().tzinfo
    if isinstance(scadenza, dt.datetime):
        return scadenza if scadenza.tzinfo else scadenza.replace(tzinfo=fuso)
    if isinstance(scadenza, dt.date):
        return dt.datetime.combine(scadenza, dt.time(23, 59, 59), tzinfo=fuso)
    testo = str(scadenza).strip()
    try:
        if len(testo) <= 10:
            return dt.datetime.combine(dt.date.fromisoformat(testo), dt.time(23, 59, 59),
                                       tzinfo=fuso)
        valore = dt.datetime.fromisoformat(testo)
    except ValueError:
        return None
    return valore if valore.tzinfo else valore.replace(tzinfo=fuso)


VALIDITA_ETICHETTE = {
    "valido": "valido",
    "valido_presunto": "valido (scadenza non indicata)",
    "scaduto": "scaduto",
    "scaduto_presunto": "scaduto (presunto)",
    "incerto": "validità non determinabile",
}


def valuta_validita(scadenza, data_pubblicazione=None, ora=None):
    """{'stato', 'scadenza' (datetime o None), 'entro_24h'}. Stati: valido, scaduto,
    valido_presunto / scaduto_presunto (nessuna scadenza: valido se pubblicato da non
    più di GIORNI_VALIDITA_SENZA_SCADENZA giorni), incerto (né scadenza né data)."""
    ora = ora or adesso()
    limite = scadenza_come_datetime(scadenza)
    if limite is not None:
        if ora > limite:
            return {"stato": "scaduto", "scadenza": limite, "entro_24h": False}
        return {"stato": "valido", "scadenza": limite,
                "entro_24h": limite - ora <= dt.timedelta(hours=24)}
    pubblicazione = parse_data_it(data_pubblicazione)
    if pubblicazione is None:
        return {"stato": "incerto", "scadenza": None, "entro_24h": False}
    if (ora.date() - pubblicazione).days <= GIORNI_VALIDITA_SENZA_SCADENZA:
        return {"stato": "valido_presunto", "scadenza": None, "entro_24h": False}
    return {"stato": "scaduto_presunto", "scadenza": None, "entro_24h": False}


def valida_codice_meccanografico(codice, sorgente=None):
    """Codice meccanografico (4 lettere, 5 cifre, 1 carattere) se ben formato e, quando
    si passa il testo sorgente, presente in esso; altrimenti None."""
    c = re.sub(r"\s+", "", str(codice or "")).upper()
    if not _RE_CODICE_MECCANOGRAFICO.match(c):
        return None
    if sorgente is not None and c.lower() not in _compatta(sorgente):
        return None
    return c


def motivo_esclusione(durata, ore, data_fine, data_pubblicazione, anno):
    """Perché un interpello A041 NON va nel report (None se supera i filtri)."""
    if durata == DURATA_TEMPORANEA:
        return "supplenza temporanea"
    if data_fine and fine_annuale(data_fine) and data_fine.year != anno[1]:
        return f"altro anno scolastico (fine {data_fine:%d/%m/%Y})"
    if data_pubblicazione and data_pubblicazione < inizio_periodo_anno(anno):
        return (f"pubblicato prima dell'a.s. {etichetta_anno_scolastico(anno)} "
                f"({data_pubblicazione:%d/%m/%Y})")
    if ore is not None and ore < ORE_MIN:
        return f"meno di {ORE_MIN} ore ({ore:g})"
    return None


def sezione_interpello(r):
    """'escluso', 'da_verificare', '31/08' o '30/06' (r: dizionario o riga SQLite)."""
    if r["motivo_esclusione"] or r["durata"] == DURATA_TEMPORANEA:
        return "escluso"
    if r["durata"] not in (DURATA_31_08, DURATA_30_06) or r["ore_settimanali"] is None \
            or r["cdc_dedotta"]:
        return "da_verificare"
    return r["durata"]


def _stringa(valore, massimo=500):
    if valore is None or isinstance(valore, (dict, list)):
        return None
    s = re.sub(r"\s+", " ", str(valore)).strip()
    if not s or s.lower() in ("null", "none", "n/d", "nd", "n.d.", "-", "non indicato",
                              "non disponibile"):
        return None
    return tronca(s, massimo)


def _intero(valore):
    try:
        n = int(float(str(valore).replace(",", ".")))
        return n if 0 < n < 100 else None
    except (TypeError, ValueError):
        return None


def _url_http(valore, base=None):
    s = _stringa(valore, 1000)
    if not s:
        return None
    if base and not re.match(r"^[a-z][a-z0-9+.-]*:", s, re.IGNORECASE):
        s = urljoin(base, s)
    return s if re.match(r"^https?://", s, re.IGNORECASE) else None


def valuta_voce(ctx, voce, avviso, metodo, sorgente="", url_documento=None):
    """Voce restituita dal modello -> record per la tabella interpelli (colonne di
    _COLONNE_INTERPELLO più 'note'), con tutti i controlli deterministici:
    classe (anti-invenzione in modalità testo), ore, durata ricalcolata, anno
    scolastico, scadenza, codice meccanografico. None se la voce non è A041."""
    if not isinstance(voce, dict):
        return None
    testuale = metodo in ("testo", "tabella")
    compatta = _compatta(sorgente) if testuale else ""
    note = []
    cdc_testo = _stringa(voce.get("cdc_testo"), 200)
    codice, dedotta = normalizza_cdc(cdc_testo) if cdc_testo else (None, True)
    if codice is None:
        codice, _ = normalizza_cdc(voce.get("classe_concorso"))
        dedotta = True
    if codice != CLASSE_A041["codice"]:
        return None
    codici = codici_cdc(cdc_testo) if cdc_testo else []
    if len(set(codici)) > 1 and codici[0] != CLASSE_A041["codice"]:
        # "B016 ... (in compresenza con A041)": la voce è della prima classe citata,
        # salvo che anche il modello dica A041 (e allora resta da verificare).
        if normalizza_cdc(voce.get("classe_concorso"))[0] != CLASSE_A041["codice"]:
            return None
        dedotta = True
    if testuale:
        if cdc_testo and not frase_nel_testo(cdc_testo, compatta):
            note.append("frase della classe non ritrovata nel testo")
            dedotta = True
        if not a041_esplicita(sorgente):
            dedotta = True
    ore, ore_dedotte = ricava_ore(voce.get("ore_settimanali"), voce.get("ore_testo"))
    if testuale and voce.get("ore_testo") and not frase_nel_testo(voce.get("ore_testo"), compatta):
        ore_dedotte = True
    data_inizio = parse_data_it(_stringa(voce.get("data_inizio")))
    data_fine = parse_data_it(_stringa(voce.get("data_fine")))
    durata_testo = _stringa(voce.get("durata_testo"))
    durata = durata_prudente(classifica_durata(data_fine, durata_testo), voce.get("durata"))
    if data_fine is None and fine_annuale(data_fine_da_testo(durata_testo)):
        # La data scritta nella frase (anche di un altro anno: il controllo dell'a.s.
        # la deve vedere), non quella dell'a.s. corrente.
        data_fine = data_fine_da_testo(durata_testo)
    if fine_annuale(data_fine) and (durata == DURATA_TEMPORANEA or possibile_supplenza_su_assenza(
            data_fine, durata_testo)):
        # Fine esplicita al 31/08 o al 30/06 ma supplenza "su assenza" (per Python o per
        # il modello): può essere comunque un posto ad anno completo. Da verificare,
        # mai escluso.
        durata = DURATA_SCONOSCIUTA
        note.append("possibile supplenza su assenza del titolare")
    if data_fine is None and durata == DURATA_31_08:
        data_fine = fine_anno_scolastico(ctx.anno)
    elif data_fine is None and durata == DURATA_30_06:
        data_fine = fine_lezioni(ctx.anno)
    data_pubblicazione = (parse_data_it(avviso.data_pubblicazione)
                          or parse_data_it(_stringa(voce.get("data_pubblicazione"))))
    scadenza, relativa = ricava_scadenza(_stringa(voce.get("scadenza_candidatura")),
                                         voce.get("scadenza_testo"), data_pubblicazione,
                                         voce.get("scadenza_relativa") is True)
    provincia = avviso.provincia
    if not provincia:
        sigla = str(voce.get("provincia") or "").strip().upper()
        provincia = sigla if sigla in SIGLE_PROVINCE else None
    info_provincia = provincia_per_sigla(provincia) or {}
    record = {
        "anno_scolastico": ctx.etichetta_anno,
        "regione": info_provincia.get("regione"),
        "provincia": provincia,
        "codice_meccanografico": valida_codice_meccanografico(
            voce.get("codice_meccanografico"), sorgente if testuale else None),
        "nome_scuola": _stringa(voce.get("nome_scuola"), 200),
        "comune": _stringa(voce.get("comune"), 100),
        "classe_concorso": CLASSE_A041["codice"],
        "cdc_testo": cdc_testo,
        "cdc_dedotta": bool(dedotta),
        "ore_settimanali": ore,
        "ore_dedotte": bool(ore_dedotte),
        "tipo_posto": _stringa(voce.get("tipo_posto"), 80) or "comune",
        "posti": _intero(voce.get("posti")),
        "durata": durata,
        "durata_testo": durata_testo,
        "data_inizio": data_inizio,
        "data_fine": data_fine,
        "scadenza_candidatura": scadenza,
        "scadenza_testo": _stringa(voce.get("scadenza_testo")),
        "scadenza_relativa": relativa,
        "data_pubblicazione": data_pubblicazione,
        "modalita_candidatura": _stringa(voce.get("modalita_candidatura"), 200),
        "contatto_candidatura": _stringa(voce.get("contatto_candidatura"), 200),
        "link_candidatura": _url_http(voce.get("link_candidatura"), avviso.url),
        "url_avviso": avviso.url,
        "url_documento": url_documento,
        "metodo_estrazione": metodo,
        "motivo_esclusione": motivo_esclusione(durata, ore, data_fine, data_pubblicazione,
                                               ctx.anno),
        "json_grezzo": tronca(json.dumps(voce, ensure_ascii=False), 4000),
    }
    record["nome_scuola_norm"] = normalizza_nome_scuola(record["nome_scuola"])
    record["note"] = note
    return record


# --- Deduplica ------------------------------------------------------------------

def _token_significativi(nome_norm):
    return {t for t in str(nome_norm or "").split() if len(t) >= 3}


def jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _comuni_compatibili(a, b):
    a, b = normalizza_testo(a), normalizza_testo(b)
    return not a or not b or a == b or a in b or b in a


def trova_interpello_simile(conn, dati):
    """chiave_dedup di un interpello già salvato che è quasi certamente lo stesso
    (ripubblicato o scritto diversamente), oppure None. Stessa provincia, classe e
    anno; stesso codice meccanografico, oppure ore e durata compatibili, comune
    compatibile e Jaccard >= 0.5 sui token significativi del nome."""
    righe = conn.execute(
        "SELECT chiave_dedup, codice_meccanografico, comune, nome_scuola_norm, "
        "ore_settimanali, durata, data_fine FROM interpelli WHERE anno_scolastico=? "
        "AND classe_concorso=? AND provincia IS ?",
        (dati.get("anno_scolastico"), normalizza_classe(dati.get("classe_concorso")),
         dati.get("provincia"))).fetchall()
    codice = dati.get("codice_meccanografico")
    token = _token_significativi(dati.get("nome_scuola_norm")
                                 or normalizza_nome_scuola(dati.get("nome_scuola")))
    ore = dati.get("ore_settimanali")
    durata = dati.get("durata") or DURATA_SCONOSCIUTA
    fine = data_iso(parse_data_it(dati.get("data_fine")))
    for r in righe:
        # Temporaneo e non temporaneo non si fondono mai.
        if (r["durata"] == DURATA_TEMPORANEA) != (durata == DURATA_TEMPORANEA):
            continue
        if r["durata"] != durata and DURATA_SCONOSCIUTA not in (r["durata"], durata):
            continue
        if r["ore_settimanali"] is not None and ore is not None and \
                float(r["ore_settimanali"]) != float(ore):
            continue
        if r["data_fine"] and fine and r["data_fine"] != fine:
            continue
        if codice and r["codice_meccanografico"]:
            if codice == r["codice_meccanografico"]:
                return r["chiave_dedup"]
            continue
        if not _comuni_compatibili(dati.get("comune"), r["comune"]):
            continue
        if jaccard(token, _token_significativi(r["nome_scuola_norm"])) >= 0.5:
            return r["chiave_dedup"]
    return None


def salva_record(conn, record, esecuzione_id=None):
    """Deduplica (chiave esatta, poi fusione approssimata) e salvataggio.
    Restituisce (id, 'nuovo' | 'visto' | 'ripubblicato')."""
    dati = dict(record)
    dati.pop("note", None)
    if not dati.get("chiave_dedup"):
        chiave = calcola_chiave_dedup(dati)
        esiste = conn.execute("SELECT 1 FROM interpelli WHERE chiave_dedup=?", (chiave,)).fetchone()
        dati["chiave_dedup"] = chiave if esiste else (trova_interpello_simile(conn, dati) or chiave)
    return salva_interpello(conn, dati, esecuzione_id)


# =============================================================================
# SEZIONE 12d - PIPELINE: ANALISI DI UN AVVISO
# =============================================================================
# cache delle fonti -> pre-filtro gratuito (regex) -> LLM sul testo dei soli blocchi
# rilevanti -> ripiego visione (limitato) -> filtro deterministico -> deduplica.

MAX_CARATTERI_PAGINA_LLM = 8000        # testo della pagina mandato come contesto
MAX_CARATTERI_DOCUMENTO_INTERO = 20000  # oltre, di un documento si mandano solo le pagine utili
PAGINA_QUASI_VUOTA = 200               # caratteri: sotto, una pagina senza allegati si guarda
_LOCK_PDFIUM = threading.Lock()        # PDFium non è thread-safe


@dataclass
class Blocco:
    """Porzione di testo mandata al modello: la pagina o un documento."""
    etichetta: str                      # "PAGINA" oppure "DOCUMENTO n"
    testo: str
    documento: Documento = None
    pagine_a041: list = field(default_factory=list)


def impronta_avviso(avviso):
    """Hash del contenuto dell'avviso (testo + allegati) per la cache delle fonti."""
    parti = [avviso.titolo or "", avviso.testo or "", avviso.contesto or ""]
    parti += [d.hash or hash_testo(d.dati or b"") for d in avviso.documenti]
    return hash_testo("\x00".join(parti))


def blocchi_rilevanti(avviso):
    """(blocchi per il modello, documenti che richiedono la visione). Un documento
    entra solo se nomina A041 (pre-filtro), e se è lungo solo con le pagine utili
    (la prima, quelle con A041 e le successive); la pagina entra come contesto
    quando c'è almeno un blocco rilevante."""
    documenti, da_vedere, visti = [], [], set()
    for n, doc in enumerate(avviso.documenti, 1):
        if doc.errore or (doc.hash and doc.hash in visti):
            continue                    # illeggibile, o stesso file allegato due volte
        visti.add(doc.hash)
        if doc.senza_testo:
            da_vedere.append(doc)
        pagine = [i for i, t in enumerate(doc.pagine) if contiene_a041(t)]
        if not pagine:
            continue
        if sum(len(t) for t in doc.pagine) <= MAX_CARATTERI_DOCUMENTO_INTERO:
            scelte = list(range(len(doc.pagine)))
        else:
            scelte = sorted({0} | set(pagine)
                            | {i + 1 for i in pagine if i + 1 < len(doc.pagine)})
        if len(doc.pagine) > 1:
            testo = "\n".join(f"[pagina {i + 1}]\n{doc.pagine[i].strip()}" for i in scelte)
        else:
            testo = doc.pagine[0].strip()
        documenti.append(Blocco(f"DOCUMENTO {n}", testo, doc, pagine))
    testo_pagina = "\n".join(x for x in (avviso.titolo, avviso.contesto, avviso.testo) if x)
    blocchi = []
    if testo_pagina.strip() and (documenti or contiene_a041(testo_pagina)):
        blocchi.append(Blocco("PAGINA", testo_pagina))
    return blocchi + documenti, da_vedere


def _righe_contesto(ctx, avviso):
    info = provincia_per_sigla(avviso.provincia) or {}
    pubblicazione = parse_data_it(avviso.data_pubblicazione)
    righe = ["CONTESTO"]
    if info:
        righe.append(f"- Ufficio scolastico provinciale: {info['nome']} ({info['sigla']})")
    righe += [
        f"- URL dell'avviso: {avviso.url}",
        "- Data di pubblicazione dell'avviso: "
        + (f"{pubblicazione:%d/%m/%Y}" if pubblicazione else "non nota"),
        f"- Oggi: {ctx.oggi:%d/%m/%Y}",
        f"- Anno scolastico corrente: {ctx.etichetta_anno} (termine delle lezioni "
        f"{fine_lezioni(ctx.anno):%d/%m/%Y}, fine dell'anno scolastico "
        f"{fine_anno_scolastico(ctx.anno):%d/%m/%Y})",
    ]
    return righe


def componi_messaggio(ctx, avviso, blocchi):
    """(messaggio per il modello, testo sorgente effettivamente inviato)."""
    righe = _righe_contesto(ctx, avviso) + [""]
    sorgente = []
    disponibili = MAX_CARATTERI_LLM
    for b in blocchi:
        if disponibili <= 500:
            break
        limite = MAX_CARATTERI_PAGINA_LLM if b.etichetta == "PAGINA" else disponibili
        testo = tronca(b.testo, max(500, min(limite, disponibili)))
        intestazione = f"=== {b.etichetta}"
        if b.documento is not None:
            intestazione += f": {b.documento.nome or 'allegato'} ({b.documento.url})"
        righe += [intestazione + " ===", testo, ""]
        sorgente.append(testo)
        disponibili -= len(testo)
    return "\n".join(righe), "\n".join(sorgente)


def componi_messaggio_visione(ctx, avviso, documento, indici):
    righe = _righe_contesto(ctx, avviso)
    if avviso.titolo:
        righe.append(f"- Titolo dell'avviso: {tronca(avviso.titolo, 300)}")
    if avviso.contesto:
        righe.append(f"- {tronca(avviso.contesto, 500)}")
    if documento is None:
        righe.append("L'immagine è la schermata della pagina dell'avviso.")
    elif documento.tipo == "immagine":
        righe.append(f"L'immagine è il documento {documento.nome or documento.url}.")
    else:
        righe.append("Le immagini sono le pagine " + ", ".join(str(i + 1) for i in indici)
                     + f" del documento {documento.nome or 'allegato'} ({documento.url}).")
    righe.append('Nel campo "fonte" metti "DOCUMENTO 1".')
    return "\n".join(righe)


def voci_da_risposta(dati):
    """Lista delle voci (dizionari) nella risposta del modello."""
    if isinstance(dati, dict):
        dati = dati.get("interpelli", [])
    return [v for v in (dati or []) if isinstance(v, dict)] if isinstance(dati, list) else []


def voce_incompleta(voce):
    """True se mancano i campi chiave (ore oppure durata/fine): serve la visione."""
    ore_mancanti = voce.get("ore_settimanali") in (None, "") and not voce.get("ore_testo")
    durata_mancante = (normalizza_durata(voce.get("durata")) == DURATA_SCONOSCIUTA
                       and not voce.get("data_fine") and not voce.get("durata_testo"))
    return ore_mancanti or durata_mancante


def _indici_unici(indici, massimo=MAX_PAGINE_VISIONE_DOCUMENTO):
    visti = []
    for i in indici:
        if i not in visti:
            visti.append(i)
    return visti[:massimo]


def _problema_unico(risultato, testo):
    if testo not in risultato.problemi:
        risultato.problemi.append(testo)


def _copertura_parziale(risultato, sigla, motivo):
    voce = (sigla or "*", motivo)
    if voce not in risultato.coperture_parziali:
        risultato.coperture_parziali.append(voce)


async def _immagini_per(documento, indici):
    if documento.tipo == "immagine":
        return [documento.dati]

    def rendi():
        with _LOCK_PDFIUM:
            return renderizza_pagine_pdf(documento.dati, indici)
    return await asyncio.to_thread(rendi)


async def analizza_avviso(ctx, avviso, risultato=None, salva=True):
    """Analizza un Avviso e restituisce i record A041 valutati (anche gli esclusi, con
    motivo_esclusione). Con salva=True e ctx.conn usa la cache delle fonti e salva
    nel database (deduplica compresa). Richiede ctx.llm (ClienteLLM aperto).
    Aggiorna `risultato` (RisultatoScansione). Gli errori della singola fonte non
    si propagano: finiscono in fonti_viste e in risultato.problemi."""
    risultato = risultato if risultato is not None else RisultatoScansione()
    log = ctx.log or logging.getLogger(APP)
    conn = ctx.conn if salva else None
    sigla = avviso.provincia or "-"
    for doc in avviso.documenti:
        await asyncio.to_thread(leggi_documento, doc)
    impronta = impronta_avviso(avviso)
    if conn is not None and not ctx.rianalizza and fonte_da_saltare(conn, avviso.url, impronta,
                                                                    visione=ctx.visione):
        risultato.fonti_saltate_cache += 1
        risultato.fonti_lette += 1
        return []

    def registra(esito, dettaglio):
        if conn is not None:
            registra_fonte(conn, avviso.url, esito, tipo="avviso", provincia=avviso.provincia,
                           hash_contenuto=impronta, dettaglio=dettaglio,
                           url_padre=avviso.url_padre,
                           data_pubblicazione=data_iso(parse_data_it(avviso.data_pubblicazione)),
                           esecuzione_id=ctx.esecuzione_id)

    blocchi, da_vedere = blocchi_rilevanti(avviso)
    quasi_vuota = (not avviso.documenti and avviso.screenshot is not None
                   and len((avviso.testo or "").strip()) < PAGINA_QUASI_VUOTA)
    if avviso.mancanti:
        elenco = "; ".join(f"{tronca(u, 150)} ({tronca(m, 80)})" for u, m in avviso.mancanti[:3])
        _copertura_parziale(risultato, sigla, f"{avviso.url}: {len(avviso.mancanti)} allegati o pagine "
                                              f"collegate non letti ({elenco}): sarà riletto")
    if not blocchi and not da_vedere and not quasi_vuota:
        if avviso.mancanti:
            # L'A041 potrebbe essere proprio nell'allegato non scaricato.
            registra("errore", "allegati o pagine collegate non letti: "
                     + "; ".join(u for u, _ in avviso.mancanti[:5]))
            risultato.fonti_errore += 1
            return []
        registra("irrilevante", "nessuna menzione di A041 (pre-filtro, nessuna chiamata al modello)")
        risultato.fonti_lette += 1
        return []

    llm = ctx.llm
    if llm is None:
        raise ErroreApp("analizza_avviso richiede ctx.llm (ClienteLLM aperto).")
    voci = []               # (voce, metodo, testo sorgente, url del documento)
    visione_mancata = False
    try:
        richieste_visione = []      # (documento o None, indici delle pagine)
        if blocchi:
            messaggio, sorgente = componi_messaggio(ctx, avviso, blocchi)
            elenco = voci_da_risposta(await llm.chat_json(prompt_estrazione(), messaggio))
            per_etichetta = {b.etichetta: b for b in blocchi}
            documenti_blocchi = [b for b in blocchi if b.documento is not None]
            for v in elenco:
                b = per_etichetta.get(re.sub(r"\s+", " ", str(v.get("fonte") or "")).strip().upper())
                if b is None and len(documenti_blocchi) == 1:
                    b = documenti_blocchi[0]
                url_documento = b.documento.url if b is not None and b.documento else None
                voci.append((v, avviso.metodo or "testo", sorgente, url_documento))
            # A041 nel testo ma nessuna voce, o voci senza ore/durata: si guardano le
            # pagine con A041 (più la prima) dei PDF rilevanti.
            if not elenco or any(voce_incompleta(v) for v in elenco):
                for b in documenti_blocchi:
                    if b.documento.tipo == "pdf" and b.documento not in da_vedere:
                        richieste_visione.append((b.documento, _indici_unici([0] + b.pagine_a041)))
        for doc in da_vedere:
            indici = pagine_senza_testo(doc) or list(range(doc.n_pagine or 1))
            richieste_visione.append((doc, _indici_unici(indici)))
        if quasi_vuota:
            richieste_visione.append((None, []))
        if richieste_visione and not ctx.visione:
            visione_mancata = bool(da_vedere or quasi_vuota)
            log.info("%s: servirebbe la visione ma è disattivata (%s).", avviso.url,
                     "--no-visione" if getattr(ctx.args, "no_visione", False) else "configurazione")
        elif richieste_visione:
            voci_visione = []
            for doc, indici in richieste_visione:
                if doc is None:
                    immagini, metodo, url_documento = [avviso.screenshot], "visione_pagina", None
                else:
                    immagini = await _immagini_per(doc, indici)
                    metodo, url_documento = "visione_pdf", doc.url
                if not immagini:
                    continue
                try:
                    dati = await llm.chat_json_immagini(
                        prompt_estrazione(visione=True),
                        componi_messaggio_visione(ctx, avviso, doc, indici), immagini)
                except VisioneNonSupportata as e:
                    ctx.visione = False
                    visione_mancata = True
                    log.warning("Visione disattivata per questa esecuzione: %s", e)
                    _problema_unico(risultato, "Visione non disponibile: i documenti scansionati "
                                               "non sono stati letti.")
                    break
                for v in voci_da_risposta(dati):
                    voci_visione.append((v, metodo, "", url_documento))
            if voci_visione:
                # Le voci testuali complete restano; quelle incomplete le sostituisce la visione.
                voci = [x for x in voci if not voce_incompleta(x[0])] + voci_visione
    except BudgetEsaurito as e:
        # Fonte non registrata: sarà analizzata alla prossima esecuzione.
        risultato.budget_esaurito = True
        _copertura_parziale(risultato, None, f"budget LLM esaurito ({e}): fonti non analizzate")
        log.warning("Budget LLM esaurito: %s non analizzato.", avviso.url)
        sincronizza_uso_llm(risultato, llm)
        return []
    except ErroreLLM as e:
        if isinstance(e, (RispostaNonValida, RispostaVuota)) and not llm.inutilizzabile:
            # Errore legato a QUESTO avviso (risposta senza JSON, vuota, richiesta
            # rifiutata): si registra e si riprova alle prossime esecuzioni.
            _problema_unico(risultato, f"{sigla}: {avviso.url}: {tronca(str(e), 200)}")
            registra("errore", str(e))
        else:
            # Guasto del servizio (chiave, credito, modello, rete): la colpa non è
            # della fonte, che resta "mai vista" come con il budget esaurito.
            if llm.inutilizzabile and llm.chiamate_riuscite == 0:
                risultato.llm_inutilizzabile = True
            else:
                risultato.llm_interrotto = True
                _copertura_parziale(risultato, None, "LLM non disponibile a metà ricerca "
                                    f"({llm.inutilizzabile or tronca(str(e), 120)}): avvisi non analizzati")
            _problema_unico(risultato, f"LLM: {tronca(str(e), 300)}")
            log.warning("LLM non disponibile: %s non analizzato (sarà riletto).", avviso.url)
        risultato.fonti_errore += 1
        sincronizza_uso_llm(risultato, llm)
        return []
    except ErroreDipendenza:
        raise
    except Exception as e:      # un documento strano non deve fermare la ricerca
        log.warning("Analisi di %s fallita: %s: %s", avviso.url, e.__class__.__name__,
                    tronca(str(e), 200))
        registra("errore", f"{e.__class__.__name__}: {e}")
        risultato.fonti_errore += 1
        _problema_unico(risultato, f"{sigla}: {avviso.url}: errore {e.__class__.__name__}")
        sincronizza_uso_llm(risultato, llm)
        return []

    record = []
    chiavi = set()
    for v, metodo, sorgente, url_documento in voci:
        r = valuta_voce(ctx, v, avviso, metodo, sorgente, url_documento)
        if r is None:
            log.debug("Voce scartata (non A041) in %s: %s", avviso.url, tronca(str(v), 200))
            continue
        chiave = calcola_chiave_dedup(r)
        if chiave in chiavi:            # stesso posto letto due volte nello stesso avviso
            continue
        chiavi.add(chiave)
        record.append(r)
    if conn is not None:
        for r in record:
            r["id"], r["stato_db"] = salva_record(conn, r, ctx.esecuzione_id)
            risultato.interpelli_trovati += 1
            if r["stato_db"] == "nuovo":
                risultato.interpelli_nuovi += 1
            elif r["stato_db"] == "ripubblicato":
                risultato.interpelli_ripubblicati += 1
    if avviso.mancanti:
        # Qualcosa non è stato letto: esito riprovabile, anche se qualche posto è uscito
        # (l'allegato mancante può contenerne altri). La deduplica evita i doppioni.
        registra("errore", f"{len(record)} interpelli A041; allegati o pagine collegate non letti: "
                 + "; ".join(u for u, _ in avviso.mancanti[:5]))
        risultato.fonti_errore += 1
    elif record:
        registra("estratto", f"{len(record)} interpelli A041")
    elif visione_mancata:
        registra("illeggibile", "documento scansionato o pagina vuota: serve la visione")
        _problema_unico(risultato, f"{sigla}: documento scansionato non letto (visione "
                                   f"disattivata): {avviso.url}")
    else:
        registra("irrilevante", "A041 citata ma nessun posto A041 estratto")
    risultato.fonti_lette += 1
    sincronizza_uso_llm(risultato, llm)
    return record


def record_per_stampa(r, ora=None):
    """Record in forma JSON-friendly per --analizza-*: date ISO, sezione e validità."""
    uscita = {k: (v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else v)
              for k, v in r.items() if k not in ("json_grezzo", "nome_scuola_norm")}
    validita = valuta_validita(r.get("scadenza_candidatura"), r.get("data_pubblicazione"), ora)
    uscita["sezione"] = sezione_interpello(r)
    uscita["validita"] = VALIDITA_ETICHETTE[validita["stato"]]
    uscita["scade_entro_24h"] = validita["entro_24h"]
    return uscita


# --- Utilità per URL e pagine (usate anche da --analizza-url) ------------------------


def url_scaricabile(url):
    """Google Drive/Docs: URL di download diretto; gli altri restano uguali."""
    m = re.search(r"drive\.google\.com/file/d/([\w-]+)", url)
    if m:
        return f"https://drive.google.com/uc?export=download&id={m.group(1)}"
    m = re.search(r"docs\.google\.com/document/d/([\w-]+)", url)
    if m:
        return f"https://docs.google.com/document/d/{m.group(1)}/export?format=pdf"
    return url


def link_della_pagina(sorgente_html, base):
    """Tutti gli href assoluti (http/https) della pagina, senza doppioni."""
    bs4 = importa("bs4", obbligatorio=False)
    if bs4 is not None:
        hrefs = [a.get("href") for a in bs4.BeautifulSoup(sorgente_html, "html.parser").find_all("a")]
    else:
        hrefs = re.findall(r"""<a\s[^>]*href\s*=\s*["']([^"']+)["']""", sorgente_html, re.IGNORECASE)
    visti = []
    for h in hrefs:
        u = _url_http(html.unescape(h or ""), base)
        if u and u.split("#")[0] not in visti:
            visti.append(u.split("#")[0])
    return visti


def data_pubblicazione_da_html(sorgente_html, url):
    for modello in (r'property=["\']article:published_time["\']\s+content=["\']([^"\']+)',
                    r'content=["\']([^"\']+)["\']\s+property=["\']article:published_time',
                    r'<time[^>]+datetime=["\']([^"\']+)'):
        m = re.search(modello, sorgente_html, re.IGNORECASE)
        if m and parse_data_it(m.group(1)):
            return parse_data_it(m.group(1))
    m = re.search(r"/(20\d{2})/(\d{2})/(\d{2})/", url)
    if m:
        return _crea_data(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return None


def provincia_da_url(url):
    """Sigla della provincia la cui fonte ufficiale ospita `url`, oppure None."""
    parti = urlparse(url)
    host = (parti.hostname or "").lower()
    for p in PROVINCE:
        par = p["parametri"]
        for chiave in ("base", "url", "url_pagina"):
            if par.get(chiave) and (urlparse(par[chiave]).hostname or "").lower() == host:
                if p["adattatore"] != "mim_liferay" or f"/web/{par['slug']}/" in parti.path:
                    return p["sigla"]
    return None


def _provincia_indicata(ctx):
    """Sigla se l'utente ha indicato una sola provincia con --provincia."""
    if getattr(ctx.args, "provincia", None) and len(ctx.province) == 1:
        return ctx.province[0]["sigla"]
    return None


async def _analizza_singolo(ctx, prepara_avviso):
    risultato = RisultatoScansione()
    avviso = await prepara_avviso()
    async with crea_cliente_llm(ctx) as llm:
        ctx.llm = llm
        try:
            record = await analizza_avviso(ctx, avviso, risultato, salva=False)
        finally:
            ctx.llm = None
        if sys.stderr is not None:
            print(f"Allegati letti: {len(avviso.documenti)}; LLM: {llm.riepilogo()}", file=sys.stderr)
    if risultato.llm_inutilizzabile or risultato.fonti_errore:
        raise ErroreFonti("Analisi non riuscita: " + "; ".join(risultato.problemi or ["errore"]))
    for problema in risultato.problemi:
        if sys.stderr is not None:
            print(f"Attenzione: {problema}", file=sys.stderr)
    return [record_per_stampa(r) for r in record]


async def avviso_da_url(ctx, url, provincia=None):
    """Legge con il browser un avviso o documento qualunque, con allegati e pagine dei
    portali collegate, usando l'adattatore della provincia se l'URL è di una fonte
    nota (articolo MIM, post WordPress). Le fonti bloccate si segnalano su stderr."""
    sigla = provincia or provincia_da_url(url)
    info = provincia_per_sigla(sigla) if sigla else None
    risultato = RisultatoScansione()
    async with Browser(ctx.log) as browser:
        fonte = crea_fonte(ctx, info or {"sigla": sigla, "parametri": {}}, browser, risultato)
        if isinstance(fonte, FonteTabellaWP):
            fonte = Fonte(ctx, info, browser, risultato)     # il link di una riga è una pagina qualunque
        avviso = await fonte.apri_avviso(Avviso(url=url, provincia=sigla))
    for s, u, motivo in risultato.fonti_bloccate:
        if sys.stderr is not None:
            print(f"Attenzione: fonte bloccata {u}: {motivo} (non aggirata)", file=sys.stderr)
    if avviso is None:
        if sys.stderr is not None:
            print(f"{url}: avviso fuori ambito (riguarda un'altra provincia).", file=sys.stderr)
        return Avviso(url=url, provincia=sigla)
    return avviso


def analizza_url(ctx, url):
    """Analizza un singolo avviso o documento (senza database né email) e restituisce
    la lista degli interpelli A041 estratti e valutati. Usa il browser (JavaScript,
    portali delle scuole, allegati)."""
    async def prepara():
        return await avviso_da_url(ctx, url, _provincia_indicata(ctx))
    return asyncio.run(_analizza_singolo(ctx, prepara))


def analizza_file(ctx, percorso):
    """Come analizza_url, per un file locale (PDF, DOCX, ODT, immagine, HTML, testo)."""
    percorso = Path(percorso)
    dati = percorso.read_bytes()

    async def prepara():
        avviso = Avviso(url=percorso.resolve().as_uri(), provincia=_provincia_indicata(ctx))
        if tipo_da_magic(dati) == "html":
            sorgente = decodifica_testo(dati)
            avviso.testo, avviso.titolo = testo_da_html(sorgente)
            avviso.data_pubblicazione = data_pubblicazione_da_html(sorgente, "")
        else:
            avviso.documenti.append(Documento(url=avviso.url, dati=dati, nome=percorso.name))
        return avviso
    return asyncio.run(_analizza_singolo(ctx, prepara))


# =============================================================================
# SEZIONE 13 - REPORT
# =============================================================================

REPORT_MAX_BYTE = 100 * 1024          # l'HTML del report resta sotto questa dimensione
REPORT_DA_TENERE = 60                 # report conservati in <home>/report
REPORT_MAX_PROBLEMI = 20
_LIMITI_SEZIONE = (100, 40, 15)       # voci per sezione, ridotte se l'HTML è troppo grande

_TITOLI_SEZIONI = (
    ("31/08", "Fino al 31/08 (anno completo)"),
    ("30/06", "Fino al 30/06 (termine lezioni)"),
    ("scaduti", "Scaduti di recente"),
    ("da_verificare", "Da verificare"),
)
_COLORI_ETICHETTE = {"NUOVO": "#1a7f37", "RIPUBBLICATO": "#9a6700", "SCADE ENTRO 24H": "#cf222e",
                     "SCADUTO": "#6e7781", "DA VERIFICARE": "#8250df"}


def _data_it(valore):
    d = parse_data_it(valore) if valore else None
    return f"{d:%d/%m/%Y}" if d else None


def _scadenza_it(valore):
    limite = scadenza_come_datetime(valore)
    if limite is None:
        return None
    if len(str(valore)) <= 10:
        return f"{limite:%d/%m/%Y}"
    return f"{limite:%d/%m/%Y ore %H:%M}"


def _motivi_da_verificare(r):
    motivi = []
    fine = parse_data_it(r["data_fine"]) if r["data_fine"] else None
    if r["durata"] not in (DURATA_31_08, DURATA_30_06) and fine_annuale(fine):
        motivi.append(f"fine al {fine:%d/%m/%Y} ma possibile supplenza su assenza del titolare")
    elif r["durata"] not in (DURATA_31_08, DURATA_30_06):
        motivi.append("durata non chiara")
    if r["ore_settimanali"] is None:
        motivi.append("ore non indicate")
    if r["cdc_dedotta"]:
        motivi.append("classe di concorso dedotta")
    if r.get("_validita", {}).get("stato") == "incerto":
        motivi.append("né scadenza né data di pubblicazione")
    return motivi


def raccogli_interpelli_report(ctx, ora=None):
    """Dizionario sezione -> lista di interpelli (dizionari) per il report.
    Esclusi e temporanei non compaiono MAI. Nei validi prima i nuovi e i
    ripubblicati, poi per scadenza."""
    ora = ora or adesso()
    cfg_report = ctx.cfg.get("report") or {}
    giorni_recenti = int(cfg_report.get("giorni_scaduti_recenti", 7) or 0)
    con_da_verificare = bool(cfg_report.get("sezione_da_verificare", True))
    sigle = [p["sigla"] for p in ctx.province] or None
    sezioni = {chiave: [] for chiave, _ in _TITOLI_SEZIONI}
    for riga in interpelli_anno(ctx.conn, ctx.etichetta_anno, sigle):
        r = dict(riga)
        sezione = sezione_interpello(r)
        if sezione == "escluso":
            continue
        validita = valuta_validita(r["scadenza_candidatura"], r["data_pubblicazione"], ora)
        r["_validita"] = validita
        r["_nuovo"] = not r["notificato_il"]
        r["_ripubblicato"] = bool(r["ripubblicato_dopo_notifica"])
        if validita["stato"] in ("scaduto", "scaduto_presunto"):
            if validita["scadenza"] is not None:
                riferimento = validita["scadenza"].date()
            else:
                riferimento = parse_data_it(r["data_pubblicazione"]) + dt.timedelta(
                    days=GIORNI_VALIDITA_SENZA_SCADENZA)
            if sezione != "da_verificare" and (ora.date() - riferimento).days <= giorni_recenti:
                sezioni["scaduti"].append(r)
            continue
        if validita["stato"] == "incerto" or sezione == "da_verificare":
            if con_da_verificare:
                sezioni["da_verificare"].append(r)
            continue
        sezioni[sezione].append(r)
    lontano = dt.datetime.max.replace(tzinfo=dt.timezone.utc)
    for chiave, voci in sezioni.items():
        if chiave == "scaduti":
            voci.sort(key=lambda r: r["_validita"]["scadenza"] or lontano.replace(year=1),
                      reverse=True)
        else:
            voci.sort(key=lambda r: (not r["_nuovo"], not r["_ripubblicato"],
                                     r["_validita"]["scadenza"] or lontano,
                                     r["provincia"] or "", r["nome_scuola"] or ""))
    return sezioni


def _etichette(r, sezione):
    etichette = []
    if sezione == "scaduti":
        etichette.append("SCADUTO")
    else:
        if r["_nuovo"]:
            etichette.append("NUOVO")
        if r["_ripubblicato"]:
            etichette.append("RIPUBBLICATO")
        if r["_validita"]["entro_24h"]:
            etichette.append("SCADE ENTRO 24H")
    if sezione == "da_verificare":
        etichette.append("DA VERIFICARE")
    return etichette


def _campi_voce(r, sezione):
    """Righe (etichetta, testo, url o None) di una voce, comuni a testo e HTML."""
    scuola = r["nome_scuola"] or "Scuola non indicata"
    if r["codice_meccanografico"]:
        scuola += f" ({r['codice_meccanografico']})"
    luogo = " ".join(x for x in (r["comune"], r["provincia"] and f"({r['provincia']})") if x)
    ore = f"{r['ore_settimanali']:g} ore" if r["ore_settimanali"] is not None else "ore non indicate"
    if r["ore_dedotte"] and r["ore_settimanali"] is not None:
        ore += " (dedotte)"
    posto = r["tipo_posto"] or "comune"
    if r["posti"] and r["posti"] > 1:
        posto += f", {r['posti']} posti"
    righe = [("Posto", f"{ore}, posto {posto}", None)]
    durata = {DURATA_31_08: "fino al 31/08", DURATA_30_06: "fino al 30/06"}.get(r["durata"], "non chiara")
    if r["durata_testo"]:
        durata += f' - "{tronca(r["durata_testo"], 200)}"'
    righe.append(("Durata", durata, None))
    validita = r["_validita"]
    scadenza = _scadenza_it(r["scadenza_candidatura"]) or "non indicata"
    if r["scadenza_relativa"]:
        scadenza += " (calcolata dalla data di pubblicazione)"
    righe.append(("Scadenza", f"{scadenza} - {VALIDITA_ETICHETTE[validita['stato']]}", None))
    candidatura = " - ".join(x for x in (r["modalita_candidatura"], r["contatto_candidatura"]) if x)
    if candidatura:
        righe.append(("Candidatura", candidatura, None))
    if r["link_candidatura"]:
        righe.append(("Link candidatura", r["link_candidatura"], r["link_candidatura"]))
    righe.append(("Avviso", r["url_avviso"], r["url_avviso"]))
    if r["url_documento"] and r["url_documento"] != r["url_avviso"]:
        righe.append(("Documento", r["url_documento"], r["url_documento"]))
    pubblicazione = _data_it(r["data_pubblicazione"]) or "data non nota"
    if (r["n_pubblicazioni"] or 1) > 1:
        pubblicazione += f" ({r['n_pubblicazioni']} pubblicazioni)"
    righe.append(("Pubblicato", pubblicazione, None))
    if str(r["metodo_estrazione"] or "").startswith("visione"):
        righe.append(("Nota", "estratto da scansione, verificare", None))
    if sezione == "da_verificare":
        righe.append(("Da verificare", "; ".join(_motivi_da_verificare(r)) or "-", None))
    return f"{scuola}" + (f" - {luogo}" if luogo else ""), righe


def stato_fonti(ctx, risultato):
    """Per ogni provincia: (sigla, nome, stato, dettagli)."""
    esito = []
    for p in ctx.province:
        s = p["sigla"]
        dettagli = []
        if risultato is None:
            stato = "non scansionata (report dai dati già raccolti)"
        else:
            fallite = [m for sigla, m in risultato.province_fallite if sigla == s]
            bloccate = [(u, m) for sigla, u, m in risultato.fonti_bloccate if sigla == s]
            parziali = [m for sigla, m in risultato.coperture_parziali if sigla == s]
            if fallite:
                stato = "ERRORE"
                dettagli += fallite
            elif bloccate:
                stato = "BLOCCATA (pagina di blocco o captcha: non aggirata)"
            elif parziali:
                stato = "PARZIALE"
            elif s in risultato.province_lette:
                stato = "ok"
            else:
                stato = "non letta" + (" (tempo esaurito)" if risultato.tempo_scaduto else "")
            dettagli += [f"{u} ({m})" for u, m in bloccate]
            dettagli += parziali
            dettagli += [m for sigla, m in risultato.note_fonti if sigla == s]
            numeri = risultato.statistiche_province.get(s)
            if numeri:
                dettagli.append(descrivi_statistiche_provincia(numeri))
        if p.get("dominio_non_gov"):
            dettagli.append(f"sito ufficiale su dominio .it: {p['dominio_non_gov']}")
        esito.append((s, p["nome"], stato, dettagli))
    return esito


def _problemi_fonti(risultato):
    if risultato is None:
        return False
    return bool(risultato.parziale() or risultato.llm_inutilizzabile or risultato.problemi)


def _statistiche(risultato):
    if risultato is None:
        return ["nessuna scansione in questa esecuzione (--solo-report)"]
    r = risultato
    righe = [f"fonti lette {r.fonti_lette} (di cui {r.fonti_saltate_cache} già analizzate, dalla "
             f"cache), in errore {r.fonti_errore}, bloccate {len(r.fonti_bloccate)}",
             f"interpelli A041 trovati {r.interpelli_trovati} (nuovi {r.interpelli_nuovi}, "
             f"ripubblicati {r.interpelli_ripubblicati})",
             f"chiamate al modello {r.chiamate_llm}, pagine lette come immagini {r.pagine_visione}, "
             f"token {r.token_ingresso} in / {r.token_uscita} out"
             + (f", costo {r.costo:.4f} $" if r.costo else "")]
    if r.tempo_scaduto:
        righe.append("tempo massimo esaurito: ricerca interrotta prima della fine")
    return righe


def _e(testo):
    return html.escape(str(testo or ""), quote=True)


def _html_report(ctx, risultato, sezioni, ora, limite, troncate):
    stile_voce = ("border:1px solid #d0d7de;border-radius:6px;padding:8px 10px;margin:8px 0;"
                  "font-family:Arial,Helvetica,sans-serif;font-size:14px")
    parti = ['<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#1f2328">',
             f'<h2 style="margin:0 0 6px 0">Interpelli A041 - a.s. {_e(ctx.etichetta_anno)}</h2>',
             f'<p style="margin:0 0 6px 0;color:#57606a">Report del {ora:%d/%m/%Y alle %H:%M}</p>',
             f'<p style="margin:0 0 6px 0">{_e(_testo_criteri(ctx))}</p>',
             f'<p style="margin:0 0 12px 0">Province: {_e(_testo_province(ctx))}</p>']
    for chiave, titolo in _TITOLI_SEZIONI:
        voci = sezioni[chiave]
        parti.append(f'<h3 style="margin:18px 0 4px 0;border-bottom:2px solid #d0d7de">'
                     f'{_e(titolo)} ({len(voci)})</h3>')
        if not voci:
            parti.append('<p style="color:#57606a;margin:4px 0">Nessuno.</p>')
            continue
        for r in voci[:limite]:
            intestazione, righe = _campi_voce(r, chiave)
            etichette = "".join(
                f'<span style="background:{_COLORI_ETICHETTE.get(x, "#57606a")};color:#fff;'
                f'border-radius:4px;padding:1px 6px;margin-right:6px;font-size:12px">{_e(x)}</span>'
                for x in _etichette(r, chiave))
            parti.append(f'<div style="{stile_voce}"><div style="margin-bottom:4px">{etichette}'
                         f'<b>{_e(intestazione)}</b></div>')
            for etichetta, testo, url in righe:
                valore = (f'<a href="{_e(url)}">{_e(tronca(testo, 160))}</a>'
                          if url and re.match(r"^https?://", url, re.IGNORECASE) else _e(testo))
                parti.append(f'<div><span style="color:#57606a">{_e(etichetta)}:</span> '
                             f'{valore}</div>')
            parti.append("</div>")
        if len(voci) > limite:
            troncate.append(chiave)
            parti.append(f'<p style="color:#57606a">... e altri {len(voci) - limite} '
                         '(elenco accorciato per le dimensioni dell\'email).</p>')
    parti.append('<h3 style="margin:18px 0 4px 0;border-bottom:2px solid #d0d7de">Stato delle fonti</h3>'
                 '<ul style="margin:4px 0;padding-left:20px">')
    for sigla, nome, stato, dettagli in stato_fonti(ctx, risultato):
        colore = "#1a7f37" if stato == "ok" else "#cf222e" if stato.startswith(
            ("ERRORE", "BLOCCATA")) else "#9a6700"
        parti.append(f'<li>{_e(nome)} ({_e(sigla)}): <b style="color:{colore}">{_e(stato)}</b>')
        if dettagli:
            parti.append('<ul style="margin:2px 0;padding-left:18px">'
                         + "".join(f"<li>{_e(d)}</li>" for d in dettagli) + "</ul>")
        parti.append("</li>")
    parti.append("</ul>")
    parziali_generali = [m for s, m in (risultato.coperture_parziali if risultato else []) if s == "*"]
    problemi = parziali_generali + list(risultato.problemi if risultato else [])
    if problemi:
        parti.append('<h3 style="margin:18px 0 4px 0">Problemi</h3><ul style="margin:4px 0;padding-left:20px">'
                     + "".join(f"<li>{_e(tronca(p, 300))}</li>" for p in problemi[:REPORT_MAX_PROBLEMI])
                     + "</ul>")
        if len(problemi) > REPORT_MAX_PROBLEMI:
            parti.append(f"<p>... e altri {len(problemi) - REPORT_MAX_PROBLEMI} (vedi il log).</p>")
    parti.append('<h3 style="margin:18px 0 4px 0">Statistiche</h3><ul style="margin:4px 0;padding-left:20px">'
                 + "".join(f"<li>{_e(x)}</li>" for x in _statistiche(risultato)) + "</ul>")
    parti.append(f'<p style="color:#57606a;font-size:12px">{_e(APP)} {_e(VERSIONE)} - '
                 'dati estratti automaticamente dai siti ufficiali: prima di candidarti verifica '
                 "sempre l'avviso originale.</p></div>")
    return "\n".join(parti)


def _testo_criteri(ctx):
    return (f"Criteri: classe di concorso A041 (A-41, Scienze e tecnologie informatiche), almeno "
            f"{ORE_MIN} ore settimanali, solo posti fino al 31/08 (anno completo) o al 30/06 "
            f"(termine lezioni); supplenze temporanee escluse; solo siti ufficiali; anno "
            f"scolastico {ctx.etichetta_anno}.")


def _testo_province(ctx):
    return ", ".join(f"{p['nome']} ({p['sigla']})" for p in ctx.province) or "nessuna"


def _testo_report(ctx, risultato, sezioni, ora, limite):
    righe = [f"INTERPELLI A041 - a.s. {ctx.etichetta_anno}", f"Report del {ora:%d/%m/%Y alle %H:%M}",
             _testo_criteri(ctx), f"Province: {_testo_province(ctx)}", ""]
    for chiave, titolo in _TITOLI_SEZIONI:
        voci = sezioni[chiave]
        righe += ["=" * 70, f"{titolo.upper()} ({len(voci)})", "=" * 70]
        if not voci:
            righe += ["Nessuno.", ""]
            continue
        for r in voci[:limite]:
            intestazione, campi = _campi_voce(r, chiave)
            etichette = " ".join(f"[{x}]" for x in _etichette(r, chiave))
            righe.append(f"{etichette} {intestazione}".strip())
            righe += [f"   {etichetta}: {testo}" + (f" <{url}>" if url and url != testo else "")
                      for etichetta, testo, url in campi]
            righe.append("")
        if len(voci) > limite:
            righe += [f"... e altri {len(voci) - limite}.", ""]
    righe += ["-" * 70, "STATO DELLE FONTI"]
    for sigla, nome, stato, dettagli in stato_fonti(ctx, risultato):
        righe.append(f" - {nome} ({sigla}): {stato}")
        righe += [f"     {d}" for d in dettagli]
    parziali_generali = [m for s, m in (risultato.coperture_parziali if risultato else []) if s == "*"]
    problemi = parziali_generali + list(risultato.problemi if risultato else [])
    if problemi:
        righe += ["", "PROBLEMI"] + [f" - {tronca(p, 300)}" for p in problemi[:REPORT_MAX_PROBLEMI]]
    righe += ["", "STATISTICHE"] + [f" - {x}" for x in _statistiche(risultato)]
    righe += ["", f"{APP} {VERSIONE}: dati estratti automaticamente dai siti ufficiali; "
                  "verifica sempre l'avviso originale prima di candidarti."]
    return "\n".join(righe) + "\n"


def costruisci_report(ctx, risultato):
    """Report dal database per ctx.etichetta_anno: PRIMA gli interpelli al 31/08,
    POI quelli al 30/06, poi gli scaduti di recente e quelli da verificare; mai i
    temporanei né gli esclusi. Stato di ogni fonte (bloccate, parziali, dominio .it
    per Ancona e Pescara), statistiche e costo. `risultato` è None con --solo-report.
    Report.ids_notificati: i nuovi e i ripubblicati mostrati (da segnare notificati
    SOLO dopo l'invio riuscito). Report.vuoto è False se ci sono problemi alle fonti,
    così la mail parte comunque."""
    ora = adesso()
    sezioni = raccogli_interpelli_report(ctx, ora)
    for limite in _LIMITI_SEZIONE:
        troncate = []
        pagina = _html_report(ctx, risultato, sezioni, ora, limite, troncate)
        if len(pagina.encode("utf-8")) <= REPORT_MAX_BYTE:
            break
    testo = _testo_report(ctx, risultato, sezioni, ora, limite)
    mostrati = {k: v[:limite] for k, v in sezioni.items()}
    ids = [r["id"] for k in ("31/08", "30/06", "da_verificare") for r in mostrati[k]
           if r["_nuovo"] or r["_ripubblicato"]]
    n31, n30, nver = len(sezioni["31/08"]), len(sezioni["30/06"]), len(sezioni["da_verificare"])
    nuovi = sum(1 for k in ("31/08", "30/06") for r in sezioni[k] if r["_nuovo"])
    problemi = _problemi_fonti(risultato)
    oggetto = f"[{APP}] A041 {ctx.etichetta_anno}: {n31} al 31/08, {n30} al 30/06"
    if nuovi:
        oggetto += f" ({nuovi} nuovi)"
    if nver:
        oggetto += f", {nver} da verificare"
    if problemi:
        oggetto += " - ATTENZIONE: fonti con problemi"
    return Report(oggetto=oggetto, testo=testo, html=pagina, n_31_08=n31, n_30_06=n30,
                  n_da_verificare=nver, vuoto=(n31 + n30 + nver == 0 and not problemi),
                  ids_notificati=ids)


def _pulisci_report_vecchi(percorsi, da_tenere=REPORT_DA_TENERE):
    """Tiene gli ultimi `da_tenere` report (gruppi .txt/.html/.eml con lo stesso nome)."""
    gruppi = {}
    for f in percorsi.report.glob("report_*"):
        m = re.fullmatch(r"(report_\d{8}_\d{6}(?:_\d+)?)\.(txt|html|eml)", f.name)
        if m:
            gruppi.setdefault(m.group(1), []).append(f)
    for nome in sorted(gruppi)[:-da_tenere] if len(gruppi) > da_tenere else []:
        for f in gruppi[nome]:
            with contextlib.suppress(OSError):
                f.unlink()


def salva_report(percorsi, report, msg=None):
    """Salva il report in <home>/report (txt, html e, se c'è, il messaggio .eml)
    PRIMA dell'invio; tiene solo gli ultimi REPORT_DA_TENERE. Restituisce il percorso HTML."""
    prepara_cartelle(percorsi)
    base = percorsi.report / f"report_{adesso():%Y%m%d_%H%M%S}"
    n = 1
    while base.with_suffix(".html").exists():
        n += 1
        base = percorsi.report / f"report_{adesso():%Y%m%d_%H%M%S}_{n}"
    scrivi_atomico(base.with_suffix(".txt"), report.testo, privato=True)
    scrivi_atomico(base.with_suffix(".html"), report.html or "", privato=True)
    if msg is not None:
        scrivi_atomico(base.with_suffix(".eml"), bytes(msg), privato=True)
    _pulisci_report_vecchi(percorsi)
    return base.with_suffix(".html")


# =============================================================================
# SEZIONE 8 - RIGA DI COMANDO E MAIN
# =============================================================================

def prepara_console():
    """Console in UTF-8 (Windows usa cp1252). Con pythonw.exe stdout/stderr sono None."""
    for flusso in (sys.stdout, sys.stderr):
        if flusso is not None and hasattr(flusso, "reconfigure"):
            with contextlib.suppress(Exception):
                flusso.reconfigure(encoding="utf-8", errors="replace")


def configura_log(percorsi, verbosita=0):
    """Log su file rotante in <home>/logs (sempre) e su stderr (avvisi; con -v anche
    le informazioni, con -vv il debug). I segreti registrati vengono oscurati."""
    log = logging.getLogger(APP)
    log.setLevel(logging.DEBUG)
    log.propagate = False
    for h in list(log.handlers):
        log.removeHandler(h)
        with contextlib.suppress(Exception):
            h.close()
    filtro = FiltroSegreti()
    formato = FormatterSicuro("%(asctime)s %(livello)-7s [%(process)d] %(message)s",
                              "%Y-%m-%d %H:%M:%S")
    try:
        prepara_cartelle(percorsi)
        nuovo = not percorsi.file_log.exists()
        gestore = logging.handlers.RotatingFileHandler(
            str(percorsi.file_log), maxBytes=2 * 1024 * 1024, backupCount=5, encoding="utf-8")
        if nuovo:
            _restringi_permessi(percorsi.file_log)
        gestore.setLevel(logging.DEBUG if verbosita else logging.INFO)
        gestore.addFilter(filtro)
        gestore.setFormatter(formato)
        log.addHandler(gestore)
    except OSError as e:
        if sys.stderr is not None:
            print(f"Attenzione: log su file non disponibile ({e.__class__.__name__}).",
                  file=sys.stderr)
    if sys.stderr is not None:
        console = logging.StreamHandler(sys.stderr)
        console.setLevel(logging.DEBUG if verbosita >= 2 else
                         logging.INFO if verbosita == 1 else logging.WARNING)
        console.addFilter(filtro)
        console.setFormatter(FormatterSicuro("%(livello)s: %(message)s"))
        log.addHandler(console)
    return log


def crea_parser():
    p = argparse.ArgumentParser(
        prog=Path(__file__).name,
        description=("Cerca interpelli A041 (Scienze e tecnologie informatiche) da almeno "
                     f"{ORE_MIN} ore, al 31/08 o al 30/06, nelle province configurate e manda "
                     "il report via email. Avviarlo da cron o dall'Utilità di pianificazione."),
        epilog=("Codici di uscita: 0 ok o saltato, 1 imprevisto, 2 argomenti, 3 configurazione/"
                "segreti/dipendenze, 4 email non inviata, 5 nessuna fonte leggibile o LLM "
                "inutilizzabile, 6 altra esecuzione in corso."))
    comandi = p.add_mutually_exclusive_group()
    comandi.add_argument("--configura", action="store_true",
                         help="configurazione guidata (provider, chiave, email, SMTP, periodicità)")
    comandi.add_argument("--mostra-config", action="store_true",
                         help="mostra configurazione (segreti mascherati) e percorsi")
    comandi.add_argument("--verifica", action="store_true",
                         help="controlla dipendenze, browser, chiave e modello LLM")
    comandi.add_argument("--test-email", action="store_true",
                         help="manda un'email di prova ai destinatari")
    comandi.add_argument("--solo-report", action="store_true",
                         help="nessuna ricerca: manda il report con i dati già raccolti")
    comandi.add_argument("--analizza-url", metavar="URL",
                         help="analizza un solo avviso o documento e stampa il risultato")
    comandi.add_argument("--analizza-file", metavar="FILE",
                         help="analizza un file locale (PDF, immagine, HTML)")
    comandi.add_argument("--autotest", action="store_true",
                         help="controlli interni offline (nessuna rete, LLM o email)")
    p.add_argument("--forza", action="store_true",
                   help="ignora la guardia di periodicità")
    p.add_argument("--dry-run", action="store_true",
                   help="cerca ma non manda email: salva il report in dati_locali/report")
    p.add_argument("--provincia", action="append", metavar="SIGLA",
                   help="limita la ricerca a una provincia (sigla o nome; ripetibile)")
    p.add_argument("--max-avvisi", type=int, metavar="N",
                   help="analizza al massimo N avvisi per provincia (per prove)")
    p.add_argument("--rianalizza", action="store_true",
                   help="ignora la cache delle fonti già analizzate")
    p.add_argument("--no-visione", action="store_true",
                   help="non manda immagini al modello (PDF scansionati, screenshot)")
    p.add_argument("--home", metavar="DIR",
                   help=f"cartella dei dati locali (predefinita: {NOME_CARTELLA_DATI} accanto "
                        f"allo script; anche con la variabile {ENV_HOME})")
    p.add_argument("-v", "--verbose", action="count", default=0,
                   help="più dettagli a schermo (-vv per il debug)")
    p.add_argument("--version", action="version", version=f"%(prog)s {VERSIONE}")
    return p


def province_da_argomenti(parser, valori, cfg=None):
    """Lista di dizionari PROVINCE: da --provincia oppure dalla configurazione."""
    if valori:
        sigle = []
        for v in valori:
            for pezzo in re.split(r"[,;]+", v):
                if not pezzo.strip():
                    continue
                sigla = provincia_da_testo(pezzo)
                if not sigla:
                    parser.error(f"provincia sconosciuta: {pezzo.strip()!r} (valori: "
                                 + ", ".join(SIGLE_PROVINCE) + ")")
                if sigla not in sigle:
                    sigle.append(sigla)
    else:
        sigle = list((cfg or {}).get("province") or SIGLE_PROVINCE)
    return [provincia_per_sigla(s) for s in sigle if provincia_per_sigla(s)]


def crea_contesto(args, cfg, percorsi, conn=None, api_key=None, province=None):
    giorno = oggi()
    anno = anno_scolastico_corrente(giorno)
    llm_cfg = cfg.get("llm") or {}
    visione_cfg = llm_cfg.get("visione", "auto")
    # "auto": si usa, salvo che --verifica abbia accertato che non funziona.
    visione = (not getattr(args, "no_visione", False) and visione_cfg is not False
               and not (visione_cfg == "auto" and llm_cfg.get("visione_verificata") is False))
    return Contesto(
        args=args, cfg=cfg, percorsi=percorsi, conn=conn, api_key=api_key,
        province=province or [], anno=anno, etichetta_anno=etichetta_anno_scolastico(anno),
        oggi=giorno, scadenza_monotonic=time.monotonic() + TIMEOUT_GLOBALE_S,
        visione=visione,
        rianalizza=bool(getattr(args, "rianalizza", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        max_avvisi=getattr(args, "max_avvisi", None), log=logging.getLogger(APP))


def comando_mostra_config(percorsi, cfg):
    print(f"Cartella dei dati locali: {percorsi.home}")
    for nome, percorso in (("config", percorsi.config), ("segreti su file", percorsi.segreti),
                           ("database", percorsi.database), ("log", percorsi.file_log),
                           ("report", percorsi.report), ("cache", percorsi.cache)):
        print(f"  {nome:<16} {percorso}{'' if percorso.exists() else '  (non ancora creato)'}")
    if cfg is None:
        print("\nNessuna configurazione: esegui --configura da un terminale.")
        return EXIT_CONFIG
    print("\nConfigurazione (senza segreti):")
    print(json.dumps(cfg, indent=2, ensure_ascii=False))
    print("\nSegreti:")
    for nome, info in SEGRETI.items():
        print(f"  {info['descrizione']:<30} {descrivi_segreto(nome, cfg, percorsi)}")
    problemi = valida_config(cfg)
    if problemi:
        print("\nProblemi: " + "; ".join(problemi))
    if percorsi.database.exists():
        with contextlib.closing(apri_database(percorsi)) as conn:
            righe = ultime_esecuzioni(conn, 5)
        if righe:
            print("\nUltime esecuzioni:")
            for r in righe:
                opzioni = [n for n in ("forzata", "dry_run", "prova") if r[n]]
                print(f"  #{r['id']} {r['inizio']} -> {r['fine'] or '...'} {r['esito']}"
                      f"{' (' + ', '.join(opzioni) + ')' if opzioni else ''}"
                      f"{' email inviata' if r['email_inviata'] else ''}")
    stampa_pianificazione(percorsi, cfg)
    return EXIT_CONFIG if problemi else EXIT_OK


VOCI_VERIFICA_BLOCCANTI = ("chiave e chiamata di prova",)


def comando_verifica(args, cfg, percorsi, parser):
    """Controlli senza effetti: dipendenze, classi di concorso, segreti, browser, LLM."""
    codice = EXIT_OK
    print("Dipendenze:")
    for pacchetto, versione in stato_dipendenze().items():
        print(f"  {pacchetto:<16} {versione or 'MANCANTE'}")
        if versione is None and pacchetto != "keyring":
            codice = EXIT_CONFIG
    if not FILE_CLASSI_CONCORSO.exists():
        print(f"  classi_concorso.json assente: uso il ripiego interno ({CLASSE_A041['codice']})")
    else:
        sha1 = hashlib.sha1(FILE_CLASSI_CONCORSO.read_bytes()).hexdigest()
        print(f"  classi_concorso.json presente (sha1 {sha1})")
    print("Segreti:")
    api_key = None
    for nome, info in SEGRETI.items():
        try:
            valore, origine = risolvi_segreto(nome, cfg, percorsi)
            print(f"  {info['descrizione']:<30} {maschera_segreto(nome, valore)} ({origine})")
            if nome == "api_key":
                api_key = valore
        except ErroreApp as e:
            print(f"  {info['descrizione']:<30} PROBLEMA: {e}")
            codice = EXIT_CONFIG
    print("Cartella dei dati:")
    if os.name == "nt":
        larghe = acl_larghe_windows(percorsi.home)
        if larghe is None:
            print(f"  NO  permessi di {percorsi.home}: non verificabili (icacls)")
        elif larghe:
            print(f"  NO  {percorsi.home} è accessibile ad altri utenti del PC: "
                  + "; ".join(larghe[:3]) + f". Cancella {percorsi.home / FILE_ACL_RISTRETTA} e "
                  "rilancia per restringerla, oppure spostala nel profilo con --home.")
            if (cfg.get("segreti") or {}).get("backend") == "file" and codice == EXIT_OK:
                codice = EXIT_CONFIG
        else:
            print(f"  OK  {percorsi.home}: accesso solo all'utente corrente (e SYSTEM)")
    else:
        modo = percorsi.home.stat().st_mode & 0o777
        print(f"  {'OK ' if modo & 0o077 == 0 else 'NO '} {percorsi.home}: permessi {modo:o}")
    ctx = crea_contesto(args, cfg, percorsi, api_key=api_key,
                        province=province_da_argomenti(parser, args.provincia, cfg))
    non_verificati = []
    for titolo, funzione, serve_chiave in (("Browser", verifica_browser, False),
                                           ("LLM", verifica_llm, True)):
        print(f"{titolo}:")
        if serve_chiave and not api_key:
            print("  saltato: manca la chiave API")
            continue
        try:
            voci = funzione(ctx) or []
        except NotImplementedError as e:
            print(f"  non ancora disponibile: {e}")
            non_verificati.append(titolo)
            continue
        except ErroreApp as e:
            print(f"  PROBLEMA: {e}")
            codice = max(codice, e.codice)
            continue
        for voce, ok, dettaglio in voci:
            print(f"  {'OK ' if ok else 'NO '} {voce}: {oscura(dettaglio)}")
            # Solo la chiamata di prova è bloccante: catalogo e visione sono informativi.
            if not ok and voce in VOCI_VERIFICA_BLOCCANTI and codice == EXIT_OK:
                codice = EXIT_FONTI
    if codice != EXIT_OK:
        print(f"\nEsito: problemi (codice {codice})")
    elif non_verificati:
        print("\nEsito: controlli di base superati; NON verificati: " + ", ".join(non_verificati))
    else:
        print("\nEsito: tutto a posto")
    return codice


def comando_analizza(args, cfg, percorsi, parser):
    """--analizza-url / --analizza-file: stampa il JSON estratto e valutato.
    Nessun database (né cache né salvataggio) e nessuna email."""
    api_key, _ = risolvi_segreto("api_key", cfg, percorsi)
    ctx = crea_contesto(args, cfg, percorsi, conn=None, api_key=api_key,
                        province=province_da_argomenti(parser, args.provincia, cfg))
    if args.analizza_url:
        if classifica_url(args.analizza_url) == "vietato":
            raise ErroreApp("URL di un sito NON ufficiale: non lo analizzo.", EXIT_CLI)
        risultati = analizza_url(ctx, args.analizza_url)
    else:
        percorso = Path(args.analizza_file).expanduser()
        if not percorso.is_file():
            raise ErroreApp(f"File non trovato: {percorso}", EXIT_CLI)
        risultati = analizza_file(ctx, percorso)
    print(json.dumps(risultati or [], indent=2, ensure_ascii=False, default=str))
    return EXIT_OK


INTERVALLO_EMAIL_GUASTO_S = 24 * 3600


def email_guasto_recente(conn, ora=None):
    """True se un'email di avviso guasto è già partita nelle ultime 24 ore (esecuzione
    in errore con email_inviata=1: le esecuzioni riuscite hanno esito ok o parziale)."""
    ora = ora or adesso()
    for riga in conn.execute("SELECT fine FROM esecuzioni WHERE esito='errore' AND email_inviata=1 "
                             "AND fine IS NOT NULL ORDER BY fine DESC LIMIT 1"):
        fine = _da_iso_dt(riga["fine"])
        if fine is not None and dt.timedelta(0) <= ora - fine < dt.timedelta(seconds=INTERVALLO_EMAIL_GUASTO_S):
            return True
    return False


def invia_email_guasto(conn, cfg, percorsi, password, motivo, problemi, log):
    """Breve email 'ricerca non eseguita' (al massimo una ogni 24 ore): sotto cron
    l'utente non vede né l'uscita né il log. True se inviata."""
    if email_guasto_recente(conn):
        log.info("Email di avviso guasto già inviata nelle ultime 24 ore: non la ripeto.")
        return False
    righe = [f"ATTENZIONE: la ricerca degli interpelli A041 NON è stata eseguita ({adesso():%d/%m/%Y %H:%M}).",
             "", f"Motivo: {motivo}."]
    righe += [f"- {oscura(tronca(p, 300))}" for p in problemi[:5] if p != motivo]
    righe += ["", "Cosa fare:",
              f"- controlla chiave API, credito e modello con: {comando_configura().replace('--configura', '--verifica')}",
              f"- se serve, rifai la configurazione con: {comando_configura()}",
              "Lo script riprova da solo alle prossime esecuzioni pianificate; questo avviso non "
              "viene ripetuto prima di 24 ore.", f"Log: {percorsi.file_log}"]
    msg = componi_email(cfg, f"ATTENZIONE: ricerca interpelli A041 non eseguita ({motivo})",
                        "\n".join(righe))
    try:
        invia_email(cfg, password, msg)
    except ErroreEmail as e:
        log.error("Email di avviso guasto non inviata: %s", e)
        return False
    log.info("Email di avviso guasto inviata a %s.", ", ".join(cfg["email"]["destinatari"]))
    return True


def esegui_ricerca(args, cfg, percorsi, parser, solo_report=False):
    """Esecuzione normale (o --solo-report): lock, guardia, segreti, ricerca,
    report, email, chiusura dell'esecuzione nel DB."""
    log = logging.getLogger(APP)
    province = province_da_argomenti(parser, args.provincia, cfg)
    # Un'esecuzione ridotta (--provincia, --max-avvisi, --solo-report) è una "prova":
    # non conta per la guardia di periodicità e non la subisce.
    prova = bool(args.provincia or args.max_avvisi or solo_report)
    with contextlib.closing(apri_database(percorsi)) as conn, LockFile(percorsi.lock):
        chiuse = chiudi_esecuzioni_appese(conn)
        if chiuse:
            log.warning("%d esecuzioni rimaste 'in_corso' segnate come interrotte.", chiuse)
        if not (args.forza or args.dry_run or prova):
            esegui, motivo = controlla_guardia(conn, cfg["periodicita_ore"])
            if not esegui:
                log.info("Esecuzione saltata: %s.", motivo)
                return EXIT_OK
            log.info("Guardia superata: %s.", motivo)
            recupero = motivo.startswith("recupero")
        else:
            recupero = False

        api_key = None
        if not solo_report:
            api_key, origine = risolvi_segreto("api_key", cfg, percorsi)
            log.info("Chiave API %s (%s).", mask_key(api_key), origine)
        smtp_password = None
        if not args.dry_run:
            smtp_password, _ = risolvi_segreto("smtp_password", cfg, percorsi)

        ctx = crea_contesto(args, cfg, percorsi, conn=conn, api_key=api_key, province=province)
        ctx.esecuzione_id = inizia_esecuzione(conn, forzata=args.forza, dry_run=args.dry_run,
                                              prova=prova, province=[p["sigla"] for p in province])
        log.info("Esecuzione #%d: a.s. %s, province %s%s%s.", ctx.esecuzione_id,
                 ctx.etichetta_anno, ",".join(p["sigla"] for p in province),
                 " [dry-run]" if args.dry_run else "", " [solo report]" if solo_report else "")

        esito, codice = "errore", EXIT_IMPREVISTO
        risultato = RisultatoScansione() if solo_report else None
        email_inviata = False
        percorso_report = None
        problemi = []
        try:
            if not solo_report:
                risultato = scansiona_fonti(ctx)
                risultato.recupero = recupero
                problemi.extend(risultato.problemi)
                if risultato.llm_inutilizzabile or risultato.fonti_lette == 0:
                    motivo = ("LLM inutilizzabile" if risultato.llm_inutilizzabile
                              else "nessuna fonte leggibile")
                    log.error("Ricerca fallita: %s. Report non inviato.", motivo)
                    problemi.append(motivo)
                    esito, codice = "errore", EXIT_FONTI
                    if not args.dry_run:
                        email_inviata = invia_email_guasto(conn, cfg, percorsi, smtp_password,
                                                           motivo, problemi, log)
                    return codice
            report = costruisci_report(ctx, None if solo_report else risultato)
            invia_se_vuoto = bool((cfg.get("report") or {}).get("invia_se_vuoto", True))
            msg = componi_email(cfg, report.oggetto, report.testo, report.html)
            # Report (txt, html, eml) salvato PRIMA di qualunque tentativo di invio.
            percorso_report = salva_report(percorsi, report, msg)
            if args.dry_run:
                # Il dry-run non "consuma" i nuovi: notificato_il resta vuoto.
                eml = percorso_report.with_suffix(".eml")
                log.info("Dry-run: email NON inviata, salvata in %s.", eml)
                print(f"Dry-run: report in {percorso_report}, email salvata in {eml}")
            elif report.vuoto and not invia_se_vuoto:
                log.info("Nessun interpello da segnalare: email non inviata (configurazione).")
            else:
                invia_email(cfg, smtp_password, msg)
                email_inviata = True
                segna_notificati(conn, report.ids_notificati)
                log.info("Report inviato a %s.", ", ".join(cfg["email"]["destinatari"]))
            esito = "parziale" if risultato.parziale() else "ok"
            codice = EXIT_OK
            return codice
        except ErroreEmail as e:
            esito, codice = "errore_email", EXIT_EMAIL
            problemi.append(str(e))
            raise
        except KeyboardInterrupt:
            esito = "interrotta"
            raise
        except BaseException as e:
            esito = "errore"
            problemi.append(f"{e.__class__.__name__}: {tronca(str(e), 300)}")
            raise
        finally:
            r = risultato or RisultatoScansione()
            chiudi_esecuzione(conn, ctx.esecuzione_id, esito, conteggi=r.conteggi(),
                              chiamate_llm=r.chiamate_llm, token_ingresso=r.token_ingresso,
                              token_uscita=r.token_uscita, costo=r.costo,
                              email_inviata=email_inviata, percorso_report=percorso_report,
                              problemi=problemi)
            log.info("Esecuzione #%d terminata: %s.", ctx.esecuzione_id, esito)


def _main(args, parser):
    if args.autotest:
        return autotest()
    global _home_attiva
    percorsi = Percorsi(risolvi_home(args.home))
    _home_attiva = percorsi.home
    try:
        prepara_cartelle(percorsi)
    except OSError as e:
        raise ErroreConfig(f"Impossibile creare la cartella dei dati {percorsi.home} "
                           f"({e.__class__.__name__}).")
    log = configura_log(percorsi, args.verbose)
    log.debug("Avvio %s %s, Python %s, home %s", APP, VERSIONE, sys.version.split()[0],
              percorsi.home)
    if args.provincia:
        province_da_argomenti(parser, args.provincia)   # errori -> uscita 2
    if args.max_avvisi is not None and args.max_avvisi < 1:
        parser.error("--max-avvisi deve essere almeno 1")

    if args.configura:
        configura_interattivo(percorsi, args)
        return EXIT_OK

    cfg = carica_config(percorsi)
    if args.mostra_config:
        return comando_mostra_config(percorsi, cfg)
    if cfg is None:
        comando = next((f"--{n.replace('_', '-')}" for n in (
            "test_email", "verifica", "solo_report", "analizza_url", "analizza_file")
            if getattr(args, n)), None)
        if comando:
            raise ErroreConfig(f"Nessuna configurazione in {percorsi.home}: {comando} richiede "
                               f"prima la configurazione. Esegui {comando_configura()}.")
        if not stdin_interattivo():
            raise ErroreConfig(
                f"Nessuna configurazione in {percorsi.home}. Esegui "
                f"{comando_configura()} da un terminale.")
        print("Primo avvio: nessuna configurazione trovata, parte la configurazione guidata.")
        configura_interattivo(percorsi, args)
        print("\nConfigurazione completata. Prova ora --verifica e --test-email; la ricerca "
              "partirà al prossimo avvio (o subito con --forza).")
        return EXIT_OK
    problemi = valida_config(cfg)
    if problemi:
        raise ErroreConfig("Configurazione incompleta: " + "; ".join(problemi)
                           + ". Correggila con --configura.")

    if args.test_email:
        return comando_test_email(cfg, percorsi)
    if args.verifica:
        return comando_verifica(args, cfg, percorsi, parser)
    if args.analizza_url or args.analizza_file:
        return comando_analizza(args, cfg, percorsi, parser)
    return esegui_ricerca(args, cfg, percorsi, parser, solo_report=args.solo_report)


def _stampa_errore(testo):
    if sys.stderr is not None:
        print(oscura(testo), file=sys.stderr)


def main(argv=None):
    prepara_console()
    parser = crea_parser()
    args = parser.parse_args(argv)          # argomenti errati -> SystemExit(2)
    log = logging.getLogger(APP)

    def segnala(errore):
        # Il log su console (se configurato) mostra già l'errore: niente doppioni.
        log.error("%s", errore)
        if not any(type(h) is logging.StreamHandler for h in log.handlers):
            _stampa_errore(f"ERRORE: {errore}")

    try:
        return _main(args, parser)
    except ErroreApp as e:
        segnala(e)
        return e.codice
    except NotImplementedError as e:
        segnala(e)
        return EXIT_IMPREVISTO
    except KeyboardInterrupt:
        log.warning("Interrotto dall'utente.")
        _stampa_errore("Interrotto.")
        return EXIT_IMPREVISTO
    except SystemExit:
        raise
    except Exception as e:
        log.exception("Errore imprevisto")
        _stampa_errore(f"Errore imprevisto: {e.__class__.__name__}: {oscura(tronca(str(e), 300))}"
                       " (dettagli nel log)")
        return EXIT_IMPREVISTO


# =============================================================================
# SEZIONE 9 - AUTOTEST (--autotest)
# =============================================================================
# Controlli offline: nessuna rete, nessun LLM, nessuna email, nessun portachiavi
# reale. Tutto avviene in una cartella temporanea che viene poi cancellata.

@contextlib.contextmanager
def _ambiente_temporaneo(**valori):
    """Imposta (o toglie, con None) variabili d'ambiente e le ripristina all'uscita."""
    vecchi = {k: os.environ.get(k) for k in valori}
    try:
        for k, v in valori.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in vecchi.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _cfg_di_prova():
    cfg = config_predefinita()
    cfg["email"].update({"destinatari": ["prova@example.org"], "mittente": "bot@example.org",
                         "smtp_host": "localhost", "smtp_porta": 2525,
                         "smtp_sicurezza": "nessuna", "smtp_utente": "bot@example.org"})
    cfg["segreti"]["backend"] = "file"
    return cfg


def _test_date(_):
    as_ = anno_scolastico_corrente
    assert as_(dt.date(2026, 6, 30)) == (2025, 2026)
    assert as_(dt.date(2026, 7, 1)) == (2026, 2027)
    assert as_(dt.date(2026, 9, 24)) == (2026, 2027)
    assert as_(dt.date(2027, 1, 15)) == (2026, 2027)
    assert etichetta_anno_scolastico((2026, 2027)) == "2026/27"
    assert fine_anno_scolastico((2026, 2027)) == dt.date(2027, 8, 31)
    assert fine_lezioni((2026, 2027)) == dt.date(2027, 6, 30)
    assert adesso().tzinfo is not None


def _test_parse_data(_):
    d = dt.date
    casi = {
        "23/09/2026": d(2026, 9, 23), "23.09.2026": d(2026, 9, 23), "23-09-26": d(2026, 9, 23),
        "scade il 3/9/2026 ore 12": d(2026, 9, 3), "23 settembre 2026": d(2026, 9, 23),
        "1° settembre 2026": d(2026, 9, 1), "entro il 25 SET 2026": d(2026, 9, 25),
        "2026-09-01T10:00:00": d(2026, 9, 1), "fino al 10/10/202 6": d(2026, 10, 10),
        "31/08/27": d(2027, 8, 31),
    }
    for testo, atteso in casi.items():
        assert parse_data_it(testo) == atteso, (testo, parse_data_it(testo))
    for testo in ("31/02/2026", "nessuna data", "", None, "A041 18 ore"):
        assert parse_data_it(testo) is None, testo
    assert trova_date("A041 1 18 23/09/2026 31/08/2027") == [d(2026, 9, 23), d(2027, 8, 31)]
    assert parse_data_it(d(2026, 1, 2)) == d(2026, 1, 2)


def _test_testo(_):
    assert normalizza_testo("  Città  PIÙ  bella ") == "citta piu bella"
    r = ripara_spazi_pdf("SCIENZE E TECNOLOGIE INFO RMATICHE - A0 41 - dal 10/10/202 6")
    assert r == "SCIENZE E TECNOLOGIE INFORMATICHE - A041 - dal 10/10/2026", r
    assert ripara_spazi_pdf(r) == r
    intatto = "la classe A 40 ore 18 del 23/09/2026 31/08/2027 e poi"
    assert ripara_spazi_pdf(intatto) == intatto, ripara_spazi_pdf(intatto)
    assert RE_A041.search(normalizza_testo("classe A-41")) and RE_A041.search("a041")
    assert not RE_A041.search("b016") and not RE_A041.search("a040")
    assert normalizza_classe("A041") == "A-41" and normalizza_classe("a-41") == "A-41"
    assert normalizza_nome_scuola('I.I.S. "Silvio D\'Arzo"') == normalizza_nome_scuola(
        "Istituto di Istruzione Superiore Silvio D'Arzo")
    assert classifica_url("https://www.istruzionepescara.it/x") == "vietato"
    assert classifica_url("https://re.istruzioneer.gov.it/2026/") == "ufficiale"
    assert classifica_url("https://www.istruzione-ancona.it/") == "ufficiale"
    assert classifica_url("https://web.spaggiari.eu/sdg/app") == "portale_scuola"
    assert classifica_url("https://example.com/") == "esterno"
    assert provincia_da_testo("monza") == "MB" and provincia_da_testo("PE") == "PE"
    assert provincia_da_testo("Reggio") == "RE" and provincia_da_testo("xyz") is None
    assert len(PROVINCE) == 13 and len(set(SIGLE_PROVINCE)) == 13
    classi = carica_classi_concorso()
    assert any(c.get("codice") == "A-41" for c in classi)
    assert interpreta_periodicita("24") == 24 and interpreta_periodicita("12h") == 12
    assert interpreta_periodicita("1g") == 24 and interpreta_periodicita("90 min") == 1.5
    for errato in ("30m", "0", "abc"):
        try:
            interpreta_periodicita(errato)
        except ValueError:
            continue
        raise AssertionError(errato)


def _test_maschera(_):
    assert mask_key(None) == "(nessuna chiave)"
    assert mask_key("corta12345") == "****"
    assert mask_key("123456789012345") == "****"
    k = "sk-or-v1-" + "a" * 40 + "Z9x8"
    assert mask_key(k) == "sk-or-v1-...Z9x8"
    assert mask_key("abcdefghijklmnopqrst") == "****"
    assert mask_key("abcdefghijklmnopqrstuvwx") == "abcd...uvwx"
    # Password per le app di Gmail (16 lettere): nessun carattere visibile.
    pw = "abcdefghijklmnop"
    assert mask_password(pw) == "****" and maschera_segreto("smtp_password", pw) == "****"
    registra_segreto(pw, "password")
    try:
        assert oscura("login fallito con " + pw) == "login fallito con ****"
    finally:
        _segreti_da_oscurare.pop(pw, None)
    segreto = "segreto-di-prova-" + hashlib.sha256(b"x").hexdigest()[:20]
    registra_segreto(segreto)
    try:
        import io
        flusso = io.StringIO()
        log = logging.getLogger(APP + ".autotest")
        log.propagate = False
        gestore = logging.StreamHandler(flusso)
        gestore.addFilter(FiltroSegreti())
        gestore.setFormatter(FormatterSicuro("%(livello)s %(message)s"))
        log.addHandler(gestore)
        try:
            log.warning("chiave %s in chiaro?", segreto)
            try:
                raise RuntimeError(f"errore con {segreto}")
            except RuntimeError:
                log.exception("traceback")
        finally:
            log.removeHandler(gestore)
        uscita = flusso.getvalue()
        assert segreto not in uscita, "segreto finito nel log"
        assert mask_key(segreto) in uscita
        assert "AVVISO" in uscita
    finally:
        _segreti_da_oscurare.pop(segreto, None)


def _test_config(home):
    percorsi = prepara_cartelle(Percorsi(home / "cfg"))
    assert carica_config(percorsi) is None
    cfg = _cfg_di_prova()
    assert valida_config(cfg) == [], valida_config(cfg)
    salva_config(percorsi, cfg)
    letta = carica_config(percorsi)
    assert letta["email"]["destinatari"] == ["prova@example.org"]
    assert letta["versione_schema"] == VERSIONE_SCHEMA_CONFIG
    assert [p.name for p in percorsi.home.iterdir() if p.name.endswith(".tmp")] == []
    if os.name != "nt":
        assert (percorsi.config.stat().st_mode & 0o777) == 0o600
        assert (percorsi.home.stat().st_mode & 0o777) == 0o700
    # Un segreto dentro la config viene rifiutato e il file resta quello di prima.
    cattiva = json.loads(json.dumps(cfg))
    cattiva["email"]["smtp_password"] = "non-deve-finire-su-disco"
    try:
        salva_config(percorsi, cattiva)
        raise AssertionError("config con segreto accettata")
    except ErroreConfig:
        pass
    assert "non-deve-finire-su-disco" not in percorsi.config.read_text(encoding="utf-8")
    # Config rovinata -> ErroreConfig (uscita 3), non un traceback.
    percorsi.config.write_text("{rotto", encoding="utf-8")
    try:
        carica_config(percorsi)
        raise AssertionError("config rotta accettata")
    except ErroreConfig as e:
        assert e.codice == EXIT_CONFIG
    # Percorso predefinito: accanto allo script, mai nella directory corrente.
    with _ambiente_temporaneo(**{ENV_HOME: None}):
        assert risolvi_home() == DIR_SCRIPT / NOME_CARTELLA_DATI
    with _ambiente_temporaneo(**{ENV_HOME: str(home / "da_env")}):
        assert risolvi_home() == (home / "da_env").resolve()
        assert risolvi_home(str(home / "da_arg")) == (home / "da_arg").resolve()
    cron, schtasks = righe_pianificazione(percorsi)
    assert str(Path(__file__).resolve()) in cron and "--home" in cron
    assert str(Path(__file__).resolve()) in schtasks and "/SC HOURLY" in schtasks


def _test_segreti(home):
    percorsi = prepara_cartelle(Percorsi(home / "segreti"))
    cfg = _cfg_di_prova()
    archivio = archivio_da_config(percorsi, cfg)
    assert archivio.backend == "file"
    ok, dettaglio = archivio.prova_andata_ritorno()
    assert ok, dettaglio
    with _ambiente_temporaneo(**{ENV_API_KEY: None, ENV_SMTP_PASSWORD: None}):
        try:
            risolvi_segreto("api_key", cfg, percorsi)
            raise AssertionError("chiave assente non segnalata")
        except ErroreSegreti as e:
            assert e.codice == EXIT_CONFIG and ENV_API_KEY in str(e)
        assert risolvi_segreto("api_key", cfg, percorsi, obbligatorio=False) == (None, None)
        chiave = "sk-or-v1-" + "b" * 40 + "0000"
        archivio.scrivi("api_key", chiave)
        assert risolvi_segreto("api_key", cfg, percorsi) == (chiave, ORIGINE_FILE)
        if os.name != "nt":
            assert (percorsi.segreti.stat().st_mode & 0o777) == 0o600
        assert chiave not in percorsi.config.read_text(encoding="utf-8") \
            if percorsi.config.exists() else True
        assert chiave not in descrivi_segreto("api_key", cfg, percorsi)
        # La variabile d'ambiente dell'app vince sul file.
        with _ambiente_temporaneo(**{ENV_API_KEY: "sk-or-v1-" + "c" * 40 + "1111"}):
            valore, origine = risolvi_segreto("api_key", cfg, percorsi)
            assert origine == ORIGINE_AMBIENTE and valore.endswith("1111")
        # OPENROUTER_API_KEY NON viene mai letta.
        archivio.cancella("api_key")
        with _ambiente_temporaneo(OPENROUTER_API_KEY="sk-or-v1-" + "d" * 40 + "2222"):
            assert risolvi_segreto("api_key", cfg, percorsi, obbligatorio=False) == (None, None)
    _segreti_da_oscurare.clear()


def _test_guardia(home):
    percorsi = prepara_cartelle(Percorsi(home / "db"))
    with contextlib.closing(apri_database(percorsi)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == VERSIONE_SCHEMA_DB
        ora = adesso()
        esegui, _ = controlla_guardia(conn, 24, ora)
        assert esegui
        # Un dry-run riuscito non conta.
        i = inizia_esecuzione(conn, dry_run=True, ora=ora - dt.timedelta(hours=2))
        chiudi_esecuzione(conn, i, "ok", ora=ora - dt.timedelta(hours=1))
        assert controlla_guardia(conn, 24, ora)[0]
        # Esecuzione riuscita un'ora fa: con periodicità 24 ore si salta.
        i = inizia_esecuzione(conn, ora=ora - dt.timedelta(hours=2))
        chiudi_esecuzione(conn, i, "ok", ora=ora - dt.timedelta(hours=1))
        esegui, motivo = controlla_guardia(conn, 24, ora)
        assert not esegui and "prossima" in motivo, motivo
        assert controlla_guardia(conn, 1, ora)[0]
        # 25 ore dopo si riparte; ma un errore di 10 minuti fa impone l'attesa.
        dopo = ora + dt.timedelta(hours=25)
        assert controlla_guardia(conn, 24, dopo)[0]
        i = inizia_esecuzione(conn, ora=dopo - dt.timedelta(minutes=20))
        chiudi_esecuzione(conn, i, "errore", ora=dopo - dt.timedelta(minutes=10))
        esegui, motivo = controlla_guardia(conn, 24, dopo)
        assert not esegui and "fallita" in motivo, motivo
        assert controlla_guardia(conn, 24, dopo + dt.timedelta(minutes=25))[0]
        # Un parziale conta come riuscito.
        i = inizia_esecuzione(conn, ora=dopo)
        chiudi_esecuzione(conn, i, "parziale", ora=dopo + dt.timedelta(minutes=30))
        assert not controlla_guardia(conn, 24, dopo + dt.timedelta(hours=2))[0]
        # Righe in_corso vecchie di 4 ore -> interrotta; quelle recenti restano.
        vecchia = inizia_esecuzione(conn, ora=ora - dt.timedelta(hours=4))
        recente = inizia_esecuzione(conn, ora=ora - dt.timedelta(minutes=5))
        assert chiudi_esecuzioni_appese(conn, ora) == 1
        esiti = {r["id"]: r["esito"] for r in conn.execute("SELECT id, esito FROM esecuzioni")}
        assert esiti[vecchia] == "interrotta" and esiti[recente] == "in_corso"


def _test_database(home):
    percorsi = prepara_cartelle(Percorsi(home / "db2"))
    with contextlib.closing(apri_database(percorsi)) as conn:
        base = {"anno_scolastico": "2026/27", "provincia": "RE", "regione": "Emilia-Romagna",
                "nome_scuola": "Istituto Superiore Silvio D'Arzo", "classe_concorso": "A041",
                "ore_settimanali": 18, "durata": DURATA_31_08,
                "data_fine": dt.date(2027, 8, 31), "scadenza_candidatura": "2026-09-23",
                "data_pubblicazione": "2026-09-21", "url_avviso": "https://re.example/1",
                "metodo_estrazione": "testo"}
        id1, stato = salva_interpello(conn, base)
        assert stato == "nuovo"
        assert salva_interpello(conn, base) == (id1, "visto")
        ripubblicato = dict(base, nome_scuola='I.I.S. "Silvio D\'Arzo"', classe_concorso="a-41",
                            url_avviso="https://re.example/2", data_pubblicazione="2026-09-25",
                            scadenza_candidatura="2026-09-28")
        assert salva_interpello(conn, ripubblicato) == (id1, "ripubblicato")
        riga = conn.execute("SELECT * FROM interpelli WHERE id=?", (id1,)).fetchone()
        assert riga["n_pubblicazioni"] == 2 and riga["scadenza_candidatura"] == "2026-09-28"
        assert riga["classe_concorso"] == "A-41" and riga["data_fine"] == "2027-08-31"
        assert len(fonti_interpello(conn, id1)) == 2
        segna_notificati(conn, [id1])
        # Ripubblicato dopo la notifica ma con la stessa scadenza: nessun flag.
        salva_interpello(conn, dict(base, url_avviso="https://re.example/3",
                                    scadenza_candidatura="2026-09-28"))
        riga = conn.execute("SELECT * FROM interpelli WHERE id=?", (id1,)).fetchone()
        assert riga["ripubblicato_dopo_notifica"] == 0 and riga["n_pubblicazioni"] == 3
        # Con una scadenza più tarda: RIPUBBLICATO.
        salva_interpello(conn, dict(base, url_avviso="https://re.example/4",
                                    data_pubblicazione="2026-09-30",
                                    scadenza_candidatura="2026-10-02T12:00"))
        riga = conn.execute("SELECT * FROM interpelli WHERE id=?", (id1,)).fetchone()
        assert riga["ripubblicato_dopo_notifica"] == 1
        assert riga["scadenza_candidatura"] == "2026-10-02T12:00"
        diverso, stato = salva_interpello(conn, dict(base, ore_settimanali=9))
        assert stato == "nuovo" and diverso != id1
        assert len(interpelli_anno(conn, "2026/27", ["RE"])) == 2
        # Fusione: prima 12 ore senza durata (escluso), poi 30/06 senza ore dallo stesso
        # posto. Il record fuso ha 12 ore e deve restare ESCLUSO (filtri ricalcolati).
        dodici = {"anno_scolastico": "2026/27", "provincia": "RE", "nome_scuola": "Convitto Corso",
                  "classe_concorso": "A041", "ore_settimanali": 12, "durata": DURATA_SCONOSCIUTA,
                  "data_pubblicazione": "2026-09-24", "url_avviso": "https://re.example/c",
                  "motivo_esclusione": "meno di 16 ore (12)"}
        id_c, _ = salva_record(conn, dodici)
        salva_record(conn, dict(dodici, ore_settimanali=None, durata=DURATA_30_06,
                                data_fine=dt.date(2027, 6, 30), motivo_esclusione=None,
                                url_documento="https://re.example/c.pdf"))
        riga = conn.execute("SELECT * FROM interpelli WHERE id=?", (id_c,)).fetchone()
        assert riga["durata"] == DURATA_30_06 and riga["ore_settimanali"] == 12
        assert riga["motivo_esclusione"] == "meno di 16 ore (12)", dict(riga)
        assert sezione_interpello(dict(riga)) == "escluso"
        # Stesso posto ripubblicato più tardi con la durata sconosciuta: resta escluso.
        salva_record(conn, dict(dodici, data_pubblicazione="2026-09-26", motivo_esclusione=None,
                                url_avviso="https://re.example/d"))
        riga = conn.execute("SELECT * FROM interpelli WHERE id=?", (id_c,)).fetchone()
        assert riga["motivo_esclusione"] == "meno di 16 ore (12)" and riga["n_pubblicazioni"] == 3
        assert _anno_da_etichetta("2026/27") == (2026, 2027) and _anno_da_etichetta("x") is None
        # Cache delle fonti.
        url = "https://re.example/pdf"
        assert not fonte_da_saltare(conn, url)
        registra_fonte(conn, url, "errore", tipo="pdf", provincia="RE", dettaglio="timeout")
        assert not fonte_da_saltare(conn, url)
        registra_fonte(conn, url, "estratto", hash_contenuto="h1")
        assert fonte_da_saltare(conn, url, "h1") and not fonte_da_saltare(conn, url, "h2")
        assert fonte_vista(conn, url)["tentativi"] == 0


def _test_lock(home):
    percorso = home / "prova.lock"
    primo = LockFile(percorso).acquisisci()
    try:
        try:
            LockFile(percorso).acquisisci()
            raise AssertionError("secondo lock acquisito")
        except ErroreLock as e:
            assert e.codice == EXIT_LOCK
    finally:
        primo.rilascia()
    assert not percorso.exists()
    # Lock orfano: processo inesistente.
    percorso.write_text(json.dumps({"pid": 2 ** 22 + 12345, "inizio_ts": time.time()}),
                        encoding="utf-8")
    with LockFile(percorso):
        assert json.loads(percorso.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert not percorso.exists()
    # Lock scaduto (più di 3 ore) anche se il PID esiste (è il nostro).
    percorso.write_text(json.dumps({"pid": os.getpid(), "inizio_ts": time.time() - 4 * 3600}),
                        encoding="utf-8")
    with LockFile(percorso):
        pass
    assert processo_attivo(os.getpid()) and not processo_attivo(0)


def _test_email(home):
    cfg = _cfg_di_prova()
    msg = componi_email(cfg, "Oggetto è", "testo con àèì", "<p>html</p>",
                        allegati=[("a.txt", b"ciao", "text/plain")])
    assert msg["Message-ID"] and msg["Date"] and msg["To"] == "prova@example.org"
    tipi = [p.get_content_type() for p in msg.walk()]
    assert "text/plain" in tipi and "text/html" in tipi
    percorsi = prepara_cartelle(Percorsi(home / "email"))
    assert salva_eml(percorsi, msg).exists()
    assert sicurezza_da_porta(465) == "ssl" and sicurezza_da_porta(587) == "starttls"
    cfg_remoto = json.loads(json.dumps(cfg))
    cfg_remoto["email"]["smtp_host"] = "smtp.example.org"
    try:
        invia_email(cfg_remoto, "x", msg, tentativi=1)
        raise AssertionError("SMTP in chiaro verso host remoto accettato")
    except ErroreEmail as e:
        assert e.codice == EXIT_EMAIL


def _test_classi_intatto(_):
    """classi_concorso.json non deve essere modificato da nessuna operazione."""
    if FILE_CLASSI_CONCORSO.exists():
        with open(FILE_CLASSI_CONCORSO, "rb") as f:
            prima = hashlib.sha1(f.read()).hexdigest()
        carica_classi_concorso()
        with open(FILE_CLASSI_CONCORSO, "rb") as f:
            assert hashlib.sha1(f.read()).hexdigest() == prima


def _test_cdc(_):
    casi = {
        "A041": ("A-41", False), "A-41": ("A-41", False), "A41": ("A-41", False),
        "a 041": ("A-41", False), "A - 041": ("A-41", False), "cl. Concorso A041": ("A-41", False),
        "SCIENZE E TECNOLOGIE INFORMATICHE – A041": ("A-41", False),
        "Scienze e tecnologie informatiche": ("A-41", False),
        "classe di concorso A0 41": ("A-41", False),
        "SCIENZE E TECNOLOGIE INFO RMATICHE": ("A-41", False),
        "B016": ("B-16", False), "B-16 Laboratori di scienze e tecnologie informatiche": ("B-16", False),
        "Laboratori di scienze e tecnologie informatiche": ("B-16", False),
        "Laboratorio di informatica": ("B-16", False),
        "A040": ("A-40", False), "A-40 Scienze e tecnologie elettriche ed elettroniche": ("A-40", False),
        "A-66 Trattamento testi, dati ed applicazioni. Informatica": ("A-66", False),
        "Trattamento testi, dati ed applicazioni. Informatica": ("A-66", False),
        "A042 Scienze e tecnologie meccaniche": ("A-42", False),
        "Informatica": ("A-41", True),
        "fino a 41 ore": (None, True), "": (None, True), None: (None, True),
    }
    for testo, atteso in casi.items():
        assert normalizza_cdc(testo) == atteso, (testo, normalizza_cdc(testo))
    assert a041_esplicita("posto A041 18 ore") and a041_esplicita("Scienze e tecnologie informatiche")
    assert not a041_esplicita("Laboratori di scienze e tecnologie informatiche - B016")
    assert contiene_a041("Interpello A-41") and contiene_a041("INFO RMATICHE")
    assert contiene_a041("classe A/41") and not contiene_a041("A042 meccanica, A040")
    assert valida_codice_meccanografico("rnis00300d") == "RNIS00300D"
    assert valida_codice_meccanografico("RNIS00300D", "codice RNIS00300D") == "RNIS00300D"
    assert valida_codice_meccanografico("RNIS00300D", "nessun codice qui") is None
    assert valida_codice_meccanografico("ABC123") is None
    assert "B016 (B-16)" in prompt_estrazione() and "{" in prompt_estrazione()
    assert "IMMAGINI" in prompt_estrazione(visione=True) and "{{" not in prompt_estrazione()


def _test_durata(_):
    cd, d = classifica_durata, dt.date
    casi = [
        (("31/08/2027", None), DURATA_31_08),
        ((None, "fino al 31/08/2027"), DURATA_31_08),
        ((None, "fino al termine dell'anno scolastico"), DURATA_31_08),
        ((None, "posto vacante"), DURATA_31_08),
        ((None, "fino al termine delle attività didattiche"), DURATA_30_06),
        (("30/06/2027", "dal 25/09/2026 al 30/06/2027"), DURATA_30_06),
        ((None, "dal 25/09/2026 al 30/06/2027"), DURATA_30_06),
        # Marcatori di temporaneità con fine 31/08 o 30/06: da verificare, mai esclusi.
        (("31/08/2027", "fino all'avente diritto 31/08/2027"), DURATA_SCONOSCIUTA),
        ((None, "fino all'avente diritto 31/08/2027"), DURATA_SCONOSCIUTA),
        ((None, "sostituzione docente in maternità fino al 30/06/2027"), DURATA_SCONOSCIUTA),
        ((None, "dal 1/10/2026 al 31/08/2027 in sostituzione del titolare in aspettativa"),
         DURATA_SCONOSCIUTA),
        ((None, "fino al 31/08/2027 salvo rientro del titolare"), DURATA_SCONOSCIUTA),
        ((None, "sostituzione docente in maternità fino al 15/12/2026"), DURATA_TEMPORANEA),
        ((None, "supplenza per maternità"), DURATA_TEMPORANEA),
        # La data di fine è quella dopo "al/fino al", non l'ultima della frase.
        ((None, "fino al 31/08/2027, presa di servizio il 28/09/2026"), DURATA_31_08),
        ((None, "Supplenza annuale al 31/08/2027. Presa servizio: 25/09/2026"), DURATA_31_08),
        ((None, "fino al rientro del titolare"), DURATA_TEMPORANEA),
        ((None, "nelle more dell'individuazione dell'avente titolo"), DURATA_TEMPORANEA),
        (("15/12/2026", None), DURATA_TEMPORANEA),
        ((d(2026, 12, 15), None), DURATA_TEMPORANEA),
        ((None, "dal 15/10/2026 al 15/12/2026"), DURATA_TEMPORANEA),
        ((None, "dal 01/10/2026"), DURATA_SCONOSCIUTA),
        ((None, None), DURATA_SCONOSCIUTA),
    ]
    for (fine, testo), atteso in casi:
        assert cd(fine, testo) == atteso, (fine, testo, cd(fine, testo))
    assert durata_prudente(DURATA_31_08, "31/08") == DURATA_31_08
    assert durata_prudente(DURATA_31_08, "temporanea") == DURATA_TEMPORANEA
    assert durata_prudente(DURATA_TEMPORANEA, "31/08") == DURATA_TEMPORANEA
    assert durata_prudente(DURATA_31_08, "30/06") == DURATA_SCONOSCIUTA
    assert durata_prudente(DURATA_SCONOSCIUTA, "31/08") == DURATA_SCONOSCIUTA
    assert durata_prudente(DURATA_30_06, None) == DURATA_SCONOSCIUTA
    ore = {("n. ore settimanali: 11", None): (11, False), ("18 ore", None): (18, False),
           ("12+6", None): (18, False), ("12 + 6 ore", 12): (18, False), ("12/18", None): (12, False),
           ("cattedra da 18 h", None): (18, False), (None, 18): (18, True), (None, "16"): (16, True),
           ("ore: non indicate", None): (None, False), (None, 99): (None, False),
           # Cattedra orario esterna con parole fra gli addendi.
           ("12 ore c/o IIS Volta + 6 ore c/o ITIS Feltrinelli", 18): (18, False),
           ("12 h + 6 h", None): (18, False), ("ore 12 + ore 6", None): (18, False),
           ("18 ore: 12 ore IIS + 6 ore ITIS", None): (18, False)}
    for (testo, llm), atteso in ore.items():
        assert ricava_ore(llm, testo) == atteso, (testo, llm, ricava_ore(llm, testo))
    assert estrai_ora("entro le ore 1 0:00 del 22/09/2026") == dt.time(10, 0)
    assert estrai_ora("entro le ore 8.00 del giorno 24/09/2026") == dt.time(8, 0)
    assert estrai_ora("entro le ore 12 del 25/09/2026") == dt.time(12, 0)
    assert estrai_ora("entro il 25/09/2026") is None
    assert ricava_scadenza(None, "entro le ore 1 0:00 del 22/09/2026", None) == ("2026-09-22T10:00", False)
    assert ricava_scadenza(None, "pubblicato il 20/09/2026, scadenza 23/09/2026", None) == \
        ("2026-09-23", False)
    assert ricava_scadenza(None, "entro 3 giorni dalla pubblicazione", d(2026, 9, 21)) == \
        ("2026-09-24", True)
    assert ricava_scadenza(None, "entro 5 giorni dalla pubblicazione del 21/09/2026", None) ==         ("2026-09-26", True)
    assert ricava_scadenza(None, "entro 48 ore dalla pubblicazione", d(2026, 9, 21)) ==         ("2026-09-23", True)
    assert ricava_scadenza(None, "entro 3 giorni e comunque entro il 25/09/2026 ore 12", None) ==         ("2026-09-25T12:00", False)
    assert ricava_scadenza("25/09/2026 09:00", None, None, True) == ("2026-09-25T09:00", True)
    # Più date senza parole chiave: la data dopo "al", non l'apertura delle candidature.
    assert ricava_scadenza(None, "dal 22/09/2026 al 25/09/2026 ore 12:00", d(2026, 9, 22)) ==         ("2026-09-25T12:00", False)
    assert ricava_scadenza(None, "22/09/2026 - 25/09/2026", d(2026, 9, 22)) == ("2026-09-25", False)
    # Data della frase non successiva alla pubblicazione: vale quella del modello.
    assert ricava_scadenza("25/09/2026 12:00", "avviso del 22/09/2026", d(2026, 9, 22)) ==         ("2026-09-25T12:00", False)
    assert data_fine_da_testo("dal 01/10/2026 al 31/08/2027, presa di servizio il 28/09/2026") ==         d(2027, 8, 31)
    assert ricava_scadenza(None, None, None) == (None, False)


def _test_validita(_):
    fuso = _fuso() or adesso().tzinfo
    ora = dt.datetime(2026, 9, 24, 12, 0, tzinfo=fuso)
    v = valuta_validita("2026-09-24", None, ora)
    assert v["stato"] == "valido" and v["entro_24h"] and v["scadenza"].hour == 23
    assert valuta_validita("2026-09-24T10:00", None, ora)["stato"] == "scaduto"
    assert valuta_validita("2026-09-23", None, ora)["stato"] == "scaduto"
    v = valuta_validita("2026-09-26T09:00", None, ora)
    assert v["stato"] == "valido" and not v["entro_24h"]
    assert valuta_validita("2026-09-25T09:00", None, ora)["entro_24h"]
    assert valuta_validita(None, "2026-09-21", ora)["stato"] == "valido_presunto"
    assert valuta_validita(None, dt.date(2026, 9, 10), ora)["stato"] == "scaduto_presunto"
    assert valuta_validita(None, None, ora)["stato"] == "incerto"
    assert set(VALIDITA_ETICHETTE) >= {"valido", "scaduto", "valido_presunto", "scaduto_presunto",
                                       "incerto"}


def _test_json(_):
    assert parse_json_response('```json\n{"interpelli": []}\n```') == {"interpelli": []}
    assert parse_json_response('Ecco il risultato: {"a": 1} spero vada bene') == {"a": 1}
    assert parse_json_response('{"interpelli": [{"nome_scuola": "IIS \\"X\\" {1}"') == \
        {"interpelli": [{"nome_scuola": 'IIS "X" {1}'}]}
    assert parse_json_response("[1, 2]") == [1, 2]
    assert parse_json_response("nessun json") is None and parse_json_response("") is None
    assert voci_da_risposta({"interpelli": [{"a": 1}, "x"]}) == [{"a": 1}]
    assert voci_da_risposta([{"a": 1}]) == [{"a": 1}] and voci_da_risposta(None) == []
    assert ClienteLLM._contenuto({"choices": [{"message": {"content": "ok",
                                                           "reasoning_content": "no"}}]}) == "ok"
    try:
        ClienteLLM._contenuto({"choices": [{"message": {"content": "", "reasoning_content": "x"}}]})
        raise AssertionError("risposta di solo reasoning accettata")
    except RispostaVuota:
        pass
    try:
        ClienteLLM("openrouter", "   ")
        raise AssertionError("chiave vuota accettata")
    except ErroreSegreti:
        pass


def _png_decodificato(png):
    """(larghezza, altezza, tipo colore, righe di pixel) di un PNG senza filtri."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    pos, idat, info = 8, b"", None
    while pos < len(png):
        lunghezza, = struct.unpack(">I", png[pos:pos + 4])
        tipo, dati = png[pos + 4:pos + 8], png[pos + 8:pos + 8 + lunghezza]
        crc, = struct.unpack(">I", png[pos + 8 + lunghezza:pos + 12 + lunghezza])
        assert crc == zlib.crc32(tipo + dati) & 0xFFFFFFFF, tipo
        if tipo == b"IHDR":
            info = struct.unpack(">IIBBBBB", dati)
        elif tipo == b"IDAT":
            idat += dati
        pos += 12 + lunghezza
    w, h, _, colore = info[:4]
    canali = {0: 1, 2: 3}[colore]
    grezzo = zlib.decompress(idat)
    passo = w * canali + 1
    righe = [grezzo[y * passo:(y + 1) * passo] for y in range(h)]
    assert all(r[0] == 0 for r in righe)
    return w, h, colore, b"".join(r[1:] for r in righe)


def _test_png(_):
    pixel = bytes([0, 128, 255, 10, 20, 30])
    assert _png_decodificato(codifica_png(3, 2, pixel)) == (3, 2, 0, pixel)
    rgb = bytes(range(18))
    assert _png_decodificato(codifica_png(3, 2, rgb, canali=3)) == (3, 2, 2, rgb)
    w, h, _, dati = _png_decodificato(immagine_di_prova())
    assert (w, h) == (96, 48) and dati[0] == 0 and dati[w - 1] == 255
    assert tipo_immagine(immagine_di_prova()) == "image/png"
    # Rendering di un PDF vero (pagina bianca creata con pypdf), se le librerie ci sono.
    pypdf = importa("pypdf", obbligatorio=False)
    if pypdf is not None and importa("pypdfium2", obbligatorio=False) is not None:
        scrittore = pypdf.PdfWriter()
        scrittore.add_blank_page(width=200, height=100)
        flusso = io.BytesIO()
        scrittore.write(flusso)
        doc = leggi_documento(Documento(url="prova.pdf", dati=flusso.getvalue()))
        assert doc.tipo == "pdf" and doc.senza_testo and pagine_senza_testo(doc) == [0]
        (png,) = renderizza_pagine_pdf(doc.dati, [0, 5])
        w, h, _, dati = _png_decodificato(png)
        assert (w, h) == (600, 300) and max(w, h) <= LATO_MAX_IMMAGINE and set(dati) == {255}


def _test_documenti(_):
    def zip_in_memoria(file):
        flusso = io.BytesIO()
        with zipfile.ZipFile(flusso, "w") as z:
            for nome, contenuto in file.items():
                z.writestr(nome, contenuto)
        return flusso.getvalue()
    docx = zip_in_memoria({"word/document.xml": '<w:document><w:body><w:p><w:r><w:t>Classe A041'
                                                '</w:t></w:r></w:p><w:p><w:t>18 ore &amp; più</w:t>'
                                                '</w:p></w:body></w:document>'})
    odt = zip_in_memoria({"mimetype": "application/vnd.oasis.opendocument.text",
                          "content.xml": "<office:text><text:p>Interpello A-41</text:p>"
                                         "<text:p>30/06/2027</text:p></office:text>"})
    assert tipo_da_magic(b"%PDF-1.7\n...") == "pdf" and tipo_da_magic(docx) == "docx"
    assert tipo_da_magic(odt) == "odt" and tipo_da_magic(b"\xff\xd8\xff\xe0xx") == "immagine"
    assert tipo_da_magic(b"<!DOCTYPE html><html></html>") == "html"
    assert tipo_da_magic(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1xxxx") == "doc"
    assert tipo_da_magic(b"") == "sconosciuto"
    assert testo_docx(docx).split() == ["Classe", "A041", "18", "ore", "&", "più"]
    assert "Interpello A-41\n30/06/2027" in testo_odt(odt)
    d = leggi_documento(Documento(url="x.docx", dati=docx))
    assert d.tipo == "docx" and contiene_a041(d.pagine[0]) and not d.senza_testo
    d = leggi_documento(Documento(url="x.doc", dati=b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1xxxx"))
    assert d.errore and "non supportato" in d.errore
    testo, titolo = testo_da_html("<html><head><title>Avviso</title><script>var a041=1</script>"
                                  "</head><body><nav>menu</nav><article><h1>Interpello A041</h1>"
                                  "<table><tr><td>A041</td><td>18</td></tr></table></article>"
                                  "</body></html>")
    assert titolo == "Avviso" and "Interpello A041" in testo and "var a041" not in testo
    assert "menu" not in testo and "A041 | 18" in testo, testo
    assert url_scaricabile("https://drive.google.com/file/d/AbC_1/view?usp=sharing") == \
        "https://drive.google.com/uc?export=download&id=AbC_1"
    assert provincia_da_url("https://re.istruzioneer.gov.it/2026/09/21/x/") == "RE"
    assert provincia_da_url("https://www.mim.gov.it/web/monza-brianza/-/avviso") == "MB"
    assert provincia_da_url("https://www.mim.gov.it/web/abruzzo/x") is None
    assert data_pubblicazione_da_html("", "https://rn.istruzioneer.gov.it/2026/09/21/x/") == \
        dt.date(2026, 9, 21)


class _LLMFinto:
    """Sostituto offline di ClienteLLM: restituisce risposte preparate e conta le chiamate."""

    def __init__(self, risposte=None, errore=None):
        self.risposte = list(risposte or [])
        self.errore = errore
        self.messaggi = []
        self.chiamate = self.chiamate_riuscite = self.pagine_visione = 0
        self.token_ingresso = self.token_uscita = 0
        self.costo = 0.0
        self.inutilizzabile = None

    async def chat_json(self, sistema, testo):
        self.chiamate += 1
        if self.errore:
            raise self.errore
        self.messaggi.append(testo)
        self.chiamate_riuscite += 1
        return self.risposte.pop(0)

    async def chat_json_immagini(self, sistema, testo, immagini):
        self.pagine_visione += len(immagini)
        return await self.chat_json(sistema, testo)


def _ctx_di_prova(home, nome, province=None):
    percorsi = prepara_cartelle(Percorsi(home / nome))
    conn = apri_database(percorsi)
    args = argparse.Namespace(no_visione=False, rianalizza=False, dry_run=False, max_avvisi=None,
                              provincia=None)
    ctx = crea_contesto(args, _cfg_di_prova(), percorsi, conn=conn,
                        province=[provincia_per_sigla(s) for s in (province or ["MO", "RE", "AN"])])
    ctx.anno, ctx.etichetta_anno, ctx.oggi = (2026, 2027), "2026/27", dt.date(2026, 9, 24)
    ctx.log = logging.getLogger(APP + ".autotest.ctx")
    ctx.log.propagate = False
    if not ctx.log.handlers:
        ctx.log.addHandler(logging.NullHandler())
    return ctx


def _voce_di_prova(**campi):
    voce = {"fonte": "PAGINA", "nome_scuola": "IIS Guglielmo Marconi", "comune": "Pavullo nel Frignano",
            "codice_meccanografico": None, "classe_concorso": "A041", "cdc_testo": "A041",
            "ore_settimanali": 18, "ore_testo": "18 ore", "tipo_posto": "comune", "posti": 1,
            "durata": "31/08", "durata_testo": "fino al 31/08/2027", "data_fine": "31/08/2027",
            "scadenza_candidatura": "25/09/2026 12:00", "scadenza_testo": "entro le ore 12:00 del 25/09/2026",
            "data_pubblicazione": "22/09/2026", "modalita_candidatura": "email",
            "contatto_candidatura": "mois01100x@istruzione.it"}
    voce.update(campi)
    return voce


def _test_pipeline(home):
    ctx = _ctx_di_prova(home, "pipeline")
    try:
        # 1) Nessuna menzione di A041: zero chiamate, poi cache.
        ctx.llm = _LLMFinto()
        irrilevante = Avviso(url="https://mo.istruzioneer.gov.it/a", provincia="MO",
                             testo="Interpello A042 Scienze e tecnologie meccaniche, 18 ore.")
        risultato = RisultatoScansione()
        assert asyncio.run(analizza_avviso(ctx, irrilevante, risultato)) == []
        assert ctx.llm.chiamate == 0 and fonte_vista(ctx.conn, irrilevante.url)["esito"] == "irrilevante"
        asyncio.run(analizza_avviso(ctx, irrilevante, risultato))
        assert risultato.fonti_saltate_cache == 1 and risultato.fonti_lette == 2
        # 2) Avviso A041: voce valida, voce B-16 scartata, voce temporanea salvata come esclusa.
        testo = ("Interpello IIS Guglielmo Marconi di Pavullo nel Frignano (MOIS01100X): classe A041, "
                 "18 ore, fino al 31/08/2027, entro le ore 12:00 del 25/09/2026. Inoltre B016 "
                 "Laboratori di scienze e tecnologie informatiche 18 ore; A041 6 ore fino al "
                 "rientro del titolare.")
        avviso = Avviso(url="https://mo.istruzioneer.gov.it/b", provincia="MO", testo=testo,
                        data_pubblicazione=dt.date(2026, 9, 22))
        ctx.llm = _LLMFinto([{"interpelli": [
            _voce_di_prova(codice_meccanografico="MOIS01100X"),
            _voce_di_prova(classe_concorso="B016", cdc_testo="B016 Laboratori di scienze e tecnologie informatiche"),
            _voce_di_prova(ore_settimanali=6, ore_testo="6 ore", durata="30/06",
                           durata_testo="fino al rientro del titolare", data_fine=None),
        ]}])
        record = asyncio.run(analizza_avviso(ctx, avviso, risultato))
        assert ctx.llm.chiamate == 1 and len(record) == 2, record
        valido, temporaneo = record
        assert valido["motivo_esclusione"] is None and valido["durata"] == DURATA_31_08
        assert valido["scadenza_candidatura"] == "2026-09-25T12:00" and not valido["cdc_dedotta"]
        assert valido["codice_meccanografico"] == "MOIS01100X" and valido["stato_db"] == "nuovo"
        assert temporaneo["durata"] == DURATA_TEMPORANEA
        assert temporaneo["motivo_esclusione"] == "supplenza temporanea"
        assert "CONTESTO" in ctx.llm.messaggi[0] and "22/09/2026" in ctx.llm.messaggi[0]
        # 3) Lo stesso interpello ripubblicato altrove, con il nome scritto diversamente.
        avviso2 = Avviso(url="https://mo.istruzioneer.gov.it/c", provincia="MO",
                         testo="I.I.S. \"G. MARCONI\" - Pavullo: A041 18 ore fino al 31/08/2027, "
                               "scadenza 29/09/2026", data_pubblicazione=dt.date(2026, 9, 26))
        ctx.llm = _LLMFinto([{"interpelli": [_voce_di_prova(
            nome_scuola='I.I.S. "G. MARCONI"', comune="Pavullo", scadenza_candidatura=None,
            scadenza_testo="scadenza 29/09/2026")]}])
        (ripubblicato,) = asyncio.run(analizza_avviso(ctx, avviso2, risultato))
        assert ripubblicato["stato_db"] == "ripubblicato" and ripubblicato["id"] == valido["id"]
        riga = ctx.conn.execute("SELECT * FROM interpelli WHERE id=?", (valido["id"],)).fetchone()
        assert riga["n_pubblicazioni"] == 2 and riga["scadenza_candidatura"] == "2026-09-29"
        # 4) Anti-invenzione: classe non presente nel testo -> dedotta (da verificare).
        avviso3 = Avviso(url="https://mo.istruzioneer.gov.it/d", provincia="MO",
                         testo="Interpello per docenti di informatica, IIS Barozzi, 18 ore, "
                               "fino al 31/08/2027")
        ctx.llm = _LLMFinto([{"interpelli": [_voce_di_prova(nome_scuola="IIS Barozzi",
                                                            comune="Modena", cdc_testo="A041")]}])
        (dedotto,) = asyncio.run(analizza_avviso(ctx, avviso3, risultato))
        assert dedotto["cdc_dedotta"] and sezione_interpello(dedotto) == "da_verificare"
        # 5) Errori: budget e chiave rifiutata.
        ctx.llm = _LLMFinto(errore=BudgetEsaurito("limite"))
        avviso4 = Avviso(url="https://mo.istruzioneer.gov.it/e", provincia="MO", testo="A041 18 ore")
        assert asyncio.run(analizza_avviso(ctx, avviso4, risultato)) == []
        assert risultato.coperture_parziali and fonte_vista(ctx.conn, avviso4.url) is None
        finto = _LLMFinto(errore=AutenticazioneLLM("chiave rifiutata"))
        finto.inutilizzabile = "chiave API rifiutata"
        ctx.llm = finto
        risultato_errore = RisultatoScansione()
        asyncio.run(analizza_avviso(ctx, avviso4, risultato_errore))
        assert risultato_errore.llm_inutilizzabile and risultato_errore.fonti_errore == 1
        assert risultato.interpelli_nuovi == 3 and risultato.interpelli_ripubblicati == 1
    finally:
        ctx.conn.close()


class _ControlloHTML(HTMLParser):
    """Verifica che i tag aperti siano chiusi nell'ordine giusto."""
    _VUOTI = {"br", "hr", "img", "meta", "link", "input"}

    def __init__(self):
        super().__init__()
        self.pila = []
        self.errori = []

    def handle_starttag(self, tag, attrs):
        if tag not in self._VUOTI:
            self.pila.append(tag)

    def handle_endtag(self, tag):
        if not self.pila or self.pila[-1] != tag:
            self.errori.append(tag)
        else:
            self.pila.pop()


def _test_report(home):
    ctx = _ctx_di_prova(home, "report", ["RE", "PR", "AN"])
    try:
        ora = adesso()
        dopo = lambda giorni: (ora + dt.timedelta(days=giorni)).date().isoformat()
        base = {"anno_scolastico": "2026/27", "provincia": "RE", "regione": "Emilia-Romagna",
                "classe_concorso": "A-41", "cdc_testo": "A041", "ore_settimanali": 18,
                "tipo_posto": "comune", "durata": DURATA_31_08, "data_fine": dt.date(2027, 8, 31),
                "durata_testo": "fino al 31/08/2027", "data_pubblicazione": dopo(-1),
                "metodo_estrazione": "testo", "modalita_candidatura": "email",
                "contatto_candidatura": "scuola@istruzione.it"}
        voci = {
            "Liceo Annuale": dict(base, scadenza_candidatura=dopo(5)),
            "Istituto Giugno": dict(base, durata=DURATA_30_06, data_fine=dt.date(2027, 6, 30),
                                    durata_testo="termine delle lezioni", scadenza_candidatura=dopo(3)),
            "Scuola Temporanea": dict(base, durata=DURATA_TEMPORANEA, motivo_esclusione="supplenza temporanea",
                                      durata_testo="maternità", scadenza_candidatura=dopo(2)),
            "Istituto Pochore": dict(base, ore_settimanali=9, motivo_esclusione="meno di 16 ore (9)",
                                     scadenza_candidatura=dopo(2)),
            "Scuola Scaduta": dict(base, scadenza_candidatura=dopo(-2)),
            "Scuola Vecchia": dict(base, scadenza_candidatura=dopo(-60), data_pubblicazione=dopo(-70)),
            "Scuola Dubbia": dict(base, durata=DURATA_SCONOSCIUTA, data_fine=None, durata_testo=None,
                                  scadenza_candidatura=dopo(4)),
            "Scuola <script>alert(1)</script>": dict(base, scadenza_candidatura=dopo(0) + "T23:00",
                                                     metodo_estrazione="visione_pdf"),
        }
        ids = {}
        for nome, dati in voci.items():
            ids[nome], _ = salva_record(ctx.conn, dict(dati, nome_scuola=nome,
                                                       url_avviso=f"https://re.istruzioneer.gov.it/{len(ids)}"))
        risultato = RisultatoScansione(fonti_lette=5, province_lette=["RE", "AN"],
                                       fonti_bloccate=[("PR", "https://pr.istruzioneer.gov.it/x", "captcha")])
        report = costruisci_report(ctx, risultato)
        for testo in (report.html, report.testo):
            i31, i30 = testo.find("Fino al 31/08"), testo.find("Fino al 30/06")
            if testo is report.testo:
                i31, i30 = testo.find("FINO AL 31/08"), testo.find("FINO AL 30/06")
            assert 0 <= i31 < i30 < testo.upper().find("SCADUTI DI RECENTE"), (i31, i30)
            assert "Temporanea" not in testo and "Pochore" not in testo and "Vecchia" not in testo
            assert "Liceo Annuale" in testo and "Scuola Scaduta" in testo and "Scuola Dubbia" in testo
            assert "istruzione-ancona.it" in testo and "BLOCCATA" in testo
        assert testo.find("Liceo Annuale") < testo.find("Istituto Giugno")
        assert "<script>" not in report.html and "&lt;script&gt;" in report.html
        assert "SCADE ENTRO 24H" in report.html and "estratto da scansione, verificare" in report.html
        controllo = _ControlloHTML()
        controllo.feed(report.html)
        assert not controllo.errori and not controllo.pila, (controllo.errori, controllo.pila)
        assert len(report.html.encode("utf-8")) < REPORT_MAX_BYTE
        assert (report.n_31_08, report.n_30_06, report.n_da_verificare) == (2, 1, 1)
        assert not report.vuoto and "fonti con problemi" in report.oggetto
        assert sorted(report.ids_notificati) == sorted(
            ids[n] for n in ("Liceo Annuale", "Istituto Giugno", "Scuola Dubbia",
                             "Scuola <script>alert(1)</script>"))
        # Dopo l'invio (segna_notificati) i "nuovi" non lo sono più.
        segna_notificati(ctx.conn, report.ids_notificati)
        secondo = costruisci_report(ctx, None)
        assert "NUOVO" not in secondo.html and secondo.ids_notificati == []
        assert "non scansionata" in secondo.testo
        # Salvataggio prima dell'invio e pulizia dei report vecchi.
        for i in range(REPORT_DA_TENERE + 5):
            (ctx.percorsi.report / f"report_20200101_{i:06d}.txt").write_text("x", encoding="utf-8")
        msg = componi_email(ctx.cfg, report.oggetto, report.testo, report.html)
        percorso = salva_report(ctx.percorsi, report, msg)
        assert percorso.exists() and percorso.with_suffix(".eml").exists()
        assert percorso.with_suffix(".txt").read_text(encoding="utf-8") == report.testo
        gruppi = {f.stem for f in ctx.percorsi.report.glob("report_*")}
        assert len(gruppi) == REPORT_DA_TENERE and percorso.stem in gruppi
    finally:
        ctx.conn.close()


def _test_prefiltro_link(_):
    e = esito_prefiltro
    assert e("Interpello per nomine A041 – c/o ISTITUTO SUPERIORE SILVIO D'ARZO") == "a041"
    assert e("IPSIA L.B. ALBERTI – INTERPELLO AO41 – 18 ORE") == "a041"          # O al posto dello zero
    assert e("Interpello per nomine A042 c/o I.I.S. Russell") == "altre_classi"
    assert e("IC De Andre - RHO Posto Primaria Comune EEEE 24 Ore") == "altre_classi"
    assert e("Interpelli personale docente – I.C. Mortara") == "altre_classi"
    assert e("INTERPELLO IC1 Bomporto – Bastiglia") == "altre_classi"
    assert e("Interpello CPIA MODENA SEDE DI MIRANDOLA (MO)") == "altre_classi"
    assert e("Interpello per la copertura dei posti da D.S.G.A. vacanti") == "altre_classi"
    assert e("Interpello varie supplenze | MBIC8CP00B - IC BELLUSCO") == "altre_classi"
    assert e("INTERPELLO SECONDARIA DI PRIMO GRADO PELLICO") == "altre_classi"
    assert e("interpello PER DOCENTE DI MATEMATICA") == "altre_classi"
    assert e("Interpelli personale docente – IIS L. Cossa") == "generico"
    assert e("Interpello Omnicomprensivo di Bobbio") == "generico"
    assert e("Interpelli per il conferimento di supplenza personale docente n. 23") == "generico"
    assert e("Avviso selezione docente | MBTF050001 - CORSO DIURNO") == "generico"
    assert e("Interpello supplenza fino a 30 ore") == "generico"       # "a 30" non è una classe
    assert e("Interpello laboratori di scienze e tecnologie informatiche B016") == "a041"  # largo di proposito
    assert riguarda_pescara("Interpello A041 – Liceo Galilei di Pescara")
    assert riguarda_pescara("Interpello IIS Volta (PE)")
    assert not riguarda_pescara("Ufficio scolastico di Chieti-Pescara: IC Umberto I di Lanciano (CH)")
    assert altra_provincia_abruzzo("Interpello Nazionale – cdc ADEE – IC Umberto I di Lanciano (CH)")
    assert not altra_provincia_abruzzo("Interpello A041 IIS Acerbo Pescara")
    # Link: documenti, pagine da seguire, link da ignorare.
    assert tipo_link("https://re.istruzioneer.gov.it/wp-content/uploads/2026/09/x.pdf", "re.istruzioneer.gov.it") == "documento"
    assert tipo_link("https://rn.istruzioneer.gov.it/?download=123", "rn.istruzioneer.gov.it") == "documento"
    assert tipo_link("https://www.mim.gov.it/documents/9081047/1/Interpelli+n.+3.pdf/uuid?t=1") == "documento"
    assert tipo_link("https://www.scuola.edu.it/pvw2/app/default/tools.php?act=downloadFile&id=2155") == "documento"
    assert tipo_link("https://web.spaggiari.eu/sdg2/Documenti/PRIT0007/207660816") == "documento"
    assert tipo_link("https://web.spaggiari.eu/sdg2/Interpelli/PCII0002") == "pagina"
    assert tipo_link("https://www.portaleargo.it/albopretorio/online/#/SG18296/atti/4622539") == "pagina"
    assert tipo_link("https://re.istruzioneer.gov.it/category/x/", "re.istruzioneer.gov.it") is None
    assert tipo_link("https://www.facebook.com/usp") is None
    assert tipo_link("https://www.istruzionepescara.it/avviso") is None
    assert tipo_link("mailto:scuola@istruzione.it") is None
    assert documento_vecchio("https://x.edu.it/wp-content/uploads/2025/09/A041.pdf", dt.date(2026, 7, 1))
    assert not documento_vecchio("https://x.edu.it/wp-content/uploads/2026/09/A041.pdf", dt.date(2026, 7, 1))
    assert priorita_link("Interpello A041", "https://x.edu.it/a") == 0
    assert priorita_link("Albo online", "https://x.edu.it/b") == 1
    lungo = "x" * 30000 + " Interpello A041 18 ore fino al 31/08/2027 " + "y" * 30000
    estratto = estratto_rilevante(lungo, 8000)
    assert len(estratto) <= 8000 and "A041 18 ore" in estratto and estratto.startswith("x")
    assert estratto_rilevante("breve", 100) == "breve"
    # Pagine di blocco: si riconoscono (e non si aggirano).
    assert motivo_blocco(403) and motivo_blocco(429) and motivo_blocco(401)
    assert motivo_blocco(200, "Just a moment...", "")
    assert motivo_blocco(200, "Sito", "Your access to this site has been limited by the site owner")
    assert motivo_blocco(200, "Interpelli", "Elenco interpelli: A041 18 ore") is None
    assert motivo_blocco(404) is None
    # Link con testo e contesto da un frammento HTML (post WordPress).
    link = link_da_html('<p>Allegato: <a href="/wp-content/uploads/2026/09/i.pdf">Interpello</a> A041</p>'
                        '<ul><li><a href="https://web.spaggiari.eu/sdg2/Interpelli/X">qui</a> per A042</li></ul>'
                        '<a href="mailto:x@y.it">mail</a>', "https://mo.istruzioneer.gov.it/2026/09/p/")
    assert link[0] == ("Interpello", "https://mo.istruzioneer.gov.it/wp-content/uploads/2026/09/i.pdf",
                       "Allegato: Interpello A041"), link
    assert link[1][1].endswith("/Interpelli/X") and "A042" in link[1][2] and len(link) == 2
    # Dati strutturati Inertia (Spaggiari): attributo data-page.
    pagina = ('<div id="app" data-page="{&quot;component&quot;:&quot;Interpelli&quot;,&quot;props&quot;:'
              '{&quot;errors&quot;:{},&quot;interpelli&quot;:[{&quot;classe&quot;:&quot;A041&quot;,'
              '&quot;ore&quot;:18,&quot;fine&quot;:&quot;30/06/2027&quot;}]}}"></div>')
    strutturati = testo_data_page(pagina)
    assert "classe: A041" in strutturati and "ore: 18" in strutturati and "fine: 30/06/2027" in strutturati
    assert testo_data_page("<html>niente</html>") == ""


_HTML_TABELLA_PC = """
<p><strong>A.S. 2026/2027</strong></p>
<table><tbody>
<tr><td><strong>Data</strong></td><td>Scuola</td><td>Cdc</td><td>Tipo posto</td><td>Link</td></tr>
<tr><td>23.09.2026</td><td>IS Mattei</td><td>A027</td><td></td>
    <td><a href="https://web.spaggiari.eu/sdg2/Interpelli/PCII0004">https://web.spaggiari.eu/sdg2/Interpelli</a></td></tr>
<tr><td>22.09.2026</td><td>Liceo Respighi</td><td>A041</td><td></td>
    <td><a href="https://www.liceorespighi.edu.it/pagine/interpello">link</a></td></tr>
<tr><td>21.09.2026</td><td>IS Marconi</td><td>A-41 / A042</td><td>Serale</td>
    <td><a href="https://web.spaggiari.eu/sdg2/Interpelli/PCII0002">x</a></td></tr>
<tr><td>23.09.2026</td><td>Istituto Comprensivo 4</td><td>Infanzia/Primaria</td><td>Comune</td>
    <td><a href="https://nuvola.madisoft.it/bacheca-digitale/2922/documento/PCEE00400C">y</a></td></tr>
<tr><td>20.06.2026</td><td>IS Vecchio</td><td>A041</td><td></td><td></td></tr>
<tr><td></td><td></td><td></td><td></td><td></td></tr>
</tbody></table>
<p>A.S 2025/2026</p>
<table><tr><td>Data</td><td>Scuola</td><td>Cdc</td><td>Tipo posto</td><td>Link</td></tr>
<tr><td>11.09.2025</td><td>IS Romagnosi</td><td>A041</td><td></td><td><a href="https://x.edu.it/a">z</a></td></tr></table>
"""

_HTML_TABELLA_PR = """
<p>(Orario di pubblicazione degli interpelli: dal lunedì al giovedì)</p>
<table><thead><tr><th>Data</th><th>Scuola</th><th>CdC</th><th>Tipo posto</th><th>LINK</th></tr></thead>
<tbody><tr><td>24/09/2026</td><td>I.I.S.S. Gadda</td><td>A041</td><td>I</td>
<td><a href="https://web.spaggiari.eu/sdg2/Documenti/PRIT0007/207660816">https://web.spaggiari.eu/sdg2/Documenti/PRIT0007/</a></td></tr>
<tr><td>24/09/2026</td><td>I.C. Val Ceno</td><td>AM2A</td><td>I</td>
<td><a href="https://www.portaleargo.it/albopretorio/online/#/SC11456/atti/4638909">a</a></td></tr>
<tr><td>18/09/2026</td><td>I.S. Galilei-Bocchialini</td><td>Scienze e tecnologie informatiche</td><td>I</td>
<td><a href="https://www.portaleargo.it/albopretorio/online/#/SG18296/atti/4622539">b</a></td></tr>
</tbody></table>
"""


def _test_tabelle(_):
    anno, dal = (2026, 2027), dt.date(2026, 7, 1)
    pc = provincia_per_sigla("PC")
    tabelle = tabelle_html(_HTML_TABELLA_PC)
    assert len(tabelle) == 2 and intestazione_dell_anno(tabelle[0]["intestazione"], anno)
    assert not intestazione_dell_anno(tabelle[1]["intestazione"], anno)
    righe = righe_interpelli(tabelle[0], pc["parametri"]["colonne"], "https://pc.istruzioneer.gov.it/interpelli/")
    assert len(righe) == 5 and righe[1]["scuola"] == "Liceo Respighi" and righe[1]["data"] == dt.date(2026, 9, 22)
    assert righe[0]["link"] == "https://web.spaggiari.eu/sdg2/Interpelli/PCII0004"
    avvisi = avvisi_da_righe(righe, pc, dal, "https://pc.istruzioneer.gov.it/interpelli/")
    assert [a.titolo for a in avvisi] == ["Liceo Respighi - A041", "IS Marconi - A-41 / A042"], avvisi
    a = avvisi[0]
    assert a.metodo == "tabella" and a.url == "https://www.liceorespighi.edu.it/pagine/interpello"
    assert a.provincia == "PC" and a.url_padre == "https://pc.istruzioneer.gov.it/interpelli/"
    assert "classe di concorso A041" in a.contesto and "Liceo Respighi" in a.contesto
    assert a.chiave_cache.startswith("https://pc.istruzioneer.gov.it/interpelli/#riga-")
    assert a.chiave_cache != avvisi[1].chiave_cache and "Serale" in avvisi[1].contesto
    # Parma: intestazione in <thead>, date gg/mm/aaaa, classe scritta per esteso.
    pr = provincia_per_sigla("PR")
    (tabella,) = tabelle_html(_HTML_TABELLA_PR)
    righe = righe_interpelli(tabella, pr["parametri"]["colonne"], "https://pr.istruzioneer.gov.it/interpelli-docenti/")
    avvisi = avvisi_da_righe(righe, pr, dal, "https://pr.istruzioneer.gov.it/interpelli-docenti/")
    assert [a.url for a in avvisi] == ["https://web.spaggiari.eu/sdg2/Documenti/PRIT0007/207660816",
                                       "https://www.portaleargo.it/albopretorio/online/#/SG18296/atti/4622539"]
    assert avvisi[0].data_pubblicazione == dt.date(2026, 9, 24)
    # Senza riga di intestazione valgono le colonne della configurazione.
    senza = {"righe": [[{"testo": "21.09.2026", "link": []}, {"testo": "IS X", "link": []},
                        {"testo": "A041", "link": []}, {"testo": "", "link": []},
                        {"testo": "qui", "link": ["https://x.edu.it/i"]}]]}
    (riga,) = righe_interpelli(senza, pc["parametri"]["colonne"])
    assert riga["cdc"] == "A041" and riga["link"] == "https://x.edu.it/i"
    assert scegli_pagina_interpelli([
        {"id": 18939, "modified": "2026-09-24T12:36:27", "title": {"rendered": "Interpelli docenti"}},
        {"id": 14919, "modified": "2026-09-25T11:40:52", "title": {"rendered": "Interpelli docenti al 24/04/2026"}},
        {"id": 17661, "modified": "2026-06-26T11:27:17", "title": {"rendered": "Interpelli docenti"}},
        {"id": 5, "modified": "2026-09-30T00:00:00", "title": {"rendered": "Contatti"}}]) == 18939
    assert scegli_categoria_anno([
        {"id": 405, "slug": "interpelli_docenti_202425", "name": ""},
        {"id": 427, "slug": "interpelli-docenti-2025-2026", "name": ""},
        {"id": 452, "slug": "interpelli-docenti-2026-2027", "name": ""},
        {"id": 116, "slug": "infanzia", "name": ""}], 2026) == 452
    assert scegli_categoria_anno([{"id": 2470, "slug": "interpelli-personale-docente-2026-27"}], 2026) == 2470
    assert scegli_categoria_anno([{"id": 405, "slug": "interpelli_docenti_202425"}], 2024) == 405
    assert scegli_categoria_anno([{"id": 1, "slug": "graduatorie-2026-27"}], 2026) is None


_HTML_MIM = """
<ul><li><a href="https://www.mim.gov.it/web/milano/interpelli-ricerca-supplenti?p_p_id=1_WAR_miurmulticategoriesnavigator100SNAPSHOT&amp;p_p_lifecycle=1&amp;p_r_p_categoryIds=100">2026</a>
<ul><li><a href="https://www.mim.gov.it/web/milano/interpelli-ricerca-supplenti?p_p_id=1_WAR_x&amp;p_r_p_categoryIds=101">Luglio</a></li>
<li><a href="https://www.mim.gov.it/web/milano/interpelli-ricerca-supplenti?p_p_id=1_WAR_x&amp;p_r_p_categoryIds=102">
   Settembre </a></li></ul></li>
<li><a href="https://www.mim.gov.it/web/milano/interpelli-ricerca-supplenti?p_r_p_categoryIds=90">2025</a>
<ul><li><a href="https://www.mim.gov.it/web/milano/interpelli-ricerca-supplenti?p_r_p_categoryIds=91">Dicembre</a></li></ul></li></ul>
<div class="list-posts">
<article class="article"><div class="article_wrapper"><div class="article_data_tags">
<span class="article_data"> 24 settembre 2026 </span>
<p class="article_tags"><a href="https://www.mim.gov.it/web/milano/interpelli-ricerca-supplenti?_1_WAR_x_categoryIds=9">Interpelli</a></p></div>
<h3><a href="https://www.mim.gov.it/web/milano/-/iis-puecher-olivetti-rho-2"> IIS Puecher- Olivetti - RHO </a></h3>
<p> Posto A042 Scienze e Tecnologie Meccaniche 18 Ore dal 28/09/26 al 31/08/27. </p></div></article>
<article class="article"><div class="article_wrapper"><span class="article_data">17 settembre 2026</span>
<h3><a href="https://www.mim.gov.it/web/milano/interpelli-ricerca-supplenti/-/asset_publisher/Ab1/content/interpello-a041?_x_redirect=https%3A%2F%2Fwww">INTERPELLO A041 &amp; B016</a></h3>
</div></article></div>
<div class="post-data-print"><p class="pull-left">Giovedì, 24 settembre 2026</p></div>
"""


def _test_mim(_):
    base = "https://www.mim.gov.it/web/milano/interpelli-ricerca-supplenti"
    mesi = estrai_mesi_mim(_HTML_MIM, base)
    assert [(a, m) for a, m, _ in mesi] == [(2026, 9), (2026, 7), (2025, 12)], mesi
    assert mesi[0][2].endswith("p_r_p_categoryIds=102") and "&amp;" not in mesi[0][2]
    articoli = estrai_articoli_mim(_HTML_MIM, base)
    assert len(articoli) == 2 and articoli[0]["titolo"] == "IIS Puecher- Olivetti - RHO"
    assert articoli[0]["data"] == dt.date(2026, 9, 24) and articoli[0]["riassunto"].startswith("Posto A042")
    assert articoli[1]["url"] == ("https://www.mim.gov.it/web/milano/interpelli-ricerca-supplenti/-/"
                                  "asset_publisher/Ab1/content/interpello-a041")
    assert articoli[1]["titolo"] == "INTERPELLO A041 & B016" and articoli[1]["riassunto"] == ""
    assert esito_prefiltro(f"{articoli[0]['titolo']} {articoli[0]['riassunto']}") == "altre_classi"
    assert data_articolo_mim(_HTML_MIM) == dt.date(2026, 9, 24)
    sitemap = ("<urlset><url><loc>https://www.mim.gov.it/web/milano/-/liceo-majorana-rho</loc>"
               "<lastmod>2026-09-10T08:00:00+00:00</lastmod></url>"
               "<url><loc>https://www.mim.gov.it/en/web/milano/-/liceo-majorana-rho</loc>"
               "<lastmod>2026-09-10T08:00:00+00:00</lastmod></url>"
               "<url><loc>https://www.mim.gov.it/web/milano/-/ic-vecchio</loc><lastmod>2026-02-17T13:06:37+00:00</lastmod></url>"
               "<url><loc>https://www.mim.gov.it/web/milano/chi-siamo</loc></url>"
               "<url><loc>https://www.mim.gov.it/web/milano/-/interpello-a041-18h</loc></url></urlset>")
    da_sitemap = articoli_da_sitemap(sitemap, "milano", dt.date(2026, 7, 1))
    assert [a["url"].rsplit("/", 1)[-1] for a in da_sitemap] == ["liceo-majorana-rho", "interpello-a041-18h"]
    assert da_sitemap[0]["data"] == dt.date(2026, 9, 10) and da_sitemap[1]["titolo"] == "interpello a041 18h"
    ricerca = {"meta": {"totalHits": 3}, "items": [
        {"date": "02/10/2025", "link": "https://www.mim.gov.it/web/milano/-/iis-einaudi",
         "title_raw": "IIS Einaudi", "description": "AOUFGAB 2025-10-02 Interpello <liferay-hl>A041</liferay-hl>"},
        {"date": "01/08/2025", "link": "https://www.mim.gov.it/web/milano/-/iban-pagamenti",
         "title_raw": "IBAN e pagamenti informatici", "description": "informazioni per i pagamenti"},
        {"date": "02/10/2025", "link": "https://www.mim.gov.it/web/pavia/-/altro", "title_raw": "A041",
         "description": "Interpello A041"}]}
    trovati = articoli_da_ricerca_mim(ricerca, "milano")
    assert [a["url"] for a in trovati] == ["https://www.mim.gov.it/web/milano/-/iis-einaudi"]
    assert "q=A041" in url_ricerca_mim("milano", "A041", 10) and "&start=10" in url_ricerca_mim("milano", "A041", 10)


class _BrowserFinto:
    """Browser offline per l'autotest: risposte preparate per sottostringa dell'URL."""

    def __init__(self, json_=None, pagine=None, file=None):
        self.json_ = json_ or {}
        self.pagine = pagine or {}
        self.file = file or {}
        self.richieste = []

    @staticmethod
    def _trova(tabella, url):
        for chiave in sorted(tabella, key=len, reverse=True):
            if chiave in url:
                return tabella[chiave]
        raise ErroreFonti(f"HTTP 404 da {url}")

    def imposta_pausa_extra(self, *_):
        pass

    async def json(self, url):
        self.richieste.append(url)
        valore = self._trova(self.json_, url)
        if isinstance(valore, tuple):
            return json.loads(json.dumps(valore[0])), {k.lower(): v for k, v in valore[1].items()}
        return json.loads(json.dumps(valore)), {}

    async def testo_url(self, url):
        self.richieste.append(url)
        return self._trova(self.pagine, url)

    async def apri(self, url, selettore=None, schermata=False):
        self.richieste.append(url)
        valore = self._trova(self.pagine, url)
        if isinstance(valore, Exception):
            raise valore
        if isinstance(valore, bytes):
            return PaginaAperta(url=url, url_finale=url, status=200, dati=valore)
        testo, link = valore
        return PaginaAperta(url=url, url_finale=url, status=200, titolo="pagina", html="",
                            testo=testo, link=link)

    async def scarica(self, url, max_byte=MAX_BYTE_DOCUMENTO):
        self.richieste.append(url)
        valore = self._trova(self.file, url)
        if isinstance(valore, Exception):
            raise valore
        return valore, "application/pdf", url


def _test_adattatori(home):
    ctx = _ctx_di_prova(home, "adattatori", ["MO", "PE", "RE", "PR"])
    try:
        risultato = RisultatoScansione()
        # Modena: categoria dell'a.s. trovata per nome + quella dell'anno prima, paginazione REST.
        post = lambda i, titolo, cat: {"id": i, "date": "2026-09-2%dT10:00:00" % (i % 10), "categories": [cat],
                                       "link": f"https://mo.istruzioneer.gov.it/2026/09/p{i}/",
                                       "title": {"rendered": titolo}}
        browser = _BrowserFinto(json_={
            "categories?search=interpell": [
                {"id": 2470, "slug": "interpelli-personale-docente-2026-27"},
                {"id": 2120, "slug": "interpelli-personale-docente-2025-26"},
                {"id": 1698, "slug": "interpelli-personale-docente-2024-25"}],
            "categories=2470&after=2026-07-01T00:00:00&per_page=100&page=1":
                ([post(1, "Interpello cdc A041 &#8211; IIS Barozzi", 2470)], {"X-WP-TotalPages": "2"}),
            "categories=2470&after=2026-07-01T00:00:00&per_page=100&page=2":
                ([post(2, "Interpello A042 IIS Corni", 2470)], {"X-WP-TotalPages": "2"}),
            "categories=2120&after=2026-07-01T00:00:00": ([post(3, "Interpello IIS Levi", 2120),
                                                            post(1, "doppione", 2120)], {}),
        })
        fonte = crea_fonte(ctx, provincia_per_sigla("MO"), browser, risultato)
        avvisi = asyncio.run(fonte.elenca_avvisi(fonte.dal))
        assert sorted(a.dati_fonte["id"] for a in avvisi) == [1, 2, 3], avvisi
        assert fonte.statistiche["categorie"] == [2470, 2120]
        barozzi = next(a for a in avvisi if a.dati_fonte["id"] == 1)
        assert barozzi.titolo == "Interpello cdc A041 – IIS Barozzi" and barozzi.data_pubblicazione == dt.date(2026, 9, 21)
        assert [fonte.da_aprire(a) for a in sorted(avvisi, key=lambda a: a.dati_fonte["id"])] == [True, False, True]
        # Pescara: categoria + ricerca, esclusa la 125, filtro sulla provincia.
        pe = lambda i, titolo, cat: {"id": i, "date": "2026-09-22T10:00:00", "categories": [cat],
                                     "link": f"https://www.istruzionechietipescara.it/p{i}/",
                                     "title": {"rendered": titolo}}
        pdf = b"%PDF-1.4 finto"
        browser = _BrowserFinto(json_={
            "posts?categories=239": [pe(10, "Interpello A041 IIS Acerbo", 239),
                                     pe(11, "Interpello Nazionale A041 – IC Lanciano (CH)", 239)],
            "posts?search=interpell": [pe(12, "Interpello A041 Liceo X", 125), pe(10, "doppione", 239)],
            "posts/10?": {"id": 10, "title": {"rendered": "Interpello A041 IIS Acerbo"},
                          "content": {"rendered": '<p>IIS Acerbo di Pescara: A041 18 ore. '
                                                  '<a href="https://www.istruzionechietipescara.it/wp-content/uploads/2026/09/a.pdf">avviso</a></p>'}},
            "posts/13?": {"id": 13, "title": {"rendered": "Interpello A041 IIS Chieti"},
                          "content": {"rendered": "<p>IIS di Chieti, ufficio di Chieti-Pescara</p>"}},
            "media?parent=10": [{"id": 1, "source_url": "https://www.istruzionechietipescara.it/wp-content/uploads/2026/09/a.pdf",
                                 "title": {"rendered": "avviso"}}],
            "media?parent=13": [],
        }, file={"uploads/2026/09/a.pdf": pdf})
        fonte = crea_fonte(ctx, provincia_per_sigla("PE"), browser, risultato)
        avvisi = asyncio.run(fonte.elenca_avvisi(fonte.dal))
        assert sorted(a.dati_fonte["id"] for a in avvisi) == [10, 11] and fonte.statistiche["categorie_escluse"] == 1
        per_id = {a.dati_fonte["id"]: a for a in avvisi}
        assert fonte.da_aprire(per_id[10]) and not fonte.da_aprire(per_id[11])
        aperto = asyncio.run(fonte.apri_avviso(per_id[10]))
        assert "Pescara" in aperto.testo and len(aperto.documenti) == 1 and aperto.documenti[0].dati == pdf
        chieti = Avviso(url="https://www.istruzionechietipescara.it/p13/", provincia="PE",
                        titolo="Interpello A041 IIS Chieti", dati_fonte={"id": 13})
        assert asyncio.run(fonte.apri_avviso(chieti)) is None
        # Parma: pagina trovata per ricerca, tabella, righe A041; link rimosso (404) -> resta la riga.
        browser = _BrowserFinto(json_={
            "pages?search=interpell": [{"id": 18939, "modified": "2026-09-24", "title": {"rendered": "Interpelli docenti"}}],
            "pages/18939?": {"id": 18939, "link": "https://pr.istruzioneer.gov.it/interpelli-docenti/",
                             "content": {"rendered": _HTML_TABELLA_PR}},
            "atti/online/4622539": {"descrizione": "Interpello A041 per tre posti a 18 ore", "dataPubblicazione": "18/09/2026",
                                    "enteDenominazione": "I.S.I.S.S.", "allegati": [{"uuid": "u1", "nome": "INTERPELLO A041.pdf"}]},
            "atti/allegati/u1": "https://files.portaleargo.it/firmato?x=1",
        }, pagine={"PRIT0007/207660816": ErroreFonti("HTTP 404 da https://web.spaggiari.eu/...")},
            file={"files.portaleargo.it/firmato": pdf})
        fonte = crea_fonte(ctx, provincia_per_sigla("PR"), browser, risultato)
        avvisi = asyncio.run(fonte.elenca_avvisi(fonte.dal))
        assert len(avvisi) == 2 and fonte.statistiche["righe_a041"] == 2 and fonte.statistiche["pagina"] == 18939
        gadda = asyncio.run(fonte.apri_avviso(avvisi[0]))
        assert "non è più disponibile" in gadda.testo and fonte.statistiche["link_rimossi"] == 1
        argo = asyncio.run(fonte.apri_avviso(avvisi[1]))
        assert "Interpello A041 per tre posti" in argo.testo and argo.documenti[0].nome == "INTERPELLO A041.pdf"
        # Reggio Emilia, orchestrazione completa: elenco -> pre-filtro -> apertura -> LLM -> DB -> cache.
        browser = _BrowserFinto(json_={
            "posts?categories=261": [
                {"id": 29010, "date": "2026-09-21T08:25:43", "categories": [261],
                 "link": "https://re.istruzioneer.gov.it/2026/09/21/a041-darzo/",
                 "title": {"rendered": "Interpello per nomine A041 &#8211; c/o ISTITUTO SUPERIORE SILVIO D&#8217;ARZO"}},
                {"id": 29013, "date": "2026-09-21T08:28:49", "categories": [261],
                 "link": "https://re.istruzioneer.gov.it/2026/09/21/a042-darzo/",
                 "title": {"rendered": "Interpello per nomine A042 c/o ISTITUTO SUPERIORE SILVIO D'ARZO"}}],
            "posts/29010?": {"id": 29010, "content": {"rendered":
                             "<p>Istituto Superiore Silvio D'Arzo di Montecchio Emilia: A041 1 posto 18 ore dal "
                             "23/09/2026 al 31/08/2027. Candidature entro il 25/09/2026.</p>"}},
            "media?parent=29010": [],
        })
        ctx.llm = _LLMFinto([{"interpelli": [_voce_di_prova(
            nome_scuola="Istituto Superiore Silvio D'Arzo", comune="Montecchio Emilia", cdc_testo="A041",
            ore_testo="18 ore", durata_testo="dal 23/09/2026 al 31/08/2027", data_fine="31/08/2027",
            scadenza_candidatura="25/09/2026", scadenza_testo="entro il 25/09/2026")]}])
        fonte = crea_fonte(ctx, provincia_per_sigla("RE"), browser, risultato)
        risultato = RisultatoScansione()
        fonte.risultato = risultato
        asyncio.run(scansiona_provincia(ctx, fonte, risultato))
        assert ctx.llm.chiamate == 1 and risultato.interpelli_nuovi == 1, (ctx.llm.chiamate, risultato)
        assert fonte.statistiche["elencati"] == 2 and fonte.statistiche["scartati_prefiltro"] == 1
        assert "RE" in risultato.province_lette and risultato.fonti_lette == 2
        riga = ctx.conn.execute("SELECT * FROM interpelli WHERE provincia='RE'").fetchone()
        assert riga["ore_settimanali"] == 18 and riga["durata"] == DURATA_31_08
        # Seconda esecuzione: l'avviso è in cache, nessuna apertura né chiamata.
        richieste = len(browser.richieste)
        asyncio.run(scansiona_provincia(ctx, fonte, risultato))
        assert ctx.llm.chiamate == 1 and fonte.statistiche["gia_analizzati"] == 1
        assert len(browser.richieste) == richieste + 1      # solo l'elenco
        # Elenco non leggibile: provincia "fallita", le altre continuano.
        vuoto = crea_fonte(ctx, provincia_per_sigla("RE"), _BrowserFinto(), risultato)
        asyncio.run(scansiona_provincia(ctx, vuoto, risultato))
        assert risultato.province_fallite and risultato.province_fallite[0][0] == "RE"
        # Fonte bloccata: registrata e mai aggirata.
        bloccato = _BrowserFinto()

        async def json_bloccato(url):
            raise FonteBloccata(url, "accesso negato (HTTP 403)")
        bloccato.json = json_bloccato
        risultato_b = RisultatoScansione()
        asyncio.run(scansiona_provincia(ctx, crea_fonte(ctx, provincia_per_sigla("RE"), bloccato, risultato_b),
                                        risultato_b))
        assert risultato_b.fonti_bloccate and risultato_b.fonti_bloccate[0][2] == "accesso negato (HTTP 403)"
        stato = {s: (st, d) for s, _, st, d in stato_fonti(ctx, risultato_b)}
        assert stato["RE"][0].startswith("BLOCCATA")
    finally:
        ctx.conn.close()


def _test_cache_e_guasti(home):
    """Allegati non scaricati, guasti dell'LLM, fonti in errore da giorni, recupero."""
    ctx = _ctx_di_prova(home, "cache_guasti", ["RN"])
    try:
        # 1) Rimini: il PDF (unica fonte dei dati) va in 503 -> l'avviso NON va in cache
        #    come definitivo, il report lo dice e alla prossima esecuzione si riapre.
        url_post = "https://rn.istruzioneer.gov.it/2026/09/21/docenti-interpello-a041-a042-guerra/"
        url_pdf = "https://rn.istruzioneer.gov.it/wp-content/uploads/2026/09/interpello-a041.pdf"
        risposte_json = {
            "categories?parent=115": [{"id": 452, "name": "Interpelli docenti a.s. 2026/27",
                                       "slug": "interpelli-2026-27", "parent": 115}],
            "posts?categories=452": [{"id": 21026, "date": "2026-09-21T10:00:00", "categories": [452],
                                      "link": url_post,
                                      "title": {"rendered": "Docenti - interpello classi di concorso A041 A042"}}],
            "posts/21026?": {"id": 21026, "content": {"rendered": "<p>Allegati</p>"}},
            "media?parent=21026": [{"id": 1, "source_url": url_pdf, "title": {"rendered": "Interpello A041"}}],
        }
        browser = _BrowserFinto(json_=risposte_json, file={url_pdf: ErroreFonti("HTTP 503 da " + url_pdf)})
        ctx.llm = _LLMFinto([{"interpelli": []}])
        risultato = RisultatoScansione()
        fonte = crea_fonte(ctx, provincia_per_sigla("RN"), browser, risultato)
        if fonte.provincia["adattatore"] != "wp_categoria_annuale" or "categoria_padre" not in fonte.par:
            fonte.par = dict(fonte.par, categoria_padre=115, ricerca_categoria=None)
        asyncio.run(scansiona_provincia(ctx, fonte, risultato))
        riga = fonte_vista(ctx.conn, url_post)
        assert riga is not None and riga["esito"] == "errore", dict(riga) if riga else None
        assert url_pdf in riga["dettaglio"]
        assert any(url_post in m for _, m in risultato.coperture_parziali), risultato.coperture_parziali
        assert not fonte_da_saltare(ctx.conn, url_post)
        # Seconda esecuzione, rete a posto: il PDF viene scaricato e analizzato.
        browser.file = {url_pdf: _pdf_di_prova("Interpello A041 18 ore fino al 31/08/2027")}
        ctx.llm = _LLMFinto([{"interpelli": [_voce_di_prova(
            fonte="DOCUMENTO 2", nome_scuola="ISISS Guerra", comune="Novafeltria",
            ore_testo="18 ore", durata_testo="fino al 31/08/2027")]}])
        risultato2 = RisultatoScansione()
        fonte2 = crea_fonte(ctx, provincia_per_sigla("RN"), browser, risultato2)
        fonte2.par = fonte.par
        asyncio.run(scansiona_provincia(ctx, fonte2, risultato2))
        assert url_pdf in browser.richieste and ctx.llm.chiamate == 1
        assert fonte_vista(ctx.conn, url_post)["esito"] == "estratto"
        # 2) Tempo scaduto a metà apertura: nessuna registrazione, copertura parziale.
        avviso = Avviso(url="https://rn.istruzioneer.gov.it/tempo/", provincia="RN", titolo="A041")
        fonte3 = crea_fonte(ctx, provincia_per_sigla("RN"), browser, RisultatoScansione())

        async def apri_lento(a):
            fonte3._tempo_interrotto = True
            return a
        fonte3.apri_avviso = apri_lento
        r3 = fonte3.risultato
        assert asyncio.run(analizza_da_fonte(ctx, fonte3, avviso, r3)) == []
        assert r3.tempo_scaduto and r3.da_recuperare() and fonte_vista(ctx.conn, avviso.url) is None
        # 3) Guasti dell'LLM (credito, chiave, rete) non contano come errori della fonte.
        for errore in (QuotaEsaurita("HTTP 402"), ErroreLLM("errore di rete")):
            finto = _LLMFinto(errore=errore)
            finto.inutilizzabile = "credito esaurito" if isinstance(errore, QuotaEsaurita) else None
            finto.chiamate_riuscite = 0 if finto.inutilizzabile else 5
            ctx.llm = finto
            a = Avviso(url=f"https://rn.istruzioneer.gov.it/llm-{errore.__class__.__name__}/",
                       provincia="RN", testo="Interpello A041 18 ore")
            r = RisultatoScansione()
            asyncio.run(analizza_avviso(ctx, a, r))
            assert fonte_vista(ctx.conn, a.url) is None, errore
        # Una risposta senza JSON invece è un errore di QUESTO avviso: si registra.
        ctx.llm = _LLMFinto(errore=RispostaNonValida("Nessun JSON valido"))
        a = Avviso(url="https://rn.istruzioneer.gov.it/json/", provincia="RN", testo="Interpello A041")
        asyncio.run(analizza_avviso(ctx, a, RisultatoScansione()))
        assert fonte_vista(ctx.conn, a.url)["esito"] == "errore"
        # 4) Fonte in errore da 3 tentativi: saltata per 20 ore, poi riprovata; il report lo dice.
        u = "https://rn.istruzioneer.gov.it/rotto/"
        t0 = adesso() - dt.timedelta(days=3)
        for n in range(3):
            registra_fonte(ctx.conn, u, "errore", provincia="RN", dettaglio="HTTP 503",
                           ora=t0 + dt.timedelta(hours=n))
        assert fonte_da_saltare(ctx.conn, u, ora=t0 + dt.timedelta(hours=3))
        assert not fonte_da_saltare(ctx.conn, u, ora=t0 + dt.timedelta(hours=2 + 21))
        registra_fonte(ctx.conn, u, "illeggibile", provincia="RN", dettaglio="scansione")
        assert fonte_da_saltare(ctx.conn, u) and not fonte_da_saltare(ctx.conn, u, visione=True)
        registra_fonte(ctx.conn, u, "errore", provincia="RN", dettaglio="HTTP 503")
        risposte_json["posts?categories=452"] = [{"id": 9, "date": "2026-09-22T10:00:00", "categories": [452],
                                                  "link": u, "title": {"rendered": "Interpello A041"}}]
        r4 = RisultatoScansione()
        fonte4 = crea_fonte(ctx, provincia_per_sigla("RN"), _BrowserFinto(json_=risposte_json), r4)
        fonte4.par = fonte.par
        asyncio.run(scansiona_provincia(ctx, fonte4, r4))
        assert r4.fonti_abbandonate and r4.fonti_abbandonate[0][1] == u and r4.fonti_saltate_cache == 0
        assert any(u in m for _, m in r4.coperture_parziali)
        # 5) Errori permanenti e passeggeri.
        assert errore_permanente(ErroreFonti("HTTP 404 da x")) and not errore_permanente(ErroreFonti("HTTP 503 da x"))
        assert not errore_permanente(ErroreFonti("x non raggiungibile (Timeout)"))
        assert not errore_permanente(FonteBloccata("x", "HTTP 403"))
        # 6) Guardia: UN recupero anticipato dopo un parziale per guasto passeggero.
        conn = ctx.conn
        ora = adesso() + dt.timedelta(days=30)
        i = inizia_esecuzione(conn, ora=ora - dt.timedelta(hours=4))
        chiudi_esecuzione(conn, i, "parziale", conteggi={"da_recuperare": True, "recupero": False},
                          ora=ora - dt.timedelta(hours=3))
        esegui, motivo = controlla_guardia(conn, 24, ora)
        assert esegui and motivo.startswith("recupero"), motivo
        assert not controlla_guardia(conn, 24, ora - dt.timedelta(hours=2))[0]
        i = inizia_esecuzione(conn, ora=ora)
        chiudi_esecuzione(conn, i, "parziale", conteggi={"da_recuperare": True, "recupero": True},
                          ora=ora + dt.timedelta(minutes=5))
        assert not controlla_guardia(conn, 24, ora + dt.timedelta(hours=3))[0]
        # 7) Email di avviso guasto: al massimo una ogni 24 ore.
        assert not email_guasto_recente(conn, ora + dt.timedelta(hours=1))
        i = inizia_esecuzione(conn, ora=ora + dt.timedelta(hours=1))
        chiudi_esecuzione(conn, i, "errore", email_inviata=True, ora=ora + dt.timedelta(hours=1))
        assert email_guasto_recente(conn, ora + dt.timedelta(hours=5))
        assert not email_guasto_recente(conn, ora + dt.timedelta(hours=26))
    finally:
        ctx.conn.close()


def _pdf_di_prova(testo):
    """PDF minimo di una pagina con `testo` (Helvetica), senza librerie esterne."""
    flusso = f"BT /F1 12 Tf 50 750 Td ({testo}) Tj ET".encode("latin-1")
    oggetti = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
               b"/Resources << /Font << /F1 5 0 R >> >> >>",
               b"<< /Length %d >>\nstream\n" % len(flusso) + flusso + b"\nendstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    corpo, posizioni = b"%PDF-1.4\n", []
    for n, o in enumerate(oggetti, 1):
        posizioni.append(len(corpo))
        corpo += b"%d 0 obj\n" % n + o + b"\nendobj\n"
    xref = len(corpo)
    corpo += b"xref\n0 %d\n0000000000 65535 f \n" % (len(oggetti) + 1)
    corpo += b"".join(b"%010d 00000 n \n" % x for x in posizioni)
    corpo += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(oggetti) + 1, xref)
    return corpo


def _test_correzioni_testo(home):
    """Refuso AO41, classe della voce, data di fine, pianificazione, config, home."""
    for t in ("Ao41", "AO41", "INTERPELLO AO41 SPEZZONE 18 ORE"):
        assert normalizza_cdc(t) == ("A-41", False) and contiene_a041(t) and a041_esplicita(t), t
    assert esito_prefiltro("IPSIA ALBERTI - INTERPELLO AO42 - SPEZZONE 7 ORE") != "a041"
    righe = [{"data": dt.date(2026, 9, 16), "data_testo": "16.09.2026", "scuola": "IS Mattei",
              "cdc": "Ao41", "tipo_posto": "comune", "link": "https://pc.istruzioneer.gov.it/x",
              "testo_riga": "16.09.2026 | IS Mattei | Ao41 | comune"}]
    avvisi = avvisi_da_righe(righe, provincia_per_sigla("PC"), dt.date(2026, 7, 1),
                             "https://pc.istruzioneer.gov.it/interpelli/")
    assert len(avvisi) == 1, avvisi
    ctx = _ctx_di_prova(home, "correzioni", ["MO"])
    try:
        avviso = Avviso(url="https://mo.istruzioneer.gov.it/v", provincia="MO",
                        data_pubblicazione=dt.date(2026, 9, 2))
        # B016 "in compresenza con A041": non è un posto A041.
        v = _voce_di_prova(classe_concorso="B016",
                           cdc_testo="B016 Laboratori di scienze e tecnologie informatiche (in compresenza con A041)")
        assert valuta_voce(ctx, v, avviso, "visione_pdf") is None
        # Fine dell'anno scorso scritta solo nella frase: esclusa come altro a.s.
        r = valuta_voce(ctx, _voce_di_prova(data_fine=None, durata="31/08", durata_testo="fino al 31/08/2026"),
                        avviso, "visione_pdf")
        assert r["data_fine"] == dt.date(2026, 8, 31) and "altro anno" in (r["motivo_esclusione"] or ""), r
        # Cattedra esterna "12 ore + 6 ore": 18, non esclusa.
        r = valuta_voce(ctx, _voce_di_prova(ore_testo="12 ore c/o IIS Volta + 6 ore c/o ITIS Feltrinelli"),
                        avviso, "visione_pdf")
        assert r["ore_settimanali"] == 18 and r["motivo_esclusione"] is None
        # Supplenza su assenza fino al 31/08: da verificare, non esclusa.
        r = valuta_voce(ctx, _voce_di_prova(durata="temporanea", data_fine="31/08/2027",
                                            durata_testo="fino al 31/08/2027 salvo rientro del titolare"),
                        avviso, "visione_pdf")
        assert r["motivo_esclusione"] is None and sezione_interpello(r) == "da_verificare", r
        assert "assenza" in "; ".join(_motivi_da_verificare(r))
    finally:
        ctx.conn.close()
    # Pianificazione: l'interprete così com'è (niente resolve dei link simbolici del venv).
    percorsi = prepara_cartelle(Percorsi(home / "pianificazione"))
    cron, schtasks = righe_pianificazione(percorsi)
    assert shlex.quote(os.path.abspath(sys.executable)) in cron, cron
    assert "-AllowStartIfOnBatteries" in comando_powershell_pianificazione(percorsi)
    # Home mai versionabile, ovunque sia.
    assert (percorsi.home / ".gitignore").read_text(encoding="utf-8").splitlines()[-1] == "*"
    # llm.base_url: la chiave solo in https ai provider noti (o a localhost per le prove).
    assert problemi_base_url("https://openrouter.ai/api/v1") == []
    assert problemi_base_url("http://127.0.0.1:8080/v1") == []
    assert problemi_base_url("http://openrouter.ai/api/v1") and problemi_base_url("https://evil.example/v1")
    # Comando suggerito: python.exe (non pythonw) e --home se non predefinita.
    global _home_attiva
    prima = _home_attiva
    try:
        _home_attiva = percorsi.home
        assert f'--home "{percorsi.home}"' in comando_configura()
        assert "pythonw" not in comando_configura().lower() or not Path(sys.executable).with_name("python.exe").exists()
    finally:
        _home_attiva = prima


AUTOTEST = [
    ("date e anno scolastico", _test_date),
    ("parse_data_it", _test_parse_data),
    ("testo, URL, province, periodicità", _test_testo),
    ("mask_key e oscuramento nei log", _test_maschera),
    ("configurazione atomica e percorsi", _test_config),
    ("segreti su backend file", _test_segreti),
    ("guardia di periodicità", _test_guardia),
    ("database e deduplica", _test_database),
    ("lock", _test_lock),
    ("composizione email", _test_email),
    ("normalizza_cdc e pre-filtro A041", _test_cdc),
    ("durata, ore e scadenza", _test_durata),
    ("validità degli interpelli", _test_validita),
    ("parsing JSON del modello", _test_json),
    ("encoder PNG e rendering PDF", _test_png),
    ("documenti (magic bytes, DOCX, ODT, HTML)", _test_documenti),
    ("pipeline con LLM finto e deduplica", _test_pipeline),
    ("report (ordine, filtri, HTML)", _test_report),
    ("pre-filtro sul titolo, link, pagine di blocco", _test_prefiltro_link),
    ("tabelle USP di Piacenza e Parma", _test_tabelle),
    ("portale MIM: mesi, articoli, sitemap, ricerca", _test_mim),
    ("adattatori REST e orchestrazione (browser finto)", _test_adattatori),
    ("cache: allegati mancanti, guasti LLM, recupero", _test_cache_e_guasti),
    ("correzioni: AO41, classe, date, pianificazione, config", _test_correzioni_testo),
    ("classi_concorso.json intatto", _test_classi_intatto),
]


def autotest():
    """Esegue AUTOTEST in una cartella temporanea. Uscita 0 se tutto passa, 1 altrimenti."""
    import traceback
    falliti = saltati = 0
    with tempfile.TemporaryDirectory(prefix=f"{APP}_autotest_", ignore_cleanup_errors=True) as cartella:
        home = Path(cartella)
        for nome, funzione in AUTOTEST:
            try:
                funzione(home)
            except ErroreDipendenza as e:
                # Libreria facoltativa non installata: il controllo qui non si può fare.
                saltati += 1
                modulo = re.search(r"modulo Python '([^']+)'", str(e))
                print(f"saltato  {nome}: manca {modulo.group(1) if modulo else 'una dipendenza'}")
            except Exception as e:
                falliti += 1
                print(f"FALLITO  {nome}: {e.__class__.__name__}: {oscura(str(e))}")
                riga = traceback.extract_tb(e.__traceback__)[-1]
                print(f"         (riga {riga.lineno}: {riga.line})")
            else:
                print(f"ok       {nome}")
        # Su Windows SQLite può tenere aperto un file per un attimo: niente errori.
        logging.shutdown()
    print(f"\n{len(AUTOTEST) - falliti - saltati}/{len(AUTOTEST)} controlli superati"
          + (f", {saltati} saltati per dipendenze mancanti." if saltati else "."))
    return EXIT_OK if falliti == 0 else EXIT_IMPREVISTO


if __name__ == "__main__":
    sys.exit(main())
