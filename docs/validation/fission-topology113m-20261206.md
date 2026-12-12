# Recherche 113M : topologie de lecteurs locaux — 6 décembre 2026

**Les 768 recherches auditées sur 113 520 750 vecteurs retrouvent 98,90625 % de recall dense@10 avec des IDs et scores identiques entre les six configurations.** Avec un CPU et un client, le p95 servi est 345,720 ms pour 3,293 QPS. La concurrence augmente le débit jusqu’à 5,120 QPS mais porte le p95 à 944,905 ms dans le cas quatre CPU, quatre banques et quatre clients. Tous les cas respectent un cgroup total de 4 Go, sans swap ni OOM. Il s’agit de lecteurs locaux sans ingestion concurrente. [Audit](fission-topology113m-20261206/audit.json), [rapports](fission-topology113m-20261206/grid-report.json).

## Périmètre et méthode

La machine est la DGX GB10 ARM64 utilisée pour les campagnes 113M précédentes. La recherche combine sémantique, catégorie et intervalle de date, avec métadonnées synthétiques ; aucun BM25 ni RRF. Les vecteurs MS MARCO de dimension 1024, ancres et résidus existants sont réutilisés sans reconstruction. Les banques privées sont des générations préparées en lecture seule : 113 520 750 documents, journal vide de mutations (en-tête 64 octets), aucune insertion ni suppression. [Préparation](fission-topology113m-20261206/prepared.json).

Chaque banque possède son propre handle natif, son état, son journal et son seal ; leurs inodes sont distincts. Les banques partagent toutefois les mêmes fichiers de vecteurs, résidus et ancres. Leurs métadonnées `base-tags.bin` partagent aussi un seul inode via liens physiques, donc le cache de ces fichiers peut être partagé. Ces banques ne sont ni quatre copies physiques du corpus, ni quatre NVMe, ni des réplicas distribués.

Le réglage reste gelé à 12 288 probes et 400 reranks. Chaque cas comporte 128 appels : les mêmes 64 requêtes de validation sont jouées deux fois. Une requête de calibration par contexte sert de warmup, hors latence servie. Aucun réglage ne dépend des résultats de cette grille. Les vérités exactes et prédicats sont identiques à ceux de la campagne sémantique 113M ; leurs SHA sont vérifiés. [Référence](fission-topology113m-20261206/reference-truth.npz), [prédicats](fission-topology113m-20261206/reference-cases.json).

Il y a exactement un contexte par client, un thread natif par contexte et une requête en cours par client. Les clients démarrent sur une barrière commune. Les affinités sont CPU 5, CPU 5–6 ou CPU 5–8 selon le cas. La durée servie encadre `query.search`, compilation des filtres comprise. Le QPS utilise la durée totale de la boucle fermée, donc inclut le traitement et l’écriture des résultats entre les requêtes. Il ne modélise pas une file d’attente réseau ou un flux d’arrivées indépendant. [Runner](fission-topology113m-20261206/run.py).

## Résultats réellement mesurés

| CPU | Banques | Clients | QPS | Médiane servie (ms) | p95 servi (ms) | Recall dense@10 | Pic RSS (Mo) | Pic cgroup (Mo) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 1 | 3.293 | 299.805 | 345.720 | 98.90625 % | 376.271 | 1422.160 |
| 2 | 1 | 2 | 4.254 | 462.589 | 551.890 | 98.90625 % | 460.317 | 1509.409 |
| 2 | 2 | 2 | 4.726 | 420.817 | 470.020 | 98.90625 % | 699.548 | 1749.426 |
| 4 | 1 | 4 | 5.028 | 782.012 | 918.559 | 98.90625 % | 613.360 | 1669.489 |
| 4 | 2 | 4 | 4.754 | 831.621 | 923.208 | 98.90625 % | 837.091 | 1893.482 |
| 4 | 4 | 4 | 5.120 | 760.977 | 944.905 | 98.90625 % | 1327.882 | 2385.347 |

Go et Mo sont décimaux. Le p95 utilise le rang `ceil(0,95 ×128)`. Le plafond demandé est 4 000 000 000 octets, arrondi à 3 999 997 952 octets par le noyau. Les pics incluent le processus, les threads, les buffers, les ouvertures, le warmup et le cache imputé au cgroup. Les lectures terminales du worker et les observations systemd sont toutes conservées ; la table prend leur maximum. Le pic le plus élevé est 2 385 346 560 octets. Aucun swap ni événement OOM n’est relevé, y compris après fermeture des contextes.

Les demandes ciblées `POSIX_FADV_DONTNEED` précèdent l’ouverture ; aucune éviction globale ni éviction entre chaque requête n’est faite. Les résidus sont lus en `O_DIRECT`, puis le cache est conservé pendant les appels après le warmup. Cette grille ne qualifie pas un régime complètement froid à chaque requête. Les coûts d’ouverture, d’éviction et de warmup sont enregistrés séparément dans chaque rapport.

Le cas un CPU et un client passe le seuil 400 ms pour cette charge de recherche seule. Les cinq configurations concurrentes dépassent 400 ms au p95. L’ajout de clients ou de banques n’assure pas une accélération linéaire : cette grille montre les compromis effectivement observés sur ce matériel et ce panel, sans projection vers une charge distribuée.

## Contrôles et tentatives conservées

L’audit vérifie les six topologies attendues, 128 steps uniques par cas, 64 IDs de requête apparaissant exactement deux fois, les affectations client/banque, chaque recall contre la référence, les quantiles et QPS recomputés, ainsi que l’égalité exacte des IDs et scores entre tous les cas. Ce dernier contrôle est externe au runner : dans un même cas, les répétitions reviennent sur le même client. Les fichiers sources volumineux ont une identité inchangée et les petits artefacts, la bibliothèque et les métadonnées sont vérifiés par SHA. [Script d’audit](fission-topology113m-20261206/audit.py).

La préparation a1 a échoué avant le premier export parce que le répertoire destination n’avait pas été créé ; elle n’a produit aucune mesure. La réparation de l’appelant et la préparation a2 sont conservées. Le premier cas un CPU a également été exclu par prudence : une compilation voisine s’était terminée juste avant le début du worker, sans chevauchement prouvé. Il est remplacé par `cpu1-r1-c1-clean-a2`. Le cas deux CPU, une banque et deux clients terminé n’a pas été rejoué. Les six mesures qualifiées ont des invocations/cgroups distincts et des unités terminales en succès. [Échec de préparation](fission-topology113m-20261206/prepare-a1-failure.json), [exclusion conservatrice](fission-topology113m-20261206/cpu1-r1-c1-concurrency-review.json).

Les sources Python sont manifestées au moment de l’audit ; cela ne reconstitue pas rétroactivement un manifeste d’import pris au démarrage de chaque worker. Les horodatages des sources effectivement importées précèdent le premier worker qualifié, hormis le script d’audit lui-même. Cette limite est explicite dans les preuves.

Cette campagne ne mesure ni ingestion simultanée, ni fraîcheur de publication, ni multi-index répartis, ni plusieurs NVMe, ni réseau, ni un milliard de vecteurs. Le résultat distinct avec ingestion/publication différée reste celui du [rapport dédié](fission-delayed-publication-113m-20261206.md). Les performances de recherche seule ci-dessus ne le remplacent pas.

Les 48 preuves sélectionnées (2 911 076 octets) sont publiées avec un [manifest SHA-256](fission-topology113m-20261206/manifest.json), sans corpus ni payloads live volumineux. SHA du manifest : `93d383dcb3d058ebd99dfafd24544413b6c75326d7e82d5823b3ff250fee43d6`.
