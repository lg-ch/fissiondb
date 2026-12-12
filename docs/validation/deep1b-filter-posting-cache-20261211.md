# DEEP1B — cache des listes de métadonnées, 11 décembre 2026

**Les quatre passes sont terminées et les 256 mesures ont passé l'audit de parité. Le candidat a3 n'est pas retenu : son p95 augmente de 7,17 %, malgré une médiane réduite de 8,45 %.** Le recall reste identique à 98,59375 %. L'objectif de 400 ms n'est pas atteint. Le statut `pass` de l'[audit](deep1b-filter-posting-cache-20261211/campaign/audit.json) valide les contrôles et les résultats de recherche ; il ne signifie pas une amélioration de performance.

## Périmètre et changement évalué

Cette campagne compare, sur le même NVMe de la GB10, **1 000 000 000 vecteurs DEEP de dimension 96**, servis en FP16 normalisé. La variante A est le correctif `native-a2` déjà qualifié le 10 décembre ; la variante B est `native-a3`, qui ajoute un cache borné de listes immuables de métadonnées et retarde la réparation de cardinalité des unions Roaring jusqu'à la fin de chaque groupe OR. Il ne s'agit pas d'un cache des résultats de recherche ni des prédicats complets. Les données live, remplacements de métadonnées et suppressions sont appliqués à chaque recherche.

Le cache B est configuré explicitement à **1 000 000 000 octets**, à l'ouverture et avant création du contexte. A n'en possède pas. Le contexte garde son budget de **1 000 000 000 octets**, et le plafond du cgroup demeure **4 000 000 000 octets au total**, sans swap : le cache B n'est pas une allocation supplémentaire hors de ce plafond. Son compteur d'occupation porte sur les charges retenues par le cache ; les buffers de repli, les allocations temporaires et le cache de fichiers sont couverts par le plafond total.

Les listes sont identifiées par leur position, leur taille et leur checksum dans `base-tags.bin`. Les alias partagent les mêmes charges ; elles sont vérifiées puis décodées à leur première lecture. Les entrées ont une éviction LRU et des références protégées pendant leur utilisation. Une réouverture commence avec un cache vide. Cette expérience est activée par une option de compilation et une API dédiées ; elle ne change pas implicitement le fonctionnement du binaire standard.

## Contrat de mesure

L'ordre est **A / B / B / A**, avec un cgroup neuf par passe, **CPU 5**, quota d'un CPU, un thread de recherche, **2 048 probes / 400 reranks / top-10**. Le panel et l'oracle exact existants sont réutilisés, sans nouvelle calibration ni adaptation à la validation. Chaque passe exécute **16 échauffements fixes** du panel de calibration, puis **64 requêtes de validation**. Le résultat comprend donc 256 mesures de validation sur 64 requêtes distinctes et 64 échauffements exclus des statistiques servies. Voir le [contrat](deep1b-filter-posting-cache-20261211/preparation/contract.json).

Les quatre banques `live-abba-a2` existantes sont réutilisées. Il n'y a aucune nouvelle copie des vecteurs, métadonnées ou résiduels, aucun nouveau lien dur ni fichier auxiliaire de cache. Les [identités des grands fichiers](deep1b-filter-posting-cache-20261211/preparation/binding.json) sont liées au contrat, sans rehash massif ; les petits fichiers et les journaux de 64 octets sont vérifiés par SHA. Seuls les horodatages des journaux peuvent changer lors d'une ouverture/fermeture native : leur contenu, inode, taille et nombre de liens restent contrôlés.

Avant chaque ouverture, fsync et `DONTNEED` ciblés puis `mincore` vérifient l'absence de pages résidentes des fichiers servis. Après les échauffements, le cache disponible est conservé entre requêtes. Les filtres de validation ne sont ni compilés ni exécutés en avance. La latence servie inclut la compilation du filtre et la recherche native ; les diagnostics, écritures de preuves, audits et l'ouverture restent en dehors de ce chronométrage. La mémoire du processus et du cgroup comprend ces phases.

Le panel historique de 128 cas comporte 118 prédicats distincts ; les **80 appels effectivement exécutés par passe** en couvrent 78 : **16 premières occurrences pendant l'échauffement**, puis **62 premières occurrences et deux répétitions pendant la validation**. Une première occurrence de prédicat peut réutiliser une liste déjà lue pour un autre filtre. L'historique des prédicats est donc distinct des hits, misses et lectures réellement mesurés dans le cache. Les métadonnées catégorie/date/présence sont synthétiques, sans BM25 ; les filtres de validation retiennent de 8 717 270 à 224 159 432 IDs.

## Résultats mesurés

| Version | Mesures | Recall@10 | Médiane servie | p95 servi | Moyenne servie | Débit séquentiel |
|---|---:|---:|---:|---:|---:|---:|
| A — a2, sans cache | 128 | 98,59375 % | 911,657 ms | 1 508,679 ms | 920,000 ms | 1,0853 req/s |
| B — a3, cache 1 Go | 128 | 98,59375 % | 834,632 ms | 1 616,788 ms | 916,848 ms | 1,0858 req/s |

Le débit séquentiel inclut les diagnostics et écritures de preuves entre requêtes ; il exclut ouverture, éviction préalable, échauffements et audit après fermeture. Il reste pratiquement inchangé. Le p95 utilise le rang supérieur `ceil(0,95 × n)`. Les IDs, bits des scores FP32, nombres de candidats, octets vectoriels demandés et cardinalités sont identiques entre les quatre passes et la référence historique. L'écart maximal des scores retournés avec leur recomposition de contrôle est de `3,42946374854e-7`.

| Passe | Version | Médiane | p95 | Ouverture hors service | Éviction préalable hors service |
|---|---|---:|---:|---:|---:|
| 0 | A | 911,657 ms | 1 508,679 ms | 0,371 s | 1,678 s |
| 1 | B | 846,929 ms | 1 610,329 ms | 0,386 s | 1,820 s |
| 2 | B | 820,765 ms | 1 616,788 ms | 0,387 s | 1,808 s |
| 3 | A | 910,278 ms | 1 495,413 ms | 0,378 s | 1,818 s |

Le pic RSS passe de **751 890 432 octets pour A** à **2 204 618 752 octets pour B**. Le pic cgroup atteint **3 999 997 952 octets dans les quatre passes**, cache de fichiers et phases hors service compris : aucune marge RAM n'est démontrée. Aucun OOM, OOM-kill ou swap n'est enregistré. Les compteurs `memory.events.max`, qui signalent une pression au plafond et non un OOM, valent respectivement **1 435 / 15 675 / 15 658 / 1 455**. Les compteurs finaux sont conservés dans les preuves par passe.

## Efficacité du cache et filtres nouveaux

Sur les 128 validations B, le cache compte **296 hits, 1 964 misses et 1 966 évictions**, sans repli non caché. Le taux de hits est **13,10 % des acquisitions**. Soixante-seize requêtes ont au moins un hit, mais **les 128 ont au moins un miss**. L'occupation comptabilisée maximale après requête est de **998 794 265 octets**, sous le budget de 1 Go. Les admissions cumulées, 51,540 Go, incluent les remplacements successifs et ne sont pas un pic mémoire.

Les lectures de listes de métadonnées totalisent **65,213 Go pour A contre 47,134 Go pour B**, soit **27,72 % de moins**. Ce sont les octets lus par l'API fichier, pas une mesure du trafic physique du NVMe. La diminution des lectures ne suffit pas à améliorer le p95 ni le débit de bout en bout.

Le premier échauffement de chacune des deux passes B constate **zéro hit, huit misses et 160 847 654 octets lus** ; il coûte 769,998 et 762,134 ms. Il prouve que le cache applicatif commence vide, mais n'entre pas dans les latences de validation. Parmi les validations B, les **124 premières occurrences de prédicat** ont une médiane de **860,263 ms** et un p95 de **1 616,788 ms**. Les quatre répétitions ont une médiane de 633,156 ms ; ce sous-ensemble est trop petit pour qualifier un régime chaud. Une répétition ne garantit d'ailleurs pas que ses listes sont encore en cache.

## Diagnostic de la même recherche au p95

Le p95 regroupé de B est une mesure réelle : **requête 816, position 115, passe 2**, à **1 616,788 ms**. Son prédicat apparaît pour la première fois pendant la validation ; il retient **224 159 388 IDs**, et la recherche visite **21 169 084 entrées candidates**. Le [diagnostic](deep1b-filter-posting-cache-20261211/diagnostic-p95.json) conserve la ligne complète et les quatre mesures de la même recherche, sans additionner des percentiles de requêtes différentes.

| Phase de cette même recherche | A, passe 0 | B, passe 1 | B, passe 2 — p95 | A, passe 3 |
|---|---:|---:|---:|---:|
| Latence servie | 1 441,403 ms | 1 601,366 ms | 1 616,788 ms | 1 435,131 ms |
| Construction du filtre | 1 072,566 ms | 1 206,276 ms | 1 220,026 ms | 1 062,151 ms |
| Lecture des listes | 398,910 ms | 371,701 ms | 385,643 ms | 407,420 ms |
| Décodage des listes | 97,008 ms | 178,385 ms | 178,131 ms | 97,653 ms |
| Unions des listes | 349,021 ms | 323,838 ms | 325,430 ms | 329,710 ms |
| Export du masque | 8,777 ms | 13,898 ms | 13,865 ms | 8,753 ms |

Dans la passe 2, B obtient **un hit et 16 misses**, provoque **37 évictions** et lit **898 590 902 octets**, contre 17 lectures et 1 023 714 710 octets pour A. Le chargement du cache coûte **759,010 ms** ; ce temps englobe lecture, contrôle d'intégrité, décodage et allocations, et ne doit pas être ajouté à ses sous-phases. L'union différée coûte encore **325,429 ms**. Le filtre représente **75,46 %** du temps servi.

Les étapes vectorielles de cette même passe coûtent 4,393 ms pour les ancres, 126,201 ms pour les E/S, 231,938 ms pour les scores et 8,003 ms pour le reranking ; l'export du masque est rapporté séparément. Le reste non attribué est 12,362 ms. Ces chronomètres situent le surcoût, mais ne constituent pas une expérience isolant sa cause. La pression mémoire accrue peut modifier le comportement du cache de fichiers ; les compteurs seuls ne prouvent pas ce mécanisme.

## Tests et préparation

Les [trois tests spécifiques du cache](deep1b-filter-posting-cache-20261211/candidate/correctness-a3.json) passent sur de petites données : partage entre alias, bornes et évictions, repli sous un budget insuffisant, modification de source refusée, métadonnées live et tombstones, cache réinitialisé à la réouverture, quatre lecteurs concurrents et parité stricte avec a2. Les [38 régressions existantes](deep1b-filter-posting-cache-20261211/tests/existing-regression-host/report.json) passent sur l'hôte en **14,50 s**. Les [dix tests purs du contrat de mesure](deep1b-filter-posting-cache-20261211/tests/contract-tests.log) passent sans ouverture du corpus.

La [première tentative des 38 régressions dans le sandbox](deep1b-filter-posting-cache-20261211/tests/existing-regression-sandbox/pytest.log) est conservée : **21 échecs, 11 succès et six erreurs**, notamment lors de la construction des résiduels avec une erreur d'E/S. La suite a été réexécutée dans l'environnement hôte autorisé ; le résultat réussi ne supprime pas la trace de cette tentative. Le premier essai du test de corruption a également révélé que son fichier temporaire était en lecture seule : les permissions de cette fixture ont été adaptées avant sa modification volontaire, sans changer le candidat natif.

La [préparation des banques](deep1b-filter-posting-cache-20261211/launch/preparation-terminal-a1.json) a terminé avec PID nul et code de sortie zéro. `systemd-run --wait` attendait encore à cause de `RemainAfterExit` ; le contrôleur a enregistré la réussite puis arrêté cette unité déjà terminée pour libérer l'attente. Aucun worker actif n'a été arrêté par cette opération. Les [quatre unités de mesure et leur coordinateur](deep1b-filter-posting-cache-20261211/campaign/terminal-units.json) ont ensuite terminé avec PID nul, `Result=success` et code zéro.

## Portée et preuves

Cette campagne mesure une recherche filtrée sur base figée, sur une machine et un client séquentiel. Elle ne mesure pas l'ingestion, un débit multi-client, une réplication, un déploiement distribué ni un milliard de vecteurs 1024d. Le contrôle des opérations live sur de petites fixtures ne remplace pas une nouvelle campagne CRUD réelle sur ce candidat. Le même panel étant réutilisé pour comparer les implémentations, il ne constitue pas une nouvelle évaluation ANN indépendante.

SHA-256 de A : `96a461c8b749d87157e63d96a4f79789a438195a95336062d251be3af124608a`.

SHA-256 de B : `3cf7853c9107211bd555c955020dfcbec87eea6e77fbf7128a6f168c56dc7bb2`.

Le [manifest des preuves sélectionnées](deep1b-filter-posting-cache-20261211/manifest.json) lie les contrats, lignes brutes, rapports, compteurs mémoire, diagnostics, signatures des sources et résultats de tests. La publication ne contient aucun corpus, index, résiduel, bibliothèque native ni fichier massif de métadonnées. Le candidat reste une expérience non retenue ; une éventuelle variante suivante aura ses propres mesures et preuves.

La sélection contient **61 fichiers, 1 737 910 octets**, hors manifest. SHA-256 du manifest : `24bce2ed776b1adb86f1070bee8a75fe13b6d63412992a99275a142e0bad99fb`.
