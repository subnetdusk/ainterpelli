"""
Gestione della chiave API di AInterpelli.

Il programma NON funziona senza chiave: serve un account presso uno di questi due
provider (a scelta dell'utente):
  - openrouter -> https://openrouter.ai/keys
  - zen        -> https://opencode.ai/zen

Ordine di risoluzione della chiave (dal più prioritario al meno prioritario):
  1. variabile d'ambiente (OPENROUTER_API_KEY / OPENCODE_ZEN_API_KEY) -> per CI e automazioni
  2. portachiavi di sistema, tramite il pacchetto "keyring" -> CANALE PRINCIPALE
     (su Windows è il Credential Manager, cifratura DPAPI legata all'utente)
  3. file .env -> solo retrocompatibilità: è testo in chiaro su disco, quindi meno sicuro
  4. prompt interattivo con getpass (nessun eco a schermo, nessuna cronologia di shell)

Regole di sicurezza rispettate in tutto il modulo:
  - la chiave non viene MAI stampata, registrata nei log o inserita in un messaggio
    d'errore: dove serve mostrarla si usa mask_key() (es. "sk-or-v1-...ab12");
  - l'import di keyring è opzionale: se manca, il programma continua con gli altri livelli;
  - il salvataggio nel portachiavi avviene solo dopo conferma esplicita;
  - se stdin non è interattivo il prompt NON parte: si solleva CredentialsError con le
    istruzioni sulle variabili d'ambiente da impostare (mai un'attesa infinita).

Uso da riga di comando (utile per impostare o revocare la chiave):
    python credentials.py --imposta [openrouter|zen]
    python credentials.py --mostra
    python credentials.py --cancella [openrouter|zen]
"""

import os
import sys
import getpass
import warnings

# L'import di keyring è OPZIONALE: su alcuni Linux headless manca il Secret Service
# e il pacchetto non è installabile/utilizzabile. Senza keyring restano gli altri livelli.
try:
    import keyring
except ImportError:  # pragma: no cover - dipende dall'ambiente
    keyring = None


# --- COSTANTI ---

# Nome del "servizio" con cui le chiavi vengono registrate nel portachiavi di sistema.
KEYRING_SERVICE = "ainterpelli"

# Percorso predefinito del file .env (accanto a questo modulo).
DOTENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")

# Provider ammessi. L'ordine conta: a parità di livello vince il primo della lista.
PROVIDERS = {
    "openrouter": {
        "nome": "OpenRouter",
        "env": "OPENROUTER_API_KEY",
        "url_chiavi": "https://openrouter.ai/keys",
        "descrizione": ("catalogo di modelli molto ampio, si paga a consumo con credito "
                        "prepagato; le chiavi iniziano per 'sk-or-'"),
        "prefissi": ("sk-or-",),
    },
    "zen": {
        "nome": "opencode zen",
        "env": "OPENCODE_ZEN_API_KEY",
        "url_chiavi": "https://opencode.ai/zen",
        "descrizione": ("pochi modelli selezionati e un unico id per DeepSeek V4 Flash "
                        "(nessuna versione fissabile), si paga a consumo"),
        "prefissi": (),
    },
}

# Etichette delle origini restituite da risolvi_credenziali().
ORIGINE_AMBIENTE = "variabile d'ambiente"
ORIGINE_KEYRING = "portachiavi di sistema"
ORIGINE_DOTENV = "file .env"
ORIGINE_PROMPT = "inserimento interattivo"

_PREFISSI_NOTI = ("sk-or-v1-", "sk-or-", "sk-ant-", "sk-proj-", "sk-")

_RISPOSTE_SI = ("s", "si", "sì", "y", "yes")


class CredentialsError(Exception):
    """Impossibile ottenere una chiave API valida.

    Il messaggio di questa eccezione è pensato per essere mostrato all'utente:
    non contiene MAI la chiave, nemmeno mascherata.
    """
    pass


class _InputNonDisponibile(Exception):
    """Uso interno: la lettura da tastiera ha incontrato la fine del flusso (EOF).

    Serve perché sys.stdin.isatty() non basta: su Windows il dispositivo NUL
    (quello usato quando si reindirizza stdin, es. 'python x.py < NUL' o
    subprocess con stdin=DEVNULL) è un device di carattere e risponde True.
    In quel caso l'unico segnale affidabile è l'EOF alla prima lettura.
    """
    pass


# --- UTILITÀ ---

def mask_key(chiave):
    """
    Rappresentazione sicura di una chiave, da usare ovunque servisse stamparla:
    prefisso riconosciuto (o primi 4 caratteri) + '...' + ultimi 4 caratteri.
    Esempio: "sk-or-v1-...ab12". Le chiavi troppo corte diventano '****'.

    La soglia è 16 e non 12: con 12 caratteri la maschera ne avrebbe mostrati 8 su 12,
    cioè più della metà. Le chiavi vere di OpenRouter e zen sono molto più lunghe, ma
    questa funzione è l'unica barriera fra la chiave e lo schermo, quindi deve essere
    prudente anche sui valori inattesi (troncati, di prova, incollati male).
    """
    if not chiave:
        return "(nessuna chiave)"
    c = str(chiave).strip()
    if len(c) < 16:
        return "****"
    prefisso = ""
    for p in _PREFISSI_NOTI:
        if c.startswith(p):
            prefisso = p
            break
    if not prefisso:
        prefisso = c[:4]
    return f"{prefisso}...{c[-4:]}"


def normalizza_provider(provider):
    """Restituisce il nome canonico del provider, o None se `provider` è vuoto.
    Solleva CredentialsError se il nome non è fra quelli ammessi."""
    if provider is None:
        return None
    p = str(provider).strip().lower()
    if not p:
        return None
    if p not in PROVIDERS:
        ammessi = ", ".join(PROVIDERS)
        raise CredentialsError(f"Provider '{provider}' non valido. Valori ammessi: {ammessi}.")
    return p


def nome_variabile_ambiente(provider):
    """Nome della variabile d'ambiente che contiene la chiave di quel provider."""
    return PROVIDERS[normalizza_provider(provider)]["env"]


def keyring_disponibile():
    """True se il pacchetto keyring è importabile e ha un backend utilizzabile."""
    if keyring is None:
        return False
    try:
        backend = keyring.get_keyring()
    except Exception:
        return False
    # Il backend "fail" di keyring esiste solo per segnalare che non c'è nulla di usabile.
    return backend is not None and "fail" not in backend.__class__.__name__.lower()


def istruzioni_installazione_keyring():
    """Messaggio che spiega come abilitare il portachiavi di sistema."""
    return ("Il portachiavi di sistema non è disponibile: installa il pacchetto con "
            "'pip install keyring' (su Windows usa il Credential Manager, su macOS il "
            "Portachiavi, su Linux il Secret Service di GNOME/KDE).")


def istruzioni_non_interattivo(provider=None):
    """
    Messaggio da mostrare quando non c'è nessuna credenziale e stdin non è interattivo
    (CI, cron, pipe): elenca le variabili d'ambiente da impostare. Nessuna chiave dentro.
    """
    if provider:
        elenco = [normalizza_provider(provider)]
    else:
        elenco = list(PROVIDERS)
    righe = ["Nessuna chiave API trovata e input non interattivo: impossibile chiederla.",
             "Imposta una di queste variabili d'ambiente prima di avviare il programma:"]
    for p in elenco:
        info = PROVIDERS[p]
        righe.append(f"  - {info['env']}   (provider '{p}', {info['nome']}, chiave su {info['url_chiavi']})")
    righe.append("In alternativa, esegui una volta 'python credentials.py --imposta' da un "
                 "terminale interattivo per memorizzare la chiave nel portachiavi di sistema.")
    return "\n".join(righe)


def valida_formato(provider, chiave):
    """
    Validazione BLANDA del formato: restituisce None se tutto sembra a posto,
    altrimenti una stringa di avviso. Non rifiuta mai una chiave: al massimo avvisa,
    perché i provider cambiano i prefissi senza preavviso.
    """
    p = normalizza_provider(provider)
    c = (chiave or "").strip()
    if not c:
        return "La chiave è vuota."
    if len(c) < 16:
        return "La chiave sembra troppo corta: controlla di averla incollata per intero."
    if any(ch.isspace() for ch in c):
        return "La chiave contiene spazi: probabilmente è stata incollata male."
    prefissi = PROVIDERS[p]["prefissi"]
    if prefissi and not any(c.startswith(x) for x in prefissi):
        atteso = " o ".join(prefissi)
        return (f"Le chiavi di {PROVIDERS[p]['nome']} di solito iniziano per '{atteso}': "
                "controlla di non aver scelto il provider sbagliato (la userò comunque).")
    return None


# --- LIVELLO 1: VARIABILI D'AMBIENTE ---

def leggi_da_ambiente(provider):
    """Chiave presa da os.environ, oppure None."""
    p = normalizza_provider(provider)
    valore = (os.environ.get(PROVIDERS[p]["env"]) or "").strip()
    return valore or None


# --- LIVELLO 2: PORTACHIAVI DI SISTEMA ---

def leggi_da_keyring(provider):
    """Chiave presa dal portachiavi di sistema, oppure None (anche se keyring manca)."""
    p = normalizza_provider(provider)
    if keyring is None:
        return None
    try:
        valore = keyring.get_password(KEYRING_SERVICE, PROVIDERS[p]["env"])
    except Exception as e:
        # Portachiavi bloccato, backend assente, sessione senza D-Bus: non è fatale.
        print(f"Attenzione: portachiavi di sistema non leggibile ({e.__class__.__name__}). "
              "Proseguo con gli altri metodi.")
        return None
    valore = (valore or "").strip()
    return valore or None


def salva_nel_keyring(provider, chiave):
    """
    Salva la chiave nel portachiavi di sistema.
    Restituisce True se il salvataggio è riuscito, False altrimenti (senza sollevare).
    """
    p = normalizza_provider(provider)
    if keyring is None:
        print(istruzioni_installazione_keyring())
        return False
    try:
        keyring.set_password(KEYRING_SERVICE, PROVIDERS[p]["env"], chiave)
        return True
    except Exception as e:
        print(f"Impossibile scrivere nel portachiavi di sistema ({e.__class__.__name__}: {e}).")
        return False


def cancella_da_keyring(provider):
    """Rimuove la chiave dal portachiavi. True se c'era ed è stata rimossa."""
    p = normalizza_provider(provider)
    if keyring is None:
        return False
    try:
        if not keyring.get_password(KEYRING_SERVICE, PROVIDERS[p]["env"]):
            return False
        keyring.delete_password(KEYRING_SERVICE, PROVIDERS[p]["env"])
        return True
    except Exception as e:
        print(f"Impossibile cancellare la chiave dal portachiavi ({e.__class__.__name__}: {e}).")
        return False


# --- LIVELLO 3: FILE .env ---

def _leggi_file_env(percorso):
    """
    Legge un file .env restituendo un dizionario nome -> valore.
    Parser volutamente minimale (righe NOME=VALORE, commenti con '#', 'export' iniziale
    facoltativo, apici opzionali). Restituisce {} se il file non esiste o non è leggibile.
    """
    valori = {}
    try:
        with open(percorso, "r", encoding="utf-8") as f:
            righe = f.readlines()
    except (OSError, UnicodeDecodeError):
        return valori

    for riga in righe:
        riga = riga.strip()
        if not riga or riga.startswith("#") or "=" not in riga:
            continue
        if riga.startswith("export "):
            riga = riga[len("export "):]
        nome, _, valore = riga.partition("=")
        nome = nome.strip()
        valore = valore.strip()
        if len(valore) >= 2 and valore[0] == valore[-1] and valore[0] in ("'", '"'):
            valore = valore[1:-1]
        if nome:
            valori[nome] = valore
    return valori


def leggi_da_file_env(provider, percorso=None):
    """Chiave letta direttamente dal file .env (senza passare da os.environ), oppure None."""
    p = normalizza_provider(provider)
    valori = _leggi_file_env(percorso or DOTENV_PATH)
    valore = (valori.get(PROVIDERS[p]["env"]) or "").strip()
    return valore or None


def _restringi_permessi(percorso):
    """Prova a rendere il file leggibile solo dal proprietario. Ignora i sistemi che non
    lo permettono (su Windows os.chmod agisce solo sul bit di sola lettura)."""
    try:
        os.chmod(percorso, 0o600)
    except OSError:
        pass


def _apri_privato(percorso):
    """
    Apre il file .env in scrittura assicurandosi che i permessi siano già ristretti
    PRIMA che la chiave finisca dentro: con la sequenza "scrivo e poi chmod" su un
    sistema multiutente esisterebbe una finestra in cui il file, appena creato con la
    umask predefinita (di solito 0644), contiene già la chiave ed è leggibile da tutti.
    """
    if os.path.exists(percorso):
        _restringi_permessi(percorso)
    fd = os.open(percorso, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    return os.fdopen(fd, "w", encoding="utf-8")


def scrivi_in_file_env(provider, chiave, percorso=None):
    """
    Scrive la chiave nel file .env COME RIPIEGO (il portachiavi è preferibile).
    Le altre variabili già presenti nel file non vengono toccate: si sostituisce solo
    la riga della variabile interessata, oppure se ne aggiunge una in fondo.
    Restituisce True se la scrittura è riuscita.
    """
    p = normalizza_provider(provider)
    percorso = percorso or DOTENV_PATH
    variabile = PROVIDERS[p]["env"]

    try:
        with open(percorso, "r", encoding="utf-8") as f:
            righe = f.read().splitlines()
    except (OSError, UnicodeDecodeError):
        righe = []

    nuova = f"{variabile}={chiave}"
    risultato = []
    sostituita = False
    for riga in righe:
        pulita = riga.strip()
        if pulita.startswith("export "):
            pulita = pulita[len("export "):]
        # Solo le righe attive: i commenti di esempio restano dove sono.
        if not pulita.startswith("#") and pulita.split("=", 1)[0].strip() == variabile:
            if sostituita:
                # Riga duplicata: va TOLTA, non lasciata lì. Chi legge il file (qui e in
                # python-dotenv) tiene l'ultimo valore, quindi una seconda riga rimasta
                # indietro terrebbe in vita la chiave vecchia e il salvataggio non
                # avrebbe alcun effetto, senza che nessuno se ne accorga.
                continue
            risultato.append(nuova)
            sostituita = True
            continue
        risultato.append(riga)
    if not sostituita:
        risultato.append(nuova)
    righe = risultato

    try:
        with _apri_privato(percorso) as f:
            f.write("\n".join(righe) + "\n")
    except OSError as e:
        print(f"Impossibile scrivere il file .env ({e.__class__.__name__}).")
        return False

    _restringi_permessi(percorso)
    return True


def cancella_da_file_env(provider, percorso=None):
    """Rimuove la riga della chiave dal file .env lasciando intatto tutto il resto.
    True se una riga è stata effettivamente rimossa."""
    p = normalizza_provider(provider)
    percorso = percorso or DOTENV_PATH
    variabile = PROVIDERS[p]["env"]

    try:
        with open(percorso, "r", encoding="utf-8") as f:
            righe = f.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return False

    rimaste = []
    rimossa = False
    for riga in righe:
        pulita = riga.strip()
        if pulita.startswith("export "):
            pulita = pulita[len("export "):]
        if not pulita.startswith("#") and pulita.split("=", 1)[0].strip() == variabile:
            rimossa = True
            continue
        rimaste.append(riga)

    if not rimossa:
        return False
    try:
        with _apri_privato(percorso) as f:
            f.write("\n".join(rimaste) + ("\n" if rimaste else ""))
    except OSError:
        return False
    _restringi_permessi(percorso)
    return True


# --- LIVELLO 4: PROMPT INTERATTIVO ---

def _input_sicuro(messaggio):
    """input() che non lascia mai il programma appeso: alla fine del flusso (stdin
    rediretto, CI, cron) solleva _InputNonDisponibile; su Ctrl-C solleva CredentialsError."""
    try:
        return input(messaggio).strip()
    except EOFError:
        raise _InputNonDisponibile()
    except KeyboardInterrupt:
        raise CredentialsError("Inserimento interrotto: nessuna chiave API configurata.")


def _conferma(domanda, default=False):
    """Domanda sì/no. Su input non interattivo o interrotto restituisce il default."""
    suffisso = "[S/n]" if default else "[s/N]"
    try:
        risposta = input(f"{domanda} {suffisso}: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return default
    if not risposta:
        return default
    return risposta in _RISPOSTE_SI


def chiedi_provider():
    """Chiede all'utente quale provider usare. Solleva CredentialsError se rinuncia."""
    print("\nQuale servizio vuoi usare per le chiamate al modello?")
    for p, info in PROVIDERS.items():
        print(f"  {p:<11} - {info['nome']}: {info['descrizione']}")
        print(f"  {'':<11}   chiave da creare su {info['url_chiavi']}")
    predefinito = "openrouter"
    for _ in range(3):
        scelta = _input_sicuro(f"Provider (openrouter/zen) [{predefinito}]: ").lower()
        if not scelta:
            return predefinito
        if scelta in PROVIDERS:
            return scelta
        print("Valore non riconosciuto: scrivi 'openrouter' oppure 'zen'.")
    raise CredentialsError("Provider non indicato: impossibile proseguire senza chiave API.")


def chiedi_chiave(provider):
    """
    Chiede la chiave con getpass (nessun eco a schermo, niente cronologia di shell).
    Restituisce la chiave; solleva CredentialsError se l'utente non ne inserisce una.
    """
    p = normalizza_provider(provider)
    info = PROVIDERS[p]
    print(f"\nServe una chiave API di {info['nome']}. Creala o copiala da {info['url_chiavi']}.")
    print("L'inserimento è nascosto: i caratteri non compaiono a schermo, è normale.")
    for tentativo in range(3):
        try:
            # getpass NON solleva quando non riesce a nascondere l'input: ripiega in
            # silenzio su input() CON ECO ed emette solo un GetPassWarning (succede su
            # Windows quando sys.stdin non è la console vera: IDE, wrapper, pexpect).
            # Lo intercettiamo per poterlo dire all'utente, invece di promettergli un
            # inserimento nascosto che non c'è stato.
            with warnings.catch_warnings(record=True) as avvisi:
                warnings.simplefilter("always", getpass.GetPassWarning)
                chiave = getpass.getpass(f"Chiave {info['env']}: ").strip()
            if any(issubclass(a.category, getpass.GetPassWarning) for a in avvisi):
                print("ATTENZIONE: questo terminale non consente l'inserimento nascosto,")
                print("quindi la chiave è comparsa a schermo mentre la digitavi.")
                print("Pulisci la console (e la cronologia, se l'hai incollata da lì).")
                print(f"Per evitarlo, imposta la variabile d'ambiente {info['env']}.")
        except EOFError:
            raise _InputNonDisponibile()
        except KeyboardInterrupt:
            raise CredentialsError("Inserimento interrotto: nessuna chiave API configurata.")
        except Exception as e:
            # Alcuni terminali non permettono l'input nascosto: NON ripieghiamo su input()
            # in chiaro, sarebbe una regressione di sicurezza.
            raise CredentialsError(
                f"Impossibile leggere la chiave in modo nascosto ({e.__class__.__name__}). "
                f"Imposta la variabile d'ambiente {info['env']} e riprova.")
        if not chiave:
            print("Nessun carattere inserito.")
            continue
        avviso = valida_formato(p, chiave)
        if avviso:
            print(f"Attenzione: {avviso}")
            if not _conferma("Vuoi usare comunque questa chiave?", default=True):
                continue
        return chiave
    raise CredentialsError("Nessuna chiave inserita dopo 3 tentativi: il programma non può proseguire.")


def richiedi_credenziali_interattive(provider=None, percorso_env=None):
    """
    Chiede provider e chiave all'utente e propone di memorizzarla.
    Restituisce (provider, chiave).
    Solleva CredentialsError se stdin non è interattivo: MAI attese infinite.
    """
    if not sys.stdin or not sys.stdin.isatty():
        raise CredentialsError(istruzioni_non_interattivo(provider))

    # isatty() da solo non basta (vedi _InputNonDisponibile): se alla prima lettura
    # arriva un EOF trattiamo la sessione come non interattiva e spieghiamo cosa fare.
    try:
        p = normalizza_provider(provider) or chiedi_provider()
        chiave = chiedi_chiave(p)
    except _InputNonDisponibile:
        raise CredentialsError(istruzioni_non_interattivo(provider))

    # Memorizzazione: solo con conferma esplicita dell'utente.
    if keyring_disponibile():
        print("\nPosso memorizzare la chiave nel portachiavi di sistema "
              "(su Windows il Credential Manager, cifrato con DPAPI per il tuo utente).")
        if _conferma("Vuoi memorizzarla?", default=True):
            if salva_nel_keyring(p, chiave):
                print(f"Chiave {mask_key(chiave)} memorizzata nel portachiavi "
                      f"(servizio '{KEYRING_SERVICE}'). Puoi cancellarla con "
                      "'python credentials.py --cancella'.")
        else:
            print("Chiave non memorizzata: verrà richiesta di nuovo al prossimo avvio.")
    else:
        print("\n" + istruzioni_installazione_keyring())
        print("In alternativa posso scriverla nel file .env, che però la conserva "
              "IN CHIARO su disco: chiunque legga il file legge la chiave.")
        if _conferma("Vuoi scriverla nel file .env?", default=False):
            percorso = percorso_env or DOTENV_PATH
            if scrivi_in_file_env(p, chiave, percorso):
                print(f"Chiave {mask_key(chiave)} scritta in {percorso}. "
                      "Assicurati che il file non finisca in un repository condiviso.")

    return p, chiave


# --- RISOLUZIONE COMPLETA ---

def risolvi_credenziali(provider=None, consenti_prompt=True, percorso_env=None):
    """
    Trova la chiave API da usare e restituisce la terna (provider, chiave, origine).

    Ordine: variabile d'ambiente -> portachiavi di sistema -> file .env -> prompt.
    Il livello ha priorità sul provider: una chiave di zen nell'ambiente batte una
    chiave di openrouter nel portachiavi.

    - provider: 'openrouter' o 'zen' per imporre la scelta; None per lasciar decidere
      a quale credenziale viene trovata per prima.
    - consenti_prompt: se False non si chiede mai nulla e, senza credenziali, si
      solleva CredentialsError.

    Solleva CredentialsError se non si arriva a nessuna chiave. La chiave non compare
    mai nei messaggi d'errore.
    """
    preferito = normalizza_provider(provider)
    ordine = [preferito] if preferito else list(PROVIDERS)
    percorso = percorso_env or DOTENV_PATH

    # Il file .env viene letto direttamente: se load_dotenv() lo ha già riversato in
    # os.environ, senza questo confronto lo scambieremmo per una vera variabile d'ambiente
    # e non potremmo avvisare che la chiave è in chiaro su disco.
    valori_dotenv = _leggi_file_env(percorso)

    # Livello 1: ambiente (ma non i valori che arrivano dal .env).
    for p in ordine:
        chiave = leggi_da_ambiente(p)
        if chiave and chiave != (valori_dotenv.get(PROVIDERS[p]["env"]) or "").strip():
            return p, chiave, ORIGINE_AMBIENTE

    # Livello 2: portachiavi di sistema (canale principale).
    for p in ordine:
        chiave = leggi_da_keyring(p)
        if chiave:
            return p, chiave, ORIGINE_KEYRING

    # Livello 3: file .env (retrocompatibilità, meno sicuro).
    for p in ordine:
        chiave = (valori_dotenv.get(PROVIDERS[p]["env"]) or "").strip() or None
        if chiave:
            print(f"Attenzione: la chiave di {PROVIDERS[p]['nome']} arriva dal file .env, "
                  "dove è scritta in chiaro. Metodo più sicuro: memorizzarla nel portachiavi "
                  "di sistema con 'python credentials.py --imposta'.")
            return p, chiave, ORIGINE_DOTENV

    # Livello 4: prompt interattivo (obbligatorio, ma solo su terminale vero).
    if not consenti_prompt:
        raise CredentialsError(istruzioni_non_interattivo(preferito))

    p, chiave = richiedi_credenziali_interattive(preferito, percorso_env=percorso)
    return p, chiave, ORIGINE_PROMPT


def stato_credenziali(percorso_env=None):
    """
    Riepilogo di dove si trova (o non si trova) una chiave, per ogni provider.
    Restituisce una lista di dizionari con le sole informazioni sicure da mostrare:
    {'provider', 'ambiente', 'portachiavi', 'file_env', 'anteprima'}.
    'anteprima' è la chiave MASCHERATA della prima origine utile, mai quella vera.
    """
    percorso = percorso_env or DOTENV_PATH
    valori_dotenv = _leggi_file_env(percorso)
    stato = []
    for p, info in PROVIDERS.items():
        da_env_file = (valori_dotenv.get(info["env"]) or "").strip() or None
        da_ambiente = leggi_da_ambiente(p)
        if da_ambiente and da_ambiente == da_env_file:
            da_ambiente = None  # in realtà viene dal .env
        da_keyring = leggi_da_keyring(p)
        prima = da_ambiente or da_keyring or da_env_file
        stato.append({
            "provider": p,
            "ambiente": bool(da_ambiente),
            "portachiavi": bool(da_keyring),
            "file_env": bool(da_env_file),
            "anteprima": mask_key(prima) if prima else None,
        })
    return stato


def cancella_credenziali(provider=None, anche_file_env=True, percorso_env=None):
    """
    Revoca la chiave memorizzata localmente: la rimuove dal portachiavi di sistema e,
    se `anche_file_env`, anche dal file .env (le altre variabili restano intatte).
    Restituisce una lista di stringhe che descrivono cosa è stato fatto.
    Nota: una chiave esportata come variabile d'ambiente può essere tolta solo da chi
    l'ha esportata, quindi in quel caso viene solo segnalata.
    """
    preferito = normalizza_provider(provider)
    elenco = [preferito] if preferito else list(PROVIDERS)
    percorso = percorso_env or DOTENV_PATH
    esito = []
    for p in elenco:
        info = PROVIDERS[p]
        if cancella_da_keyring(p):
            esito.append(f"{info['nome']}: chiave rimossa dal portachiavi di sistema.")
        if anche_file_env and cancella_da_file_env(p, percorso):
            esito.append(f"{info['nome']}: riga {info['env']} rimossa dal file .env.")
        if leggi_da_ambiente(p):
            esito.append(f"{info['nome']}: attenzione, {info['env']} è ancora impostata "
                         "nell'ambiente di questa sessione: rimuovila a mano "
                         "(su Windows 'setx NOME \"\"' o dalle Variabili d'ambiente).")
    if not esito:
        esito.append("Nessuna chiave memorizzata da cancellare.")
    return esito


# --- USO DA RIGA DI COMANDO ---

def _main(argomenti):
    comando = argomenti[0] if argomenti else "--mostra"
    provider = argomenti[1] if len(argomenti) > 1 else None

    try:
        if comando in ("--mostra", "-m", "stato"):
            for riga in stato_credenziali():
                print(f"\n{PROVIDERS[riga['provider']]['nome']} ({riga['provider']})")
                print(f"  variabile d'ambiente : {'SI' if riga['ambiente'] else 'no'}")
                print(f"  portachiavi          : {'SI' if riga['portachiavi'] else 'no'}")
                print(f"  file .env            : {'SI' if riga['file_env'] else 'no'}")
                print(f"  chiave in uso        : {riga['anteprima'] or '(nessuna)'}")
            if not keyring_disponibile():
                print("\n" + istruzioni_installazione_keyring())
            return 0

        if comando in ("--imposta", "-i", "imposta"):
            p, chiave = richiedi_credenziali_interattive(provider)
            print(f"\nProvider '{p}' configurato con la chiave {mask_key(chiave)}.")
            return 0

        if comando in ("--cancella", "-c", "cancella"):
            for riga in cancella_credenziali(provider):
                print(riga)
            return 0

        print(__doc__)
        return 1
    except CredentialsError as e:
        print(f"\n{e}")
        return 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
