import config
import scraper
import llm_processor
import logging
import os
import json
import ssl
import asyncio
import aiohttp

def setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        filename='simple_diagnostics.log',
        filemode='w'
    )

def select_province_for_test(province_disponibili):
    """
    Menu di scelta della provincia da diagnosticare.

    `province_disponibili` è la lista di coppie (nome, url) scoperta a runtime dalla
    pagina indice regionale del MIM: nel codice non esiste più nessun elenco fisso di
    siti. Restituisce la coppia (nome, url) scelta, oppure None per uscire.
    """
    if not province_disponibili:
        print("\nNessuna provincia disponibile: impossibile eseguire la diagnostica.")
        return None

    while True:
        print("\n--- SELEZIONA PROVINCIA PER LA DIAGNOSTICA ---")
        for i, (nome, _) in enumerate(province_disponibili, 1):
            print(f"{i:2}: {nome}")
        print("---------------------------------------------")
        try:
            choice = int(input("Inserisci il numero della provincia da testare (0 per uscire): "))
        except ValueError:
            print("Input non valido.")
            continue
        if choice == 0:
            return None
        if 1 <= choice <= len(province_disponibili):
            return province_disponibili[choice - 1]
        print("Scelta non valida.")


async def scopri_province_diagnostica(session):
    """
    Elenco delle province letto dalla pagina indice regionale del MIM.
    Se la scoperta fallisce ripiega su config.PROVINCE_DI_RISERVA, dicendolo.
    """
    province = await scraper.scopri_province(session, logger=logging)
    if province:
        return province
    _riporta("ATTENZIONE: impossibile leggere l'elenco delle province dalla pagina indice "
             f"{config.MIM_INDICE_REGIONALE}. Uso config.PROVINCE_DI_RISERVA, che è una "
             "fotografia del 17/08/2026 e potrebbe essere obsoleta.", 'warning')
    return list(config.PROVINCE_DI_RISERVA)

def _riporta(messaggio, livello='info'):
    """Scrive il messaggio nel log E a schermo: i problemi del sito devono essere
    visibili subito, senza aspettare di aprire 'simple_diagnostics.log'."""
    getattr(logging, livello)(messaggio)
    print(messaggio)

async def verifica_raggiungibilita_sito(session, url):
    """
    Controllo preliminare sulla pagina elenco, PRIMA di coinvolgere l'LLM.
    Distingue i tre casi che vengono confusi più spesso:
      - 200: la pagina esiste, si può proseguire;
      - 404: il percorso non esiste più (il MIM ha ristrutturato il sito);
      - errore TLS: certificato non valido lungo il percorso di rete.
    Restituisce True solo se ha senso continuare la diagnostica.
    """
    _riporta(f"[FASE 0] Controllo di raggiungibilità del sito: {url}")
    if not config.VERIFY_SSL:
        _riporta(" - Nota: verifica dei certificati TLS disattivata (VERIFY_SSL=false).")

    try:
        async with session.get(url, headers=scraper.HEADERS, timeout=20,
                               ssl=config.get_ssl_param()) as response:
            stato = response.status
            motivo = response.reason
            corpo = await response.text()
    except (aiohttp.ClientSSLError, ssl.SSLError) as e:
        _riporta(">>> RISULTATO FASE 0: FALLITO - ERRORE DI CERTIFICATO TLS.", 'error')
        _riporta(f"    Dettaglio: {e}", 'error')
        _riporta("    www.mim.gov.it ha un certificato regolare: se l'errore riguarda il MIM il "
                 "problema è nella rete locale (proxy che ispeziona il traffico) o nei "
                 "certificati di sistema.", 'error')
        if config.VERIFY_SSL:
            _riporta("    Ripiego: imposta VERIFY_SSL=false nel file .env (connessione non "
                     "verificata, rischio accettato consapevolmente).", 'error')
        return False
    except asyncio.TimeoutError:
        _riporta(">>> RISULTATO FASE 0: FALLITO - Timeout: il server non ha risposto entro "
                 "20 secondi.", 'error')
        return False
    except Exception as e:
        _riporta(f">>> RISULTATO FASE 0: FALLITO - Impossibile contattare il sito: {e}", 'error')
        return False

    if stato == 404:
        _riporta(">>> RISULTATO FASE 0: FALLITO - Il server risponde 404 (pagina non trovata).",
                 'error')
        _riporta("    La pagina /web/<provincia>/interpelli-ricerca-supplenti non esiste più a "
                 "questo indirizzo: il MIM ha ristrutturato il sito e va aggiornata la scoperta "
                 "dei link in scraper.py.", 'error')
        _riporta("    Non è un problema dell'LLM, dei prompt o della chiave API.", 'error')
        return False

    if stato != 200:
        _riporta(f">>> RISULTATO FASE 0: FALLITO - Il server ha risposto {stato} "
                 f"({motivo}).", 'error')
        return False

    # Anche con un 200 la pagina può essere il segnaposto di manutenzione dell'USR.
    if "site maintenance" in corpo.lower() or "manutenzione" in corpo.lower():
        _riporta(">>> RISULTATO FASE 0: ATTENZIONE - Il server risponde 200 ma la pagina sembra "
                 "un avviso di manutenzione: i risultati potrebbero essere vuoti.", 'warning')
        return True

    _riporta(f">>> RISULTATO FASE 0: SUCCESSO - Il sito risponde 200 ({len(corpo)} caratteri "
             "di HTML).")
    return True

async def run_simple_diagnostics():
    setup_logging()
    logging.info("Avvio Diagnostica Semplice (Logica Universale)")
    print("Avvio diagnostica... L'output verrà salvato nel file 'simple_diagnostics.log'")

    # L'elenco delle province si scopre a runtime dalla pagina indice del MIM:
    # serve una sessione HTTP prima ancora di configurare l'LLM.
    async with aiohttp.ClientSession() as sessione_scoperta:
        province_disponibili = await scopri_province_diagnostica(sessione_scoperta)

    scelta = select_province_for_test(province_disponibili)
    if not scelta:
        print("Nessuna provincia selezionata. Uscita.")
        return
    provincia_test, base_url = scelta

    client = config.setup_llm(logging)
    if not client:
        logging.error("Impossibile configurare il client LLM. Test interrotto.")
        print("Impossibile configurare il client LLM: controlla il file .env "
              "(vedi .env.example). Test interrotto.")
        return

    logging.info("="*40)
    logging.info(f"\n--- TEST: Provincia di {provincia_test.upper()} ---")
    logging.info(f"Provider LLM: {config.LLM_PROVIDER} | modello veloce: {config.FAST_MODEL_NAME} "
                 f"| modello potente: {config.POWERFUL_MODEL_NAME}")

    try:
        async with aiohttp.ClientSession() as session:
            try:
                # FASE 0: se il sito non risponde è inutile scomodare l'LLM.
                if not await verifica_raggiungibilita_sito(session, base_url):
                    return

                logging.info("\n[FASE 1] Trovare i link agli articoli...")
                html_content_list = await scraper.get_page_html(session, base_url, logging)
                if not html_content_list:
                    logging.error(">>> RISULTATO FASE 1: FALLITO - Impossibile recuperare l'HTML della pagina elenco.")
                    return

                article_links = await llm_processor.extract_page_links(client, html_content_list, base_url, logging)
                if not article_links:
                    logging.warning(">>> RISULTATO FASE 1: FALLITO - L'LLM non ha trovato link ad articoli.")
                    return

                first_article_url = article_links[0]
                logging.info(f"Articolo di test selezionato: {first_article_url}")

                logging.info("\n[FASE 2] Analisi universale della pagina articolo...")
                html_content_article = await scraper.get_page_html(session, first_article_url, logging)
                if not html_content_article:
                    logging.error(f">>> RISULTATO FASE 2: FALLITO - Impossibile recuperare l'HTML dell'articolo: {first_article_url}")
                    return

                analysis_result = await llm_processor.analyze_article_page_and_get_data_or_links(client, html_content_article, first_article_url, logging)
                if not analysis_result:
                    logging.error(">>> RISULTATO FASE 2: FALLITO - L'analisi della pagina non ha restituito un risultato valido.")
                    return

                logging.info(f">>> RISULTATO FASE 2: SUCCESSO - L'analisi ha prodotto un risultato.")

                logging.info("\n[FASE 3] Azione basata sull'analisi...")
                file_links = analysis_result.get("file_links", [])
                gdrive_links = analysis_result.get("gdrive_links", [])
                portal_links = analysis_result.get("portal_links", [])
                extracted_data_from_html = analysis_result.get("extracted_data")

                if file_links:
                    doc_url = file_links[0]
                    logging.info(f"Azione: Scaricare il primo file diretto trovato: {doc_url}")
                    file_path = await scraper.download_direct_file(session, doc_url)
                    if file_path:
                        extracted_data = await llm_processor.process_pdf(client, file_path, logging)
                        os.remove(file_path)
                        if extracted_data:
                            logging.info(f">>> RISULTATO FASE 3: SUCCESSO - Dati estratti dal file: {json.dumps(extracted_data, indent=2, ensure_ascii=False)}")

                elif gdrive_links:
                    doc_url = gdrive_links[0]
                    logging.info(f"Azione: Scaricare il primo file Google Drive trovato: {doc_url}")
                    file_path = await scraper.download_google_drive_file(session, doc_url)
                    if file_path:
                        extracted_data = await llm_processor.process_pdf(client, file_path, logging)
                        os.remove(file_path)
                        if extracted_data:
                            logging.info(f">>> RISULTATO FASE 3: SUCCESSO - Dati estratti da Google Drive: {json.dumps(extracted_data, indent=2, ensure_ascii=False)}")

                elif portal_links:
                    portal_url = portal_links[0]
                    logging.info(f"Azione: Analizzare HTML del portale: {portal_url}")
                    portal_html = await scraper.get_page_html(session, portal_url, logging)
                    if portal_html:
                        extracted_data = await llm_processor.extract_data_from_html(client, portal_html, logging)
                        if extracted_data:
                            logging.info(f">>> RISULTATO FASE 3: SUCCESSO - Dati estratti dal portale: {json.dumps(extracted_data, indent=2, ensure_ascii=False)}")

                elif extracted_data_from_html:
                    logging.info(f">>> RISULTATO FASE 3: SUCCESSO - Dati estratti dall'HTML: {json.dumps(extracted_data_from_html, indent=2, ensure_ascii=False)}")

                else:
                    logging.warning(">>> RISULTATO FASE 3: FALLITO - L'LLM non ha trovato né link a documenti né dati estraibili.")

            except Exception as e:
                logging.error(f">>> ERRORE IMPREVISTO: {e}", exc_info=True)
                print(f"Errore imprevisto durante la diagnostica: {e}")
    finally:
        # Il client LLM va sempre chiuso, altrimenti aiohttp segnala "Unclosed client session".
        await client.close()

    logging.info("\n" + "="*40)
    print("Diagnostica completata. Controllare il file 'simple_diagnostics.log'.")

if __name__ == '__main__':
    try:
        asyncio.run(run_simple_diagnostics())
    except KeyboardInterrupt:
        print("\nDiagnostica interrotta dall'utente.")
