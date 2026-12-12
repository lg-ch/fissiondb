# Lecture sélective des résidus : 113M, 6 décembre 2026

Le premier lecteur expérimental réduit les octets lus, mais **ralentit la
recherche sur GB10 et Scaleway**. Il reste désactivé par défaut. Les comparaisons
ABBA sur les deux architectures sont terminées et auditées.

## Comparaison GB10 terminée

Corpus MS MARCO de 113 520 750 vecteurs, dimension 1024, filtres catégorie/date
exacts, configuration gelée 12 288 cellules / rerank 400. Quatre passes ABBA
désactivé/activé/activé/désactivé, chacune dans un cgroup neuf de 4 Go sans swap,
affinité réelle 5–6 et quota de deux CPU. Chaque passe contient 16 requêtes de
préchauffage puis les mêmes 64 requêtes de validation : 256 mesures au total,
64 requêtes distinctes. Les préparations 1B sont gelées pendant ces passes,
avec leurs PID et invocations conservés, puis reprises après la comparaison.

| Mesure regroupée | Lecture complète | Lecture sélective |
|---|---:|---:|
| Recall@10 | 98,90625 % | 98,90625 % |
| Médiane servie | 305,443 ms | 332,206 ms |
| p95 servi | 346,959 ms | 393,376 ms |
| Maximum servi | 386,035 ms | 466,505 ms |
| Octets moyens lus par requête | 1 028 734 656 | 344 090 432 |
| Temps I/O moyen | 185,253 ms | 201,687 ms |
| Temps score/préparation moyen | 88,298 ms | 101,858 ms |

Tous les IDs, bits de scores, signatures des cellules routées et du tas de
candidats, nombres d’entrées et cardinalités de filtres sont identiques entre
les quatre passes. Les neuf fichiers sources ont la même identité avant/après
et entre passes. Les copies figées des bindings, helpers, bibliothèque et
protocole conservent leurs SHA. Aucun fallback du lecteur, échec d’intégrité,
OOM ou swap. Le pic cgroup observé est de **3 295 395 840 octets**.

Le même binaire ouvre le fichier d’IDs dans les deux modes. Cette comparaison
isole la lecture sélective ; le mode désactivé conserve la table de checksums
du sidecar. Ce n’est donc pas une mesure de son coût total face au produit sans
sidecar. Copies privées, ouverture et éviction précèdent les latences servies ;
leurs allocations attribuées au cgroup entrent dans le pic mémoire observé.

## Limite de qualification du cache GB10

L’éviction ciblée `POSIX_FADV_DONTNEED` est demandée sur chaque source. `mincore`
confirme zéro page résidente pour les fichiers observables. Plusieurs gros
fichiers appartiennent à root et sont accessibles seulement en lecture au
worker : le noyau masque leur résidence en retournant tous les bits à 1. Leur
résidence réelle est donc enregistrée comme **inconnue**, sans changer leurs
permissions ni leur propriétaire. Le pic cgroup ne certifie pas l’attribution
de tout éventuel cache antérieur de ces fichiers. Aucun cache global n’est vidé.

La tentative locale a5 a échoué avant ouverture et n’a servi aucune requête.
Un changement tardif de l’instrumentation d’ouverture a également croisé son
lancement ; les deux versions et les horodatages sont conservés. La tentative
a6 utilise des copies figées propres et constitue la seule mesure locale citée.

## Ce que les compteurs expliquent

Le mode sélectif émet en moyenne 10 672 requêtes de lecture d’IDs et 45 100
requêtes de codes par recherche, soit environ 55 773 I/O. Une requête de codes
ne lit en moyenne que 5 448 octets. Les vagues de 256 I/O au maximum sont
entièrement terminées avant la suivante. Le lecteur parcourt aussi deux fois
les 13,68 millions d’IDs candidats pour tester leur éligibilité.

Ces observations justifient d’expérimenter la fusion de courtes plages de
lecture et la mémorisation ordonnée des positions éligibles. Elles ne prouvent
aucun gain de ces variantes. Aucun paramètre n’a été adapté sur cette validation.
Une nouvelle variante devra passer les contrôles de parité, corruption et
budget mémoire, puis une nouvelle comparaison avant toute activation.

## Comparaison Scaleway terminée

Le même protocole ABBA utilise quatre nouveaux cgroups de 4 Go, sans swap,
affinité réelle 5–6 et quota de deux CPU sur l’EPYC 7232P. Le binaire AVX2 passe
les huit tests de correction avant mesure. Les données existantes sont
réutilisées ; le sidecar est reconstruit localement sans transfert de corpus.

| Mesure regroupée | Lecture complète | Lecture sélective |
|---|---:|---:|
| Recall@10 | 98,90625 % | 98,90625 % |
| Médiane servie | 500,086 ms | 838,592 ms |
| p95 servi | 554,439 ms | 974,811 ms |
| Maximum servi | 575,215 ms | 1 038,623 ms |
| Octets moyens lus par requête | 1 028 734 656 | 344 090 432 |
| Temps I/O moyen | 205,221 ms | 531,998 ms |
| Temps score/préparation moyen | 226,535 ms | 244,262 ms |

Les 256 mesures conservent exactement IDs, bits de scores, signatures des
candidats, filtres et sources entre modes sur Scaleway. Le pic cgroup, y compris
la capture après fermeture, est de **3 298 410 496 octets**, sans OOM ni swap.
Ici, le worker possède les neuf fichiers sources : `mincore` confirme zéro page
résidente avant chaque ouverture après l’éviction ciblée. Cette vérification
complète de la résidence initiale est plus forte que celle possible sur GB10.

Les 55 773 petites I/O moyennes sont identiques au cas GB10 ; leur coût domine
la régression distante. Les top10 ordonnés sont également identiques entre GB10
et x86, avec un écart maximal de score de 1,78814e-7. Les signatures complètes
incluent les bits des scores flottants et diffèrent entre architectures : elles
ne prouvent pas à elles seules l’identité de tous les IDs candidats entre ARM
et x86. La parité exacte des candidats entre modes est vérifiée séparément sur
chaque architecture.

## Variante a7 : coalescence bornée, résultat GB10 négatif

Une seconde variante conserve les positions éligibles dès le premier parcours
et fusionne seulement les trous de 16 Kio maximum dans une même plage de cellule.
Le seuil est fixé avant la comparaison. L’allocation des positions entre dans
le budget ; les compteurs d’octets/pages incluent les trous effectivement lus.
Dix contrôles de correction passent sur la bibliothèque ARM isolée, dont une
comparaison indépendante des plages et tous les 4 096 motifs de 12 pages.

Une nouvelle comparaison ABBA GB10 de 256 mesures, même panel/configuration et
mêmes limites, conserve la parité exacte, sans OOM, swap ou fallback. Le résultat
reste négatif : médiane **305,399 → 348,520 ms**, p95 **348,589 → 392,595 ms**.
Le recall reste à 98,90625 %. Les lectures moyennes passent de 1 028 734 656 à
567 987 200 octets. Les requêtes de codes diminuent à 19 055 par recherche,
soit 24 645 octets par lecture en moyenne, auxquelles s’ajoutent 10 672 lectures
d’IDs. Le temps score/préparation moyen baisse légèrement, de 88,689 à 83,217 ms,
mais le temps I/O augmente de 185,347 à 230,397 ms.

Les vagues IDs puis codes restent séquentielles, sans le recouvrement du lecteur
complet. La coalescence seule ne suffit donc pas dans ce test. Cette variante
reste désactivée. Sa comparaison x86 n’a pas été exécutée ; la reprise du
10 décembre récupère seulement l’essai quatre cœurs déjà terminé et ne lance
aucune nouvelle exploration. La limite de qualification du cache GB10 s’applique
également à a7. Aucune autre variante n’est promue sur ces résultats.

Preuves : [manifest local a6](filtered-residual-io-113m-20261206/manifest-local-a6.json),
[audit et profil GB10](filtered-residual-io-113m-20261206/local-sidecar-a6-independent-audit-profile.json),
[manifest Scaleway](filtered-residual-io-113m-20261206/manifest-scaleway-a5.json),
[audit et profil Scaleway](filtered-residual-io-113m-20261206/scaleway-sidecar-a5-independent-audit-profile.json),
[manifest GB10 a7](filtered-residual-io-113m-20261206/manifest-local-a7.json),
[profil GB10 a7](filtered-residual-io-113m-20261206/local-sidecar-a7-independent-audit-profile.json).
