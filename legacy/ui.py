import sys
import time
import asyncio
from collections import defaultdict
from rich.console import Console
from rich.table import Table

# reportlab NON si importa qui: serve solo a export_to_pdf (voce 4 del menu database).
# Importandolo a livello di modulo, chi non ha reportlab installato non riuscirebbe
# nemmeno ad aprire il programma. L'import sta dentro la funzione che lo usa.

# Nota: qui non si importa più config. L'elenco delle province non è una costante:
# arriva dal chiamante, che lo scopre a runtime dalla pagina indice del MIM.


class SharedCounter:
    """
    Contatore condiviso dei worker: quanti stanno lavorando adesso e quanti hanno finito.

    Serve alla barra di avanzamento: ogni worker chiama increment() quando entra e
    decrement() quando esce (anche in caso di errore, con un try/finally).
    """
    def __init__(self, totale=0):
        self._attivi = 0
        self._completati = 0
        self._totale = totale
        self._lock = asyncio.Lock()

    async def increment(self):
        async with self._lock:
            self._attivi += 1

    async def decrement(self):
        async with self._lock:
            self._attivi -= 1
            self._completati += 1

    async def stato(self):
        """Terna (attivi, completati, totale), letta con un solo lock."""
        async with self._lock:
            return self._attivi, self._completati, self._totale

def print_results(rows):
    if not rows:
        print("\nNessun risultato trovato per i criteri selezionati.")
        return

    console = Console()
    data_by_province = defaultdict(list)
    for row in rows:
        provincia = row[4]
        data_by_province[provincia].append(row)

    for provincia, province_rows in sorted(data_by_province.items()):
        table = Table(title=f"\n--- PROVINCIA: {provincia.upper()} ---", show_header=True, header_style="bold magenta", show_lines=True)
        table.add_column("ID", style="dim", width=5)
        table.add_column("Scuola", style="cyan", no_wrap=False, width=40)
        table.add_column("Città", style="green")
        table.add_column("Fine Incarico", style="yellow")
        table.add_column("CDC", style="bold red")
        table.add_column("Ore", style="blue")
        table.add_column("Cattedra", style="purple", no_wrap=False)

        for row in province_rows:
            (id_interpello, nome_scuola, _, citta, _, data_fine, cdc, ore, cattedra, _, _) = row
            table.add_row(
                str(id_interpello), str(nome_scuola or 'N/D'), str(citta or 'N/D'),
                str(data_fine or 'N/D'), str(cdc or 'N/D'), str(ore or 'N/D'), str(cattedra or 'N/D')
            )
        console.print(table)

def export_to_pdf(rows):
    if not rows:
        print("Nessun dato da esportare.")
        return

    # Import ritardato: solo chi esporta davvero in PDF ha bisogno di reportlab.
    try:
        from reportlab.platypus import SimpleDocTemplate, Table as PdfTable, TableStyle, Paragraph, Spacer
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.lib.pagesizes import landscape, letter
        from reportlab.lib import colors
    except ImportError:
        print("\nL'esportazione in PDF richiede il pacchetto 'reportlab', che non risulta installato.")
        print("Installalo con:  pip install reportlab")
        return

    timestamp = time.strftime("%Y%m%d-%H%M%S")
    filename = f"report_interpelli_{timestamp}.pdf"
    
    doc = SimpleDocTemplate(filename, pagesize=landscape(letter))
    elements = []
    styles = getSampleStyleSheet()
    
    title = Paragraph("Report Interpelli", styles['h1'])
    elements.append(title)
    
    data_by_province = defaultdict(list)
    for row in rows:
        provincia = row[4]
        data_by_province[provincia].append(row)

    for provincia, province_rows in sorted(data_by_province.items()):
        elements.append(Spacer(1, 24))
        prov_title = Paragraph(f"Provincia: {provincia.upper()}", styles['h2'])
        elements.append(prov_title)
        elements.append(Spacer(1, 12))

        data = [["ID", "Scuola", "Città", "Fine Incarico", "CDC", "Ore", "Cattedra"]]
        
        for row in province_rows:
            (id_interpello, nome_scuola, _, citta, _, data_fine, cdc, ore, cattedra, _, _) = row
            data.append([
                str(id_interpello), str(nome_scuola or 'N/D'), str(citta or 'N/D'),
                str(data_fine or 'N/D'), str(cdc or 'N/D'), str(ore or 'N/D'), str(cattedra or 'N/D')
            ])

        pdf_table = PdfTable(data)
        style = TableStyle([
            ('BACKGROUND', (0,0), (-1,0), colors.grey), ('TEXTCOLOR',(0,0),(-1,0),colors.whitesmoke),
            ('ALIGN', (0,0), (-1,-1), 'CENTER'), ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
            ('BOTTOMPADDING', (0,0), (-1,0), 12), ('BACKGROUND', (0,1), (-1,-1), colors.beige),
            ('GRID', (0,0), (-1,-1), 1, colors.black)
        ])
        pdf_table.setStyle(style)
        elements.append(pdf_table)
    
    doc.build(elements)
    print(f"\nTabella esportata con successo nel file: {filename}")

async def display_progress(contatore, limite_semaforo, nome_fase, futuro_dei_task):
    """
    Barra di avanzamento della fase in corso, da lanciare come task accanto al
    gather dei worker: legge il contatore condiviso e si ferma appena il gather è
    concluso (anche se è finito con un'eccezione, così non resta mai appesa).

    Durante la scansione i worker scrivono solo sul file di log, mai a schermo:
    questa riga è l'unica cosa che occupa la console.
    """
    spinner_chars = ['|', '/', '-', '\\']
    i = 0
    start_time = time.time()

    giallo = "\033[93m"
    grassetto = "\033[1m"
    reset = "\033[0m"
    lunghezza_barra = 30

    while not futuro_dei_task.done():
        attivi, completati, totale = await contatore.stato()

        quota = completati / totale if totale > 0 else 0
        pieni = int(lunghezza_barra * quota)
        barra = f"{giallo}{'=' * pieni}{' ' * (lunghezza_barra - pieni)}{reset}"

        spinner = spinner_chars[i % len(spinner_chars)]
        i += 1
        trascorso = time.time() - start_time

        riga = (
            f"\r{spinner} {nome_fase}... [{barra}] "
            f"{grassetto}{completati}/{totale}{reset} "
            f"| attivi: {attivi}/{_limite_visualizzato(limite_semaforo)} "
            f"| tempo: {trascorso:.0f}s"
        )
        sys.stdout.write(riga)
        sys.stdout.flush()

        await asyncio.sleep(0.2)

    # Ripuliamo la riga della barra e lasciamo a schermo una riga di riepilogo:
    # il ciclo esce appena il gather è concluso, quindi l'ultimo disegno della barra
    # non arriverebbe mai a mostrare il totale raggiunto.
    _, completati, totale = await contatore.stato()
    sys.stdout.write("\r" + " " * 120 + "\r")
    sys.stdout.flush()
    print(f"{nome_fase}: {completati}/{totale} completati in {time.time() - start_time:.0f}s")


def _limite_visualizzato(limite):
    """Il limite del semaforo mostrato nella barra, protetto da valori assurdi."""
    return limite if limite and limite > 0 else 1

def get_provinces_to_scan(province_disponibili):
    """
    Menu di selezione delle province.

    `province_disponibili` è la lista di coppie (nome, url) scoperta a runtime da
    scraper.scopri_province(): l'elenco non è più una costante, quindi la voce
    "seleziona tutte" NON può avere un numero fisso e viene calcolata ogni volta.

    Restituisce la lista delle coppie (nome, url) selezionate, oppure None se non
    è stata scelta nessuna provincia.
    """
    if not province_disponibili:
        print("\nNessuna provincia disponibile: impossibile procedere.")
        return None

    nomi = [nome for nome, _ in province_disponibili]
    url_per_nome = dict(province_disponibili)
    selezionate = []
    # La voce "tutte" sta subito dopo l'ultima provincia: con 12 province è la 13,
    # e non collide più con una provincia reale come faceva il '12' scritto a mano.
    voce_tutte = len(nomi) + 1
    larghezza = len(str(voce_tutte))

    while True:
        print("\n--- SELEZIONE PROVINCE ---")
        for i, nome in enumerate(nomi, 1):
            marcatore = "[x]" if nome in selezionate else "[ ]"
            print(f"{i:{larghezza}}: {marcatore} {nome}")

        print("-" * 26)
        print(f"{voce_tutte:{larghezza}}: Seleziona/deseleziona tutte le province")
        print("-" * 26)

        print("\nProvince selezionate: " + (", ".join(selezionate) if selezionate else "Nessuna"))
        print("--------------------------")
        try:
            scelta = int(input("Inserisci il numero della provincia da aggiungere/rimuovere "
                               "(0 per avviare la ricerca): "))
        except ValueError:
            print("Input non valido.")
            continue
        except EOFError:
            # stdin chiuso o rediretto: senza questo ramo il ciclo rilancerebbe
            # all'infinito o morirebbe con un traceback grezzo.
            print("\nInput non disponibile (stdin non interattivo): selezione annullata.")
            return None

        if scelta == 0:
            if not selezionate:
                return None
            # Restituiamo le coppie nell'ordine dell'elenco, non in quello di selezione.
            return [(nome, url_per_nome[nome]) for nome in nomi if nome in selezionate]

        if scelta == voce_tutte:
            if len(selezionate) == len(nomi):
                selezionate = []
                print("Selezione azzerata.")
            else:
                selezionate = list(nomi)
                print("Tutte le province sono state selezionate.")
            continue

        if 1 <= scelta <= len(nomi):
            nome = nomi[scelta - 1]
            if nome in selezionate:
                selezionate.remove(nome)
            else:
                selezionate.append(nome)
        else:
            print("Scelta non valida.")


def get_num_mesi_da_scansionare():
    """
    Quanti mesi, a partire dal più recente, scansionare per ogni provincia.

    Sul MIM non esiste la paginazione /page/N/: l'archivio si sfoglia per mese, e
    ogni mese è una pagina di elenco. Questo numero sostituisce il vecchio "numero
    massimo di pagine".
    """
    while True:
        try:
            numero = int(input("\nQuanti mesi più recenti vuoi scansionare per ogni provincia? (es. 3): "))
        except ValueError:
            print("Input non valido.")
            continue
        except EOFError:
            # stdin non interattivo: usiamo un valore prudente invece di restare
            # bloccati o morire con un traceback.
            print("\nInput non disponibile (stdin non interattivo): uso 1 mese.")
            return 1
        if numero > 0:
            return numero
        print("Per favore, inserisci un numero maggiore di zero.")