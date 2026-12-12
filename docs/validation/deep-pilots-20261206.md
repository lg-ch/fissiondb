# Pilotes DEEP 1M et 10M — 6 décembre 2026

**Les deux pilotes manquent la cible de recall dense@10 de 98 % : 97,34375 % sur 1 million de vecteurs et 96,40625 % sur 10 millions.** Les p95 servis sont respectivement **21,467 ms** et **54,161 ms**, sans retouche des paramètres après validation. Les contrôles CRUD sur des overlays privés passent aux deux tailles. **Le milliard reste en préparation : aucun résultat 1B n’est revendiqué.** [Audit des résultats bruts](deep-pilots-20261206/pilot-publication-audit.json).

## Ce qui a été mesuré

Il s’agit des préfixes réels de 1 000 000 et 10 000 000 vecteurs du jeu DEEP1B, de dimension **96**, sur la DGX GB10 ARM64. Les données et index sont sur SSD USB ; la recherche utilise le CPU 5, un contexte et un thread natif. Ces essais de capacité sont distincts du corpus sémantique MS MARCO de 113M vecteurs en dimension 1024. Ils ne constituent ni un résultat sémantique 1B, ni une extrapolation du 113M.

La conversion normalise chaque vecteur en float64, puis stocke la ligne en FP16. Le moteur et la référence exacte comparent les lignes FP16 servies après normalisation. Les IDs restent les positions contiguës du préfixe. Les métadonnées sont synthétiques : deux catégories, 365 jours possibles, et une date absente pour les IDs multiples de 11. Les prédicats combinent catégorie, présence et intervalle de date, avec borne inférieure incluse et supérieure exclue. Les fenêtres du panel couvrent 7, 30, 90 ou 180 jours. Aucun BM25 ni RRF n’est utilisé. [Préparation 1M](deep-pilots-20261206/pilot1m/preparation/preparation.json), [préparation 10M](deep-pilots-20261206/pilot10m/preparation/preparation.json).

Le panel contient 16 requêtes de calibration et 64 requêtes de validation disjointes, réutilisées aux deux tailles. Le premier budget croissant qui atteint 98 % sur la calibration est gelé, avec 400 reranks. À 1M, 128 probes donnent 98,125 % en calibration. À 10M, 128 probes donnent 96,875 %, puis 256 probes donnent 100 %. Le réglage choisi n’est ensuite pas ajusté à la validation. Le petit panel de calibration n’a donc pas suffi à garantir 98 % sur les requêtes de validation. [Gel 1M](deep-pilots-20261206/pilot1m/measurement/frozen.json), [gel 10M](deep-pilots-20261206/pilot10m/measurement/frozen.json).

## Recherche retenue après calibration

Chaque pilote comporte **128 mesures**, soit deux passes sur les mêmes 64 requêtes de validation. Le cache est conservé après calibration ; aucune éviction explicite n’a précédé ces mesures. Le chronomètre encadre `query.search`, filtres compris. Conversion, construction, métadonnées, référence exacte, ouverture et audit ultérieur des scores restent hors latence servie. Ces résultats ne sont pas un benchmark d’ingestion ou de QPS sous concurrence.

| Corpus | Probes / reranks gelés | Recall calibration | Recall validation | Cible 98 % | Médiane servie | p95 servi | Maximum servi |
| --- | ---: | ---: | ---: | --- | ---: | ---: | ---: |
| 1 000 000 vecteurs | 128 / 400 | 98,125 % | **97,34375 %** | Manquée | 14,459 ms | **21,467 ms** | 22,850 ms |
| 10 000 000 vecteurs | 256 / 400 | 100 % | **96,40625 %** | Manquée | 38,842 ms | **54,161 ms** | 61,123 ms |

Le p95 est le rang `ceil(0,95 × 128)`. L’audit de publication retrouve exactement les recalls et quantiles à partir des 256 lignes brutes, vérifie les 64 requêtes répétées deux fois par pilote, leur éligibilité catégorie/date et l’égalité des IDs et scores entre répétitions. Les écarts maximaux des scores servis au recalcul float64 sont `2,6172e-7` à 1M et `3,9631e-7` à 10M. [Mesures 1M](deep-pilots-20261206/pilot1m/measurement/queries.jsonl), [mesures 10M](deep-pilots-20261206/pilot10m/measurement/queries.jsonl), [rapport 1M](deep-pilots-20261206/pilot1m/measurement/report.json), [rapport 10M](deep-pilots-20261206/pilot10m/measurement/report.json).

| Corpus | Pic RSS observé | Pic cgroup observé | Plafond cgroup demandé | Swap / OOM |
| --- | ---: | ---: | ---: | --- |
| 1M | 52 412 416 octets | 139 673 600 octets | 4 000 000 000 octets | 0 / 0 |
| 10M | 71 720 960 octets | 179 884 032 octets | 4 000 000 000 octets | 0 / 0 |

**Ces pics cgroup ne prouvent pas la comptabilisation intégrale du cache préexistant.** La préparation avait lu et hashé notamment les ancres et les métadonnées avec `bind()`, sans éviction ciblée ultérieure. Des pages pouvaient donc rester en cache, chargées à un ancien cgroup ou réattribuées à son parent, puis être utilisées par le worker mesuré sans apparaître entièrement dans son propre pic. Le plafond de 4 Go, les pics observés et l’absence de swap/OOM sont des observations réelles ; ils ne doivent pas devenir une affirmation de consommation totale de 140 ou 180 Mo. Les lectures terminales après fermeture sont conservées. Un contrôle mémoire après éviction devra être présenté séparément, sans remplacer ces mesures ni requalifier leurs latences. [Mémoire terminale 1M](deep-pilots-20261206/pilot1m/measurement/terminal-memory.json), [mémoire terminale 10M](deep-pilots-20261206/pilot10m/measurement/terminal-memory.json).

## Préparation hors mesures

Le pilote 1M utilise 8 192 ancres. Le pilote 10M utilise trois niveaux d’assignation privés, 256 → 8 192 → 65 536 ancres, puis une matérialisation résiduelle séquentielle. Les étapes du build 10M prennent respectivement 4,285 s, 77,323 s, 27,708 s et 6,875 s, soit 116,257 s pour le contrôleur complet ; son pic cgroup de préparation atteint 3 524 337 664 octets sous un plafond de 8 Go. Ce sont des coûts de construction hors service, pas du débit d’ingestion live. [Construction 10M](deep-pilots-20261206/build10m-state.json).

Les deux références utilisées dans ces pilotes sont les oracles denses float64 originaux, calculant les top10 exacts après filtrage sur la totalité du préfixe concerné. Leurs durées de préparation sont 3,048 s à 1M et 31,554 s à 10M. Les ouvertures mesurées sont 13,310 ms et 33,857 ms, séparées des latences servies. [Oracle 1M](deep-pilots-20261206/pilot1m/preparation/oracle.json), [oracle 10M](deep-pilots-20261206/pilot10m/preparation/oracle.json).

Un oracle filtré autonome a ensuite été validé pour une future préparation plus grande : il élimine les couples document/requête inéligibles avant les produits scalaires et conserve un top10 exact avec rescoring et départage par ID. Sur le vrai 1M, deux comparaisons alternées sur le même CPU donnent 3,194/3,174 s pour l’oracle original contre 1,340/1,367 s pour le candidat, soit un rapport moyen de 2,353×. Les IDs et compteurs éligibles des 80 requêtes sont identiques ; l’écart maximal de score float64 est `8,882e-16`, soit 8 ULPs. Ces essais de préparation n’ont changé ni les vérités ni les résultats des pilotes ci-dessus, et ne prédisent aucune durée à 1B. [Contrat et preuve de parité](deep-pilots-20261206/oracle-filtered.md), [résultats du contrôle](deep-pilots-20261206/oracle-filtered-test-report.json).

## CRUD ciblé avec le produit standard

Les opérations CRUD utilisent la bibliothèque produit standard reconstruite, SHA `8b938a164d14d620448266be5fddde55741fca690551c579d65fa7fe79319ab7`. Les mesures de recherche précédentes utilisent le snapshot natif SHA `d82b54d4015a72c2a502366656b06f7694f35a4dbdfa73cb972aa1e8c6f2eb0e` ; les deux builds ne sont pas confondus.

Pour chaque taille, le runner crée un nouvel overlay privé. Il réutilise la base, l’index et le résiduel en lecture seule et copie seulement les métadonnées et leur schéma ; il ne crée pas de liens physiques qui changeraient le `ctime` des métadonnées mesurées. Les identités et SHA des entrées sont vérifiés avant/après. Chaque essai alloue **163 nouveaux IDs**, vérifie **25 contrôles**, provoque **six splits Fission**, puis ferme et rouvre le même overlay. [Runner](deep-pilots-20261206/crud.py), [contrat 1M](deep-pilots-20261206/crud1m-a1/contract.json), [contrat 10M](deep-pilots-20261206/crud10m-a1/contract.json).

Les contrôles couvrent l’insertion avec reçus d’idempotence, le refus d’un payload différent sous la même clé, le remplacement du vecteur et des catégories/dates d’un ID live et d’un ID de base, la suppression d’une date puis sa restauration, et l’effacement complet des métadonnées d’un autre ID de base. Deux dates adjacentes en microsecondes au-delà de `2^53` restent distinctes, avec bornes inclusives/exclusives correctes. Un ID de base et un ID live sont supprimés ; répéter leur suppression ne change pas les compteurs. Une répétition d’insertion ou une tentative d’update ne ressuscite pas l’ID supprimé.

Un lot de 160 vecteurs réels déclenche les splits et est entièrement drainé ; un checkpoint est suivi d’une dernière insertion. Après réouverture ordinaire, les vecteurs modifiés, les filtres, les deux suppressions, les 163 reçus d’idempotence et cette dernière insertion sont conservés. Le compteur alloué vaut **1 000 163** ou **10 000 163**, dont deux IDs supprimés. Les sources mesurées restent inchangées. [Rapport CRUD 1M](deep-pilots-20261206/crud1m-a1/report.json), [rapport CRUD 10M](deep-pilots-20261206/crud10m-a1/report.json), [manifest CRUD](deep-pilots-20261206/crud-qualification.json).

Ces recherches CRUD emploient des catégories privées et, pour certains contrôles de base ou de lot, une restriction explicite d’ID. Elles établissent la visibilité fonctionnelle ciblée avec les vrais index, mais ne constituent ni un nouveau recall ANN général, ni une qualification de latence, ni un test SIGKILL. La mémoire observée et le plafond des unités sont enregistrés, avec la même prudence sur le cache partagé préexistant ; aucune conclusion de RAM à 1B n’en découle.

## Preuves et limite de portée

Les **45 preuves sélectionnées**, soit **545 746 octets**, sont publiées avec un [manifest SHA-256](deep-pilots-20261206/manifest.json), sans corpus, index, résidus ou payloads live volumineux. SHA du manifest : `2f33f87af1a46164159723eae015c25fc5f8724692fc56524de627b6102d8497`.

Ces pilotes établissent des comportements et mesures sur DEEP96d à 1M et 10M, avec les paramètres gelés indiqués. Ils montrent deux échecs du seuil de recall en validation malgré une calibration réussie. Le milliard doit encore être préparé, référencé exhaustivement puis mesuré avec son propre protocole ; aucun résultat présent n’est transformé en mesure 1B.

Un [contrôle mémoire séparé après éviction vérifiée](deep-pilot-memory-20261206.md) a ensuite retrouvé les réponses gelées et mesuré des pics cgroup de 130 629 632 et 235 761 664 octets. Il ne remplace ni les latences ni les résultats initiaux.
