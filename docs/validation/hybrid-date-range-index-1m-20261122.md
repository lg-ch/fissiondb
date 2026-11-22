# Index couvrant pour les plages de dates : mesure hybride 1M

Le nouvel index `ordered_values_by_range(field,key,doc_id)` permet au BM25 natif de préparer les documents admissibles par une recherche de plage. **Les 2 560 recherches conservent exactement les IDs, scores et recall des deux branches et de la fusion RRF.** Les tableaux ci-dessous comparent le scan primaire à ce parcours indexé, sur le même fichier.

## Changement et compatibilité

`TextIndex.build_ordered_index()` construit explicitement cet index et retourne `True` lors de sa création, puis `False` lorsque sa définition exacte existe déjà. Une collision de nom avec un objet ou une définition différente est refusée. Aucune construction ne se déclenche à l’ouverture ou pendant une requête.

La construction est transactionnelle et monopolise le writer SQLite. Les lecteurs WAL conservent leur snapshot, avec une contention CPU/disque toujours possible. Les insertions, mises à jour et suppressions maintiennent ensuite l’index dans leur transaction normale. La version 2 du schéma SQLite, la génération logique et la projection BMW restent inchangées ; les bornes BLOB int64/float64/timestamp conservent leur sémantique exacte. Les anciennes bases sans cet index restent utilisables.

```python
with TextIndex(path, ordered_fields={"published_at": "timestamp"}) as index:
    index.build_ordered_index()  # opération explicite de maintenance
```

Le plafond des tableaux d’admissibilité reste de 32 Mio par requête active, avec garde des termes rares et repli exact. Il ne remplace pas un plafond global sur SQLite, les requêtes concurrentes et le cache système.

## Protocole

GB10, CPU17, un thread de calcul, plafond total de 999 997 440 octets (demande de 1 Go), sans swap. Même corpus de 1M passages MS MARCO en 1024 dimensions, mêmes métadonnées synthétiques indépendantes, 200 000 cellules héritées de l’index 113M. Même panel historique de 64 requêtes, même GT, aucun réglage recalibré : 24 576 cellules (49 152 pour dates 0,1 % et catégorie + dates), pool de 16 000, 2 000 reranks, fenêtres 100/100, constante RRF de 60, sortie top10. Vecteurs/résidus O_DIRECT ; métadonnées vectorielles buffered/asynchrones ; cache SQLite de 32 Mio réparti sur cinq connexions.

Une seule copie indépendante de `text.db` est indexée. Les deux modes utilisent ce même fichier, les mêmes sources et les mêmes bibliothèques. Le témoin force uniquement les flux ordonnés sur le B-tree primaire via `INDEXED BY sqlite_autoindex_ordered_values_1`. `EXPLAIN` doit confirmer `SCAN` ; le candidat utilise l’API publique inchangée et `SEARCH USING COVERING INDEX`. `NOT INDEXED` a été écarté avant mesure : SQLite 3.45.1 utilisait encore l’index secondaire sur cette table `WITHOUT ROWID`. Le filtrage rare par lots est commun aux deux modes et peut voir le nouvel index.

Le régime retained réutilise le cache borné ; la première requête reste froide et incluse. Le régime evicted vide les caches SQLite et demande `DONTNEED` sur `text.db` avant chaque requête, sans purger les caches matériels SSD ni évincer les colonnes vectorielles à chaque fois. Ouverture, vérification `EXPLAIN`, éviction et warmup sont séparés ; préparation du filtre et ses I/O sont incluses dans la recherche.

Pilote de 192 recherches, puis 40 passes : deux régimes × cinq cas × quatre répétitions ABBA × 64 requêtes, soit 2 560 recherches. Chaque case du tableau regroupe 128 temps et 64 requêtes distinctes. Toutes les premières requêtes, erreurs et pointes sont conservées. Il s’agit de vitesse à qualité inchangée sur un panel historique, pas d’une nouvelle validation indépendante ou d’un résultat à 100M.

## Latence totale mesurée

### Cache réutilisé

| Cas | Scan médiane / p95 (ms) | Index médiane / p95 (ms) | Baisse médiane |
|---|---:|---:|---:|
| Sans filtre | 219,20 / 275,42 | 231,43 / 602,84 | Témoin de variabilité |
| Catégorie ≈1 % | 232,93 / 299,72 | 233,10 / 300,13 | Témoin de variabilité |
| Dates ≈1 % | 273,40 / 364,84 | 225,85 / 302,04 | 17,4 % |
| Dates ≈0,1 % | 339,95 / 435,56 | 288,85 / 375,23 | 15,0 % |
| Catégorie ET dates ≈0,5 % | 430,56 / 939,70 | 372,85 / 465,39 | 13,4 % |

### SQLite évincé avant chaque requête

| Cas | Scan médiane / p95 (ms) | Index médiane / p95 (ms) | Baisse médiane |
|---|---:|---:|---:|
| Sans filtre | 218,28 / 272,78 | 219,22 / 281,86 | Témoin de variabilité |
| Catégorie ≈1 % | 244,10 / 329,34 | 241,60 / 323,85 | Témoin de variabilité |
| Dates ≈1 % | 698,18 / 1128,49 | 236,47 / 324,70 | 66,1 % |
| Dates ≈0,1 % | 746,90 / 842,60 | 295,90 / 394,77 | 60,4 % |
| Catégorie ET dates ≈0,5 % | 966,90 / 1050,09 | 519,42 / 599,52 | 46,3 % |

Les deux cas sans prédicat ordonné sont des témoins : leur variation ne doit pas être attribuée au nouvel index. Le p95 vectoriel du témoin sans filtre retained passe de 217,58 à 526,57 ms ; celui de catégorie + dates retained passe de 767,06 à 325,92 ms. Ces pauses touchent une phase inchangée : toute la différence des p95 globaux ne constitue donc pas un gain isolé de l’index. Les médianes de phases ne s’additionnent pas nécessairement à celle de l’appel complet.

## Préparation, qualité et lectures

| Cas évincé | Préparation médiane scan → index (ms) | BM25 médiane scan → index (ms) | Lectures physiques moyennes scan → index (Mo) | Accord RRF@10 inchangé |
|---|---:|---:|---:|---:|
| Sans filtre | 0,00 → 0,00 | 35,35 → 36,59 | 112,18 → 112,18 | 97,6562 % |
| Catégorie ≈1 % | 4,23 → 4,07 | 53,37 → 52,53 | 151,13 → 151,13 | 99,8438 % |
| Dates ≈1 % | 452,36 → 2,29 | 514,53 → 52,07 | 110,83 → 70,79 | 98,5938 % |
| Dates ≈0,1 % | 449,15 → 0,59 | 506,83 → 58,29 | 65,65 → 24,74 | 99,0625 % |
| Catégorie ET dates ≈0,5 % | 621,89 → 171,11 | 673,62 → 224,03 | 125,52 → 85,48 | 99,8438 % |

L’audit contrôle 2 240 comparaisons exactes et les compteurs lexicaux/vectoriels hors temps, y compris le nombre de candidats et les allocations d’admissibilité. La GT RRF correspond à la fusion des deux top100 exacts ; elle ne mesure pas une pertinence humaine. Les bitmaps restent de 125 000 octets pour les dates seules, et 250 000 pour catégorie + dates. Les requêtes utilisant la garde rare conservent leur chemin exact.

## Construction, stockage et mémoire

La construction mesurée prend **1,021 s**, suivie d’un checkpoint explicite de **3,46 ms**. Ouverture : 1,39 ms. Le build inclut le commit et tout checkpoint automatique SQLite déclenché par celui-ci. Les scans de preuve et d’intégrité exécutés ensuite ne sont pas inclus dans ces temps.

L’index occupe **35,926 Mo**, soit 8 771 pages pour 989 983 valeurs présentes sur 1M documents. Le fichier n’a pas grandi ; les pages libres passent de 38 677 à 29 906. L’espace utilisé par l’index et la croissance du fichier sont deux mesures distinctes : la réutilisation de pages libres ne rend pas l’index gratuit.

Durant la construction : pic RSS **53,56 Mo**, pic cgroup **147,59 Mo** cache compris, sans OOM ni swap. Temporaires SQLite ouverts échantillonnés : 33,63 Mo ; WAL maximal échantillonné : 36,14 Mo. Échantillonnage toutes les 20 ms : les pics courts peuvent être manqués. Compteurs `/proc/self/io` du build : 41,66 Mo lus, 105,78 Mo écrits, et 33,63 Mo au compteur des écritures annulées ; ne pas sommer ces grandeurs comme un volume net physique.

| Mesure mémoire maximale | Scan | Index |
|---|---:|---:|
| RSS échantillonné en recherche | 373,21 Mo | 373,21 Mo |
| Pic RSS, ouverture comprise | 487,25 Mo | 487,26 Mo |
| Pic total cgroup, ouverture et cache compris | 801,30 Mo | 798,83 Mo |

Ces maxima ne sont pas tous simultanés et ne s’additionnent pas. Les compteurs persistés du noyau font foi ; les résumés systemd-run affichant parfois quelques centaines de ko ne sont pas utilisés.

Ouverture texte : 5,70–8,20 ms pour le scan, 5,85–8,17 ms pour l’index. Ouverture vectorielle : 352,58–404,44 ms et 359,08–403,26 ms respectivement. Éviction initiale : 5,22–31,76 ms et 5,83–25,21 ms. Warmup lexical : 4,05–4,26 ms et 4,04–4,33 ms. Vérification des plans SQL : au plus 0,30 ms. Ces phases sont hors temps de recherche, mais leur mémoire est incluse.

Les 20 premières requêtes retained après éviction initiale sont incluses. Les maxima observés, sans retrait de point, sont :

| Cas | Maximum retained scan → index (ms) | Maximum evicted scan → index (ms) |
|---|---:|---:|
| Sans filtre | 305,74 → 635,88 | 303,92 → 331,95 |
| Catégorie ≈1 % | 333,46 → 335,87 | 364,73 → 359,29 |
| Dates ≈1 % | 824,23 → 337,09 | 1 838,47 → 349,27 |
| Dates ≈0,1 % | 813,89 → 399,77 | 882,65 → 427,28 |
| Catégorie ET dates ≈0,5 % | 1 045,17 → 620,70 | 1 085,39 → 631,66 |

## Coût des écritures texte et métadonnées

Quatre copies privées repartent du même contenu de 1M documents : sans index / avec index / avec index / sans index. Chaque passe ajoute 4 096 textes réels du corpus avec catégories/dates synthétiques, modifie 512 dates et supprime 256 documents. La projection BMW est maintenue. Les entrées sont préparées avant le chronomètre, leur RAM reste comptée. Copie, ouverture et construction de l’index sont exclues du débit d’écriture. Aucune recherche n’est exécutée simultanément.

Les insertions/mises à jour utilisent les lots normaux (au plus 256 documents / 1 Mio) ; chaque suppression est une transaction durable distincte. Les débits des différentes opérations ne sont donc pas directement comparables. Deux répétitions par mode donnent un ordre de grandeur, pas un intervalle de confiance. Ces mesures concernent le stockage texte+métadonnées+BMW, **pas le débit complet d’ingestion vectorielle**.

| Opération | Sans index (op/s) | Avec index (op/s) | Variation du temps médian |
|---|---:|---:|---:|
| Insertion de 4 096 documents | 924,5 | 857,7 | +7,8 % |
| Mise à jour de 512 dates | 12 338,1 | 11 577,9 | +6,6 % |
| Suppression de 256 documents | 105,0 | 105,1 | ≈0 % |

Les nouveaux contenus survivants et les générations sont identiques entre les quatre passes ; 64 comparaisons BMW natif/FTS5 exactes après écritures vérifient également les classements. Elles sont hors chronomètres d’écriture. Les rapports conservent temps, I/O, WAL et ressources de chaque phase.

Le compteur `write_bytes` augmente également : 843,94 → 943,71 Mo pour les 4 096 insertions, 1,94 → 4,13 Mo pour les 512 mises à jour, et 433,78 → 437,17 Mo pour les 256 suppressions. Ces valeurs sont identiques sur les deux répétitions de chaque mode. Elles couvrent les écritures du stockage texte, de ses index, du WAL et des checkpoints pendant chaque phase ; elles ne représentent pas la seule taille des valeurs de dates.

## Validation et limites

**274 tests passent** avant les mesures. API explicite/idempotence, anciennes bases, erreurs de nom, bornes int64/float/date, mises à jour/suppressions, rollback/annulation et snapshots WAL sont couverts. Les tables physiques complètes (documents, catégories, dates, BMW, FTS et config) ont des empreintes logiques identiques avant/après la création du seul index. La référence originale est inchangée.

Le script de coût a reçu une validation BMW/FTS5 dans `mutate()` pendant que le processus de build était encore actif. Le chemin `clone()`/`build()` et ses helpers sont strictement identiques (AST vérifié) ; la version exécutée reconstruite (SHA256 identique à celui enregistré par le processus de clonage), la version suivante et cette provenance explicite sont archivées. Les sources des recherches et des écritures mesurées sont ensuite figées avec hashes. Aucun résultat ni réglage n’a été corrigé après mesure.

Les 80 snapshots et 988 échantillons d’activité sont conservés ; les vérifications aux frontières des passes rejettent les autres services Fission actifs. Le bureau reste actif et le NVMe est mesuré entre 53,85 et 59,85 °C : cela ne prouve pas une machine exclusivement réservée ni la cause des pauses. Les maxima et toutes les premières requêtes après éviction initiale sont conservés dans les fichiers bruts. Aucune garantie de p95 en production, de concurrence ingestion/recherche ou de passage à 100M n’est déduite de ce test 1M.

Le gain porte sur le coût d’énumération des plages. Le moteur conserve ses coûts de BM25, de catégorie et de recherche vectorielle, ainsi que son budget d’admissibilité par requête. La construction est une maintenance explicite qui bloque les autres writers jusqu’au commit.

## Preuves

Les [résultats complets](hybrid-date-range-index-1m-20261122/summary.json), le [build](hybrid-date-range-index-1m-20261122/build.json), les [écritures](hybrid-date-range-index-1m-20261122/writes-summary.json), l’[audit indépendant](hybrid-date-range-index-1m-20261122/independent-audit.json) et le [manifeste](hybrid-date-range-index-1m-20261122/archive-manifest.json) accompagnent l’[archive](hybrid-date-range-index-1m-20261122/evidence.tar.gz). Sources, bibliothèques, plans, références, mesures brutes et journaux sont conservés ; chaque entrée est vérifiée par SHA256. Les bases SQLite et gros fichiers vectoriels sont exclus de l’archive.
