import config
import database
import scraper
import ui
import worker
import logging
import asyncio
import aiohttp
import ssl
from itertools import chain

# L'avviso sulla verifica TLS disattivata va stampato una sola volta per esecuzione.
_avviso_ssl_stampato = False

def setup_main_logging():
    """Configura il logger per il processo principale."""
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        filename='ainterpelli.log',
        filemode='w'
    )

def avvisa_ssl_disattivato():
    """Stampa una sola volta l'avviso di sicurezza se VERIFY_SSL è disattivato."""
    global _avviso_ssl_stampato

    if config.VERIFY_SSL or _avviso_ssl_stampato:
        return
    print("\n*** AVVISO DI SICUREZZA ***")
    print("VERIFY_SSL=false: la verifica dei certificati TLS è DISATTIVATA.")
    print("Le connessioni ai siti scolastici non sono più protette da attacchi")
    print("man-in-the-middle e i dati scaricati non sono autenticati.")
    print("Rimetti VERIFY_SSL=true nel file .env appena possibile.\n")
    _avviso_ssl_stampato = True

def crea_connector():
    """Crea il TCPConnector per le sessioni HTTP rispettando l'opzione VERIFY_SSL.

    www.mim.gov.it ha un certificato valido, quindi il default (verifica attiva) va
    benissimo. VERIFY_SSL=false serve solo per i portali delle singole scuole con
    certificati mal configurati, e chi lo imposta accetta consapevolmente il rischio.
    Ogni sessione vuole il proprio connector, perché lo chiude quando esce dal `with`.
    """
    if config.VERIFY_SSL:
        return aiohttp.TCPConnector(ssl=ssl.create_default_context())

    avvisa_ssl_disattivato()
    contesto = ssl.create_default_context()
    contesto.check_hostname = False
    contesto.verify_mode = ssl.CERT_NONE
    return aiohttp.TCPConnector(ssl=contesto)

def stampa_concorrenza():
    """Mostra la concorrenza effettiva delle due fasi."""
    print(f"\nConcorrenza in uso: {config.LINK_COLLECTION_CONCURRENCY} pagine in parallelo (Fase 1), "
          f"{config.ARTICLE_ANALYSIS_CONCURRENCY} articoli in parallelo (Fase 2).")
    print("  Si regolano con LINK_COLLECTION_CONCURRENCY e ARTICLE_ANALYSIS_CONCURRENCY nel file .env.")

async def scopri_province_disponibili(logger):
    """
    Ricava l'elenco delle province dalla pagina indice regionale del MIM.

    Non c'è nessun elenco di URL scritto a mano nel codice: questi siti cambiano
    spesso, quindi le province si leggono ogni volta dalla pagina indice. Solo se
    la scoperta fallisce si ripiega sull'elenco di riserva, avvisando l'utente che
    potrebbe essere obsoleto.
    """
    print(f"\nLettura dell'elenco delle province da:\n  {config.MIM_INDICE_REGIONALE}")
    async with aiohttp.ClientSession(connector=crea_connector()) as session:
        province = await scraper.scopri_province(session, logger=logger)

    if province:
        print(f"Province trovate: {len(province)}.")
        return province

    print("\n*** ATTENZIONE ***")
    print("Non è stato possibile leggere l'elenco delle province dalla pagina indice del MIM.")
    print("Uso l'ELENCO DI RISERVA scritto in config.PROVINCE_DI_RISERVA: è una fotografia")
    print("del 17/08/2026 e POTREBBE ESSERE OBSOLETO (province mancanti o indirizzi cambiati).")
    print("Controlla il file ainterpelli.log per capire cosa è andato storto.\n")
    logger.warning("Scoperta dinamica delle province fallita: uso PROVINCE_DI_RISERVA.")
    return list(config.PROVINCE_DI_RISERVA)

async def raccogli_pagine_mese(province_selezionate, num_mesi, logger):
    """
    Per ogni provincia scelta ricava i mesi disponibili e tiene i `num_mesi` più recenti.

    Sul MIM non esiste la paginazione /page/N/: l'archivio si sfoglia filtrando per
    mese (parametro Liferay p_r_p_categoryIds). Restituisce la lista di coppie
    (url_della_pagina_mese, nome_provincia) da dare alla Fase 1.
    """
    print(f"\n--- FASE 0: Ricerca dei {num_mesi} mesi più recenti per "
          f"{len(province_selezionate)} province ---")

    semaforo = asyncio.Semaphore(config.LINK_COLLECTION_CONCURRENCY)

    async def mesi_di(session, nome, url):
        async with semaforo:
            return nome, url, await scraper.scopri_mesi(session, url, logger=logger)

    async with aiohttp.ClientSession(connector=crea_connector()) as session:
        esiti = await asyncio.gather(
            *[mesi_di(session, nome, url) for nome, url in province_selezionate])

    pagine = []
    for nome, url_provincia, mesi in esiti:
        if not mesi:
            # Nessuna navigazione per data: scansioniamo almeno la pagina non filtrata.
            print(f"  {nome}: nessun mese trovato, uso la pagina principale.")
            pagine.append((url_provincia, nome))
            continue
        scelti = mesi[:num_mesi]
        etichette = ", ".join(f"{nome_mese} {anno}" for anno, nome_mese, _, _ in scelti)
        print(f"  {nome}: {len(mesi)} mesi disponibili, scansiono {len(scelti)} ({etichette}).")
        for _, _, _, url_mese in scelti:
            pagine.append((url_mese, nome))

    return pagine

async def esegui_con_barra(coroutines, contatore, limite, nome_fase):
    """
    Esegue le coroutine dei worker mostrando la barra di avanzamento.

    La barra è un task a parte che legge il contatore condiviso e si spegne da sola
    quando il gather è concluso; i worker aggiornano il contatore entrando e uscendo.
    """
    futuro = asyncio.gather(*coroutines)
    barra = asyncio.create_task(ui.display_progress(contatore, limite, nome_fase, futuro))
    try:
        return await futuro
    finally:
        await barra

async def run_scraping_mode():
    """Orchestra l'intero processo di scraping asincrono."""
    logger = logging.getLogger()

    # La chiave API è obbligatoria, quindi la risolviamo PRIMA di ogni altra cosa:
    # se manca, l'utente deve saperlo subito e non dopo aver atteso la scoperta di rete
    # e aver risposto al menu delle province e alla domanda sui mesi.
    llm = config.setup_llm(logger)
    if not llm: return

    # Il client LLM tiene aperta una sessione HTTP: va chiuso in ogni caso, altrimenti
    # aiohttp segnala "Unclosed client session" all'uscita.
    try:
        # La scoperta delle province viene PRIMA del menu: l'elenco mostrato all'utente
        # è quello vero del momento, non una costante nel codice.
        province_disponibili = await scopri_province_disponibili(logger)

        province_selezionate = ui.get_provinces_to_scan(province_disponibili)
        if not province_selezionate: return

        num_mesi = ui.get_num_mesi_da_scansionare()
        print(f"\nAvvio della ricerca per le province selezionate "
              f"({num_mesi} mesi più recenti ciascuna)...")

        await esegui_scansione(llm, province_selezionate, num_mesi, logger)
    finally:
        await llm.close()

async def esegui_scansione(llm, province_selezionate, num_mesi, logger):
    """Esegue le fasi di scansione e salva i risultati nel database."""
    db_conn = database.create_connection()
    if not db_conn: return

    stampa_concorrenza()
    avvisa_ssl_disattivato()

    # --- FASE 0: quali pagine elenco (mesi) scansionare ---
    all_pages_to_scan = await raccogli_pagine_mese(province_selezionate, num_mesi, logger)
    if not all_pages_to_scan:
        print("\nNessuna pagina di elenco da scansionare.")
        db_conn.close()
        return

    # --- FASE 1: Raccolta Parallela di tutti i link degli articoli ---
    link_semaphore = asyncio.Semaphore(config.LINK_COLLECTION_CONCURRENCY)
    contatore_link = ui.SharedCounter(len(all_pages_to_scan))

    print(f"\n--- FASE 1: Raccolta link da {len(all_pages_to_scan)} pagine "
          f"(max {config.LINK_COLLECTION_CONCURRENCY} parallele) ---")

    async with aiohttp.ClientSession(connector=crea_connector()) as session:
        link_collection_tasks = [
            worker.fetch_and_extract_links_worker(link_semaphore, session, llm, url, prov,
                                                  logger, contatore_link)
            for url, prov in all_pages_to_scan]
        results_of_link_collection = await esegui_con_barra(
            link_collection_tasks, contatore_link, config.LINK_COLLECTION_CONCURRENCY,
            "Raccolta link")

    processed_urls = set()
    all_article_tasks = []
    for task_result in results_of_link_collection:
        for url, prov in task_result:
            if url not in processed_urls:
                processed_urls.add(url)
                all_article_tasks.append((url, prov))

    if not all_article_tasks:
        print("\nNessun nuovo articolo da analizzare trovato.")
        # Capita spesso e non è un guasto: sul MIM il mese in corso (e a volte anche
        # il precedente) è ancora vuoto, perché gli interpelli si concentrano
        # nei mesi di attività scolastica.
        print(f"I {num_mesi} mesi più recenti possono essere ancora vuoti: "
              f"riprova indicando un numero di mesi più alto.")
        db_conn.close()
        return

    # --- FASE 2: Esecuzione parallela controllata da semaforo ---
    analysis_semaphore = asyncio.Semaphore(config.ARTICLE_ANALYSIS_CONCURRENCY)
    contatore_articoli = ui.SharedCounter(len(all_article_tasks))

    print(f"\n--- FASE 2: Inizio Analisi di {len(all_article_tasks)} Articoli (max {config.ARTICLE_ANALYSIS_CONCURRENCY} in parallelo) ---")

    async with aiohttp.ClientSession(connector=crea_connector()) as session:
        worker_tasks = [
            worker.process_single_article_worker(analysis_semaphore, session, llm, url, prov,
                                                 logger, contatore_articoli)
            for url, prov in all_article_tasks]
        results_from_workers = await esegui_con_barra(
            worker_tasks, contatore_articoli, config.ARTICLE_ANALYSIS_CONCURRENCY,
            "Analisi articoli")

    all_results = list(chain.from_iterable(results_from_workers))
    print(f"\nRaccolti {len(all_results)} risultati totali.")
    logger.info(f"Raccolti {len(all_results)} risultati totali.")

    for data in all_results:
        database.insert_interpello(db_conn, data)

    db_conn.close()
    print("\nProcesso di scraping e analisi completato!")
    logger.info("\nProcesso di scraping e analisi completato!")

def run_database_mode():
    print("\n--- Modalità di Interrogazione Database ---")
    db_conn = database.create_connection()
    if not db_conn:
        print("Impossibile connettersi al database.")
        return
    
    print("\nRecupero tutti gli interpelli salvati (ordinati per Provincia)...")
    last_displayed_rows = database.get_all_interpelli(db_conn)
    ui.print_results(last_displayed_rows)

    while True:
        print("\n--- Menu Filtri ---")
        print(" 1: Filtra per Classe di Concorso (singola)")
        print(" 2: Filtra per Ore (minimo)")
        print(" 3: Mostra tutti gli interpelli")
        print(" 4: Esporta questa vista in PDF")
        print(" 0: Torna al menu principale")
        
        choice = chiedi("Scegli un'opzione: ")
        if choice is None:
            break

        if choice == '1':
            classi = database.get_unique_classi_di_concorso(db_conn)
            if not classi:
                print("Nessuna classe di concorso trovata nel database per filtrare.")
                continue
            
            print("\n--- Seleziona Classe di Concorso ---")
            for i, cdc in enumerate(classi, 1):
                print(f"{i:2}: {cdc}")
            print("---------------------------------")
            
            try:
                cdc_choice_str = chiedi("Inserisci il numero della classe da filtrare: ")
                if cdc_choice_str is None:
                    break
                cdc_choice = int(cdc_choice_str)
                if 1 <= cdc_choice <= len(classi):
                    selected_cdc = classi[cdc_choice - 1]
                    filters = {'classe_di_concorso': selected_cdc}
                    last_displayed_rows = database.get_interpelli_by_filter(db_conn, filters)
                    print(f"\n--- Risultati Filtrati per CDC: {selected_cdc} ---")
                    ui.print_results(last_displayed_rows)
                else:
                    print("Scelta non valida.")
            except (ValueError, IndexError):
                print("Input non valido.")

        elif choice == '2':
            try:
                ore_str = chiedi("\nInserisci il numero minimo di ore (es. 16): ")
                if ore_str is None:
                    break
                min_ore = int(ore_str)
                if min_ore > 0:
                    filters = {'min_ore': min_ore}
                    last_displayed_rows = database.get_interpelli_by_filter(db_conn, filters)
                    print(f"\n--- Risultati Filtrati per Ore >= {min_ore} ---")
                    ui.print_results(last_displayed_rows)
                else:
                    print("Inserisci un numero positivo.")
            except ValueError:
                print("Input non valido. Inserisci un numero.")

        elif choice == '3':
            print("\nRecupero tutti gli interpelli salvati...")
            last_displayed_rows = database.get_all_interpelli(db_conn)
            ui.print_results(last_displayed_rows)

        elif choice == '4':
            ui.export_to_pdf(last_displayed_rows)

        elif choice == '0':
            break
        else:
            print("Scelta non valida.")
            
    db_conn.close()

def chiedi(prompt):
    """
    input() che non esplode quando stdin non è interattivo (rediretto, chiuso,
    esecuzione automatica). Restituisce None a fine input: i menu lo trattano
    come "esci", invece di morire con un traceback EOFError.
    """
    try:
        return input(prompt)
    except EOFError:
        print("\nInput non disponibile (stdin non interattivo): uscita.")
        return None


def main():
    setup_main_logging()
    database.setup_database()

    while True:
        print("\n--- AInterpelli: Menu Principale ---")
        print(" 1: Interroga il Database Esistente")
        print(" 2: Avvia Scansione e Scraping Nuovi Interpelli")
        print(" 9: Cancella Intero Database")
        print(" 0: Esci")
        choice = chiedi("Scegli un'opzione: ")
        if choice is None:
            break

        if choice == '1':
            run_database_mode()
        elif choice == '2':
            try:
                asyncio.run(run_scraping_mode())
            except KeyboardInterrupt:
                print("\nEsecuzione interrotta dall'utente.")
        elif choice == '9':
            print("\nATTENZIONE: Stai per cancellare l'intero database degli interpelli.")
            confirm = chiedi("Sei assolutamente sicuro? Digita 'SI' in maiuscolo per confermare: ")
            if confirm == "SI":
                print("Cancellazione del database in corso...")
                if database.delete_database_file():
                    print("Database cancellato con successo.")
                    database.setup_database()
                else:
                    print("Errore durante la cancellazione del file.")
            else:
                print("Cancellazione annullata.")
        elif choice == '0':
            print("Uscita.")
            break
        else:
            print("Scelta non valida.")

if __name__ == '__main__':
    main()