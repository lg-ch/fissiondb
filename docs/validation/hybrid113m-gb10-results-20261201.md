# Hybride 113M — résultats DGX GB10 du 1er décembre 2026

Les quatre passes GB10 sont terminées : **256 mesures sur 64 requêtes distinctes**, chacune répétée quatre fois, sur **113 520 750 passages MS MARCO de dimension 1024**. La latence hybride médiane est d'environ **31 secondes** sous une limite mémoire de 1 Go, sans OOM. Le recall dense@10 atteint **98,125 %**, mais l'accord RRF@10 atteint **94,21875 % : le seuil de 95 % est manqué en validation**. Ces résultats couvrent la GB10 ; les mesures Scaleway et la comparaison entre architectures restent en attente. [Rapport brut](hybrid113m-gb10-20261201/report.json), [audit final](hybrid113m-gb10-20261201/audit.json).

## Protocole et périmètre

Le commit est `e807a4485a951f96b70bc35feb24b853b11c73de`. La recherche combine sémantique, BM25, catégorie et intervalle de date. Les deux prédicats catégorie/date retiennent environ 561 000 passages chacun, soit 0,5 % du corpus. Les métadonnées sont synthétiques et le corpus est statique. Le panel historique de 80 requêtes, déjà utilisé dans le contrôle de portage à 1 million, est réutilisé : 16 requêtes de calibration et 64 de validation disjointes dans cette campagne. Les chiffres ci-dessous sont mesurés sur le corpus complet 113M ; ce panel ne constitue pas une nouvelle évaluation de pertinence humaine.

Le réglage gelé après calibration est **6 144 probes, pool de 4 000, reranking exact de 400**, top-10, fenêtres dense/lexicale 100/100 et constante RRF 60. Aucun ajustement n'a été fait sur la validation. La branche vectorielle utilise la cascade 256/512 bits puis les vecteurs stockés en float16 pour le reranking exact. La référence dense exhaustive porte sur ces mêmes vecteurs stockés. [Configuration gelée](hybrid113m-gb10-20261201/frozen-config.json), [audit du gel](hybrid113m-gb10-20261201/freeze-audit.json).

Les passes suivent l'ordre `retained-a / evicted-a / evicted-b / retained-b`. Chacune utilise un cgroup neuf, un CPU (CPU 5), zéro swap et O_DIRECT pour les vecteurs. La limite demandée de 1 000 000 000 octets est arrondie par le noyau à 999 997 440 octets. `Retained` conserve le cache disponible ; ce cache peut être récupéré sous la limite mémoire. `Evicted` demande une éviction avant chaque requête, sans garantir la purge des caches matériels.

## Latence servie et mémoire

Les deux passes de chaque régime sont regroupées : **128 observations de 64 requêtes, répétées deux fois**, et non 128 requêtes indépendantes. Les percentiles sont recalculés sur les lignes brutes ; p95 utilise le rang `ceil(0,95 × n)`.

| Régime | Mesures | Médiane hybride | p95 hybride | Pic RSS, ouverture incluse | Pic cgroup, cache inclus |
|---|---:|---:|---:|---:|---:|
| Retained | 128 | 31,209 s | 37,942 s | 523 821 056 octets | 999 997 440 octets |
| Evicted | 128 | 31,003 s | 37,881 s | 523 808 768 octets | 999 997 440 octets |

Le pic RSS est cumulatif pour le processus, ouverture comprise. Le pic cgroup comprend aussi le cache de fichiers et la mémoire noyau : la consommation totale atteint donc pratiquement la limite de 1 Go. Les pics **échantillonnés** de cache de fichiers sont respectivement de 653 402 112 et 653 950 976 octets ; ils ne sont pas nécessairement simultanés aux pics RSS. Les quatre passes présentent zéro événement OOM/OOM-kill et zéro swap. Les événements `memory.events.max` signalent la pression sur la limite, pas des OOM. [Métriques et formules](hybrid113m-gb10-20261201/metrics.json), [preuves hôte](hybrid113m-gb10-20261201/host-evidence.json).

La préparation d'éligibilité des filtres représente **87,11 % / 87,19 %** du temps servi cumulé en retained/evicted ; sa médiane est de **28,809 s / 27,929 s**. À chaque requête, elle énumère environ **57,88 millions de lignes** dans les flux indexés catégorie et date, puis les intersecte en bitmaps natifs de 28 380 188 octets au total. Ce compteur additionne les lignes des flux ; il ne désigne pas autant de documents distincts. Le backend lexical est `block-max-wand-native`, avec bitmap natif et zéro lot de repli SQL par candidat.

La **branche vectorielle seule** prend une médiane de **282,69 ms / 275,96 ms**, avec p95 **305,41 ms / 299,11 ms**. Elle ne représente pas la latence hybride complète. Les lectures physiques autour de l'appel hybride totalisent **386,85 Go / 390,32 Go**, soit **3,02 Go / 3,05 Go par mesure** en moyenne (unités décimales). Les compteurs de charges utiles vectorielles et lexicales ne permettent pas de répartir exactement ces lectures physiques. Les mesures internes ne séparent pas non plus précisément l'énumération des index, l'attente disque et le calcul des bitmaps.

## Qualité et vérifications

Les résultats sont identiques dans les quatre passes : recall dense@10 **98,125 %**, recall dense@100 **90,84375 %**, accord RRF@10 **94,21875 %**. Cet accord compare la fusion obtenue à une fusion exacte limitée aux fenêtres 100/100 ; ce n'est pas une mesure de pertinence humaine. Le succès de la calibration et de l'audit d'intégrité ne transforme pas le seuil RRF manqué en succès de qualité. Le corpus est figé pendant les recherches : ces mesures ne valident pas une ingestion simultanée et ne sont pas extrapolées à un milliard de passages.

L'audit a recalculé recall et fusion RRF, vérifié le lexical contre l'oracle local FTS5 exact, les mêmes configurations, prédicats et ensembles éligibles, ainsi que l'identité des IDs, scores et compteurs de candidats/travail entre passes. Les quatre unités se terminent avec le code zéro. Les 554 observations de concurrence ne détectent aucun travail lourd concurrent dans le périmètre surveillé (services Fission et scripts lourds reconnus) ; les processus inaccessibles ou non reconnus ne sont pas exclus par ce contrôle. La comparaison GB10/Scaleway reste à effectuer. [Audit](hybrid113m-gb10-20261201/audit.json), lignes brutes [retained-a](hybrid113m-gb10-20261201/retained-a/queries.jsonl), [evicted-a](hybrid113m-gb10-20261201/evicted-a/queries.jsonl), [evicted-b](hybrid113m-gb10-20261201/evicted-b/queries.jsonl), [retained-b](hybrid113m-gb10-20261201/retained-b/queries.jsonl).

## Coûts séparés et poursuite de campagne

Les références sont des préparations hors latence servie : référence dense exhaustive **646,21 s**, pic cgroup **1 546 661 888 octets** ; oracle lexical exact GB10 **2 552,64 s** pour 80/80 requêtes, pic cgroup **8 000 000 000 octets**, sans OOM. [Audit des références](hybrid113m-gb10-20261201/oracle-audit.json), [référence lexicale](hybrid113m-gb10-20261201/oracle-reference.json).

Par passe, les vérifications initiales prennent **3,849–3,894 s**, l'ouverture de la cascade **0,444–0,474 s**, celle du texte **2–4 ms** et l'éviction initiale **72–125 ms**, hors latence servie. Les évictions avant requête des deux passes evicted totalisent **7,206 s**, également exclues. La préparation des filtres dépendante de la requête demeure incluse dans les 31 secondes servies.

Après sauvegarde du rapport GB10 complet, la reprise du coordinateur a échoué parce que son ancienne unité systemd n'existait plus. Cet incident d'orchestration est **réparé** : le nouveau coordinateur `fission-hybrid113m-search-campaign-20261201-retry2.service` attend la construction Scaleway. L'état GB10 a conservé le même SHA et aucun worker GB10 n'a été relancé. [Preuve de réparation](hybrid113m-gb10-20261201/controller-repair.json). Les preuves sélectionnées et leurs empreintes sont recensées dans le [manifest](hybrid113m-gb10-20261201/manifest.json).
