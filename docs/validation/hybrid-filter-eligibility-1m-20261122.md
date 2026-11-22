# Admissibilité préparée une fois pour le BM25 filtré

**Le filtrage préparé en C réduit les médianes hybrides de 26 à 51,5 % avec
cache réutilisé, et de 15,3 à 92,2 % avec SQLite évincé, sur les cinq filtres
testés.** Les 3 072 recherches conservent exactement les IDs et scores lexicaux,
vectoriels et RRF. Le pic total du candidat est de **799,74 Mo**, cache système
compris, sans OOM ni swap. Les dates restent coûteuses lorsque SQLite est évincé.

## Changement mesuré

Le BM25 natif peut construire une fois l'ensemble des documents admissibles,
puis tester l'appartenance directement en C. Il remplace ainsi les milliers de
lots SQL de vérification observés dans la
[campagne hybride filtrée précédente](hybrid-filters-1m-20261122.md).
Les scores BM25, leurs statistiques globales, les budgets vectoriels et la fusion
RRF restent identiques. Les filtres s'appliquent avant le top100 dans les deux
branches ; le texte ne devient pas un prédicat obligatoire pour le vectoriel.

Les groupes de catégories utilisent l'index couvrant existant
`metadata_by_key(key,doc_id)`. Les groupes ordonnés réutilisent exactement les
bornes BLOB int64/float64/timestamp et parcourent `ordered_values`. Il n'y a pas
de nouvel index de dates, de modification des données ni de migration du schéma.
Les alternatives d'un champ sont unies, les champs sont intersectés dans le
même snapshot SQLite que les postings. Les doublons de tags ne changent pas
l'ensemble. Le bitmap est libéré à la fin de chaque requête.

Le budget additionnel est de **32 Mio par requête active** pour tous les tableaux
d'admissibilité. Un bitmap est dimensionné sur le maximum des IDs vivants, pas
sur le nombre de documents ; un second bitmap temporaire sert aux intersections.
Sur les IDs 0..999999, cela représente 125 000 ou 250 000 octets. Un seul groupe
avec IDs très clairsemés peut utiliser une liste uint32 triée en place. Les
intersections clairsemées et dépassements du budget reviennent au filtrage SQL
exact précédent : aucune troncature d'ensemble admissible.

Une garde fixée avant le pilote évite une préparation disproportionnée pour
les mots rares. Si le corpus contient au moins 4 096 documents et que la somme
des DF uniques en OR, ou leur minimum en AND, est au plus 1 024, le moteur garde
les vérifications à la demande. Les autres allocations natives, les statements
et caches SQLite restent supplémentaires ; le cgroup impose la limite totale.
L'ancien protocole natif à trois arguments reste compatible. Le nouveau
protocole ajoute les flux de filtres et leurs compteurs.

## Protocole et comparabilité

Le corpus et les références sont ceux de la campagne précédente : **1M passages
MS MARCO en 1024 dimensions**, métadonnées synthétiques indépendantes et
**200 000 cellules héritées de l'index 113M**. Ce n'est pas un index 1M reconstruit
proportionnellement. Il ne s'agit ni d'une preuve de performance BM25 à 100M,
ni d'une mesure de pertinence RAG humaine.

Les six cas, leurs prédicats, les 64 requêtes de validation et les références
exactes sont réutilisés. Aucun budget n'est recalibré : 24 576 cellules, sauf
dates 0,1 % et catégorie ET dates à 49 152 ; pool 16 000, 2 000 reranks exacts,
fenêtres 100/100, RRF60 et sortie top10. C'est une mesure de vitesse à qualité
inchangée sur un panel historique, pas une nouvelle validation indépendante du
choix de ces budgets.

Chaque variante utilise ses sources Python et sa bibliothèque native figées.
Le témoin provient des sources et binaires de la campagne précédente ; la
cascade vectorielle, les helpers de mesure, SQLite et tous les fichiers de
données sont communs. Seuls `text.py`, `_text_bmw_native.py`, `_ordered_meta.py`
et `text_bmw_native.c` changent. Les ouvertures sont séparées de la latence ;
**compilation du prédicat, préparation des bitmaps, leurs I/O et intersection
font partie du temps de recherche**.

Sur GB10, CPU17, un thread de calcul, chaque worker a un plafond total de
1 000 000 000 octets, arrondi à **999 997 440**, sans swap. Les vecteurs et résidus
restent en lecture seule avec O_DIRECT ; les colonnes de métadonnées vectorielles
restent buffered/asynchrones avec le lecteur de pages optimisé. Le cache SQLite
configuré est de 32 Mio répartis entre cinq connexions. Le cgroup compte aussi
le cache de fichiers et l'instrumentation.

Chaque worker demande l'éviction initiale des fichiers. Le régime retained
réutilise ensuite le cache borné ; il ne garantit pas une base entièrement
chaude et sa première requête est conservée. Le régime evicted vide les caches
SQLite et demande l'éviction de `text.db` avant chaque requête ; les colonnes
natives ne sont pas évincées entre requêtes. Les caches matériels du SSD ne
sont pas purgés.

Le pilote utilise 16 requêtes de calibration sur trois cas, les deux régimes
et les deux variantes : **192 recherches**. La validation couvre six cas,
deux régimes, ordre témoin/candidat/candidat/témoin, 64 requêtes par passe :
**3 072 recherches**, soit 128 temps par cas/régime/variante. Toutes les requêtes,
erreurs et pointes sont conservées. Les sources, fichiers immuables, descripteurs
et chargements Python sont contrôlés, ainsi que les IDs/scores des trois listes
et tous les compteurs vectoriels hors temps.

Entre pilote et validation, seul un correctif d'ouverture du pont Python est
ajouté : charger une ancienne bibliothèque après une nouvelle sur la même
connexion remet à zéro sa capacité optionnelle. Il ne modifie ni le kernel ni
la recherche ; un test le couvre. La bibliothèque C et les budgets sont identiques.

## Résultats mesurés

Les **48 passes et 3 072 recherches** sont terminées sans erreur ni timeout.
Chaque ligne ci-dessous regroupe deux passes de 64 requêtes par variante,
soit 128 temps et 64 requêtes distinctes. Les p95 sont interpolés linéairement.
Les 2 688 comparaisons à la première occurrence vérifient les trois listes
d’IDs/scores et tous les compteurs vectoriels hors temps. BM25 est aussi
vérifié contre son oracle exact et RRF recalculé indépendamment.

### Cache réutilisé

| Cas | Témoin médiane / p95 (ms) | Candidat médiane / p95 (ms) | Baisse de la médiane |
|---|---:|---:|---:|
| Sans filtre | 206.73 / 261.83 | 207.11 / 261.21 | Témoin de variabilité |
| Catégorie ≈50 % | 419.22 / 918.67 | 310.30 / 386.58 | 26.0 % |
| Catégorie ≈1 % | 479.90 / 698.10 | 232.88 / 300.77 | 51.5 % |
| Dates ≈1 % | 414.68 / 600.66 | 276.47 / 363.77 | 33.3 % |
| Dates ≈0,1 % | 538.17 / 804.66 | 337.33 / 431.01 | 37.3 % |
| Catégorie ET dates ≈0,5 % | 686.76 / 998.79 | 424.19 / 523.00 | 38.2 % |

### SQLite évincé avant chaque requête

| Cas | Témoin médiane / p95 (ms) | Candidat médiane / p95 (ms) | Baisse de la médiane |
|---|---:|---:|---:|
| Sans filtre | 239.75 / 704.16 | 221.79 / 287.32 | Témoin de variabilité |
| Catégorie ≈50 % | 1686.17 / 2702.67 | 455.71 / 528.16 | 73.0 % |
| Catégorie ≈1 % | 3146.78 / 3910.22 | 243.94 / 328.02 | 92.2 % |
| Dates ≈1 % | 811.57 / 1023.18 | 687.58 / 785.46 | 15.3 % |
| Dates ≈0,1 % | 952.63 / 1189.19 | 747.86 / 850.82 | 21.5 % |
| Catégorie ET dates ≈0,5 % | 3829.96 / 4675.32 | 964.70 / 1046.60 | 74.8 % |

Le témoin sans filtre retained reste stable, **206,73 → 207,11 ms**. Le témoin
evicted contient des pauses affectant aussi son lecteur vectoriel inchangé :
sa médiane vectorielle est 182,57 → 178,23 ms, mais son p95 531,56 → 187,32 ms.
**Le gain apparent de ce témoin ne doit pas être attribué au filtrage.**
Le témoin catégorie 50 % retained comporte également des pauses vectorielles
(p95 709,79 → 259,38 ms). Les p95 globaux sont publiés sans retirer ces points,
mais toute leur différence ne constitue pas un gain isolé de l’algorithme.

### Qualité et travail lexical

| Cas | Accord RRF@10, identique | BM25 retained, témoin → candidat (ms) | BM25 evicted, témoin → candidat (ms) |
|---|---:|---:|---:|
| Sans filtre | 97.6562 % | 25.98 → 26.26 | 52.02 → 38.02 |
| Catégorie ≈50 % | 98.7500 % | 137.47 → 62.44 | 1438.32 → 206.62 |
| Catégorie ≈1 % | 99.8438 % | 290.16 → 43.04 | 2957.76 → 55.36 |
| Dates ≈1 % | 98.5938 % | 232.42 → 91.03 | 628.36 → 501.44 |
| Dates ≈0,1 % | 99.0625 % | 325.11 → 101.02 | 732.69 → 510.22 |
| Catégorie ET dates ≈0,5 % | 99.8438 % | 414.59 → 128.18 | 3537.19 → 672.61 |

Cet accord porte sur la fusion des deux top100 exacts, pas sur des jugements
humains de pertinence. Les requêtes faibles et minima de la campagne précédente
restent inchangés ; aucune amélioration de qualité n’est revendiquée. Les médianes
de phases ne s’additionnent pas nécessairement à la médiane totale.

Pour chaque filtre, **63 des 64 requêtes utilisent le bitmap** ; `2032626`
conserve le filtrage exact par lots grâce à la garde pour termes rares. Les
allocations mesurées sont 125 000 octets par groupe simple et 250 000 octets
pour catégorie ET dates ; le repli rare ne prépare aucun tableau. La préparation
reste dans les temps publiés : elle coûte encore environ **450 ms** pour les
dates seules évincées et **617 ms** pour catégorie ET dates évincées.

| Cas | Lectures physiques moyennes evicted, témoin → candidat (Mo) |
|---|---:|
| Sans filtre | 112.18 → 112.18 |
| Catégorie ≈50 % | 325.18 → 164.50 |
| Catégorie ≈1 % | 518.57 → 151.13 |
| Dates ≈1 % | 110.19 → 110.83 |
| Dates ≈0,1 % | 67.40 → 65.65 |
| Catégorie ET dates ≈0,5 % | 498.91 → 125.52 |

Les I/O et candidats vectoriels sont identiques. La forte baisse des lectures
des catégories provient donc du chemin lexical. Pour les dates seules, les
octets changent peu : le parcours unique et la suppression des vérifications
répétées réduisent le temps, mais le scan de la table ordonnée reste présent.

### Mémoire, ouverture et pointes

| Ressource maximale mesurée | Témoin | Candidat |
|---|---:|---:|
| RSS échantillonné en recherche | 372.64 Mo | 372.38 Mo |
| Pic RSS, ouverture comprise | 485.99 Mo | 485.99 Mo |
| Total cgroup, cache système compris | 1000.00 Mo | 799.74 Mo |

Ces maxima ne sont pas tous simultanés et ne doivent pas être additionnés.
Le plafond total est resté 999 997 440 octets, avec zéro OOM et zéro swap.
Les pics de cgroup et RSS proviennent des compteurs noyau enregistrés ; les
résumés de fin de `systemd-run` affichant parfois quelques centaines de ko
ne sont pas utilisés comme mesures de la mémoire du worker.

Témoin : ouverture texte 5.61–7.81 ms, ouverture cascade 352.10–643.57 ms, initialisation lexicale 4.21–4.62 ms, éviction initiale 5.98–68.86 ms.
Candidat : ouverture texte 5.69–8.62 ms, ouverture cascade 338.15–396.70 ms, initialisation lexicale 4.03–4.28 ms, éviction initiale 5.79–70.25 ms.

Ces phases restent hors latence de recherche, mais leur mémoire est incluse.
Toutes les premières requêtes retained après éviction initiale restent dans
les distributions, soit 24 recherches froides. Les maxima complets sont :

| Cas | Maximum retained, témoin → candidat (ms) | Maximum evicted, témoin → candidat (ms) |
|---|---:|---:|
| Sans filtre | 280.40 → 274.90 | 976.98 → 320.94 |
| Catégorie ≈50 % | 3057.69 → 494.47 | 8795.34 → 570.81 |
| Catégorie ≈1 % | 3914.31 → 334.43 | 4106.52 → 364.36 |
| Dates ≈1 % | 972.95 → 758.71 | 1074.12 → 799.90 |
| Dates ≈0,1 % | 1163.15 → 814.91 | 1300.31 → 880.17 |
| Catégorie ET dates ≈0,5 % | 4697.09 → 1039.92 | 4768.99 → 1121.37 |

La cause individuelle de ces pauses n’est pas isolée. Les 96 snapshots et
2 406 échantillons d’activité ne signalent aucun autre service Fission actif
aux frontières des passes ; le bureau reste actif. La température NVMe est
de 52,85 à 60,85 °C. Cela ne constitue pas une réservation exclusive ni une
preuve de la cause des pointes. Aucun percentile de production n’est garanti.

## Validation et preuves

La suite fonctionnelle/protocole/runner passe **277 tests** avant le dernier
correctif d’ouverture ; les **28 tests ciblés** repassent après ce correctif,
dont son nouveau test. Les tests d’intégration vecteurs sont exécutés hors
sandbox : une première tentative dans le sandbox échouait à la création du
résidu, avant le nouveau filtrage ; les 15 tests de cette suite passent hors
sandbox. Le kernel compile également avec les avertissements traités comme
erreurs, sauf l’indentation compacte préexistante.

L’audit indépendant v2 vérifie 3 072 recherches, 2 688 comparaisons, les
métadonnées brutes des résultats et **189 contrôles de sources**. La version v1
avait une alerte de périmètre du chronomètre : elle imposait au témoin historique
de construire sa chaîne SQL dans `text_ms`. Dans le témoin, seule cette
construction précède `text_ms` ; le filtrage réel est chronométré, et le temps
total de l’API inclut aussi la construction. Le candidat inclut les deux dans
`text_ms`. Le contrôle a été précisé ; aucun temps, résultat ou code figé du
benchmark n’a changé. L’alerte initiale, son script et l’audit corrigé sont conservés.

Le [résumé complet](hybrid-filter-eligibility-1m-20261122/summary.json), le
[plan figé](hybrid-filter-eligibility-1m-20261122/plan.json),
l’[audit indépendant](hybrid-filter-eligibility-1m-20261122/independent-audit.json)
et le [manifeste](hybrid-filter-eligibility-1m-20261122/archive-manifest.json)
accompagnent l’[archive des preuves](hybrid-filter-eligibility-1m-20261122/evidence.tar.gz).
Elle contient les lignes brutes complètes, les références, les sources/bibliothèques
figées, les logs et audits. Chaque entrée est relue et vérifiée par SHA256.
Les gros vecteurs, bases SQLite et colonnes binaires sont exclus ; leurs identités
et les hachages de préparation restent enregistrés. Les fichiers multi-Go sont
contrôlés par identité inchangée entre les passes, pas rehachés à chaque requête.

## Limites connues

Le scan de la table ordonnée reste un coût réel pour les dates, surtout lorsque
SQLite est évincé. Un index couvrant `(field,key,doc_id)` est une piste distincte
qui aurait un coût de stockage, de construction et de mises à jour ; aucun gain
de cette piste n'est revendiqué ici. Le choix entre préparation globale et
filtrage à la demande reste conservateur et ne garantit pas le meilleur chemin
pour chaque géométrie, volume ou distribution de métadonnées.

Les 32 Mio sont un plafond par requête active, pas un cache partagé. La campagne
est séquentielle, sans ingestion concurrente ; elle ne mesure pas le débit
multirequête. L'horloge du seul compteur diagnostic `filter_prepare_us` est UTC ;
les latences principales utilisent l'horloge monotone Python.
