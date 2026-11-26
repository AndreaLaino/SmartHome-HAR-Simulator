# Confronto interattivo fra due case e immagini degli alberi

Apri **Training → Compare houses…**. È una finestra autonoma, separata da
**Learned activity recognition…**: puoi aprirla anche quando la finestra di training
è chiusa. Se richiami il comando mentre il confronto è già aperto, ritrovi la stessa
prova; **Refresh** aggiorna l'elenco di modelli e case disponibili.

Serve un modello già addestrato, per esempio `modelloA`, creato in
**Training → Learned activity recognition… → Train & evaluate**. Il confronto usa
quel modello senza riaddestrarlo. Anche la casa aperta nella mappa e le sue
registrazioni restano intatte. La selezione di A e B carica le scene: le predizioni
e le metriche arrivano aggiungendo campioni con **Sample / advance both houses**.

## Scegliere case e modello

1. In **House A**, scegli la casa sorgente. Puoi usare un CSV dall'elenco,
   **Choose CSV…**, oppure **Recorded scene**, che usa l'ultima scena di una
   registrazione salvata. Quest'ultima conserva categorie e contesto PIR del frame;
   non ricostruisce orientamenti sconosciuti di registrazioni precedenti.
2. Scegli una casa diversa in **House B** e il confronto salvato in **Saved model**,
   per esempio `modelloA`. Un modello RF precedente può essere provato da solo.
3. Premi **Load comparison**. Il riepilogo indica se A ha l'identità della casa
   sorgente del modello. Un CSV privo di identità HAR riceve un identificativo
   locale ricavato dal contenuto, senza riscrivere il file; non viene considerato
   automaticamente la sorgente. Due copie con la stessa identità HAR vanno distinte
   prima con **New house identity for a copied scenario**.

Il CSV viene letto senza aprirlo nella mappa e senza avviare sensori fisici.
Le stanze e gli eventuali tipi impostati manualmente vengono ricostruiti come
nel caricamento ordinario. I contatori integrati delle luci smart sono inclusi.
Le unità delle categorie condivise devono essere compatibili con il modello:
non viene eseguita una conversione implicita fra W e kW.

Il modello usa sempre il proprio schema congelato. Le categorie aggiuntive non
diventano nuovi ingressi e i nomi di sensori, case e label attese non entrano nelle
feature. Le categorie degli oggetti descrivono capacità, non associazioni ad attività.

## Modificare letture e controllare le label

Le due tabelle mostrano sensori, categorie, unità, lettura, oggetto collegato e **On**.
Per i contatori elettrici le righe sono grigie e i watt sono in sola lettura:
fai clic sulla spunta **On** per accendere o spegnere l'apparecchio collegato.
Puoi anche selezionare quella riga e premere **Spazio**. Più contatori collegati
allo stesso apparecchio condividono l'accensione e la stessa potenza simulata.

Con **Observed = Yes**, spento significa **0 W**, mentre acceso segue il profilo
di consumo del tipo di apparecchio. I watt si aggiornano a ogni **Sample / advance
both houses**, in secondi simulati; il primo campione dopo l'accensione inizia il
profilo e una nuova accensione lo riavvia. Per simulare un guasto o un dato
mancante, fai clic su **Observed** nella riga del contatore: diventa **No** e la
lettura appare come `—`, anche se l'apparecchio è acceso. Un contatore senza un
apparecchio elettrico collegato rimane senza misura: il pannello non ne inventa
la potenza.

Sono usati i profili predefiniti di `consumption_profiles.py`, con la stessa
scala di rumore della simulazione ordinaria: deviazione standard del 2%, con
minimo 3 W, riproducibile tramite seed 42. Un profilo esplicitamente a zero e
un apparecchio spento restano a zero. Alcuni profili, come TV e microonde, hanno
una base costante: in quel caso varia soltanto il piccolo rumore simulato.
Il frigo ripete il profilo; gli altri profili mantengono l'ultimo livello al
termine, finché spegni l'apparecchio. Le luci e i tipi senza un profilo specifico
usano un carico nominale costante. Le categorie di potenza devono usare watt.
Si tratta di generazione sintetica delle osservazioni, non di una correzione
o di un nuovo addestramento del modello HAR.

Per gli altri sensori, fai doppio clic sulla cella **Value**, scrivi il numero e conferma con **Invio**
o cliccando altrove. **Esc** annulla la modifica e mantiene il valore precedente.
La validazione avviene nella cella: un testo non numerico, `nan` o `inf` viene
rifiutato; correggilo oppure premi Esc. Uno stesso sensore
con categorie multiple mantiene le categorie; se espone sia potenza sia un'altra
misura, queste hanno righe distinte. Un sensore non classificato resta visibile,
ma non fornisce un canale di categoria al modello.

- **Value** uguale a `0`, con **Observed = Yes**: è una lettura zero valida, per esempio
  PIR inattivo o contatore a 0 W.
- **Value** lasciato vuoto per un sensore modificabile, oppure **Observed = No** sul contatore:
  manca la lettura. Non viene sostituita con uno stato
  precedente memorizzato nel sensore. Il sensore rimane presente nella casa.
- Per simulare una presenza cambia il valore del PIR, per esempio da 0 a 1.
  **Observed** viene aggiornato automaticamente in base alla presenza del numero.
- Nelle celle con unità **binary**, **boolean** o **bool**, `0` resta `0` e ogni
  altro numero finito diventa `1`, inclusi numeri negativi e frazionari. La cella
  vuota resta una lettura mancante. Questa conversione avviene alla conferma della
  modifica e non si applica alle misure in watt o alle altre unità numeriche.
- Una potenza è una misura in watt, non la potenza nominale dell'apparecchio.
  Le letture dei contatori collegati alimentano i canali delle categorie dei
  dispositivi, come nel riconoscimento normale. I sensori Weight collegati a
  oggetti passivi ne aggiornano l'occupazione osservata.

Premi **Sample / advance both houses**. Il primo campione è a `t=0`; i successivi
avanzano di **Step**, in secondi simulati. Il valore applicato entra nel campione
successivo: non riscrive il passato. Le letture precedenti contribuiscono ancora
alla finestra temporale del modello. A e B hanno storie separate; entrambi gli
algoritmi ricevono gli stessi ingressi per la stessa casa.

In **Predicted labels** ogni attività ha una riga per casa e algoritmo:
**Detected**, **Not detected**, **Uncertain**, oppure **Unsupported** per label
attese mai apprese. `P(activity)` e `Certainty` sono punteggi non calibrati del
modello, non accuratezze misurate. Un'attività incerta non sopprime le altre
decisioni sicure. **Model** mostra parametri e soglie; **Inputs** contiene tutti i
valori effettivi delle feature temporali, affiancati per A e B.

Per verificare le decisioni, inserisci in **True labels** le attività realmente
previste per quel campione, separate da virgole; sono ammesse attività simultanee.
Per un negativo esplicito scegli **No activity** lasciando vuoto il campo. Campo
vuoto senza questa spunta significa verità sconosciuta: quel campione contribuisce
alla storia sensoriale, ma non viene valutato. Le label valgono soltanto per i
campioni che aggiungerai, senza correggere quelli precedenti.

**Overall metrics** mostra separatamente per casa e algoritmo numero di campioni
etichettati, accuratezza dell'insieme completo, Micro-F1, Macro-F1 e coverage;
**Activity metrics** mostra precision, recall, F1, coverage, supporto e TP/FP/FN. Le
astensioni conservano le stesse convenzioni del valutatore ordinario. Senza
campioni etichettati le metriche sono indicate con `—`, non come risultati zero.

**Reset probe** cancella entrambe le storie e le metriche mantenendo le spunte
On/Observed e le letture degli altri sensori; i profili elettrici ripartono
dall'inizio. Cambiando casa o modello devi premere nuovamente **Load
comparison**; non puoi proseguire mescolando storie di modelli o case differenti.
Se cambi modello mantenendo le stesse case selezionate, ritrovi le spunte degli
apparecchi e dei contatori, le letture degli altri sensori e le label attese. I
watt vengono ricalcolati dai profili, partendo dal tempo zero. Le letture sono mantenute
solo sui canali ancora compatibili per sensore, misura e unità; cambiando una
casa, quella casa riparte dai valori della nuova scena. Non serve premere Invio
prima di caricare il modello: anche la cella in modifica viene confermata.
Tempo, storia sensoriale, predizioni e metriche ripartono per il nuovo modello;
prima di caricarlo puoi salvare la prova precedente. I valori restano nella
finestra aperta, senza scriverli nei CSV delle case o nelle preferenze.

## Dati sintetici, dati reali e significato dei risultati

Questa finestra costruisce una **prova sintetica interattiva**. Vale anche se una
scena di partenza proviene da sensori fisici: le letture qui impostate sono una
nuova sequenza sintetica. Il contesto geometrico è quello della scena scelta;
il pannello non verifica che le combinazioni di letture modificate siano
fisicamente possibili e non ricalcola automaticamente un avatar.

Le metriche descrivono le predizioni su questa sequenza etichettata. Se modifichi
le letture dopo aver visto il risultato, non stai conducendo un test indipendente
di generalizzazione. Un esperimento cross-home richiede registrazioni indipendenti
di B, lasciate fuori da training, scelta degli ingressi e regolazione di soglie e
parametri. La valutazione ordinaria rimane nella scheda **Train & evaluate**.

Una registrazione etichettata manualmente nel simulatore resta simulata. Un'origine
assente o `human-labelled` indica che l'acquisizione fisica **non è verificata**;
non basta a dichiarare dati reali. I risultati di questa finestra non certificano
prestazioni su persone reali e non vengono mescolati con i report di test.

**Save probe…** salva un JSON nella destinazione scelta, inizialmente
`har_data/reports/probe_<id>.json`. Contiene provenienza del template, categorie,
frame con tempo e label, ID e impronta del modello, schema degli ingressi, seed,
finestra, feature dell'ultimo campione, predizioni etichettate e metriche per casa.
La sezione `power_simulation` conserva definizioni dei profili, seed del rumore,
spunte On/Observed e tempi di accensione per ciascun campione. Le spunte sono
comandi dell'esperimento: il classificatore continua a ricevere soltanto le
misure e il contesto previsti dal proprio schema congelato.
Il tipo è `two-house-synthetic-probe`, separato dalle sessioni utilizzabili per il
training. Per riprodurre la sequenza conserva il report e il JSON del modello
corrispondente: ogni frame può essere rielaborato con `FeatureEncoder` e
`predict_vector` senza generare nuovi dati o riaddestrare.

## Esportare tutti gli alberi durante il training

In **Train & evaluate → Train & compare RF + Gradient Boosting**, il dialogo
del nome offre **Export all tree images (128 per activity and algorithm)**,
inizialmente deselezionato. Lo stesso dialogo viene usato dal generatore di
routine quando avvia automaticamente il training: puoi selezionare lì la spunta.

L'esportazione crea una nuova cartella accanto al JSON del modello:

```text
har_data/models/
├── <id>.json
└── <nome_sicuro>_<id>/
    ├── index.json
    └── trees/
        ├── random_forest/
        │   └── cooking_<hash>/
        │       ├── tree_001.png
        │       ├── … tree_128.png
        │       └── svg/
        │           ├── tree_001.svg
        │           └── … tree_128.svg
        └── gradient_boosting/
            └── cooking_<hash>/
                ├── tree_001.png
                ├── … tree_128.png
                └── svg/
                    ├── tree_001.svg
                    └── … tree_128.svg
```

Ogni attività ha una sottocartella per algoritmo. I nomi vengono resi sicuri e
disambiguati con un hash; `index.json` mantiene il nome originale, tutti i percorsi,
l'ID e l'impronta del modello. Gli algoritmi attuali hanno 128 alberi per attività:
due attività producono 512 PNG e altrettanti SVG; cinque attività producono 1.280
PNG e altrettanti SVG. Il codice esporta tutti gli alberi effettivamente salvati,
senza imporre artificialmente quel numero ai modelli.

Ogni PNG è una panoramica completa. Gli alberi molto ampi possono avere scritte
piccole: apri il corrispondente SVG, che mantiene tutti i nodi e può essere
ingrandito senza perdere dettaglio. Sono mostrati indice del nodo, feature,
soglia, rami True/False e valore. In RF il valore è `P(activity)`; nel Gradient
Boosting è un contributo grezzo, combinato con gli altri alberi, il valore iniziale
e il learning rate del modello. Un albero boosting da solo non è un voto di classe.
Numeri di campioni e impurità non vengono inventati: il JSON del modello non li
conserva. Le immagini derivano dai medesimi alberi usati nell'inferenza, senza
un secondo training.

Il lavoro avviene in background e mostra l'avanzamento. Il modello e il report
vengono salvati prima delle immagini. Se l'esportazione fallisce, restano utilizzabili;
il report nell'interfaccia segnala il problema e non viene pubblicata una cartella
parziale. Chiudere la finestra interrompe l'esportazione al termine dell'albero in
corso. Le esportazioni esistenti non vengono sovrascritte. L'esportazione è locale,
non richiede Graphviz, servizi esterni o nuove dipendenze.
