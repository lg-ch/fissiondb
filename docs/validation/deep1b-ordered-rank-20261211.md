# DEEP1B — rangs ordonnés pour le filtre de date, 11 décembre 2026

**a5 mesure une médiane de 439,517 ms et un p95 de 569,311 ms sur un CPU, avec un recall@10 de 98,59375 %. La cible de 400 ms reste manquée.** Les 128 nouvelles mesures conservent exactement les résultats de la référence. Le pic cgroup, ouverture et cache de fichiers compris, est de **2 693 734 400 octets**, sous le plafond autorisé de 4 Go.

## Données, préparation et protocole

La campagne conserve **1 milliard de vecteurs DEEP96 sur le NVMe de la GB10**, les métadonnées synthétiques catégorie/date/présence, **2 048 probes / 400 reranks / top-10**, CPU 5, quota d'un CPU, un thread et aucun swap. Elle mesure une recherche sur base figée, sans ingestion ni mutation pendant les passes.

Le candidat utilise un fichier auxiliaire de **1 250 144 256 octets** pour `published_at`. Il encode les rangs du dictionnaire de dates en plans de bits et calcule les intervalles admissibles avant l'intersection avec la catégorie. Il provient des listes réelles de la base, sans formule synthétique de reconstruction ni précalcul de filtres du panel. Le [constructeur](deep1b-ordered-rank-20261211/builder/report.json) vérifie 365 feuilles disjointes, 3 688 clés de préfixe et 399 listes distinctes, soit 909 090 909 IDs ayant une date. Il termine en 48,706 s ; son pic cgroup séparé est 1 950 416 896 octets, sans OOM ni swap.

Le fichier est ouvert en lecture seule et entièrement vérifié avant les requêtes. Il est lié à l'identité de la base et de ses métadonnées. Le budget du contexte est explicitement porté à **2 500 000 000 octets, incluant la mémoire partagée déclarée de 1 250 144 576 octets** ; le cache de listes est réduit à **268 435 456 octets**. Le plafond de **4 000 000 000 octets** couvre l'ensemble. Ce changement de budgets internes fait partie du candidat mesuré.

Deux nouvelles passes B utilisent les banques existantes 1 et 2 : chacune commence dans un cgroup neuf, après éviction ciblée et vérification `mincore`, puis exécute **16 échauffements fixes et 64 validations**. Les deux passes A antérieures sont réutilisées et réauditées. Il s'agit de **128 nouvelles mesures B et 128 anciennes mesures A, sur les mêmes 64 requêtes**, dans une comparaison **non entrelacée**, sans nouvelle calibration. Les effets temporels ne sont donc pas contrôlés comme dans une ABBA. Le [contrat](deep1b-ordered-rank-20261211/preparation/contract.json) conserve cette distinction.

Aucun grand fichier existant n'est copié ou supprimé. Seul le fichier auxiliaire est ajouté. La réserve d'admission disque passe de 50 à **48 Go pour cette nouvelle campagne** afin de permettre cette allocation ; les anciens contrats restent inchangés. Le SHA intégral produit par le constructeur et l'identité figée du fichier sont réutilisés, sans nouvelle lecture intégrale de hash par le harness.

## Résultats mesurés

| Version | Provenance | Médiane | p95 | Maximum | Débit séquentiel | Pic RSS | Pic cgroup |
|---|---|---:|---:|---:|---:|---:|---:|
| A — native-a2 | 128 mesures réutilisées | 911,657 ms | 1 508,679 ms | 1 601,007 ms | 1,0853 req/s | 751 890 432 | 3 999 997 952 |
| B — native-a5 | 128 nouvelles mesures | 439,517 ms | 569,311 ms | 698,583 ms | 2,2196 req/s | 2 020 388 864 | 2 693 734 400 |

Les pics mémoire sont en octets. Les écarts observés avec A sont de **−51,79 % en médiane et −62,26 % au p95**, dans les limites de la comparaison non entrelacée et des budgets internes modifiés. Le recall est identique à **98,59375 %**. L'[audit](deep1b-ordered-rank-20261211/campaign/audit.json) confirme la parité des IDs, bits des scores FP32, nombres de candidats, octets vectoriels et cardinalités avec A et la référence historique. L'écart maximal des scores avec leur recomposition de contrôle est `3,42946374854e-7`.

| Passe B | Médiane | p95 | Ouverture de l'index | Chargement/vérification du fichier auxiliaire | Ouverture totale | Éviction préalable |
|---|---:|---:|---:|---:|---:|---:|
| 1 | 439,601 ms | 566,279 ms | 0,365 s | 1,039 s | 1,404 s | 2,004 s |
| 2 | 438,925 ms | 569,311 ms | 0,382 s | 1,065 s | 1,447 s | 1,810 s |

Ouverture, vérification initiale, éviction et échauffements sont exclus de la latence servie et inclus dans le suivi mémoire. La latence servie comprend la compilation du prédicat et la recherche native ; le débit séquentiel inclut les diagnostics et écritures entre requêtes. Aucun OOM, OOM-kill, swap ni événement `memory.events.max` n'est enregistré. Les workers terminent avec PID nul et code zéro, et le coordinateur enregistre l'état complet. Cette mesure ne garantit pas la même mémoire avec plusieurs clients concurrents.

## Diagnostic des filtres

Les **128 validations accélèrent chacune un groupe de date, sans repli**. L'évaluation du groupe de rangs coûte une médiane de 149,926 ms et un p95 de 161,263 ms. Chaque requête parcourt 15 259 blocs. `logical_plane_bytes_upper_bound`, soit 1 250 017 280 octets par requête, est une **borne logique nominale** ; ce n'est ni une mesure des octets physiques lus ni un compteur précis des pages effectivement touchées.

Le cache de catégories enregistre **128 hits, zéro miss et zéro lecture de listes pendant la validation**. Cela n'inclut ni les échauffements ni la lecture initiale du fichier auxiliaire ; les recherches continuent à consulter ses plans en mémoire. Aucun filtre de validation n'est compilé ou exécuté à l'avance. Les 124 premières occurrences de prédicat ont une médiane de 440,147 ms ; elles peuvent réutiliser les catégories échauffées et le fichier auxiliaire chargé à l'ouverture. Aucun régime entièrement froid n'est revendiqué pour la validation.

Le [p95 réel](deep1b-ordered-rank-20261211/diagnostic-p95.json) est la requête **4213, position 109, passe 2**, à **569,311 ms**. Elle retient 37 359 909 IDs et visite 16 159 912 entrées candidates. Le filtre coûte **227,845 ms**, dont **143,610 ms** pour l'évaluation des rangs et **72,751 ms** pour l'intersection des groupes ; l'export du masque coûte séparément **19,478 ms**. Les étapes vectorielles coûtent 2,972 ms pour les ancres, 166,151 ms d'E/S, 131,668 ms de scores et 2,469 ms de reranking. Les sous-phases ne s'ajoutent pas aux chronomètres qui les englobent.

La même requête coûtait 955,017 et 1 011,234 ms dans A, puis 717,457 et 719,225 ms dans les passes [a4](deep1b-filter-fusion-20261211.md), également antérieures. Le temps restant se partage désormais entre filtrage et travail vectoriel ; ces diagnostics ne prouvent pas à eux seuls la cause de chaque écart.

## Vérification et limites

Les [sept tests spécifiques](deep1b-ordered-rank-20261211/candidate/correctness-a5.json), comprenant l'intégration du constructeur réel et le refus d'un fichier tronqué, passent. Les [38 régressions sur l'hôte](deep1b-ordered-rank-20261211/tests/existing-regression-host/report.json) passent en 14,44 s ; les 17 tests purs du harness passent. Les configurations, sources, identités et preuves du constructeur sont liées au contrat.

Les essais précédents restent conservés : le premier associait un comparateur scalaire à une fixture dont la forme de retour était incorrecte ; le second a été remplacé après déplacement du contrôle d'identité avant les lectures mappées. Seule la bibliothèque finale identifiée ci-dessous a servi aux mesures. Le contrat exige un fichier immuable ; une troncature malveillante concurrente après le contrôle ponctuel d'identité reste hors de ce contrat.

Cette campagne ne qualifie pas encore l'ingestion ou les mises à jour/suppressions réelles avec a5 à cette échelle : le runner CRUD n'a pas été exécuté avant ces mesures. Elle ne mesure pas plusieurs clients, la distribution, ni un milliard de vecteurs 1024d. Le panel réutilisé permet une comparaison d'implémentations, sans constituer une nouvelle validation ANN indépendante. Le passage sous 400 ms reste à démontrer.

SHA-256 de la bibliothèque a5 : `33fea6062cb5d3b907de01bcb0bf8b0e3cb1888d4183c9902d87f44f5f41a7e3`.

SHA-256 du fichier auxiliaire : `d01ba137133068896f71c3162ce8e6420085cce709e67b279eeab6a0b7b2cf83`.

Le [manifest](deep1b-ordered-rank-20261211/manifest.json) lie les petites preuves sélectionnées et les lignes brutes, sans corpus, bibliothèque native ni fichier auxiliaire de 1,25 Go.

La sélection contient **63 fichiers, 1 553 674 octets**, hors manifest. SHA-256 du manifest : `5ae65aaae1db7f676c5960f4136ec65ae4f53c9e6dfad762cf9af4704a9005ac`.
