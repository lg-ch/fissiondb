# Fission natif : ingestion live, recherche sémantique et filtres exacts

Le 5 décembre 2026, la voie **Fission native (`AnchorIndex`)** fonctionne avec
ingestion durable, divisions de cellules en arrière-plan, catégorie et dates
exactes. Elle constitue le repli demandé par l'utilisateur. L'absorption
automatique du delta dans la cascade immuable n'est pas implémentée par cette
livraison. Aucun résultat de performance de la cascade statique n'est transféré
à Fission.

**Validation fonctionnelle : 176 tests passent et un essai synthétique ingère
110 592 vecteurs de dimension 1 024 sous un plafond total de 2 Go, pendant des
recherches filtrées concurrentes.** Cet essai ne qualifie ni 113 millions ni
1 milliard de vecteurs, et ne mesure pas le recall. L'objectif de p95 inférieur
à 400 ms avec ingestion et RAM totale inférieure à 2 Go à ces échelles reste
à établir.

## Fonctionnalités livrées

- Déclaration `ordered_fields` à la création d'un index vide, persistée dans
  `live/ordered-fields.json` et rechargée à l'ouverture. Une déclaration
  incompatible ou la perte du fichier en présence de données ordonnées est
  refusée.
- Catégorie et champs ordonnés combinés avant admission des candidats :
  timestamps UTC à la microseconde, entiers signés 64 bits, flottants 64 bits
  finis ; égalité, IN, bornes ouvertes/fermées, intervalle inclusif et présence.
  Les timestamps sans fuseau sont refusés ; une plage inversée est vide.
- Encodage dans les métadonnées du journal natif existant : le vecteur et ses
  métadonnées sont validés ensemble. Les insertions acquittées sont cherchables
  immédiatement ; les splits ne nécessitent pas une reconstruction complète.
- Remplacement atomique vecteur/métadonnées, remplacement des métadonnées,
  suppression, idempotence des insertions, checkpoints et récupération.
- CLI de création, serveur HTTP, consultation des documents et sauvegarde /
  restauration portable conservent le contrat ordonné. Les anciens champs non
  déclarés conservent leurs règles historiques.

Le [guide d'utilisation](../OPERATIONS.md#semantic-live-ingestion-with-category-and-exact-timestamps)
donne les commandes et un exemple de recherche catégorie + date.

La voie native alloue ses propres IDs. Elle conserve les IDs lors des mises à
jour mais ne propose pas `expected_revision`, résurrection ou reçus d'opération
de mise à jour. Il n'y a pas de conversion automatique d'une `Collection` mappée
ou d'un index cascade existant. Les textes de date et leurs fuseaux d'origine
ne sont pas conservés : la consultation restitue des microsecondes UTC.
`add_metadata` refuse les champs ordonnés ; leur remplacement passe par
`set_metadata` ou `update`.

## Tests et protocole de l'essai

Le [journal des tests](fission-ordered-live-20261205/tests-final.log) contient
**176 succès en 22,60 s**, sans test ignoré. La sélection couvre le codec exact
et ses bornes extrêmes, la fission native, les requêtes concurrentes,
l'idempotence, les mises à jour et suppressions, les checkpoints, une sortie
brutale après acquittement puis récupération, le chemin ANN avec plus de
4 096 candidats admissibles, CLI/HTTP et sauvegarde/restauration. Les tests de
filtrage comparent aussi des résultats à une référence exhaustive indépendante
sur de petits jeux. Cela n'est pas un recall mesuré sur le corpus 113M.

L'essai final `a2` utilise un index neuf, des vecteurs gaussiens synthétiques et
des métadonnées déterministes ; aucune base historique n'est modifiée. La
machine est ARM aarch64, noyau `6.17.0-1014-nvidia`, avec affinité sur les CPU
5 et 6. Le processus contient le producteur, le lecteur et le worker natif de
fission. Son cgroup neuf impose 2 000 000 000 octets, arrondis par le noyau à
1 999 998 976 octets, et interdit le swap. Les threads OpenMP/BLAS sont limités
à un. L'essai ne comporte pas de BM25.

Paramètres : cellules de 512 vecteurs, plafond de 4 096 cellules, `nprobe=4096`,
`rerank=400`, 432 batches de 256 vecteurs avec group commit et clés
d'idempotence. Les checkpoints automatiques sont désactivés pour placer trois
checkpoints explicites à 32 768, 65 536 et 98 304 insertions. Les deux seeds sont
411 pour la requête et 412 pour l'ingestion.

Le lecteur réutilise **un seul vecteur de requête**. Pour chaque préfixe
acquitté `n`, il cherche `category=kept` et une date dans
`[START + n/4, START + n[`, où `date=START+id` et la catégorie est conservée pour
les IDs multiples de quatre. La sélectivité est donc d'environ 18,75 % du
préfixe. Cette borne haute exclut les insertions concurrentes ultérieures.
Chaque réponse doit contenir dix IDs uniques, tous admissibles, avec des scores
finis. L'audit vérifie aussi l'ordre des scores.

L'agrégat de latence regroupe les recherches durant les **préfixes croissants
et le drainage final**. Sur 3 059 recherches, seulement 134 portent sur le
préfixe final de 110 592 vecteurs. Le client est en boucle fermée, sans charge
HTTP ni mesure d'attente avant lancement d'un appel. `nprobe` dépasse le nombre
final de cellules : ce réglage n'est pas une calibration à grande échelle.

## Résultats effectivement mesurés

Source : [rapport complet a2](fission-ordered-live-20261205/report.json),
[lignes brutes](fission-ordered-live-20261205/queries.jsonl) et
[audit indépendant des traces](fission-ordered-live-20261205/audit-a2.json).
Le p95 est le rang `ceil(0,95 × N)` ; la médiane est la médiane usuelle.

| Mesure | Résultat a2 |
|---|---:|
| Vecteurs insérés / dimension | 110 592 / 1 024 |
| Recherches filtrées vérifiées | 3 059 |
| Latence d'appel recherche, médiane / p95 / max | 3,765 / 14,612 / 19,337 ms |
| Acquittement d'un **batch de 256**, médiane / p95 / max | 30,428 / 40,378 / 53,172 ms |
| Checkpoints aux trois préfixes | 30,279 / 34,898 / 182,435 ms |
| Drainage final des splits | 1,162 s |
| Splits publiés / cellules finales | 573 / 575 |
| Recherches pendant préparation de splits, compteur natif | 1 233 |
| Splits en attente / préparation après drainage | 0 / 0 |
| Pic RSS | 99 356 672 octets |
| Pic cgroup observé, cache compris | 1 137 491 968 octets |
| Événements OOM / OOM kill / dépassement mémoire | 0 / 0 / 0 |
| Swap courant / plafond swap | 0 / 0 octet |

La latence de recherche mesure l'appel Python complet, compilation des filtres
et attente interne incluses. L'ouverture, la réouverture, l'écriture des traces
et les opérations de contrôle sont hors de ce timer. Les checkpoints sont
chronométrés séparément ; leurs éventuelles attentes à l'intérieur d'un appel
de recherche restent incluses. Il ne faut pas additionner les checkpoints aux
quantiles servis. Ces quantiles synthétiques ne sont pas un résultat MS MARCO.

La mémoire est celle du processus et de son cgroup complet : ingestion,
recherche, fission, cache de fichiers, checkpoints, fermeture/réouverture et
hachage des traces. La lecture finale du pic intervient après ces opérations,
avant la sérialisation du rapport ; le pic systemd après sortie n'est plus
disponible. Le [relevé de l'unité](fission-ordered-live-20261205/service-a2.json)
confirme une sortie avec code 0, sans processus restant. La durée globale du
runner, distincte du temps servi, est de 16,267 s.

Après ingestion, le runner remplace le vecteur et les deux métadonnées de
l'ID 0, vérifie son nouveau filtre et son score, supprime l'ID 4 et vérifie son
absence. La réouverture conserve le schéma, 110 592 IDs alloués, une suppression
et 110 591 documents actifs. Les 110 593 records internes incluent le
remplacement ; ils ne représentent pas 110 593 insertions.

## Limites de capacité et suite de qualification

Les métadonnées natives et leurs bitmaps Roaring restent résidents. Un champ
ordonné présent utilise 17 tags de préfixes ; une plage se décompose en au plus
464 clés. Le plafond de 256 tags par document reste applicable. La cardinalité
des valeurs fait croître le dictionnaire : **ce stockage ne constitue pas une
preuve de mémoire bornée à 2 Go pour 113M ou 1B**. Le plafond de cellules peut
également arrêter les splits et augmenter leur taille. Les checkpoints peuvent
bloquer des opérations ; ils doivent faire partie du prochain protocole sous
charge durable.

La prochaine qualification doit mesurer le chemin Fission sur le corpus 113M,
avec ingestion prolongée, requêtes distinctes et filtres représentatifs
(notamment dates rares), oracle dense local pour le recall, mêmes critères
d'exactitude après mutation/récupération, et plafond total de 2 Go incluant les
caches. La cible p95 de 400 ms ne sera acquise que sur ces mesures. Le passage
à 1B vient ensuite ; aucune extrapolation de cet essai n'est publiée comme
résultat. La cascade conserve séparément son delta plafonné et son besoin
d'absorption automatique non terminé.

## Traçabilité

HEAD reste `e807a4485a951f96b70bc35feb24b853b11c73de` ; les modifications de cette
livraison sont dans l'arbre de travail. La
[provenance](fission-ordered-live-20261205/provenance.json) enregistre les SHA
des sources utilisées et de la bibliothèque native effectivement chargée.
La [vérification](fission-ordered-live-20261205/verification.json) précise la
commande de compilation, la sélection pytest et les SHA des fichiers livrés.
La bibliothèque de test est isolée dans `work/fission-live-ordered-20261205` ;
elle ne remplace pas le binaire historique à la racine.

Un pilote `a1` reste conservé dans `work` et n'est pas combiné à `a2`. Les preuves
publiées sont inventoriées dans le
[manifest](fission-ordered-live-20261205/manifest.json), sans index, base,
bibliothèque binaire ni secret. Les résultats BM25 antérieurs restent conservés
et la campagne abandonnée n'a pas été relancée.
