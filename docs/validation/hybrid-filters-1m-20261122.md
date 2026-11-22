# BM25, métadonnées et recherche sémantique sur 1M MS MARCO

**Le trio fonctionne sous 1 Go total sur ce corpus, avec 98,59 à 99,84 %
d’accord RRF moyen pour les cinq filtres. Son coût lexical reste élevé :
384–686 ms de médiane avec réutilisation du cache, 821–3 831 ms lorsque SQLite
est évincé avant chaque requête.** Le témoin sans filtre reste à 206/221 ms.
Ces résultats portent sur la campagne ci-dessous ; ils ne constituent pas une
garantie de latence ni de pertinence pour un autre corpus.

Le test combine le BM25 natif exact, les filtres de métadonnées et la cascade
vectorielle immuable par l’API publique `TextIndex.hybrid_search`. Les mêmes
prédicats s’appliquent avant la sélection dans les deux branches. La référence
est une fusion RRF des deux top100 exacts, avec constante 60 et sortie top10.
L’accord avec cette référence à fenêtres finies ne mesure pas, à lui seul, la
pertinence RAG pour des utilisateurs.

## Corpus, identité et métadonnées

Le corpus contient **1 000 000 passages MS MARCO, en dimension 1024**. Les IDs
locaux `0..999999` alignent les textes, vecteurs float16, résidus et métadonnées.
L’alignement a été vérifié dans la [campagne précédente](bm25-hybrid-1m-20261122.md).
Les **200 000 cellules sont héritées de l’index 113M** : ce n’est pas un index
1M reconstruit avec un nombre de représentants proportionné à sa taille.

Les 16 requêtes de calibration et 64 de validation de la dernière campagne
non filtrée sont réutilisées, avec leur partition et leurs embeddings inchangés.
Les prédicats sont nouveaux et déterministes, mais les 64 requêtes ne sont pas
un nouveau panel indépendant de toute l’étude antérieure. Aucun résultat de
validation filtrée ne sert à choisir un budget. Les quelques jugements humains
présents dans le sous-ensemble ne suffisent pas à établir une qualité RAG générale.

Une nouvelle copie privée de `lexical-layouts/compact.db` reçoit **trois champs
synthétiques**, indépendants des textes, embeddings et jugements. Les vecteurs
et la cascade restent des liens vers les sources immuables. La migration hors
ligne fait passer le schéma SQLite de 1 à 2 et les générations texte/BMW de
3911 à **3912**, dans une seule transaction. Elle ne retokenise aucun texte et
ne reconstruit aucun posting. Tous les enregistrements des tables texte,
FTS/BMW, DF et tails, ainsi que les sept millions d’anciennes lignes de
métadonnées, ont le même hachage avant et après. Chaque nouvelle valeur SQL
et sa présence sont vérifiées contre les colonnes brutes ; les hashes des
sources restent identiques.

| Champ | Représentation | Construction |
|---|---|---|
| `bench_group2` | catégorie uint32, labels `g0` et `g1` | `splitmix64(id XOR seed) % 2` |
| `bench_group100` | catégorie uint32, labels `g0` à `g99` | `splitmix64(id XOR seed) % 100` |
| `bench_published_at` | timestamp int64, microsecondes UTC | 2020-01-01 UTC + un bucket de minutes parmi 1 000 000 |

Les graines hexadécimales sont respectivement `a24baed4963ee407`,
`9fb21c651e98df25` et `c13fa9a902a6328f`. La présence de la date utilise
`91e10da5c79e7b1d` : `splitmix64(id XOR seed) % 100 != 0`. Il y a **989 983
dates présentes**. Les absences sont signalées par une colonne de présence
uint8 ; leur valeur brute zéro est ignorée et aucune ligne SQL ordonnée n’est
créée. Les catégories sont toutes présentes ; leur sentinelle réservée est
`UINT32_MAX`. Les fichiers sont little-endian, avec un mapping complet des
labels vers les codes.

Chaque ID de requête fixe ses catégories et ses bornes via les huit premiers
octets little-endian de SHA256 de `fission-filter-v1:QUERY_ID`. Le mélange des
bornes larges utilise la graine `d1b54a32d192ed03`. Les intervalles de dates sont
**semi-ouverts**, `gte` en bas et `lt` en haut, sans conversion en flottant.
Les formules complètes et les graines sont publiées dans `fields.json` et
`prepare_filtered.py` ; les prédicats et les hashes des ensembles admissibles
sont figés dans `cases.json`.

| Cas | Prédicat | Nombre admissible selon la requête |
|---|---|---:|
| `unfiltered` | aucun filtre | 1 000 000 |
| `cat50` | une valeur de `bench_group2` | 499 728–500 272 |
| `cat1` | une valeur de `bench_group100` | 9 807–10 192 |
| `date1` | intervalle de 10 000 minutes | 9 689–10 144 |
| `date01` | intervalle de 1 000 minutes | 939–1 056 |
| `cat_and_date` | `cat50` ET le même intervalle que `date1` | 4 752–5 088 |

## Références exactes et calibration

Les **480 couples requête/prédicat** ont une référence exhaustive. Le calcul
dense parcourt les 1M vecteurs et applique des masques issus des fichiers bruts,
indépendants des encodeurs SQL et natifs du moteur. Il recalcule aussi le nombre
et le SHA256 des IDs admissibles, triés et encodés en uint32 little-endian.
Le score est `dot(requête normalisée, vecteur float16 stocké)` sans renormaliser
les documents. Le GPU utilise FP32 cuBLAS **PEDANTIC**, TF32 désactivé ; le
contrôle ponctuel indépendant en float64 observe un écart maximal de
`4,474804e-7`.

L’oracle lexical exécute FTS5 sur la base entière avec un ensemble admissible
indépendant en table temporaire. Il conserve les statistiques BM25 **globales
au million de documents** (`N`, DF et longueur moyenne), puis filtre avant
top100. Il ne recalcule pas l’IDF sur le sous-ensemble. La fusion des listes
exactes produit le top10 RRF de référence. Pour chaque recherche mesurée, on
vérifie séparément les IDs et scores BM25, les filtres dans les deux branches,
le calcul RRF sur les listes retournées et le recall dense@10/@100 ainsi que
l’accord RRF@10 avec la référence.

La calibration fixe un pool de 16 000 affectations, 2 000 reranks exacts et
des fenêtres lexicales/vectorielles de 100/100. Les seules cellules explorées
testées sont `24576, 49152, 98304, 200000`, dans cet ordre, avec une cible
moyenne RRF@10 de 98 % sur les **16 requêtes de calibration uniquement**.
Le témoin sans filtre reste à 24 576 cellules. Le premier budget satisfaisant
la règle est figé par cas avant les recherches de validation.

Un timeout lexical est censuré, jamais converti en résultat vide réussi. Le
délai est de 10 s en calibration et 30 s en validation. Toute erreur ou au moins
quatre timeouts sur les seize requêtes laisse le cas explicitement non validé.
Les agrégats distinguent les recherches terminées et l’ensemble des recherches,
avec contribution de qualité nulle pour les échecs censurés. Aucun cas ni point
lent ne disparaît d’une moyenne de réussite.

## Mesures et modes d’I/O réels

Chaque worker est limité à **CPU17**, un thread de calcul, **1 000 000 000 octets
de mémoire totale** et aucun swap. Le plafond effectif arrondi aux pages est
999 997 440 octets. Le cache SQLite configuré est de 32 Mio, réparti entre
l’écriture et quatre lecteurs. Les compteurs incluent la mémoire privée, le
cache système chargé au cgroup, les colonnes brutes de l’oracle et
l’instrumentation. Ouverture, initialisation et demandes d’éviction sont
mesurées séparément de la latence de l’appel public.

Les vecteurs et résidus utilisent **O_DIRECT**, vérifié sur les descripteurs
réellement ouverts en lecture seule. Les trois colonnes de métadonnées utilisent
le chemin **buffered/asynchrone**, déjà validé dans les campagnes
[catégories](cascade-category-speed-113m-20261119.md) et
[intervalles](cascade-ranges-113m-20261122.md). Les modes sont enregistrés et
contrôlés : il ne s’agit pas d’une mesure entièrement O_DIRECT.

Avant chaque worker, `POSIX_FADV_DONTNEED` est demandé sur les fichiers privés,
les colonnes et les fichiers vectoriels afin de limiter l’héritage de pages
chargées dans un autre cgroup. Le sidecar de checksums des pages de préfixes
est présent et utilisé par les recherches filtrées ; le témoin sans filtre
conserve son lecteur vectoriel habituel. Ensuite :

- **Retained** : réutilisation du cache borné, sans éviction volontaire par
  requête ; cela ne signifie pas que toute la base est chaude.
- **Evicted** : `shrink_memory` sur les connexions SQLite et
  `POSIX_FADV_DONTNEED` sur `text.db` avant chaque requête. **Seul le cache
  SQLite est évincé par requête**, y compris ses tables de métadonnées ; le cache
  des colonnes natives de métadonnées peut être réutilisé dans les deux régimes
  et reste compté dans le plafond. Les caches matériels
  du SSD ne sont pas purgés.

Chaque cas admis reçoit quatre passes de 64 requêtes : retained, evicted,
evicted, retained. L’ordre des cas alterne ; le mélange des requêtes utilise
la graine 221126. Cela donne au maximum 1 536 recherches de validation si les
six cas sont admis. Le contrôleur conserve les mesures brutes, les erreurs,
les délais dépassés, les snapshots d’activité, les ressources et les sources
figées. Les médianes/p95, lectures physiques et mémoire sont publiés
avec le nombre exact de recherches terminées.

## Coût de préparation et incidents conservés

La préparation privée réussie prend **185,79 s** : copie bornée 17,44 s,
transaction de métadonnées 29,06 s et colonnes natives/checksums 6,31 s ; le
reste comprend les preuves intégrales et contrôles. Son pic RSS est
**499,45 Mo** et son pic cgroup **999 997 440 octets**, cache compris, sans OOM
ni swap. La taille du SQLite reste 3 136 802 816 octets. Les colonnes natives
occupent environ 47,62 Mo et leur mémoire résidente déclarée 22,40 Mo ; le
sidecar ajoute 1,11 Mo. Ce coût de préparation n’est pas une latence de recherche.

Une première copie a été tuée par OOM à cause de l’accumulation des pages sales.
Son journal et sa copie partielle sont conservés. Le helper privé a été corrigé
pour synchroniser puis demander l’éviction des deux fichiers tous les **32 Mio** ;
la deuxième tentative utilise le même plafond et un journal distinct.

La préparation des références réussie prend **143,07 s**, avec un pic cgroup
de **722,33 Mo** sous un plafond séparé de 8 Go, sans swap. Une première tentative
d’oracle FTS5 utilisant `rowid IN (...)` a dépassé son délai et reste archivée
dans `truth-in-rowid-failed-20261122`. La formulation de l’oracle a été remplacée
par `EXISTS` sur la clé primaire des IDs temporaires, afin de conserver un flux
MATCH unique. Cette correction touche le générateur de vérité terrain, **pas
le moteur mesuré**. Ces deux tentatives échouées ne sont pas masquées ni
incorporées aux temps des recherches réussies.

## Résultats de validation

Les **1 536 recherches de validation** et les **128 recherches de calibration** ont terminé sans erreur ni timeout. Les 24 passes ont des IDs, scores et compteurs algorithmiques non temporels identiques pour chaque couple requête/filtre. BM25 correspond exactement à sa GT filtrée ; les 1 536 fusions RRF sont recalculées indépendamment et exactes. Les six cas sont conservés, sans exclusion de requête lente.

Les chiffres ci-dessous agrègent **deux passes de 64 requêtes par régime**, soit 128 temps et 64 requêtes distinctes par ligne/régime. Les p95 utilisent une interpolation linéaire des rangs. Les qualités sont des moyennes sur les 64 requêtes, identiques dans les quatre passes.

| Cas | Cellules demandées | Cache réutilisé : médiane / p95 (ms) | SQLite évincé : médiane / p95 (ms) | Accord RRF@10 moyen |
|---|---:|---:|---:|---:|
| Sans filtre | 24,576 | 206.5 / 260.4 | 220.7 / 274.6 | 97.6562 % |
| Catégorie ≈50 % | 24,576 | 383.9 / 604.5 | 1689.1 / 2720.2 | 98.7500 % |
| Catégorie ≈1 % | 24,576 | 489.0 / 871.9 | 3151.7 / 3958.7 | 99.8438 % |
| Dates ≈1 % | 24,576 | 414.0 / 626.7 | 820.8 / 1040.6 | 98.5938 % |
| Dates ≈0,1 % | 49,152 | 545.3 / 809.5 | 954.6 / 1207.9 | 99.0625 % |
| Catégorie ET dates ≈0,5 % | 49,152 | 686.2 / 994.8 | 3831.0 / 4677.4 | 99.8438 % |

Le palier est choisi uniquement sur les 16 calibrations. Les cinq cas filtrés dépassent la cible de 98 % en validation ; **le témoin ne l’atteint pas**, avec 97,6563 % malgré 99,375 % en calibration. Les moyennes ne sont pas des garanties par requête :

| Cas | Recall dense@10 | Recall dense@100 | Minimum RRF@10 par requête | Requêtes RRF <95 % /64 |
|---|---:|---:|---:|---:|
| Sans filtre | 99.0625 % | 98.0781 % | 60 % | 10 |
| Catégorie ≈50 % | 99.6875 % | 98.6562 % | 80 % | 6 |
| Catégorie ≈1 % | 100.0000 % | 99.9688 % | 90 % | 1 |
| Dates ≈1 % | 99.3750 % | 98.9062 % | 80 % | 8 |
| Dates ≈0,1 % | 100.0000 % | 99.1875 % | 80 % | 5 |
| Catégorie ET dates ≈0,5 % | 99.8438 % | 99.8125 % | 90 % | 1 |

### Démarrage et pointes conservés

La première requête de chaque passe retained reste froide après l’éviction initiale et **fait partie des 64**. Les p95 ne montrent pas toutes les pointes :

| Cas | Maximum cache réutilisé (ms) | Maximum SQLite évincé (ms) |
|---|---:|---:|
| Sans filtre | 384.5 | 306.5 |
| Catégorie ≈50 % | 3105.3 | 3265.3 |
| Catégorie ≈1 % | 3926.3 | 8834.7 |
| Dates ≈1 % | 979.7 | 3238.1 |
| Dates ≈0,1 % | 1160.2 | 1332.9 |
| Catégorie ET dates ≈0,5 % | 4658.6 | 4764.4 |

Le maximum de 8 834,7 ms concerne `2005861`, catégorie 1 %, lors du premier passage évincé ; la même requête coûte 3 438,2 ms au second. Les résultats et les 583 479 296 octets physiques lus sont identiques. Pour `1133169`, dates 1 %, on observe 1 038,0 puis 3 238,1 ms, également avec mêmes lectures physiques. Ces variations restent dans les distributions ; leur cause ponctuelle n’est pas isolée. Il serait abusif d’en déduire une garantie p99 à partir des médianes.

### Décomposition observée

Les médianes de phases ne s’additionnent pas exactement à la médiane totale. Les lectures physiques proviennent de `/proc/self/io` autour de l’appel public ; elles comprennent les deux branches et les métadonnées.

| Cas | BM25 médiane réutilisé / évincé (ms) | Vectoriel médiane réutilisé / évincé (ms) | Lectures physiques moyennes réutilisé / évincé (Mo) |
|---|---:|---:|---:|
| Sans filtre | 26.0 / 37.2 | 178.0 / 178.1 | 104.8 / 112.2 |
| Catégorie ≈50 % | 137.2 / 1442.8 | 248.2 / 247.9 | 152.2 / 325.2 |
| Catégorie ≈1 % | 291.0 / 2963.2 | 188.0 / 187.7 | 151.5 / 518.6 |
| Dates ≈1 % | 234.0 / 644.5 | 176.8 / 176.4 | 63.0 / 110.2 |
| Dates ≈0,1 % | 323.9 / 738.3 | 238.2 / 238.1 | 17.9 / 67.4 |
| Catégorie ET dates ≈0,5 % | 413.4 / 3548.9 | 291.1 / 291.0 | 72.6 / 498.9 |

Le surcoût principal se trouve dans la branche lexicale. Suivant le filtre,
elle vérifie environ 1 952 à 8 657 lots SQL de métadonnées par requête en moyenne,
avec au plus 128 IDs par lot. Le WAND élague aussi moins de blocs lorsqu’il
cherche un top100 parmi les admissibles. Ces compteurs localisent le travail ;
il n’y a pas de chronomètre isolant chaque lot SQL, donc toute la durée BM25
ne doit pas être attribuée aux seuls appels SQL.

Les budgets de probes identiques ne signifient pas des lectures identiques.
Dans ce sous-index hérité, le témoin demande 24 576 routes mais ne lit en moyenne
qu’environ 16 800 cellules non vides. Le routage filtré écarte les cellules
inadmissibles avant son heap : `cat50` remplit les 24 576 probes avec des cellules
non vides. Ses préfixes moyens passent ainsi d’environ 69,9 à 102,5 Mo.

`cat1` visite toutes les quelque 15 648 cellules admissibles : environ 727 601
affectations sont décodées, puis 20 016 sont scorées. Le pool de 16 000 se disperse
sur environ 12 083 lectures de suffixes, contre 4 686 pour le témoin ; leurs
volumes moyens passent de 20,8 à 56,6 Mo. Le stockage vectoriel reste en O_DIRECT.

Pour les dates rares, peu de résidus passent le filtre, mais il faut encore
examiner de nombreuses cellules. Le compteur `score_ms` vectoriel comprend aussi
la préparation des poids, des masques et des checksums ; ce n’est pas un temps
pur de calcul SIMD sur les résidus. Ces observations ne justifient donc ni une
régression supposée du kernel ni une simple règle fondée sur le nombre de
candidats finaux.

La prochaine optimisation à évaluer est le chemin de filtrage lexical : réduire
les vérifications SQL répétées au moyen de listes ou bitmaps admissibles bornés
en mémoire. **Aucun gain de cette piste n’est mesuré dans cette campagne.**

### Mémoire, ouverture et activité

Le maximum RSS observé après une recherche est **374 149 120 octets (374,15 Mo)**.
Le pic RSS de toute la vie d’un worker est **484 405 248 octets (484,41 Mo)**,
atteint lors de l’ouverture. Le pic du cgroup est **999 997 440 octets**, cache
système facturé au groupe inclus ; aucun swap, aucun OOM et aucun processus tué.
Certains cas atteignent effectivement le plafond et subissent de la récupération
de cache (`memory.events.max`, jusqu’à 1 123), ce qui ne doit pas être décrit
comme une marge mémoire libre.

Sur les 24 ouvertures : SQLite prend 1,80–3,90 ms, la cascade avec ses trois
colonnes 348,55–390,72 ms, l’initialisation lexicale 4,25–4,57 ms. L’éviction
initiale prend 5,41–74,55 ms. Ces coûts sont exclus des latences du tableau.
Les maxima mémoire d’ouverture sont, eux, bien inclus.

Les recherches s’exécutent sur la GB10 ARM, CPU17, stockage local
`/dev/nvme0n1p2` (ext4). Les [faits matériels enregistrés](hybrid-filters-1m-20261122/hardware.json)
indiquent une fréquence maximale configurée de 3,9 GHz et le gouverneur
`performance` ; ce n’est pas une mesure de la fréquence effective par requête.
Aucun autre benchmark n’a été identifié dans les snapshots et traces d’activité.
La console et le bureau restent actifs : environ 0,275 cœur de charge desktop
observée en moyenne, avec des pointes à deux cœurs et 96,42 Mo d’écritures
observées. Le SSD est entre 50,85 et 57,85 °C. Il n’y a donc pas de revendication
d’exclusivité absolue de la machine.

Les lignes de bilan `systemd-run` affichent parfois un pic mémoire incohérent
de quelques centaines de Kio. Les chiffres publiés viennent des lectures directes
persistées de `memory.peak`, `memory.stat`, `/proc/self/status` et `getrusage`,
revérifiées par l’audit.

### Preuves archivées

- [Synthèse vérifiée](hybrid-filters-1m-20261122/summary.json), [configuration figée](hybrid-filters-1m-20261122/configuration.json) et [contrôleur terminé](hybrid-filters-1m-20261122/controller-summary.json).
- [Audit indépendant de qualité](hybrid-filters-1m-20261122/quality-audit.json) : GT, fusion, 1 152 comparaisons entre répétitions et compteurs non temporels.
- [Audit des ressources et de l’activité](hybrid-filters-1m-20261122/resource-audit.json) : 32 workers, plafonds, modes I/O et contexte de la machine.
- [Archive des mesures, références, sources et incidents](hybrid-filters-1m-20261122/evidence.tar.gz), accompagnée du [manifeste SHA256](hybrid-filters-1m-20261122/archive-manifest.json). Les gros corpus/SQLite et copies partielles restent hors Git ; leurs identités et preuves sont archivées.
- [78 tests de protocole réussis](hybrid-filters-1m-20261122/tests.txt). Aucun source du moteur de production n’a été modifié pour obtenir ces résultats.

## Fichiers et reproduction

Le runtime privé est
`/home/chatelet/fission-hybrid-filters-1m-20261122`. Les preuves consultables sont
le [manifeste de préparation](/home/chatelet/fission-hybrid-filters-1m-20261122/report.json),
les [champs](/home/chatelet/fission-hybrid-filters-1m-20261122/fields.json),
les [prédicats](/home/chatelet/fission-hybrid-filters-1m-20261122/cases.json),
les [références exactes](/home/chatelet/fission-hybrid-filters-1m-20261122/truth/reference.json)
et le [plan de mesure](/home/chatelet/fission-hybrid-filters-1m-20261122/results/plan.json).
Les SHA256 des sources et des deux bibliothèques natives figurent dans les
manifestes ; le contrôleur en conserve une copie figée avec les mesures.

Les scripts versionnés sont
[prepare_filtered.py](../../experiments/lexical_cascade/prepare_filtered.py),
[filtered_truth.py](../../experiments/lexical_cascade/filtered_truth.py),
[bench_filtered.py](../../experiments/lexical_cascade/bench_filtered.py),
[measure_filtered.py](../../experiments/lexical_cascade/measure_filtered.py) et
[summarize_filtered.py](../../experiments/lexical_cascade/summarize_filtered.py).
Ils refusent l’écrasement d’une campagne existante. Pour reproduire, choisir
un nouveau répertoire et exécuter successivement, depuis le dépôt et avec
les sources préparées disponibles :

```bash
study=/home/chatelet/fission-hybrid-filters-1m-reproduction
systemd-run --user --wait --pipe --collect --unit=fission-filter-prepare-repro \
  -p MemoryMax=1000000000 -p MemorySwapMax=0 -p AllowedCPUs=17 \
  --working-directory="$PWD" /usr/bin/python3 -u \
  experiments/lexical_cascade/prepare_filtered.py \
  --source-study /home/chatelet/fission-bm25-cascade-1m-20261122 --output "$study"
systemd-run --user --wait --pipe --collect --unit=fission-filter-truth-repro \
  -p MemoryMax=8000000000 -p MemorySwapMax=0 -p AllowedCPUs=17 \
  --working-directory="$PWD" /usr/bin/python3 -u \
  experiments/lexical_cascade/filtered_truth.py --study "$study"
python3 experiments/lexical_cascade/measure_filtered.py \
  --study "$study" --output "$study/results" \
  --native-library "$study/bmw-native.so" --cascade-library "$study/cascade256.so"
```

Ne pas lancer une reproduction pendant une autre campagne lourde. Les commandes
de référence nécessitent le GPU pour la vérité terrain, mais les recherches
chronométrées sont effectuées sur CPU.
