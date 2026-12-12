# DEEP1B — fusion des listes de métadonnées, 11 décembre 2026

**Le candidat a4 mesure une médiane de 685,654 ms et un p95 de 1 244,392 ms, avec un recall@10 de 98,59375 %. L'objectif de 400 ms reste manqué.** Les deux nouvelles passes B sont comparées aux deux passes A déjà terminées de la [campagne a3](deep1b-filter-posting-cache-20261211.md). Les baisses observées sont de 24,79 % pour la médiane et 17,52 % pour le p95 ; cette comparaison est **non entrelacée, avec référence réutilisée**, et ne contrôle pas les effets temporels comme une nouvelle ABBA.

## Changement et protocole

a4 conserve le cache immuable de listes de métadonnées de 1 000 000 000 octets et fusionne chaque groupe OR par blocs de 65 536 IDs dans un bitmap local de 8 192 octets. Les remplacements de métadonnées, données live et suppressions sont ensuite appliqués selon les mêmes règles. La réserve explicite pour les références et entrées décodées retenues est de 268 435 456 octets ; les groupes qui ne peuvent pas y tenir reviennent au chemin exact antérieur. Ce candidat expérimental ne modifie pas implicitement le binaire standard.

Le [contrat](deep1b-filter-fusion-20261211/preparation/contract.json) conserve **1 milliard de vecteurs DEEP96 sur NVMe GB10**, les métadonnées synthétiques catégorie/date/présence, **2 048 probes, 400 reranks, top-10, CPU 5, un CPU et un thread**, sans swap. Le contexte garde son budget de 1 Go. Le plafond **total de 4 Go** comprend contexte, cache, réserve temporaire, autres allocations et cache de fichiers. Il ne valide pas l'objectif initial de 2 Go.

Seules les banques B existantes 1 et 2 sont rouvertes, chacune dans un cgroup neuf, après éviction ciblée et vérification `mincore`. Aucune copie ni lien supplémentaire des grands fichiers n'est créé. Les identités immuables sont contrôlées ; les journaux restent de 64 octets avec le même SHA, seuls leurs horodatages d'ouverture/fermeture pouvant changer.

Chaque nouvelle passe exécute **16 échauffements fixes puis 64 validations**, sans recalibration ni préchauffage des filtres de validation. Cela donne **128 nouvelles mesures sur 64 requêtes distinctes**, auxquelles l'audit compare **128 mesures A réutilisées**, et non 256 nouvelles mesures. Les 80 appels par passe couvrent 78 prédicats : 62 premières occurrences et deux répétitions pendant la validation. Une première occurrence peut partager des listes avec des filtres précédents.

## Résultats

| Version | Provenance | Mesures | Médiane servie | p95 servi | Débit séquentiel | Pic RSS |
|---|---|---:|---:|---:|---:|---:|
| A — native-a2 | Deux passes antérieures réutilisées | 128 | 911,657 ms | 1 508,679 ms | 1,0853 req/s | 751 890 432 octets |
| B — native-a4 | Deux nouvelles passes | 128 | 685,654 ms | 1 244,392 ms | 1,3690 req/s | 1 776 721 920 octets |

Le recall@10 est **98,59375 % pour les deux versions**. Les IDs, bits des scores FP32, nombres de candidats, octets vectoriels et cardinalités sont identiques entre A, B et la référence historique. Le [statut `pass` de l'audit](deep1b-filter-fusion-20261211/campaign/audit.json) valide cette parité et les contrôles du protocole ; il ne signifie pas que l'objectif de latence est atteint. L'écart maximal des scores avec leur recomposition de contrôle est `3,42946374854e-7`.

| Passe B | Médiane | p95 | Maximum | Ouverture hors service | Éviction préalable hors service |
|---|---:|---:|---:|---:|---:|
| 1 | 687,477 ms | 1 266,329 ms | 1 430,861 ms | 0,364 s | 1,829 s |
| 2 | 682,418 ms | 1 243,209 ms | 1 407,840 ms | 0,394 s | 1,803 s |

La latence servie inclut compilation du prédicat et recherche native. Ouverture, éviction, diagnostics, écritures de preuves et audit sont exclus du chronomètre servi. Le débit séquentiel inclut les diagnostics et écritures entre requêtes. Le p95 utilise le rang `ceil(0,95 × n)`.

Le pic cgroup atteint **3 999 997 952 octets dans les deux passes**, phases hors service et cache de fichiers compris. Il n'y a **aucun OOM, OOM-kill ou swap**, mais aucune marge RAM n'est démontrée. Les événements de pression `memory.events.max` sont 6 341 et 6 319. Les deux workers terminent avec PID nul, `Result=success` et code zéro ; le coordinateur enregistre l'état complet.

## Ce qui coûte encore du temps

Les **128 validations utilisent chacune un groupe fusionné, sans repli**. La réserve temporaire comptabilisée atteint au maximum **8 928 octets** sur ces données ; cela ne borne ni la sortie du filtre, ni les autres allocations natives. La fusion parcourt au total 24 468 244 678 valeurs de conteneurs ARRAY ; aucun mot BITSET n'est parcouru dans ces groupes mesurés. Les tests séparés couvrent aussi les autres types de conteneurs et le repli.

Le cache garde les mêmes acquisitions que dans a3 : **296 hits, 1 964 misses, 1 966 évictions, 47,134 Go de lectures de métadonnées** sur les 128 validations. Toutes les requêtes ont au moins un miss. L'occupation maximale après requête est 998 794 265 octets. Ces octets sont des lectures de fichiers, pas une mesure du trafic physique du NVMe. Le premier échauffement de chaque passe part de zéro hit et huit misses ; aucune latence entièrement chaude n'est revendiquée.

Le [p95 réel de B](deep1b-filter-fusion-20261211/diagnostic-p95.json) est la **requête 9349, position 83, passe 2**. Elle retient 224 159 408 IDs et visite 4 682 803 entrées candidates :

| Mesure de cette recherche | Valeur |
|---|---:|
| Latence servie | 1 244,392 ms |
| Construction du filtre | 1 104,522 ms, soit 88,76 % du temps servi |
| Chargement dans le cache | 737,761 ms |
| Fusion par blocs | 260,149 ms |
| Union du chemin restant | 22,470 ms |
| Export du masque | 12,968 ms |

Cette recherche subit **27 misses, un hit et 41 évictions**, et lit **899 933 764 octets** de métadonnées. Le chargement englobe lecture, intégrité, décodage et allocations : il ne faut pas l'ajouter à ses sous-phases. La fusion parcourt encore **448 318 802 valeurs ARRAY**, avec 8 904 octets de réserve comptabilisée. La même recherche coûtait 1 274,214 et 1 300,895 ms dans les deux passes A réutilisées. Ces observations situent le travail restant ; elles ne constituent pas une isolation causale des effets du cache, de l'allocateur et de la pression mémoire.

## Vérification et portée

Les [quatre tests spécifiques](deep1b-filter-fusion-20261211/candidate/correctness-a4.json) et un test séparé de repli borné passent, ainsi que [38 régressions sur l'hôte](deep1b-filter-fusion-20261211/tests/existing-regression-host/report.json) en 14,81 s. Les 13 tests purs du harness passent. Une première fixture de repli admettait correctement 59 400 octets sous un plafond de 60 000 ; un nouveau binaire réservé au test avec plafond de 59 000 a exercé le repli. La bibliothèque de production et son plafond sont inchangés ; les preuves des deux essais sont conservées.

La campagne porte sur une base figée et un client séquentiel. Elle ne mesure pas l'ingestion, les opérations CRUD réelles à cette échelle, les clients concurrents, un système distribué ou un milliard de vecteurs 1024d. Le panel est réutilisé pour comparer des implémentations exactes ; il n'est pas une nouvelle validation ANN indépendante. Le gain mesuré reste insuffisant pour qualifier le service à 400 ms.

SHA-256 de A : `96a461c8b749d87157e63d96a4f79789a438195a95336062d251be3af124608a`.

SHA-256 de B : `3e841f7642548b5ec8825a4206c16b250f4bf980da8160b568dd8ad0523e62bd`.

Le [manifest](deep1b-filter-fusion-20261211/manifest.json) lie les petites preuves sélectionnées, les lignes brutes, les contrôles mémoire, les contrats et la provenance des deux passes A réutilisées. Les grands fichiers de données et bibliothèques natives sont exclus.

La sélection contient **52 fichiers, 1 431 116 octets**, hors manifest. SHA-256 du manifest : `55466f453109680ac292f94e8eb239767eacd096369ee9864b95fbc2e00963ec`.
