"""
Client asincrono unico per le API LLM compatibili con lo standard OpenAI
(POST /chat/completions).

Provider supportati e verificati. Entrambi richiedono OBBLIGATORIAMENTE una API key
(non esiste piu' nessuna modalita' anonima):
  - "zen"        -> https://opencode.ai/zen/v1
  - "openrouter" -> https://openrouter.ai/api/v1

La chiave viene risolta da credentials.py e passata qui da config.setup_llm().
Questo modulo non stampa e non registra MAI la chiave, nemmeno nei messaggi d'errore.

Questo modulo sostituisce l'uso diretto di google.generativeai: qui c'è tutto
ciò che serve per parlare con il modello (retry, parsing JSON tollerante,
lettura dei PDF) e nient'altro. I prompt restano in llm_processor.py.
"""

import os
import re
import json
import base64
import random
import asyncio
import logging
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

import aiohttp

# --- COSTANTI ---

# Endpoint noti (usati da config.py; qui servono anche per le euristiche interne)
ZEN_BASE_URL = "https://opencode.ai/zen/v1"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

DEFAULT_MAX_RETRIES = 4      # numero massimo di tentativi per singola richiesta
DEFAULT_TIMEOUT = 120        # secondi, timeout totale della singola richiesta HTTP
BACKOFF_BASE = 2.0           # secondi: attesa = BACKOFF_BASE * 2**tentativo (+ jitter)
BACKOFF_MAX = 60.0           # tetto massimo dell'attesa fra un tentativo e l'altro

# Quanto testo di un PDF inviamo al modello: un avviso di interpello non supera
# mai qualche pagina, oltre questa soglia stiamo solo bruciando token.
MAX_PDF_CHARS = 120000

# Plugin gratuito di OpenRouter che fa l'OCR dei PDF scansionati lato server.
# ("mistral-ocr" costa 2$/1000 pagine, "pdf-text" è deprecato: usiamo cloudflare-ai.)
FILE_PARSER_PLUGIN = [{"id": "file-parser", "pdf": {"engine": "cloudflare-ai"}}]

_logger_modulo = logging.getLogger(__name__)


# --- ECCEZIONI ---

class LLMError(Exception):
    """Errore definitivo nella comunicazione con il modello (dopo tutti i retry)."""
    pass


class ModelNotAvailableError(LLMError):
    """Il modello richiesto non esiste più / non è disponibile per questo account.

    Succede quando l'id del modello configurato in LLM_FAST_MODEL / LLM_POWERFUL_MODEL
    è sbagliato o è stato ritirato dal provider.
    """
    pass


class EmptyResponseError(LLMError):
    """Il modello ha risposto 200 ma senza contenuto utile
    (risposta di solo reasoning, oppure troncata): il client ritenta."""
    pass


class QuotaExhaustedError(LLMError):
    """Il modello continua a rispondere 429 anche dopo tutti i tentativi:
    credito finito o rate limit dell'account superato."""
    pass


# --- PARSING JSON TOLLERANTE ---

def _scan_json(testo, start):
    """
    Scansiona `testo` da `start` (che deve essere '{' o '[') bilanciando le
    parentesi e ignorando quelle dentro le stringhe.
    Restituisce (frammento, completo, chiusure_mancanti).
    """
    stack = []
    in_stringa = False
    escape = False

    for i in range(start, len(testo)):
        c = testo[i]
        if in_stringa:
            if escape:
                escape = False
            elif c == '\\':
                escape = True
            elif c == '"':
                in_stringa = False
            continue
        if c == '"':
            in_stringa = True
        elif c == '{':
            stack.append('}')
        elif c == '[':
            stack.append(']')
        elif c in '}]':
            if not stack or stack[-1] != c:
                break  # parentesi sbilanciate: frammento non valido
            stack.pop()
            if not stack:
                return testo[start:i + 1], True, ''

    # Siamo arrivati in fondo senza chiudere: quasi sempre risposta troncata.
    chiusure = ('"' if in_stringa else '') + ''.join(reversed(stack))
    return testo[start:], False, chiusure


def parse_json_response(raw_text):
    """
    Estrae il primo oggetto `{...}` o array `[...]` JSON valido da una risposta
    del modello. Gestisce i casi tipici delle risposte "sporche":
      - risposta avvolta in ```json ... ```
      - testo di cortesia prima o dopo il JSON
      - risposta troncata (tenta di richiudere le parentesi rimaste aperte)
    Restituisce l'oggetto Python (dict o list) oppure None se non trova nulla.
    """
    if not raw_text or not isinstance(raw_text, str):
        return None

    testo = raw_text.strip()

    # Toglie i recinti markdown se avvolgono l'intera risposta.
    if testo.startswith("```"):
        testo = re.sub(r"^```[a-zA-Z0-9_-]*[ \t]*\r?\n?", "", testo)
        if testo.rstrip().endswith("```"):
            testo = testo.rstrip()[:-3]
        testo = testo.strip()

    # Caso migliore: è già JSON puro.
    try:
        return json.loads(testo)
    except (json.JSONDecodeError, ValueError):
        pass

    # Altrimenti cerchiamo il primo frammento JSON bilanciato.
    for i, c in enumerate(testo):
        if c not in '{[':
            continue
        frammento, completo, chiusure = _scan_json(testo, i)
        try:
            return json.loads(frammento)
        except (json.JSONDecodeError, ValueError):
            pass
        if not completo:
            # Risposta troncata: ripuliamo la coda incompleta e richiudiamo.
            riparato = re.sub(r'[\s,]+$', '', frammento) + chiusure
            try:
                return json.loads(riparato)
            except (json.JSONDecodeError, ValueError):
                pass

    return None


# --- GESTIONE PDF ---

def extract_text_from_pdf(pdf_path, max_chars=MAX_PDF_CHARS, logger=None):
    """
    Estrae il testo da un PDF in locale con pypdf.
    È la strada che funziona con tutti i provider: su zen non esistono allegati,
    quindi il testo estratto qui è l'unico modo per far leggere un PDF al modello.
    Restituisce la stringa estratta, oppure "" se il PDF è scansionato
    (immagini senza testo), protetto o illeggibile.
    """
    log = logger or _logger_modulo
    try:
        from pypdf import PdfReader
    except ImportError:
        raise LLMError("pypdf non è installato: impossibile leggere i PDF. Esegui 'pip install pypdf'.")

    try:
        reader = PdfReader(pdf_path)
        if reader.is_encrypted:
            # Molti PDF della PA sono cifrati con password vuota.
            try:
                reader.decrypt("")
            except Exception:
                log.warning(f"PDF protetto da password, testo non estraibile: {pdf_path}")
                return ""

        pezzi = []
        totale = 0
        for pagina in reader.pages:
            try:
                testo_pagina = pagina.extract_text() or ""
            except Exception as e:
                log.warning(f"Errore nell'estrazione di una pagina di {pdf_path}: {e}")
                continue
            if not testo_pagina.strip():
                continue
            pezzi.append(testo_pagina)
            totale += len(testo_pagina)
            if max_chars and totale >= max_chars:
                log.info(f"Testo del PDF troncato a {max_chars} caratteri: {pdf_path}")
                break

        testo = "\n\n".join(pezzi).strip()
        if max_chars:
            testo = testo[:max_chars]
        if not testo:
            log.warning(f"pypdf non ha estratto testo da {pdf_path} (probabile PDF scansionato).")
        return testo
    except Exception as e:
        log.error(f"Impossibile leggere il PDF {pdf_path}: {e}")
        return ""


def build_pdf_content_parts(pdf_path, testo_iniziale=""):
    """
    Costruisce le "content parts" per inviare un PDF come allegato base64.
    Funziona SOLO con OpenRouter + plugin file-parser (vedi FILE_PARSER_PLUGIN).
    """
    with open(pdf_path, 'rb') as f:
        b64 = base64.b64encode(f.read()).decode('ascii')

    parti = []
    if testo_iniziale:
        parti.append({"type": "text", "text": testo_iniziale})
    parti.append({
        "type": "file",
        "file": {
            "filename": os.path.basename(pdf_path),
            "file_data": "data:application/pdf;base64," + b64
        }
    })
    return parti


# --- CLIENT ---

class LLMClient:
    """
    Client asincrono per una API OpenAI-compatibile.

    Incapsula provider, base_url, chiave API (OBBLIGATORIA), i due modelli usati dal
    programma ('fast' per l'analisi HTML, 'powerful' per l'estrazione dati) e
    gli header extra.

    La chiave viene usata solo per costruire l'header Authorization: non viene mai
    stampata, registrata nei log o inserita in un messaggio d'errore.
    """

    def __init__(self, provider, base_url, api_key, fast_model=None, powerful_model=None,
                 extra_headers=None, max_retries=DEFAULT_MAX_RETRIES,
                 timeout=DEFAULT_TIMEOUT, reasoning_effort="low", max_pdf_chars=MAX_PDF_CHARS,
                 logger=None):
        self.provider = (provider or "").strip().lower()
        self.base_url = (base_url or "").rstrip('/') or ZEN_BASE_URL
        # La chiave è obbligatoria: una stringa vuota o di soli spazi non è una chiave.
        self.api_key = (api_key or "").strip()
        if not self.api_key:
            raise LLMError("Chiave API mancante: entrambi i provider la richiedono. "
                           "Impostala con 'python credentials.py --imposta'.")
        self.fast_model = fast_model
        self.powerful_model = powerful_model or fast_model
        self.extra_headers = dict(extra_headers or {})
        self.max_retries = max(1, int(max_retries))
        self.timeout = int(timeout)
        self.reasoning_effort = reasoning_effort
        self.max_pdf_chars = max_pdf_chars
        self.logger = logger or _logger_modulo

        self._session = None
        self._session_lock = asyncio.Lock()

    # -- proprietà di comodo --

    def model_id(self, model='fast'):
        """Traduce il ruolo 'fast'/'powerful' nell'id reale del modello.
        Se `model` non è un ruolo noto viene interpretato come id esplicito."""
        if model in (None, 'fast'):
            return self.fast_model
        if model == 'powerful':
            return self.powerful_model
        return model

    def supports_json_mode(self, model='fast'):
        """I modelli ':free' di OpenRouter non dichiarano response_format: inviarlo li fa
        fallire. Il programma non li usa più per default, ma restano configurabili a mano
        con LLM_FAST_MODEL / LLM_POWERFUL_MODEL, quindi il controllo resta."""
        mid = self.model_id(model) or ""
        if self.provider == 'openrouter' and mid.endswith(':free'):
            return False
        return True

    # -- ciclo di vita --

    async def _get_session(self):
        """Crea (una sola volta) la sessione aiohttp interna."""
        if self._session is None or self._session.closed:
            async with self._session_lock:
                if self._session is None or self._session.closed:
                    self._session = aiohttp.ClientSession(
                        timeout=aiohttp.ClientTimeout(total=self.timeout)
                    )
        return self._session

    async def close(self):
        """Chiude la sessione HTTP interna. Da chiamare a fine programma."""
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()

    # -- interno --

    def _headers(self):
        """Header della richiesta. È l'UNICO punto in cui la chiave viene usata:
        questo dizionario non va mai stampato né passato a un logger."""
        headers = {"Content-Type": "application/json",
                   "Authorization": f"Bearer {self.api_key}"}
        headers.update(self.extra_headers)
        return headers

    def _attesa_da_retry_after(self, header_value):
        """Interpreta l'header Retry-After (secondi o data HTTP). None se assente/illeggibile."""
        if not header_value:
            return None
        try:
            return max(0.0, float(header_value.strip()))
        except (TypeError, ValueError):
            pass
        try:
            quando = parsedate_to_datetime(header_value)
            if quando.tzinfo is None:
                quando = quando.replace(tzinfo=timezone.utc)
            return max(0.0, (quando - datetime.now(timezone.utc)).total_seconds())
        except Exception:
            return None

    def _messaggio_errore(self, corpo):
        """Estrae un messaggio leggibile dal corpo di errore dell'API."""
        try:
            dati = json.loads(corpo)
        except (json.JSONDecodeError, ValueError, TypeError):
            return (corpo or "").strip()[:300]
        errore = dati.get("error") if isinstance(dati, dict) else None
        if isinstance(errore, dict):
            return str(errore.get("message") or errore)[:300]
        if isinstance(errore, str):
            return errore[:300]
        return str(dati)[:300]

    def _e_modello_mancante(self, status, messaggio, model_id=None):
        """
        Riconosce gli errori del tipo 'questo modello non esiste più'.
        Attenzione: zen risponde 401 (non 404) quando l'id del modello è sconosciuto,
        quindi in quel caso pretendiamo che il messaggio citi proprio quel modello,
        per non confondere il caso con una chiave API sbagliata.
        """
        if status not in (400, 401, 403, 404):
            return False
        m = (messaggio or "").lower()
        problemi = ("not found", "not exist", "does not exist", "unknown", "invalid model",
                    "not supported", "unsupported", "no endpoints", "no longer",
                    "unavailable", "not available", "deprecated", "non supportato")
        if not any(p in m for p in problemi):
            return False
        if model_id and model_id.lower() in m:
            return True
        if status == 401:
            return False  # 401 generico: è un problema di autenticazione, non di modello
        return "model" in m or "modello" in m

    def _costruisci_payload(self, model_id, system_prompt, user_content, json_mode,
                            temperature, max_tokens, plugins):
        messaggi = []
        if system_prompt:
            messaggi.append({"role": "system", "content": system_prompt})
        messaggi.append({"role": "user", "content": user_content})

        payload = {"model": model_id, "messages": messaggi}

        # response_format solo dove è supportato (vedi supports_json_mode).
        if json_mode and not (self.provider == 'openrouter' and model_id.endswith(':free')):
            payload["response_format"] = {"type": "json_object"}
        elif json_mode:
            self.logger.debug(f"response_format omesso: {model_id} non lo supporta.")

        # Su OpenRouter deepseek ha il reasoning attivo con effort 'high' di default:
        # per un compito di estrazione è solo spreco di token.
        if self.provider == 'openrouter' and self.reasoning_effort and not model_id.endswith(':free'):
            payload["reasoning"] = {"effort": self.reasoning_effort}

        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if plugins:
            payload["plugins"] = plugins
        return payload

    def _estrai_contenuto(self, dati):
        """Legge il testo dalla risposta, ignorando message.reasoning_content."""
        if isinstance(dati, dict) and dati.get("error"):
            # Alcuni provider rispondono 200 con l'errore nel corpo.
            raise LLMError(f"Il provider ha restituito un errore: {self._messaggio_errore(json.dumps(dati))}")

        scelte = (dati or {}).get("choices") or []
        if not scelte:
            raise LLMError("Risposta del modello priva del campo 'choices'.")

        messaggio = scelte[0].get("message") or {}
        contenuto = messaggio.get("content")

        # Alcuni provider restituiscono il contenuto come lista di parti.
        if isinstance(contenuto, list):
            contenuto = "".join(p.get("text", "") for p in contenuto if isinstance(p, dict))

        if not contenuto or not str(contenuto).strip():
            raise EmptyResponseError("Il modello ha restituito un contenuto vuoto "
                                     "(possibile risposta di solo reasoning o troncata).")
        return str(contenuto)

    async def _esegui_richiesta(self, model_id, payload, logger):
        """
        Esegue la POST con retry esponenziale su 429 e 5xx (rispettando Retry-After)
        e sugli errori di rete. Solleva LLMError al fallimento definitivo.
        """
        url = f"{self.base_url}/chat/completions"
        session = await self._get_session()
        ultimo_errore = "errore sconosciuto"
        quota_esaurita = False  # True se abbiamo mollato per una raffica di 429

        for tentativo in range(self.max_retries):
            try:
                async with session.post(url, headers=self._headers(), json=payload) as risposta:
                    corpo = await risposta.text()

                    if risposta.status == 200:
                        try:
                            dati = json.loads(corpo)
                        except (json.JSONDecodeError, ValueError):
                            raise LLMError(f"Risposta non JSON dal provider {self.provider}: {corpo[:300]}")
                        try:
                            return self._estrai_contenuto(dati)
                        except EmptyResponseError as e:
                            # Risposta vuota: è un incidente passeggero, ritentiamo.
                            ultimo_errore = str(e)
                            quota_esaurita = False
                            if tentativo < self.max_retries - 1:
                                attesa = min(BACKOFF_MAX, BACKOFF_BASE * (2 ** tentativo)) + random.uniform(0, 0.5)
                                logger.warning(f"{ultimo_errore} ({self.provider}/{model_id}): "
                                               f"nuovo tentativo fra {attesa:.1f}s "
                                               f"({tentativo + 2}/{self.max_retries}).")
                                await asyncio.sleep(attesa)
                                continue
                            break

                    messaggio = self._messaggio_errore(corpo)

                    # Modello sparito o id sbagliato: eccezione dedicata, così chi chiama
                    # capisce che è un problema di configurazione e non di rete.
                    if self._e_modello_mancante(risposta.status, messaggio, model_id):
                        raise ModelNotAvailableError(
                            f"Il modello '{model_id}' non è disponibile su {self.provider} "
                            f"(HTTP {risposta.status}: {messaggio})."
                        )

                    # 429 e 5xx: vale la pena riprovare.
                    if risposta.status == 429 or risposta.status >= 500:
                        ultimo_errore = f"HTTP {risposta.status}: {messaggio}"
                        quota_esaurita = (risposta.status == 429)
                        attesa = self._attesa_da_retry_after(risposta.headers.get("Retry-After"))
                        if attesa is None:
                            attesa = min(BACKOFF_MAX, BACKOFF_BASE * (2 ** tentativo))
                        attesa += random.uniform(0, 0.5)  # jitter, evita che 50 worker ripartano insieme
                        if tentativo < self.max_retries - 1:
                            logger.warning(
                                f"{ultimo_errore} da {self.provider}/{model_id}: "
                                f"nuovo tentativo fra {attesa:.1f}s "
                                f"({tentativo + 2}/{self.max_retries})."
                            )
                            await asyncio.sleep(attesa)
                            continue
                        break

                    # 401/403: quasi sempre chiave sbagliata, revocata o senza credito:
                    # inutile insistere. Nel messaggio non finisce mai la chiave.
                    if risposta.status in (401, 403):
                        raise LLMError(
                            f"Autenticazione rifiutata da {self.provider} (HTTP {risposta.status}): {messaggio}. "
                            "La chiave API non è valida per questo provider: verificala con "
                            "'python credentials.py --mostra' oppure reimpostala con "
                            "'python credentials.py --imposta'."
                        )

                    # Ogni altro 4xx è un errore nostro: non ha senso ritentare.
                    raise LLMError(f"Richiesta rifiutata da {self.provider} (HTTP {risposta.status}): {messaggio}")

            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                ultimo_errore = f"errore di rete: {e.__class__.__name__}: {e}"
                quota_esaurita = False
                if tentativo < self.max_retries - 1:
                    attesa = min(BACKOFF_MAX, BACKOFF_BASE * (2 ** tentativo)) + random.uniform(0, 0.5)
                    logger.warning(f"{ultimo_errore} verso {self.provider}: "
                                   f"nuovo tentativo fra {attesa:.1f}s "
                                   f"({tentativo + 2}/{self.max_retries}).")
                    await asyncio.sleep(attesa)
                    continue
                break

        # Se abbiamo battuto la testa solo contro dei 429, il credito o il rate limit
        # dell'account sono esauriti: lo diciamo con un'eccezione dedicata, così chi
        # chiama può distinguerlo da un errore di rete.
        if quota_esaurita:
            raise QuotaExhaustedError(
                f"Quota o rate limit esauriti per {self.provider}/{model_id} dopo "
                f"{self.max_retries} tentativi ({ultimo_errore})."
            )

        raise LLMError(f"Chiamata a {self.provider}/{model_id} fallita dopo "
                       f"{self.max_retries} tentativi. Ultimo errore: {ultimo_errore}")

    # -- API pubblica --

    async def chat_completion(self, system_prompt, user_content, model='fast', json_mode=False,
                              temperature=None, max_tokens=None, plugins=None, logger=None):
        """
        Esegue una chat completion e restituisce la STRINGA di contenuto.

        - system_prompt: istruzioni di sistema (può essere None)
        - user_content : stringa oppure lista di "content parts" (per gli allegati)
        - model        : 'fast', 'powerful' oppure un id di modello esplicito
        - json_mode    : chiede al modello un oggetto JSON (response_format);
                         viene omesso automaticamente dove non è supportato
        - plugins      : lista di plugin OpenRouter (es. FILE_PARSER_PLUGIN)

        Solleva LLMError (o le sue sottoclassi ModelNotAvailableError /
        QuotaExhaustedError) se la chiamata fallisce definitivamente. Non esiste più
        nessuna catena di modelli di ripiego: si usa il modello configurato e basta.
        """
        log = logger or self.logger
        model_id = self.model_id(model)
        if not model_id:
            raise LLMError("Nessun modello configurato per il ruolo richiesto.")

        payload = self._costruisci_payload(model_id, system_prompt, user_content,
                                           json_mode, temperature, max_tokens, plugins)
        try:
            return await self._esegui_richiesta(model_id, payload, log)
        except ModelNotAvailableError as e:
            # Errore di configurazione: aggiungiamo dove trovare gli id validi.
            raise ModelNotAvailableError(
                f"{e} Imposta LLM_FAST_MODEL / LLM_POWERFUL_MODEL nel file .env con un id "
                f"valido (l'elenco è su GET {self.base_url}/models)."
            ) from None

    async def chat_json(self, system_prompt, user_content, model='fast', temperature=None,
                        max_tokens=None, plugins=None, logger=None):
        """
        Come chat_completion ma restituisce direttamente l'oggetto JSON (dict o list).
        Solleva LLMError se la risposta non contiene alcun JSON riconoscibile.
        """
        testo = await self.chat_completion(system_prompt, user_content, model=model, json_mode=True,
                                           temperature=temperature, max_tokens=max_tokens,
                                           plugins=plugins, logger=logger)
        dati = parse_json_response(testo)
        if dati is None:
            raise LLMError(f"Nessun JSON valido nella risposta del modello. Risposta ricevuta: {testo[:500]}")
        return dati

    async def chat_with_pdf(self, pdf_path, system_prompt, testo_utente="", model='powerful',
                            json_mode=True, logger=None):
        """
        Invia un PDF al modello e restituisce la STRINGA di risposta.

        Strategia (in ordine):
        1. estrazione locale del testo con pypdf: funziona con TUTTI i provider
           e con tutti i modelli;
        2. se il PDF è scansionato (pypdf non estrae nulla) e il provider è OpenRouter,
           si invia il PDF in base64 con il plugin gratuito file-parser (OCR cloudflare-ai);
        3. altrimenti si solleva LLMError: il documento non è leggibile.
        """
        log = logger or self.logger
        testo_pdf = extract_text_from_pdf(pdf_path, max_chars=self.max_pdf_chars, logger=log)

        if testo_pdf:
            log.info(f"Testo estratto da {pdf_path} con pypdf ({len(testo_pdf)} caratteri).")
            contenuto = f"{testo_utente}\n\n--- CONTENUTO DEL DOCUMENTO ---\n{testo_pdf}".strip()
            return await self.chat_completion(system_prompt, contenuto, model=model,
                                              json_mode=json_mode, logger=log)

        if self.provider == 'openrouter':
            log.warning(f"PDF senza testo estraibile: {pdf_path}. "
                        "Provo l'OCR lato server con il plugin file-parser di OpenRouter.")
            parti = build_pdf_content_parts(pdf_path, testo_utente)
            return await self.chat_completion(system_prompt, parti, model=model,
                                              json_mode=json_mode, plugins=FILE_PARSER_PLUGIN, logger=log)

        raise LLMError(
            f"Il PDF '{pdf_path}' è scansionato (nessun testo estraibile con pypdf) e il provider "
            f"'{self.provider}' non offre OCR. Per questi documenti serve OpenRouter con il plugin file-parser."
        )

    async def list_models(self, logger=None):
        """
        Restituisce la lista degli id dei modelli disponibili sul provider
        (GET /models). Utile per verificare che l'id configurato esista davvero.
        Restituisce [] in caso di errore, senza sollevare eccezioni.
        """
        log = logger or self.logger
        try:
            session = await self._get_session()
            async with session.get(f"{self.base_url}/models", headers=self._headers()) as risposta:
                if risposta.status != 200:
                    log.warning(f"Elenco modelli non disponibile (HTTP {risposta.status}).")
                    return []
                dati = json.loads(await risposta.text())
            return [m.get("id") for m in (dati.get("data") or []) if m.get("id")]
        except Exception as e:
            log.warning(f"Impossibile recuperare l'elenco dei modelli da {self.base_url}: {e}")
            return []
