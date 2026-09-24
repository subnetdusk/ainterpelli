"""
Configurazione di AInterpelli.

Qui vivono l'elenco dei siti provinciali e tutta la configurazione del livello LLM
(provider, modelli, concorrenza, TLS), letta dal file .env.
Vedi .env.example per la descrizione di ogni variabile.

LA CHIAVE API E' OBBLIGATORIA. Non esiste piu' nessuna modalita' anonima e nessun
modello gratuito: il programma richiede un account presso UNO di questi due provider,
a scelta dell'utente:
  - openrouter -> https://openrouter.ai/api/v1   (chiave su https://openrouter.ai/keys)
  - zen        -> https://opencode.ai/zen/v1     (chiave su https://opencode.ai/zen)

La chiave NON viene cercata qui: se ne occupa credentials.py, che la prende (in
quest'ordine) da variabile d'ambiente, portachiavi di sistema, file .env oppure la
chiede all'utente con getpass. La risoluzione avviene dentro setup_llm(), MAI
all'importazione del modulo: importare config.py non deve mai fermarsi a chiedere
qualcosa all'utente.
"""

import os
from dotenv import load_dotenv

import llm_client
import credentials

# Carichiamo il .env subito: le costanti qui sotto dipendono dalle variabili d'ambiente.
load_dotenv()


# --- SITI DA SCANSIONARE ---
#
# L'elenco delle province NON è più scritto a mano qui dentro: questi siti cambiano
# spesso, quindi l'unica cosa fissata è la pagina indice regionale del MIM, da cui
# scraper.scopri_province() ricava a ogni esecuzione i link ai singoli UST.
#
# Struttura dei link nella pagina indice (verificata il 17/08/2026): href RELATIVI
# nella forma /web/<slug>/interpelli-ricerca-supplenti, 12 province.

MIM_INDICE_REGIONALE = "https://www.mim.gov.it/web/usr-lombardia/interpelli-ricerca-supplenti"

# Lo slug della pagina indice stessa: va escluso dall'elenco delle province, perché
# la pagina regionale contiene anche il link a se stessa.
MIM_SLUG_INDICE = "usr-lombardia"

# Elenco DI RISERVA, usato SOLO se la scoperta dinamica fallisce (rete giù, pagina
# ristrutturata...). È una fotografia del 17/08/2026 e può essere obsoleto: quando
# viene usato il programma lo dice esplicitamente all'utente.
PROVINCE_DI_RISERVA = [
    ("Bergamo", "https://www.mim.gov.it/web/bergamo/interpelli-ricerca-supplenti"),
    ("Brescia", "https://www.mim.gov.it/web/brescia/interpelli-ricerca-supplenti"),
    ("Como", "https://www.mim.gov.it/web/como/interpelli-ricerca-supplenti"),
    ("Cremona", "https://www.mim.gov.it/web/cremona/interpelli-ricerca-supplenti"),
    ("Lecco", "https://www.mim.gov.it/web/lecco/interpelli-ricerca-supplenti"),
    ("Lodi", "https://www.mim.gov.it/web/lodi/interpelli-ricerca-supplenti"),
    ("Mantova", "https://www.mim.gov.it/web/mantova/interpelli-ricerca-supplenti"),
    ("Milano", "https://www.mim.gov.it/web/milano/interpelli-ricerca-supplenti"),
    ("Monza e Brianza", "https://www.mim.gov.it/web/monza-brianza/interpelli-ricerca-supplenti"),
    ("Pavia", "https://www.mim.gov.it/web/pavia/interpelli-ricerca-supplenti"),
    ("Sondrio", "https://www.mim.gov.it/web/sondrio/interpelli-ricerca-supplenti"),
    ("Varese", "https://www.mim.gov.it/web/varese/interpelli-ricerca-supplenti"),
]

# --- VECCHIA FONTE, CONSERVATA SOLO COME TRACCIA STORICA ---
#
# Fino al 17/08/2026 il programma leggeva i siti dei singoli UST su
# istruzionelombardia.gov.it, con questo schema:
#
#   https://bergamo.istruzionelombardia.gov.it/argomento/interpelli-ricerca-supplenti/
#   https://como.istruzionelombardia.gov.it/argomento/interpelli-ricerca-supplenti/
#   https://cremona.istruzionelombardia.gov.it/argomento/interpelli-ricerca-supplenti/
#   https://lecco.istruzionelombardia.gov.it/argomento/interpelli-ricerca-supplenti/
#   https://lodi.istruzionelombardia.gov.it/argomento/interpelli-ricerca-supplenti/
#   https://mantova.istruzionelombardia.gov.it/argomento/interpelli-ricerca-supplenti/
#   https://milano.istruzionelombardia.gov.it/argomento/interpelli-ricerca-supplenti/
#   https://monza.istruzionelombardia.gov.it/argomento/interpelli-ricerca-supplenti/
#   https://pavia.istruzionelombardia.gov.it/argomento/interpelli-ricerca-supplenti/
#   https://sondrio.istruzionelombardia.gov.it/argomento/interpelli-ricerca-supplenti/
#   https://varese.istruzionelombardia.gov.it/argomento/interpelli-ricerca-supplenti/
#
# NON vanno più usati. Misurato il 17/08/2026: 404 su TUTTE le province; la sola "/"
# risponde 200 con una pagina "Site Maintenance" di USR Lombardia. In più il
# certificato TLS è self-signed (CN=k-csi-fe01) e SCADUTO dal 29/11/2018, quindi
# servivano deroghe alla verifica dei certificati. Mancava anche Brescia.
# Il MIM invece ha un certificato valido e regolare: VERIFY_SSL=true va benissimo.


# --- MODELLI PREDEFINITI PER PROVIDER ---
#
# Entrambi i ruoli del programma (modello "veloce" per l'HTML e modello "potente"
# per l'estrazione dei dati) usano DeepSeek V4 Flash, che e' abbastanza economico da
# reggere anche il ruolo potente. Restano sovrascrivibili singolarmente con
# LLM_FAST_MODEL e LLM_POWERFUL_MODEL nel file .env.

# zen espone un solo id per DeepSeek V4 Flash a pagamento: non e' possibile fissare
# la versione (non esistono varianti '0731' o 'latest' su questo provider).
ZEN_DEFAULT_MODEL = "deepseek-v4-flash"

# OpenRouter: ATTENZIONE, la tilde iniziale fa parte dell'id del modello.
# L'alias "latest" punta alla build 0731 ma costa circa META':
#   ~deepseek/deepseek-v4-flash-latest -> 0.0786 $/M input, 0.157 $/M output
#   deepseek/deepseek-v4-flash-0731    -> 0.14   $/M input, 0.28  $/M output
# Quindi il default e' l'alias. Chi vuole la versione FISSATA (per avere risultati
# riproducibili nel tempo, sapendo che costa circa il doppio) puo' mettere nel .env:
#   LLM_FAST_MODEL=deepseek/deepseek-v4-flash-0731
#   LLM_POWERFUL_MODEL=deepseek/deepseek-v4-flash-0731
OPENROUTER_DEFAULT_MODEL = "~deepseek/deepseek-v4-flash-latest"
OPENROUTER_PINNED_MODEL = "deepseek/deepseek-v4-flash-0731"

MODELLI_PREDEFINITI = {
    "zen": ZEN_DEFAULT_MODEL,
    "openrouter": OPENROUTER_DEFAULT_MODEL,
}

BASE_URL_PREDEFINITI = {
    "zen": llm_client.ZEN_BASE_URL,
    "openrouter": llm_client.OPENROUTER_BASE_URL,
}


# --- LETTURA DELLE VARIABILI D'AMBIENTE ---

def _env(nome, default=None):
    """Legge una variabile dal .env restituendo None se vuota o assente."""
    valore = os.getenv(nome)
    if valore is None:
        return default
    valore = valore.strip()
    return valore if valore else default


def _env_bool(nome, default):
    valore = _env(nome)
    if valore is None:
        return default
    return valore.lower() in ("1", "true", "vero", "si", "sì", "yes", "y", "on")


def _env_int(nome, default):
    valore = _env(nome)
    if valore is None:
        return default
    try:
        return int(valore)
    except ValueError:
        # Non blocchiamo il programma per un numero scritto male: lo segnaliamo e usiamo il default.
        print(f"Attenzione: {nome}='{valore}' non è un numero intero, uso il default {default}.")
        return default


# --- COSTANTI PUBBLICHE ---

def _provider_richiesto():
    """
    Provider imposto dall'utente con LLM_PROVIDER ('openrouter' o 'zen'), oppure None
    se la scelta e' lasciata alla chiave effettivamente disponibile.
    'auto' e' accettato per retrocompatibilita' e vale come "nessuna preferenza".
    """
    valore = (_env("LLM_PROVIDER") or "").lower()
    if not valore or valore == "auto":
        return None
    if valore not in MODELLI_PREDEFINITI:
        print(f"Attenzione: LLM_PROVIDER='{valore}' non è valido "
              f"(valori ammessi: {', '.join(MODELLI_PREDEFINITI)}). Lo ignoro.")
        return None
    return valore


# Preferenza dell'utente sul provider: None significa "decide la chiave disponibile".
LLM_PROVIDER_RICHIESTO = _provider_richiesto()

# Provider, endpoint e modelli EFFETTIVI. Restano None finché setup_llm() non ha
# risolto la credenziale: solo allora si sa quale provider si sta usando davvero.
LLM_PROVIDER = LLM_PROVIDER_RICHIESTO
LLM_BASE_URL = None
FAST_MODEL_NAME = None
POWERFUL_MODEL_NAME = None

LLM_MAX_RETRIES = _env_int("LLM_MAX_RETRIES", llm_client.DEFAULT_MAX_RETRIES)
LLM_TIMEOUT = _env_int("LLM_TIMEOUT", llm_client.DEFAULT_TIMEOUT)
LLM_MAX_PDF_CHARS = _env_int("LLM_MAX_PDF_CHARS", llm_client.MAX_PDF_CHARS)
# Su OpenRouter deepseek ragiona con effort 'high' di default: per estrarre dati
# da un avviso è solo spreco di token, quindi lo abbassiamo a 'low'.
LLM_REASONING_EFFORT = _env("LLM_REASONING_EFFORT", "low")

# Concorrenza delle due fasi. Con una chiave vera i rate limit sono ampi, quindi si
# usano i valori pieni; chi ha un piano ridotto può abbassarli dal file .env.
LINK_COLLECTION_CONCURRENCY = max(1, _env_int("LINK_COLLECTION_CONCURRENCY", 10))
ARTICLE_ANALYSIS_CONCURRENCY = max(1, _env_int("ARTICLE_ANALYSIS_CONCURRENCY", 50))

# Verifica del certificato TLS dei siti scolastici.
# www.mim.gov.it ha un certificato valido: il default true è quello giusto e non va
# cambiato. L'opzione resta solo per i portali delle singole scuole (Axios, Nuvola,
# Argo, Spaggiari e i vari siti d'istituto), che ogni tanto hanno certificati mal
# configurati: chi ne ha bisogno può mettere VERIFY_SSL=false nel .env, consapevole
# che così disattiva la verifica per TUTTE le connessioni, MIM compreso.
VERIFY_SSL = _env_bool("VERIFY_SSL", True)


def get_ssl_param():
    """Valore da passare ad aiohttp come parametro `ssl=` nelle richieste ai siti
    scolastici: None significa verifica normale, False disattiva la verifica."""
    return None if VERIFY_SSL else False


# --- MODELLI E ENDPOINT DEL PROVIDER SCELTO ---

def base_url_per_provider(provider):
    """Endpoint da usare: LLM_BASE_URL del .env se valorizzato, altrimenti quello noto."""
    return _env("LLM_BASE_URL", BASE_URL_PREDEFINITI[provider])


def modelli_per_provider(provider):
    """
    Restituisce la coppia (modello_veloce, modello_potente) per il provider indicato,
    applicando le eventuali sovrascritture LLM_FAST_MODEL / LLM_POWERFUL_MODEL.
    """
    predefinito = MODELLI_PREDEFINITI[provider]
    veloce = _env("LLM_FAST_MODEL", predefinito)
    potente = _env("LLM_POWERFUL_MODEL", predefinito)
    return veloce, potente


def _extra_headers(provider):
    """Header facoltativi di attribuzione nelle classifiche pubbliche di OpenRouter."""
    if provider != "openrouter":
        return {}
    headers = {}
    referer = _env("OPENROUTER_SITE_URL")
    titolo = _env("OPENROUTER_APP_NAME", "AInterpelli")
    if referer:
        headers["HTTP-Referer"] = referer
    if titolo:
        headers["X-Title"] = titolo
    return headers


# --- SETUP DEL CLIENT LLM ---

def setup_llm(logger=None, consenti_prompt=True):
    """
    Risolve la chiave API e crea il client LLM (llm_client.LLMClient).

    La chiave viene cercata da credentials.risolvi_credenziali() nell'ordine:
    variabile d'ambiente -> portachiavi di sistema -> file .env -> prompt interattivo
    con getpass. Se stdin non è interattivo il prompt non parte: si stampa cosa
    impostare e si restituisce None (il programma non resta MAI appeso).

    Stampa provider, endpoint, modelli e la chiave MASCHERATA (mai quella vera).
    Restituisce il client, oppure None con un messaggio d'errore chiaro.
    """
    global LLM_PROVIDER, LLM_BASE_URL, FAST_MODEL_NAME, POWERFUL_MODEL_NAME

    try:
        provider, chiave, origine = credentials.risolvi_credenziali(
            provider=LLM_PROVIDER_RICHIESTO,
            consenti_prompt=consenti_prompt
        )
    except credentials.CredentialsError as e:
        print("\nErrore: il programma richiede obbligatoriamente una chiave API.")
        print(e)
        return None

    LLM_PROVIDER = provider
    LLM_BASE_URL = base_url_per_provider(provider)
    FAST_MODEL_NAME, POWERFUL_MODEL_NAME = modelli_per_provider(provider)

    if not FAST_MODEL_NAME or not POWERFUL_MODEL_NAME:
        print("Errore di configurazione: modello non impostato. "
              "Controlla LLM_FAST_MODEL e LLM_POWERFUL_MODEL nel file .env.")
        return None

    print("Configurazione del client LLM...")
    print(f" - Provider: {LLM_PROVIDER} ({LLM_BASE_URL})")
    print(f" - Modello Veloce (analisi HTML): {FAST_MODEL_NAME}")
    print(f" - Modello Potente (estrazione dati): {POWERFUL_MODEL_NAME}")
    # La chiave viene mostrata SEMPRE mascherata: mai in chiaro, mai nei log.
    print(f" - Chiave API: {credentials.mask_key(chiave)} (origine: {origine})")
    print(f" - Concorrenza: {LINK_COLLECTION_CONCURRENCY} (raccolta link) / "
          f"{ARTICLE_ANALYSIS_CONCURRENCY} (analisi articoli)")
    if not VERIFY_SSL:
        print(" - ATTENZIONE: verifica dei certificati TLS DISATTIVATA (VERIFY_SSL=false)")

    try:
        client = llm_client.LLMClient(
            provider=LLM_PROVIDER,
            base_url=LLM_BASE_URL,
            api_key=chiave,
            fast_model=FAST_MODEL_NAME,
            powerful_model=POWERFUL_MODEL_NAME,
            extra_headers=_extra_headers(LLM_PROVIDER),
            max_retries=LLM_MAX_RETRIES,
            timeout=LLM_TIMEOUT,
            reasoning_effort=LLM_REASONING_EFFORT,
            max_pdf_chars=LLM_MAX_PDF_CHARS,
            logger=logger
        )
    except Exception as e:
        # Attenzione: `e` non deve mai contenere la chiave (LLMClient non la stampa).
        print(f"Errore durante la creazione del client LLM: {e}")
        return None

    print("Configurazione del client LLM completata con successo.")
    return client
