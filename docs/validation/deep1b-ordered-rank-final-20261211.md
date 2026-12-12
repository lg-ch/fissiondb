# DEEP1B — recherche filtrée et opérations live, résultat final du 11 décembre 2026

**Le candidat a7 atteint 315,250 ms en médiane et 436,528 ms au p95, avec un recall@10 de 98,59375 %. La cible de 400 ms au p95 reste manquée de 9,13 %.** Les résultats de recherche sont identiques à la référence. Le pic mémoire total est **2 694 914 048 octets**, sous le plafond autorisé de 4 Go, avec **quatre CPU disponibles pour le filtre de date et un seul thread pour l'ANN et les résiduels**. Le contrôle fonctionnel des modifications et suppressions a également réussi ; sa portée est détaillée ci-dessous.

## Ce qui a été réellement mesuré

La base figée contient **1 000 000 000 vecteurs DEEP de dimension 96**, servis sur **un NVMe de la GB10**. Les métadonnées catégorie/date/présence sont synthétiques ; il n'y a pas de BM25. Le panel, l'oracle exact et les paramètres **2 048 probes / 400 reranks / top-10** restent inchangés. Chaque passe utilise un cgroup neuf, sans swap, un client séquentiel, 16 échauffements fixes puis 64 validations. Les filtres de validation ne sont ni compilés ni exécutés en avance.

Le [contrat a7](deep1b-ordered-rank-final-20261211/a7/preparation/contract.json) fixe l'affinité aux CPU **5, 6, 7 et 8**, avec quota de **400 %**. Les **128 validations a7 ont effectivement utilisé quatre threads pour le calcul des rangs** ; contexte ANN et résiduels gardent un thread. Le budget du contexte est de **2 500 000 000 octets, mémoire partagée comprise**, celui du cache de listes de **268 435 456 octets**, et le plafond du cgroup de **4 000 000 000 octets**.

Le fichier auxiliaire de dates, construit une seule fois à partir des listes réelles, contient **1 250 144 256 octets**. Il encode les rangs de 365 dates en plans de bits ; sa mémoire déclarée, structures comprises, est **1 250 144 576 octets**. Le [constructeur](deep1b-ordered-rank-final-20261211/builder/report.json) vérifie 365 feuilles disjointes, 3 688 préfixes et 399 listes distinctes, couvrant 909 090 909 IDs ayant une date. Il termine en 48,706 s, avec un pic cgroup de 1 950 416 896 octets, hors recherche. Son contenu reste inchangé pour a5, a6 et a7.

Les grands fichiers existants ne sont ni recopiés ni supprimés. Le fichier auxiliaire est ouvert en lecture seule et lié aux identités de la base et des métadonnées. Le SHA intégral établi par le constructeur est réutilisé avec l'identité figée ; le harness ne recommence pas ce hash. La réserve d'admission disque passe de 50 à **48 Go** pour ces nouvelles campagnes, afin de permettre l'allocation de ce fichier ; les anciens contrats restent inchangés.

## Comparaison consolidée

| Version | CPU disponibles | Changement principal | Mesures | Médiane | p95 | Maximum | Débit séquentiel |
|---|---:|---|---:|---:|---:|---:|---:|
| A — native-a2 | 1 | Référence initiale | 128 | 911,657 ms | 1 508,679 ms | 1 601,007 ms | 1,0853 req/s |
| a5 | 1 | Plans de bits des rangs de date | 128 | 439,517 ms | 569,311 ms | 698,583 ms | 2,2196 req/s |
| a6 | 4 | Rangs parallèles, conservation des bitmaps denses, intersection dense dédiée | 128 | 384,904 ms | 504,078 ms | 549,142 ms | 2,6193 req/s |
| a7 | 4 | Intersection dense en place, réutilisant le stockage mutable | 128 | 315,250 ms | 436,528 ms | 478,413 ms | 3,1781 req/s |

Chaque ligne reprend deux passes sur **les mêmes 64 requêtes distinctes**. A, a5 et a6 sont des mesures antérieures réutilisées ; seules les 128 mesures a7 sont nouvelles dans la campagne finale. La comparaison est **non entrelacée**, sans contrôle des effets temporels équivalent à une ABBA. Le changement de budget CPU et les changements algorithmiques interdisent d'attribuer l'ensemble du gain au seul parallélisme. Le panel réutilisé n'est pas une nouvelle validation ANN indépendante. Les essais [a3](deep1b-filter-posting-cache-20261211.md) et [a4](deep1b-filter-fusion-20261211.md), y compris la régression a3, restent conservés.

Le recall@10 reste **98,59375 % dans les quatre versions**. Les audits vérifient les **IDs, bits des scores FP32, nombres de candidats, octets vectoriels et cardinalités** contre les références figées. L'écart maximal des scores retournés avec leur recomposition de contrôle est `3,42946374854e-7`. Le statut `pass` de l'[audit a7](deep1b-ordered-rank-final-20261211/a7/campaign/audit.json) valide ces contrôles ; il ne signifie pas que le p95 satisfait 400 ms. Le p95 utilise le rang `ceil(0,95 × n)`.

| Version | Pic RSS | Pic cgroup, cache et ouverture compris |
|---|---:|---:|
| A | 751 890 432 octets | 3 999 997 952 octets |
| a5 | 2 020 388 864 octets | 2 693 734 400 octets |
| a6 | 2 146 721 792 octets | 2 823 028 736 octets |
| a7 | 2 021 105 664 octets | 2 694 914 048 octets |

a7 ne présente **aucun OOM, OOM-kill, swap ni événement de pression `memory.events.max`**. La différence au plafond n'est pas une garantie de capacité pour plusieurs clients ou d'autres corpus. Les deux workers et le coordinateur ont terminé avec PID nul, `Result=success` et code zéro, selon le [contrôle réel des unités](deep1b-ordered-rank-final-20261211/a7/campaign/root-terminal-check.json).

## Ouverture, cache et diagnostic du p95

| Passe a7 | Médiane servie | p95 servi | Ouverture de l'index | Chargement/vérification des rangs | Ouverture totale | Éviction préalable |
|---|---:|---:|---:|---:|---:|---:|
| 1 | 313,873 ms | 433,966 ms | 0,367 s | 1,065 s | 1,432 s | 1,826 s |
| 2 | 317,569 ms | 436,528 ms | 0,370 s | 1,129 s | 1,499 s | 1,781 s |

L'éviction ciblée et `mincore` précèdent chaque ouverture. L'ouverture vérifie entièrement le fichier auxiliaire et en charge les pages avant les échauffements. Ces phases sont **hors latence servie et incluses dans la mémoire mesurée**. La latence servie inclut compilation du prédicat et recherche native ; diagnostics et écritures de preuves sont exclus. Le débit séquentiel inclut les écritures et contrôles entre requêtes.

La validation n'est pas un régime entièrement froid : elle réutilise le fichier de rangs chargé et les catégories échauffées. Une première occurrence de prédicat peut partager ces composants. Les 128 validations accélèrent chacune un groupe de date, sans repli. L'évaluation des rangs coûte une médiane de **48,414 ms** et un p95 de **52,114 ms**. Le compteur `logical_plane_bytes_upper_bound` est une borne logique nominale, pas une mesure du trafic physique ou des pages effectivement touchées.

Le [p95 réel regroupé](deep1b-ordered-rank-final-20261211/diagnostic-p95-final.json), au rang 122 sur 128, est la **requête 6261, position 126, passe 2**, à **436,528 ms**. Les phases non superposées de cette recherche sont :

| Phase | Temps |
|---|---:|
| Construction du filtre | 69,784 ms |
| Export du masque | 8,882 ms |
| Sélection des ancres | 2,925 ms |
| E/S vectorielles | 161,441 ms |
| Calcul des scores vectoriels | 189,096 ms |
| Reranking | 2,940 ms |
| Reste non attribué | 1,461 ms |

Le filtre représente **15,99 %** du temps servi ; les E/S et scores vectoriels en représentent **80,30 %**. À l'intérieur du filtre, compilation des intervalles, évaluation des rangs et intersection coûtent respectivement **0,017 ms, 47,493 ms et 8,340 ms** ; ces sous-phases ne doivent pas être ajoutées une seconde fois au total.

Pour cette même recherche, l'intersection coûtait 55,336 et 53,709 ms dans a6, contre 8,215 et 8,340 ms dans a7. Les latences servies passent de 504,078 / 503,258 ms à 433,966 / 436,528 ms. Le diagnostic conserve les huit lignes correspondantes A/a5/a6/a7, toutes identiques pour les IDs, bits des scores, candidats, cardinalité et position du journal. Cette comparaison est également non entrelacée ; les chronomètres situent le travail restant sans isoler tous les effets du matériel et du cache.

Le cache de catégories compte 128 hits, sans miss, éviction ou lecture de liste pendant les validations a7, après les 16 échauffements. Les plans de date continuent d'être évalués à chaque requête ; les lectures initiales du fichier auxiliaire restent comptées dans l'ouverture. Ces compteurs ne signifient donc pas une absence d'accès mémoire ou de travail de filtrage.

## Modifications, suppressions et persistance

Le [contrôle CRUD a7](deep1b-ordered-rank-final-20261211/crud/report.json) utilise la même base figée de 1 milliard et un overlay privé préexistant. Il réalise **huit mutations** : deux remplacements de métadonnées, trois changements de vecteur et métadonnées, deux suppressions et une insertion. **24 recherches de vérification** et les intentions/acquittements forment **45 lignes durables de journal de contrôle** ; ces 45 lignes ne sont pas 45 mutations.

Le contrôle couvre un cache désactivé puis froid et chaud, l'effacement et la restauration des métadonnées d'un ID de base, le déplacement d'un vecteur de base dans le filtre, et l'entrée/sortie d'un nouvel ID à la borne supérieure stricte de date. Chaque étape combine une recherche avec le prédicat large, sans liste d'IDs autorisés, et une recherche exacte des IDs ciblés. Les cardinalités attendues sont vérifiées après les acquittements.

L'ID de base **31** et le nouvel ID **1 000 000 163** sont supprimés ; leur lecture vectorielle est refusée après réouverture. L'ID de base **37** conserve son vecteur et ses métadonnées modifiés. Le retry de l'insertion renvoie le reçu d'origine sans ressusciter l'ID supprimé. Après `pack_live` et **réouverture normale**, compteurs, reçus et résultats restent cohérents. La cardinalité large revient à **454 545 461 IDs**. Les sources immuables restent inchangées, sans nouvelle copie massive ni lien dur.

Le pic RSS de ce contrôle est **1 941 954 560 octets**, le pic cgroup **2 873 008 128 octets**, sans OOM, swap ou pression au plafond. Le [service CRUD](deep1b-ordered-rank-final-20261211/crud/terminal.json) termine avec succès. Ce contrôle ne réingère pas le milliard de vecteurs, ne mesure pas le débit d'ingestion concurrente, et ne teste pas une reprise après crash : il valide les opérations décrites et leur persistance après fermeture normale. L'historique de 163 allocations live et six splits précédait ce contrôle ; il n'est pas compté comme une nouvelle mesure a7.

## Intégration produit et tests

L'[intégration optionnelle](deep1b-ordered-rank-final-20261211/product/applied-and-tested.json) est **appliquée après fermeture des workers de mesure et du contrôle CRUD**. `AnchorIndex` et le serveur HTTP acceptent le chemin des rangs, sa limite mémoire, le budget du cache et le nombre de threads de rangs. Les méthodes publiques de configuration imposent la fermeture des contextes avant reconfiguration ; les opérations usuelles d'insertion, mise à jour, métadonnées et suppression restent disponibles.

Les options du constructeur sont `ordered_rank_path`, `ordered_rank_memory_bytes`, `metadata_cache_bytes` et `ordered_rank_threads`, avec les quatre drapeaux CLI équivalents. Les valeurs par défaut gardent l'absence de fichier auxiliaire et de cache ; l'accélération requiert la sélection explicite de la bibliothèque native a7 validée. La [procédure de démarrage](ordered-rank-serving-20261211.md) donne les réglages et l'enveloppe mémoire. Aucun service HTTP sur le milliard de vecteurs n'a été démarré par cette intégration.

**Deux tests produit hôte passent en 1,48 s** : constructeur et configuration avant contexte, capacités natives explicites et anciens défauts, endpoints HTTP health/search/insert/update/metadata/delete, mutations avec contexte HTTP réutilisé, réouverture des données live, nettoyage après mauvais fichier auxiliaire et présence des quatre options dans l'aide CLI. Ces tests sur fixtures complètent le contrôle natif réel à 1 milliard ; ils ne sont pas un benchmark HTTP à cette échelle. Les sources Python antérieures et les versions appliquées sont conservées avec leurs SHA. La bibliothèque native mesurée et le fichier auxiliaire n'ont pas changé.

La bibliothèque native finale passe **neuf tests spécifiques**, **38 régressions hôte**, les contrôles d'intersection en place et de copie sur écriture sous AddressSanitizer, UndefinedBehaviorSanitizer et LeakSanitizer, ainsi que **33 échecs d'allocation injectés avec croissance mémoire détenue nulle**. Le harness passe 19 tests purs. L'essai LeakSanitizer non supporté dans le sandbox sous ptrace et la réussite ultérieure sur l'hôte sont tous deux conservés. Les [preuves natives](deep1b-ordered-rank-final-20261211/candidate/correctness-a7.json) détaillent la portée et les limites.

Les mesures utilisent un fichier auxiliaire immuable. Une troncature malveillante concurrente après le contrôle ponctuel d'identité reste hors contrat. Les résultats ne qualifient ni plusieurs clients concurrents sous 4 Go, ni la réplication, ni un système distribué, ni un milliard de vecteurs 1024d. Le résultat final est une amélioration mesurée de la recherche filtrée et un contrôle CRUD réussi ; **le p95 inférieur à 400 ms reste à atteindre**.

## Provenance

SHA-256 de la bibliothèque a7 : `b563bc9255c2ae755280beb7cebc60bdb9947b68693df172dda90b477fae9139`.

SHA-256 du fichier auxiliaire, identique pour a5/a6/a7 : `d01ba137133068896f71c3162ce8e6420085cce709e67b279eeab6a0b7b2cf83`.

Le [manifest](deep1b-ordered-rank-final-20261211/manifest.json) lie les contrats, lignes brutes, rapports, contrôles mémoire, preuves CRUD et intégration produit. Il conserve les versions antérieures des deux sources Python modifiées après les mesures, notamment le binding `AnchorIndex` utilisé par le benchmark. Les corpus, index, bibliothèques natives et le fichier auxiliaire de 1,25 Go sont exclus de la publication.

La sélection contient **137 fichiers  4 290 844 octets**  hors manifest. SHA-256 du manifest : `fc268bbbe8e2d7e5e6002192f8f959bc8b537169cecee1cc52c379fb08629a67`.
