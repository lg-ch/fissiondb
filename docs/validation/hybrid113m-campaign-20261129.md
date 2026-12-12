# Recherche hybride sur 113 millions de passages — campagne GB10 / Scaleway du 29 novembre 2026

**Les 256 mesures GB10 sur les 113 520 750 passages sont terminées et auditées : recall dense@10 de 98,125 % et accord RRF@10 de 94,21875 %. La cible RRF de 95 % est manquée. La latence hybride médiane est d'environ 31 s, avec un p95 d'environ 38 s, sous 1 Go total sans OOM. Le [rapport GB10](hybrid113m-gb10-results-20261201.md) et ses preuves sont conservés. La campagne et son suivi ont été arrêtés à la demande de l’utilisateur le 3 décembre 2026 ; la finalisation Scaleway est inachevée et le rapport comparatif de 512 mesures n’a pas été produit.**

L’objectif est de mesurer le moteur intégré avec recherche sémantique, BM25,
catégorie et date sur le corpus MS MARCO complet, en dimension 1 024. Les
résultats historiques d’environ 375 / 519 ms concernent uniquement le corpus
hybride de 1 million de passages. La médiane Scaleway de 95,75 ms sur les
113 millions concerne uniquement la recherche vectorielle.

## État de la campagne

Arrêt demandé par l’utilisateur (« ok stop * ») le **3 décembre 2026**.
Les deux contrôleurs locaux ont été arrêtés à **07:09:51 UTC** ; le worker
Scaleway a été arrêté à **07:11:38 UTC**, puis son absence de processus et
l’absence d’unité de campagne en cours ont été vérifiées sur les deux machines.
Le suivi automatique `terminer-hybride-113m-gb10-et-scaleway` est supprimé.
L’exception `/etc/needrestart/conf.d/99-fission-hybrid113m-20261129.conf`
a été retirée après vérification du SHA attendu `c0589dcc3ab1ce47126623237d00be72941c970889d33d7c0c6a62160e47ded8`.

Les 256 mesures GB10 et leurs neuf phases complètes sont préservées ; le SHA
du rapport GB10 et les octets de son état sont inchangés. La progression BMW
Scaleway au moment de l’arrêt était non validée : elle ne constitue ni une
finalisation réussie ni un résultat de recherche. Aucun rapport final de
512 mesures n’a été produit. Aucun fichier de base ou WAL n’a été supprimé ;
aucune maintenance SQLite, relance de benchmark ou modification de source
scellée n’a été effectuée. Les états et journaux historiques sont conservés.
Preuve de clôture : [hybrid113m-stop-20261203.json](hybrid113m-stop-20261203.json) ;
preuves détaillées dans `work/scaleway-avx2-20261128/hybrid113m/campaign-stop-user-20261203/`.
Les paragraphes ci-dessous décrivent les jalons antérieurs à cet arrêt.

Jalon du **1 décembre 2026 à 10:52 UTC**, audité puis publié vers **11:05 UTC** :
les quatre passes GB10 `retained-a / evicted-a / evicted-b / retained-b`
sont complètes. Elles représentent 256 observations de 64 requêtes distinctes,
avec la configuration gelée 6 144 / 4 000 / 400. Les IDs, scores, filtres et
compteurs de travail concordent entre les passes. Le lexical et la fusion sont
vérifiés contre les références locales exactes. Aucun OOM, swap ou concurrent
lourd reconnu n'a été détecté ; les limites d'observation des processus restent
documentées. Les 128 lignes regroupées par régime donnent médiane/p95
**31,209 / 37,942 s en retained** et **31,003 / 37,881 s en evicted**.
Le pic RSS maximal est de **523 821 056 octets**, le pic cgroup de
**999 997 440 octets**, cache et ouverture compris. La préparation des filtres
représente environ 87 % du temps servi. Le recall dense@10 est **98,125 %** et
l'accord RRF@10 **94,21875 %** dans chaque passe : l'intégrité est validée,
la cible RRF de 95 % ne l'est pas. Aucune adaptation sur validation.

Le rapport machine `search-gb10-report.json`, SHA
`60eb5f9637df7629336d66ea71e78696a2bff945117e641f18f0441d6931c176`,
et les preuves sélectionnées sont sauvegardés dans
[`hybrid113m-gb10-20261201/`](hybrid113m-gb10-20261201/manifest.json).
Le compte rendu autonome est
[`hybrid113m-gb10-results-20261201.md`](hybrid113m-gb10-results-20261201.md).
Ces résultats GB10 sont publiés immédiatement conformément à la priorité de
l'utilisateur ; ils ne constituent pas le rapport final de 512 mesures.

Après sauvegarde des mesures, le wrapper a échoué à relancer l'ancienne unité
transitoire du coordinateur commun, qui avait disparu après son arrêt volontaire.
Son échec, ses journaux et les états antérieurs sont conservés. Une vérification
du verrou, des processus réels, des signatures et des neuf phases GB10 achevées
a précédé la création de la seule orchestration originale :
**`fission-hybrid113m-search-campaign-20261201-retry2.service`**, PID initial
**4170428**, invocation **`ca23338907a7472cbca636fa726c8f57`**.
Elle exécute le contrôleur scellé avec `--run --retry-failed` et attend
`build-controller-scaleway`. L'état des phases GB10 conserve le même SHA ; aucun
worker n'a été relancé. Preuve :
[`controller-repair.json`](hybrid113m-gb10-20261201/controller-repair.json).
L'ancienne unité GB10-first `failed` décrit cet incident après mesures ; elle
ne doit pas être interprétée comme un échec des quatre workers de validation.

Scaleway demeure sous l'invocation de reprise
`816d95feb4184bc09dd415b62a299c31`, sans OOM ni swap, avec environ 402,8 Go
libres au contrôle de 10:59 UTC. Avant son oracle, la préparation contrôlée du
WAL privé, si nécessaire, reste à effectuer comme décrit plus bas. L'exception
needrestart ciblée est toujours intacte et devra être retirée après vérification
de son SHA à la fin de la campagne. Le suivi complet reste actif ; ne pas
republier les résultats GB10 inchangés à chaque heartbeat.

Point de suivi du **29 novembre 2026 à 19:53 UTC** :

| Étape | État constaté |
|---|---|
| Archivage des anciens artefacts GB10 | Terminé le 29 novembre à 19:45:14 UTC : 18 fichiers, soit 189 722 803 405 octets de contenu |
| Vues vectorielles et colonnes natives | Prêtes sur GB10 et Scaleway ; copies privées et pages vérifiées |
| Référence dense exhaustive sur 113 520 750 passages | Terminée pour les 80 requêtes et les deux prédicats prévus |
| Contrôle préalable du portage hybride sur 1 million | Terminé après récupération d’un incident de préparation SQLite ; résultats distincts ci-dessous |
| Pilotes d’ingestion visant 200 000 passages | Première tentative arrêtée sur les deux machines après 28 928 passages validés ; caractères NUL présents dans les sources |
| Reprise après correction de l’import | Pilote de 200 000 passages terminé sur GB10 ; étape de 1 million lancée. Pilote de 200 000 passages encore en cours sur Scaleway. Préfixes et preuves des tentatives échouées conservés |
| Construction textuelle complète, référence BM25, calibration et recherche hybride sur 113 millions | Pas encore terminées ; aucun résultat de recherche complet à présenter |

Jalon du **30 novembre 2026 à 02:10 UTC** : le constructeur GB10 a atteint
**113 520 750 passages** et vérifie le préfixe durable après fermeture de la
base. La finalisation de l’index de dates et de la projection BM25 reste à
effectuer ; aucune latence de recherche hybride complète n’est encore mesurée.
Scaleway poursuit son ingestion, avec **37 949 709 passages** au relevé.
Les deux workers sont actifs, sans OOM, sous une limite totale de 2 Go sans
swap. Il reste environ 292,8 Go libres sur GB10 et 572,5 Go sur Scaleway.
Preuve du jalon :
`work/scaleway-avx2-20261128/hybrid113m/dgx-ingestion-target-reached-20261130.json`.

Jalon du **30 novembre 2026 à 13:25 UTC** : le constructeur Scaleway a atteint
à son tour **113 520 750 passages**. Il est en phase
`verifying_durable_prefix` ; la vérification après fermeture est encore en
cours et le résultat final d’ingestion n’est donc pas encore certifié. La
finalisation de l’index ordonné et de la projection BM25 reste à effectuer
sur cette machine. GB10 poursuit sa projection BM25. Les workers et les deux
contrôleurs de reprise sont actifs, sans OOM ni swap ; les réserves libres
constatées sont d’environ 251,1 Go sur GB10 et 426,1 Go sur Scaleway.
Aucun résultat de recherche hybride 113M n’est encore mesuré. Les états et
contrôles système de ce jalon sont conservés dans
`work/scaleway-avx2-20261128/hybrid113m/scaleway-ingestion-target-reached-20261130.json`
et `scaleway-ingestion-target-host-checks-20261130.json`, dans le même répertoire.

À **13:40 UTC**, la vérification d’ingestion Scaleway est terminée avec succès :
le rapport `complete` confirme 113 520 750 documents, un préfixe de 0 à
113 520 749 et les 60 cardinalités de shards. Ces cardinalités, le préfixe,
la génération 443 745 et les compteurs de normalisation de l’étape complète
concordent avec le rapport GB10. Le SHA du rapport distant correspond à celui
enregistré par le contrôleur. L’étape Scaleway, depuis le palier de 1 million
jusqu’à la fin de cette vérification, a pris **59 452,299 s** pour
112 520 750 ajouts ; elle exclut les pilotes et la finalisation encore à venir.
Son pic RSS est de 98 459 648 octets, son pic cgroup de 1 999 998 976 octets,
sans OOM ni swap. Le contrôleur a lancé l’unité de finalisation
`fission-hybrid113m-scaleway-finalize-20261129-a1` après admission disque :
426,1 Go libres pour une exigence projetée de 159,8 Go, réserve de 50 Go incluse.
Cette projection ne constitue pas une taille finale mesurée. La nouvelle unité
est active ; les recherches attendent toujours les deux finalisations.
Preuves : `scaleway-full-ingest-result-20261130.json`,
`scaleway-finalize-entry-20261130.json` et
`scaleway-ingestion-verified-host-checks-20261130.json`, dans le même répertoire
de campagne. Aucun résultat de recherche hybride 113M n’est encore disponible.

Jalon du **1 décembre 2026 à 01:25 UTC** : la construction BMW GB10 est
terminée pour **113 520 750 documents**, avec **21 232 915 termes**,
**11 539 935 857 postings** et **110 219 039 blocs**. L’appel de construction
BMW a pris **80 800,503 s** ; sa mesure interne `build_seconds`, sur un
périmètre distinct, vaut **80 468,758 s**. L’index ordonné a été créé en
201,944 s et le checkpoint a traité les 13 673 141 frames indiquées.
Le constructeur est maintenant en phase `verifying_durable_prefix` : la
vérification après fermeture, le rapport final, le SHA de la base et la
validation du contrôleur restent à achever. Ce jalon ne certifie donc pas
encore toute la finalisation et ne constitue aucun résultat de recherche
hybride 113M. Le marqueur, les instantanés des contrôleurs et les contrôles
hôte sont référencés avec leurs SHA dans
`work/scaleway-avx2-20261128/hybrid113m/gb10-bmw-built-20261201-evidence.json`.

Jalon du **1 décembre 2026 à 02:25 UTC** : la finalisation GB10 est
**validée**. Le worker a terminé avec succès à 02:20:02 UTC, puis le contrôleur
est passé à `finalized`. Les rapports concordent sur les 113 520 750 documents,
le préfixe SQL/FTS de 0 à 113 520 749, la génération 443 745, les 60 shards et
la projection BMW. La chaîne SHA rapport/preuve/contrôleur et l’identité
actuelle de la base ont été vérifiées, avec relecture indépendante des petites
pièces. Le SHA de la base calculé par le worker est
`5b98c85d14e1367bc21d6839157b289ae0622c55fd41e9ff91b37cd0287619af` ;
cet audit ne l’a pas recalculé et ne prétend pas avoir relu chaque texte.
L’invocation du constructeur de finalisation, vérifications comprises, a pris
**85 623,015 s** ; le worker complet jusqu’à la preuve et au hash a pris
**85 966,266 s**. Ces durées excluent l’ingestion préalable ; leur différence
n’est pas un chronométrage isolé du hash. Le pic RSS du constructeur est de
223 404 032 octets et le pic cgroup de 1 999 998 976 octets, cache inclus,
sans OOM ni swap, y compris au contrôle après hash. La base mesure
277 395 464 192 octets ; l’ensemble base/WAL/SHM conservé occupe
333 838 217 496 octets logiques. La réserve libre observée reste de 170,6 Go.
Les preuves sont regroupées dans
`work/scaleway-avx2-20261128/hybrid113m/gb10-finalized-20261201-audit.json`.
Scaleway poursuit sa construction BMW ; le contrôleur de recherche attend
désormais seulement sa finalisation. **Aucune mesure hybride 113M n’est
encore disponible.**

Incident constaté le **1 décembre 2026 à 06:25 UTC** : les mises à jour
automatiques Ubuntu ont arrêté puis redémarré le worker Scaleway à
**06:18:47 UTC**. Le journal `unattended-upgrades-dpkg.log` contient
explicitement la commande de redémarrage de
`fission-hybrid113m-scaleway-finalize-20261129-a1.service`. L'ancienne
invocation avait commencé le 30 novembre à 13:37:53 UTC, soit **16 h 40 min
54 s avant cet arrêt**. Ce temps interrompu ne doit pas être confondu avec
la durée d'une construction réussie. Aucun OOM n'est observé dans les
instantanés conservés ; la cause établie est le redémarrage par `needrestart`.

La même unité et le même numéro de tentative ont été réutilisés par Ubuntu :
les PIDs 288015/288018 sont remplacés par 525034/525041 et la nouvelle
invocation systemd est `816d95feb4184bc09dd415b62a299c31`. Le fichier de
progression, daté de 06:18:43 UTC, décrit encore l'ancienne invocation
(8 992 983 termes, 4 337 366 194 postings, 42 425 828 blocs). **Ces compteurs
ne constituent pas une progression durable de la reprise.** La projection
BMW se construit dans une seule transaction, avec un `COMMIT` final ; aucun
marqueur de finalisation ni rapport final Scaleway n'existe au relevé.
Le worker repris doit revérifier le préfixe d'ingestion déjà validé puis
reconstruire BMW. Ses lectures progressent ; sa nouvelle vérification n'a
pas encore publié de résultat. Le suivi n'a pas ouvert la base ni lancé
de second worker. Les sept fichiers scellés du constructeur concordent,
la limite reste de 2 Go sans swap sur le CPU 2, et la réserve disque dépasse
402 Go. GB10 reste finalisée ; les recherches attendent toujours Scaleway.

À **06:32 UTC**, une protection réversible a été installée sur Scaleway dans
`/etc/needrestart/conf.d/99-fission-hybrid113m-20261129.conf` :
`override_rc=0` pour cette unité de finalisation exacte et pour la famille
des workers `fission-hybrid113m-search-scaleway-*.service`. Les mises à jour
restent actives et les autres politiques de redémarrage sont conservées.
Le chargement réel de la configuration Perl et les sélections avant/après
ont été vérifiés ; le PID du worker est resté inchangé. **Cette exception
doit être retirée à la fin ou à l'abandon de la campagne**, avant de terminer
son suivi. Aucun script scellé, réglage de mesure ni source du corpus n'a
été modifié. Les preuves de l'invocation interrompue, de la cause et de la
protection sont conservées dans
`work/scaleway-avx2-20261128/hybrid113m/scaleway-worker-restarted-20261201-audit.json`,
`scaleway-worker-restarted-20261201-cause.json` et
`scaleway-worker-restarted-20261201-mitigation.json`.
**Aucun résultat de recherche hybride 113M n'est encore mesuré.**

Le **1 décembre 2026**, l'utilisateur a demandé explicitement de mesurer le
recall GB10 sans attendre Scaleway. L'ordre des phases est donc amendé :
référence lexicale exacte GB10, quatre configurations de calibration sur
16 requêtes, gel inchangé, puis les quatre passes prévues sur 64 requêtes.
Le protocole scientifique, les scripts scellés et leurs SHA restent inchangés.
Le nouveau coordinateur `run_gb10_first_campaign.py` délègue ces phases aux
fonctions du contrôleur scellé ; il utilise le même verrou et les mêmes états
de phases afin que le contrôleur à deux machines puisse les réutiliser ensuite.
Seul le coordinateur search inactif en attente de Scaleway a été arrêté ;
le build Scaleway continue. La dérogation au contrôle des prérequis communs
est limitée à `build-controller-scaleway`. Les contrôles locaux de préparation,
concurrence, mémoire, intégrité, qualité et invocation restent actifs.

L'unité `fission-hybrid113m-gb10-first-20261201.service` a été lancée sous
8 Go sans swap sur le CPU 5 pour son orchestration et sa préparation. Avant
l'oracle, elle réalise un checkpoint SQLite `TRUNCATE` du WAL privé GB10,
déjà entièrement checkpointé par le constructeur : le préparateur d'oracle
exige un WAL nul. Aucun fichier WAL n'est supprimé manuellement et le
coordinateur exige l'identité exacte inchangée de la base certifiée après
fermeture ; sinon il s'arrête pour vérification indépendante. Ce travail est
hors mesures. Chaque oracle et chaque passe de recherche conserve son cgroup
neuf prévu, respectivement 8 Go et 1 Go, sans swap.

Suivre désormais `search-gb10-first.json`, `search-state-dgx.json` et
`gb10-first-coordinator.log` dans le répertoire de campagne. Le résultat local
sera `search-gb10-report.json`, explicitement limité à **256 mesures GB10**,
et non le rapport final de 512 mesures. Sur succès, le coordinateur d'origine
reprendra après libération du verrou ; sur échec, aucune relance automatique
des phases échouées n'est effectuée. L'autorisation, la revue du contrôleur
supplémentaire, ses tests de séquence sans worker et le lancement sont
documentés dans `gb10-first-order-amendment-20261201.json` et
`gb10-first-launch-20261201.json`. La preuve du checkpoint est séparée dans
`gb10-search-checkpoint-20261201.json`.

Le checkpoint GB10 a terminé avec `[0,0,0]` et un WAL nul, sans OOM. SQLite
a réécrit des pages déjà certifiées et modifié les horodatages du fichier ;
le premier coordinateur s'est arrêté sur son contrôle d'identité **avant
tout oracle ou recherche**. La relecture intégrale des **277 395 464 192
octets** a ensuite pris **336,665 s**, sous 8 Go sans swap, sans OOM. Elle
retrouve exactement le SHA certifié
`5b98c85d14e1367bc21d6839157b289ae0622c55fd41e9ff91b37cd0287619af`.
Le contenu, la taille et la génération certifiés sont donc conservés.

Le rapport builder historique est inchangé. Ses trois pièces originales
(rapport, evidence, entry) ont été sauvegardées byte pour byte dans le
répertoire privé `maintenance-checkpoint-20261201` avant publication de
l'identité après maintenance. L'evidence canonique garde l'identité de fin
de construction dans `database_identity_at_build` et référence la preuve de
maintenance ; seul son pointeur SHA a été actualisé dans l'entry. Les
contrôles build `host_probe` et search `host_gate` passent. Les snapshots
anciens du contrôleur et les tailles WAL du jalon de construction restent
des observations historiques, pas l'état courant après checkpoint.
Preuves : `gb10-checkpoint-content-verification-20261201.json`,
`gb10-checkpoint-maintenance-20261201.json` et
`gb10-checkpoint-publication-20261201.json`, dans le répertoire de campagne.

La reprise `fission-hybrid113m-gb10-first-20261201-retry1.service` réutilise
cette vérification et conserve l'échec initial. L'oracle exact GB10 est
effectivement lancé dans
`fission-hybrid113m-search-dgx-oracle-a1-312b4830.service`, invocation
`538fb577032a40b0af663c03292410d3`, sous 8 Go sans swap sur le CPU 5.
Sa préparation doit terminer avant les mesures ; aucun recall nouveau
n'est encore revendiqué à ce lancement. Ces opérations de maintenance et
de référence restent exclues des latences servies.

Une coupure SSH transitoire a été observée pendant le suivi Scaleway, puis la
connexion a été rétablie. Le worker distant n’a pas été relancé. Le champ
`error` du contrôleur conserve ce message historique après récupération ;
la phase revenue à `full`, les nouveaux probes et l’unité active confirment
la poursuite du travail.

Jalon du **1 décembre 2026 à 08:07 UTC** : l'oracle lexical GB10 a terminé
ses **80 requêtes**, dont 16 de calibration et 64 de validation. L'audit des
lignes brutes, des références denses, des filtres, de la fusion RRF et des
empreintes des entrées passe. La préparation a pris **2 552,643 s**, avec un
pic RSS de **84 164 608 octets** et un pic cgroup de **8 000 000 000 octets**,
sans OOM ni swap. Les 172 relevés du contrôleur ne détectent pas de travail
lourd concurrent. Ces coûts de référence sont exclus des latences servies.

La première configuration, **1 536 probes / pool 4 000 / rerank 400**, a
terminé **16 requêtes de calibration seulement**, sur le corpus complet,
en régime `retained`. Le recall dense@10 est **93,125 %** et l'accord
RRF@10 **94,375 %** : cette configuration ne satisfait pas les deux seuils
de 95 % prévus pour la calibration. La grille scellée continue avec 3 072,
puis 6 144 et 12 288 probes, avant le gel et les passes de validation.
Aucun réglage n'est adapté sur les requêtes de validation.

Sur ces 16 appels de calibration, la latence hybride médiane est
**31 510,082 ms** et le p95 **38 157,963 ms** (rang le plus proche).
Le pic RSS est **523 468 800 octets** ; le pic cgroup, cache compris,
**999 997 440 octets**, sous la limite demandée de 1 Go arrondie par le
noyau, sans OOM ni swap. Le RSS maximal inclut l'ouverture du processus.
Le chronométrage servi comprend la préparation des filtres dans la branche
BM25. Le chemin natif construit ses bitmaps à chaque appel en énumérant les
résultats SQLite des groupes catégorie/date ; il parcourt environ
57,88 millions de lignes pour environ 561 000 documents admissibles.
L'ouverture, les vérifications, l'oracle et les évictions restent séparés.
Ces observations de calibration ne sont pas les 256 mesures de validation
GB10 attendues et ne remplacent pas le rapport final des deux architectures.

Preuves dans `work/scaleway-avx2-20261128/hybrid113m/` :
`gb10-lexical-oracle-audit-20261201.json`,
`gb10-oracle-calibration1536-host-evidence-20261201.json` et
`gb10-calibration1536-filter-cost-20261201.json`. Le rapport de calibration
a pour SHA `8671b2cafec81bb20c7489b5586728a44182cd278825c3a66fb89f6310eadae4`
et ses 16 lignes brutes
`e61e043faf2f4acb7d869cf241c98a101163cdc9b45c58e4748a7607b31f9d11`.

Jalon du **1 décembre 2026 à 08:34 UTC** : les quatre configurations de
calibration sont terminées. Elles utilisent les **mêmes 16 requêtes**, soit
64 appels de calibration au total, distincts des 64 requêtes de validation.

| Probes / pool / rerank | Recall dense@10 de calibration | Accord RRF@10 de calibration | Deux seuils de 95 % atteints |
|---|---:|---:|---|
| 1 536 / 4 000 / 400 | 93,125 % | 94,375 % | Non |
| 3 072 / 4 000 / 400 | 94,375 % | 95 % | Non |
| 6 144 / 4 000 / 400 | 96,25 % | 96,25 % | Oui, premier palier admissible |
| 12 288 / 8 000 / 800 | 98,75 % | 98,75 % | Oui |

Le contrôleur scellé sélectionne donc **6 144 / 4 000 / 400**, conformément
à la règle du premier palier atteignant les deux seuils. Les fenêtres restent
100/100, avec une constante RRF de 60 et un top 10. Les quatre rapports et la
configuration gelée sont présents avec des SHA identiques sur les deux hôtes.
Le SHA du fichier `search/frozen/config.json` est
`f30fabdb00715b52b6af1ad9aa598db17ca82a91d71c940cfd44c7cc76486241`.

La première passe de validation GB10, `retained-a`, a démarré dans un nouveau
cgroup limité à 1 Go, sans swap, sur le CPU 5, avec cette configuration.
Aucun recall de validation n'est déduit des chiffres de calibration ci-dessus.
Les quatre passes prévues restent nécessaires pour le rapport GB10 de
256 mesures. L'audit du gel est dans
`work/scaleway-avx2-20261128/hybrid113m/gb10-calibration-freeze-audit-20261201.json`
et la comparaison des fichiers déployés dans
`gb10-calibration-freeze-deployment-20261201.json`, au même emplacement.

Jalon du **1 décembre 2026 à 09:08:47 UTC** : la première passe de
validation GB10, `retained-a`, est terminée sur les **64 requêtes de
validation**, avec le réglage gelé **6 144 / 4 000 / 400**. Il s'agit de
**64 mesures sur les 256 prévues pour GB10**, et non du rapport final.

Le recall dense@10 est **98,125 %** et l'accord RRF@10 **94,21875 %**.
Le second résultat est inférieur à 95 %, malgré une calibration ayant
atteint ce seuil. La conformité des résultats lexicaux, des filtres et de
la fusion passe ; elle ne signifie pas que la cible d'accord RRF est
atteinte. Aucun réglage n'est modifié après observation de la validation.
L'accord RRF reste relatif à la fusion exacte bornée aux fenêtres 100/100,
et ne mesure pas la pertinence humaine.

Sur cette passe `retained`, la latence servie médiane est **31 209,263 ms**
et le p95 **37 942,014 ms**, recalculés sur les 64 lignes brutes. La
préparation des filtres représente **87,092 % du temps servi cumulé**,
avec une médiane de **28 026,823 ms**. L'ouverture, les références et les
évictions ne sont pas incluses dans ces latences servies. Le pic RSS est
**523 821 056 octets**, ouverture comprise ; le pic cgroup, cache compris,
est **999 997 440 octets**, sous une limite de 1 Go arrondie par le noyau.
L'unité est sortie avec le code 0, sur le CPU 5, sans OOM ni swap.
Les passes `evicted-a`, `evicted-b` et `retained-b` restent à terminer.

Preuves dans `work/scaleway-avx2-20261128/hybrid113m/` :
`gb10-validation-retained-a-audit-20261201.json` et
`gb10-validation-retained-a-host-evidence-20261201.json`.
SHA du rapport :
`801befe642c7b165c89662de6a13a21367ad917a76a0cf2ef423b484e9025b8d` ;
SHA des 64 lignes brutes :
`f46dbc1c3442a0b6b9018a5343906d4d845145abc9c35bf716e2e4e72f763ed3`.

## Corpus et référence

Jalon suivant, **29 novembre 2026 à 21:10 UTC** : le transfert Scaleway est
terminé avec succès. Les 66 fichiers, représentant 28 848 646 859 octets,
ont été vérifiés et le marqueur `sources-ready.json` est présent. Scaleway a
terminé son palier de 1 million et lancé la construction complète ; les deux
machines ingèrent désormais en parallèle. Aucun résultat de recherche hybride
113M n'est encore disponible. Ce jalon ne modifie ni les réglages ni les
signatures du protocole.

- Source moteur : `e807a4485a951f96b70bc35feb24b853b11c73de`.
- Dataset : révision `e78737fe92ac1b783211b705c12207ca75fcc9b7`.
- Les textes proviennent du champ `segment`, dans l’ordre des 60 shards. Les
  IDs sont les positions globales dans la base vectorielle complète. Le
  constructeur utilise `TextIndex.upsert_batch` et contrôle les 480 points
  d’alignement publiés, les cardinalités des shards, leurs fins de fichier gzip
  et le préfixe SQL/FTS contigu. Ces contrôles doivent être achevés sur tout le
  corpus avant de revendiquer son alignement complet.
- Catégories et dates **synthétiques**, reprises des colonnes existantes sur
  113 millions de passages. Deux prédicats combinant catégorie et date
  alternent sur le panel : ils admettent respectivement 561 625 et 561 754
  documents, soit environ 0,495 % du corpus. Ce ne sont pas des dates natives
  de MS MARCO.
- 80 requêtes réelles avec embeddings publiés vérifiés : 16 pour la calibration
  et 64 pour la validation. Ce panel a déjà servi au contrôle sur 1 million ;
  il ne constitue pas un nouveau jeu de requêtes indépendant. Les anciennes
  réponses calculées sur 1 million ne servent pas de référence pour le corpus
  complet.
- La nouvelle référence dense exhaustive conserve les 100 meilleurs résultats
  filtrés. Sa métrique est le produit scalaire entre la requête normalisée et
  le vecteur float16 stocké, sans renormalisation du document, conformément au
  reranker actuel. Le calcul utilise le GPU en FP32, avec TF32 désactivé et des
  contrôles indépendants en float64.
- La référence BM25 FTS5 exacte et filtrée sera calculée séparément sur chaque
  machine, avec les statistiques du corpus complet. La fusion RRF utilise une
  constante de 60 et des fenêtres de 100 résultats par branche. L’accord
  RRF@10 mesure la reproduction de cette fusion bornée, pas la pertinence
  humaine des réponses du RAG.

La préparation de la référence dense complète a pris **646,208 s**, soit environ
10 min 46 s. Son pic RSS était de **1 174 806 528 octets** et son pic mémoire
cgroup de **1 546 661 888 octets**, sous une limite de 8 Go sans swap, sans OOM.
L’erreur maximale observée par rapport aux contrôles float64 était de
`6.573039086354981e-07`. Le code et les sources sont restés inchangés.
**Ces chiffres décrivent la préparation de la référence, pas une requête du
moteur ni le budget mémoire de la recherche.** Les preuves sont consignées dans
`work/scaleway-avx2-20261128/hybrid113m/protocolreview.json`.

## Incident d’ingestion et normalisation explicite

Les premiers pilotes ont atteint le même préfixe durable de **28 928 passages**
sur les deux machines, puis se sont arrêtés sur un caractère NUL dans le texte
source. Le message initial regroupait le refus des NUL et le dépassement de la
taille admissible ; il ne faut donc pas l’interpréter comme une preuve de
document trop volumineux. Aucune recherche n’a été mesurée sur ces préfixes.

La correction de l’import remplace uniquement **U+0000 par U+0020**, un espace.
Elle conserve les autres caractères, l’ordre des passages et leurs IDs globaux.
Chaque passage concerné est tracé avec son ID, son nombre de NUL et les SHA256
UTF-8 avant et après normalisation. La trace d’intention précède l’écriture par
lot ; elle ne prouve pas, à elle seule, que le lot a été validé en base.

Un contrôle de cinq segments avec le tokenizer `unicode61` a conservé les mêmes
termes, fréquences et positions après cette substitution. Ce contrôle ciblé
n’est pas présenté comme une validation de tous les textes du corpus.
Les bases partielles, journaux et sources de la première tentative sont
conservés dans les répertoires privés `failed-nul-pilot-attempt1`. La correction
a passé 18 contrôles sur de petits jeux de données. La nouvelle tentative a
terminé le pilote GB10 de 200 000 passages avec un code de sortie nul ; six
passages y ont nécessité 38 remplacements de NUL, consignés dans le rapport.
La reprise reste distincte de toute mesure hybride complète.

Le contrôleur de construction `fission-hybrid113m-build-campaign-20261129-retry2`
est actif. Le contrôleur de recherche attend les prérequis : il ne publie pas de
mesure avant la fin de la construction, des références et de la calibration.
Un suivi automatique est prévu toutes les 15 minutes.

## Budgets et comparaison prévus

Un ralentissement de construction a été observé sur GB10 vers 70 millions de
passages, le **29 novembre à 23:40 UTC** : environ 356 passages/s sur une fenêtre
de 900 s, avec des lots API atteignant 38,74 s. Un échantillon de 5 s montre
0,45 cœur utilisé, 196 Mo lus et 629 Mo écrits ; la pression I/O moyenne sur
60 s atteint 55,69 %, contre 1,31 % pour la mémoire. Les commits continuent et
aucun OOM n'est observé. Les fusions FTS et checkpoints sont des causes
possibles, sans attribution isolée à ce stade. La taille physique du WAL seule
ne mesure pas le volume restant à checkpoint. Le protocole de construction à
2 Go reste inchangé. Preuve :
`work/scaleway-avx2-20261128/hybrid113m/slowdown-dgx-70m-20261129.json`.

Au contrôle suivant, **23:55 UTC**, le débit GB10 est revenu à environ
4 993 passages/s : 4 504 182 passages supplémentaires en 902,09 s, pour un
total de 74 466 746. Cette reprise est spontanée, sans changement de code,
de limite mémoire ni redémarrage. Elle confirme le caractère transitoire du
ralentissement observé, sans isoler sa cause interne exacte.

| Phase | Limite mémoire totale | Exécution |
|---|---:|---|
| Construction texte et projections | 2 Go, sans swap | Un CPU par machine |
| Calcul des références exactes | 8 Go, sans swap | Préparation hors chronométrage des recherches |
| Recherche | 1 Go, sans swap | CPU 5 sur GB10 / CPU 2 sur EPYC ; lectures vectorielles en `O_DIRECT` |

La mémoire totale comprend le cache système du cgroup ; elle est distinguée du
RSS. L’ouverture, la construction, le calcul des références, l’éviction du cache
SQLite et la latence de recherche sont enregistrés séparément.

Configurations de calibration prévues `(cellules, pool, rerank)` :
`(1536, 4000, 400)`, `(3072, 4000, 400)`, `(6144, 4000, 400)` et
`(12288, 8000, 800)`. Le premier réglage atteignant 95 % de recall dense@10 et
d’accord RRF@10 sur les 16 requêtes de calibration sera gelé pour les deux
machines. Si aucun réglage ne passe, l’insuffisance sera conservée et signalée.
Aucune adaptation ne sera faite sur les 64 requêtes de validation.

Les passes prévues sont `retained / evicted / evicted / retained`, dans des
cgroups neufs. Les IDs, scores, compteurs de candidats et de lectures, médiane,
p95, CPU, RSS et mémoire totale seront conservés dans les lignes brutes.
`retained` désigne le cache SQLite conservé et borné ; les lectures vectorielles
restent en `O_DIRECT`. L’absence de mesures lourdes concurrentes devra être
vérifiée avant de présenter les latences comme isolées.

## Exécution et espace

Les scripts de cette campagne sont dans
`work/scaleway-avx2-20261128/hybrid113m/`. Ils disposent de verrous et de marqueurs
de provenance : une perte SSH ne doit pas provoquer de relance aveugle.

La construction doit passer par 200 000 puis 1 million de passages avant le
corpus complet, dans une base privée, avec admission d’espace disque et réserve
de 50 Go. L’extrapolation de disque sert à autoriser la suite ; elle ne constitue
pas une mesure du stockage final.

L’archivage GB10 a déplacé vers le disque USB **189 722 803 405 octets** de
binaires expérimentaux, représentant **189 722 923 008 octets alloués** sur le
NVMe. Chacun des 18 fichiers a été copié, relu et vérifié avant remplacement de
son chemin par un lien. Le code, les rapports et l’index de référence sur
113 millions sont conservés. Une réutilisation des anciens index archivés peut
nécessiter un rebind de leurs identités de fichiers. Le nouveau benchmark reste
sur NVMe.

La première tentative d’archivage a été interrompue par un **OOM sous une limite
de 1 Go**. La reprise a réussi sous 2 Go après ajout de synchronisations
périodiques et d’évictions du cache des fichiers copiés. Les preuves de l’échec
initial sont conservées. Cet incident concerne **l’outil de préparation et de
copie**, pas l’empreinte mémoire du moteur de recherche.

Les quelque 252 Go de vecteurs et de résidus déjà transférés sur Scaleway sont
réutilisés. Les 60 shards textuels compressés représentent 26,919 Go, auxquels
s’ajoutent les métadonnées. Les vues vectorielles et leurs colonnes sont prêtes
sur les deux machines. Sur Scaleway, seuls les en-têtes des copies privées ont
été rebindés ; les données natives ont été vérifiées inchangées et les pages
ont été régénérées.

## Contrôle de portage sur 1 million, distinct du nouveau benchmark

Le contrôle x86 du corpus historique de 1 million est terminé. Sa première
préparation avait échoué avant toute recherche : un context manager SQLite
ne fermait pas explicitement une connexion de lecture et laissait un journal
WAL non vide. La récupération a fermé les connexions, utilisé le checkpoint
SQLite normal de la copie privée et vérifié l’égalité des empreintes logiques
avec la source immuable. Les preuves de l’arrêt sont conservées. Le compteur
`/proc/self/io` a également été corrigé avant les passes mesurées.

| Régime | Médiane x86, deux passes | p95 x86, deux passes | Médiane ARM historique |
|---|---:|---:|---:|
| Cache SQLite conservé | 721,64 / 732,44 ms | 986,23 / 992,40 ms | 374,51 ms |
| Cache SQLite évincé | 1 144,00 / 1 141,17 ms | 1 497,12 / 1 483,28 ms | 519,42 ms |

Le recall@10 dense et l’accord RRF@10 atteignent **99,84375 %**. Les IDs et
l’ordre des résultats lexicaux, denses et fusionnés sont identiques à ARM ; les
scores RRF sont également identiques. Les scores flottants présentent des
écarts maximaux de `3.552713678800501e-15` en lexical et de
`1.1920928955078125e-07` en dense, sans changement de classement. Les compteurs
de lectures et de candidats sont identiques. Le pic RSS x86 est de 486 à 487 Mo
et le pic cgroup de 679 à 781 Mo, sans OOM ni swap.

Ce contrôle utilise un **sous-ensemble clairsemé de 1 million de passages qui
conserve 200 000 cellules**, avec 49 152 probes, un pool de 16 000 candidats et
2 000 reranks. Il ne représente ni un nouvel index de 1 million construit
normalement, ni la configuration vectorielle 1 536 / 400, ni une recherche
hybride sur le corpus complet. La référence ARM est historique, et non une
réexécution simultanée. L’audit des quatre rapports et des 256 lignes brutes est
dans `work/scaleway-avx2-20261128/hybrid1m/audit-summary.json`.
