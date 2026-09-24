"""
I due worker asincroni della scansione.

Regole valide per entrambi:
  - non sollevano mai eccezioni verso il chiamante: in caso di problema loggano e
    restituiscono una lista vuota;
  - scrivono SOLO sul logger, mai a schermo: durante la scansione la console è
    occupata dalla barra di avanzamento (ui.display_progress);
  - se ricevono un contatore (ui.SharedCounter) lo aggiornano all'ingresso e
    all'uscita, in un try/finally, così la barra resta coerente anche sugli errori.
"""

import contextlib

import scraper
import llm_processor
import llm_client
import os


@contextlib.asynccontextmanager
async def _conta_lavoro(contatore):
    """Segna un worker come attivo per tutta la durata del blocco.

    Il contatore è facoltativo: senza barra di avanzamento (per esempio nei test)
    si passa None e non succede nulla.
    """
    if contatore is None:
        yield
        return
    await contatore.increment()
    try:
        yield
    finally:
        await contatore.decrement()


def _rimuovi_file(file_path, logger):
    """Cancella un file temporaneo scaricato, segnalando l'eventuale errore senza bloccare."""
    try:
        os.remove(file_path)
    except OSError as e:
        logger.warning(f"Impossibile rimuovere il file temporaneo {file_path}: {e}")


def _normalizza_risultati(extracted_data, provincia, url_sorgente):
    """L'LLM può restituire un singolo oggetto o una lista: qui uniformiamo tutto a
    una lista di dizionari, aggiungendo provincia e URL di provenienza."""
    if not extracted_data:
        return []
    items = extracted_data if isinstance(extracted_data, list) else [extracted_data]
    risultati = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item['provincia'] = provincia
        item['url_sorgente'] = url_sorgente
        risultati.append(item)
    return risultati


async def _elabora_documento_scaricato(llm, file_path, doc_url, provincia, logger):
    """Analizza un documento già scaricato e restituisce i record trovati.
    Il file viene rimosso SEMPRE (try/finally), anche se l'analisi fallisce."""
    try:
        extracted_data = await llm_processor.process_pdf(llm, file_path, logger)
        return _normalizza_risultati(extracted_data, provincia, doc_url)
    except llm_client.LLMError as e:
        logger.error(f"Errore LLM durante l'elaborazione del documento {doc_url}: {e}")
        return []
    finally:
        _rimuovi_file(file_path, logger)


async def fetch_and_extract_links_worker(semaphore, session, llm, url, provincia, logger,
                                         contatore=None):
    """Worker per la Fase 1: recupera l'HTML di una pagina elenco (un mese di una
    provincia) e restituisce le coppie (link_articolo, provincia)."""
    async with semaphore, _conta_lavoro(contatore):
        try:
            html_content = await scraper.get_page_html(session, url, logger=logger)
            if not html_content:
                logger.warning(f"Nessun HTML recuperato dalla pagina elenco: {url}")
                return []
            try:
                article_links = await llm_processor.extract_page_links(llm, html_content, url, logger)
            except llm_client.LLMError as e:
                logger.error(f"Errore LLM durante l'estrazione dei link da {url}: {e}")
                return []
            # Associa immediatamente la provincia corretta a ogni link trovato
            return [(link, provincia) for link in article_links]
        except Exception as e:
            logger.error(f"Errore imprevisto nel worker di raccolta link per {url}: {e}")
            return []


async def process_single_article_worker(semaphore, session, llm, article_url, provincia, logger,
                                        contatore=None):
    """Worker per la Fase 2: analizza un singolo articolo."""
    async with semaphore, _conta_lavoro(contatore):
        try:
            logger.info(f"Task per {article_url} avviato.")
            all_extracted_data = []

            html_content_article = await scraper.get_page_html(session, article_url, logger=logger)
            if not html_content_article:
                logger.warning(f"Impossibile recuperare l'HTML dell'articolo: {article_url}")
                return all_extracted_data

            try:
                analysis_result = await llm_processor.analyze_article_page_and_get_data_or_links(llm, html_content_article, article_url, logger)
            except llm_client.LLMError as e:
                logger.error(f"Errore LLM durante l'analisi della pagina {article_url}: {e}")
                return all_extracted_data

            if not analysis_result:
                logger.error(f"Analisi della pagina fallita per {article_url}")
                return all_extracted_data

            file_links = analysis_result.get("file_links", [])
            gdrive_links = analysis_result.get("gdrive_links", [])
            portal_links = analysis_result.get("portal_links", [])
            extracted_data_from_html = analysis_result.get("extracted_data")

            if file_links:
                for doc_url in file_links:
                    file_path = await scraper.download_direct_file(session, doc_url, logger=logger)
                    if file_path:
                        all_extracted_data.extend(
                            await _elabora_documento_scaricato(llm, file_path, doc_url, provincia, logger))

            if gdrive_links:
                for doc_url in gdrive_links:
                    file_path = await scraper.download_google_drive_file(session, doc_url, logger=logger)
                    if file_path:
                        all_extracted_data.extend(
                            await _elabora_documento_scaricato(llm, file_path, doc_url, provincia, logger))

            if portal_links:
                for portal_url in portal_links:
                    portal_html = await scraper.get_page_html(session, portal_url, logger=logger)
                    if not portal_html:
                        logger.warning(f"Impossibile recuperare l'HTML del portale: {portal_url}")
                        continue
                    try:
                        extracted_data = await llm_processor.extract_data_from_html(llm, portal_html, logger)
                    except llm_client.LLMError as e:
                        logger.error(f"Errore LLM durante l'estrazione dati dal portale {portal_url}: {e}")
                        continue
                    all_extracted_data.extend(
                        _normalizza_risultati(extracted_data, provincia, portal_url))

            if extracted_data_from_html:
                all_extracted_data.extend(
                    _normalizza_risultati(extracted_data_from_html, provincia, article_url))

            return all_extracted_data
        except Exception as e:
            logger.error(f"Errore imprevisto nel worker di analisi articolo per {article_url}: {e}")
            return []
