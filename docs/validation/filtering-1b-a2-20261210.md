# Filtrage natif — candidat a2, 10 décembre 2026

Le candidat corrige la construction du masque exact et réduit les lectures
redondantes des métadonnées. Cette qualification établit la correction
fonctionnelle et l’intégration du produit ; elle ne mesure aucun gain de latence
ni de QPS sur un milliard de vecteurs. La comparaison NVMe reste distincte.

## Changements et périmètre

Le masque n’énumère plus chaque ID des conteneurs Roaring denses. Les bitsets
sont copiés par mots, les runs remplis par plages, et seuls les tableaux épars
énumèrent leurs valeurs. Les conteneurs partagés restent en lecture seule. La
construction retire ensuite uniquement les IDs ayant un vecteur de remplacement.
Une modification de métadonnées seule conserve son vecteur figé.

Chaque groupe OR de métadonnées lit une seule fois les alias d’un même payload,
réunit les métadonnées figées, retire `metadata_replaced`, puis ajoute les tags
live actuels. Les groupes restent intersectés. Les contrôles de checksum,
format portable et bornes d’IDs sont conservés. Aucun cache de postings décodés
n’est ajouté.

Le masque garde son allocation bornée et comptée : `8 × ceil(N/64)` octets,
soit 125 000 000 octets à un milliard, plus les allocations existantes du contexte.
La liste temporaire de déduplication utilise au maximum 524 288 octets pour
65 536 clés sur une machine 64 bits. Si son allocation échoue, les lectures
répétées exactes sont utilisées. Le repli Roaring du masque reste disponible.

Les mesures de phases sont propres à chaque contexte, réinitialisées à chaque
appel et accessibles par une API expérimentale séparée. Elles distinguent
lecture, contrôle d’intégrité, décodage, OR/AND, export du masque et retrait des
vecteurs remplacés. L’API standard ne lit aucune horloge de profilage.

## Qualification

- 38 tests ciblés passent : conteneurs array/run/bitset/COW, limites 63/64 et
  65 535/65 536, dernière région partielle, canaris mémoire, alias entre groupes,
  injection d’échec d’allocation, suppression, remplacement de métadonnées et
  de vecteurs, live et réouverture.
- Un contrôle supplémentaire passe pour le refus du profil après une entrée
  native invalide et l’isolation de deux contextes recherchant simultanément.
  Les profils du filtrage de métadonnées sont également vérifiés avec quatre
  lecteurs concurrents.
- La petite fixture générée de 5 120 vecteurs de dimension 1 024 produit avec
  a1 et a2 les mêmes IDs, bits de scores, snapshots, candidats, entrées, octets
  lus et journal durable, avant et après CRUD/réouverture. Ce n’est pas une
  mesure de performance 113M ou 1B.
- Les revues statiques indépendantes n’ont relevé aucun blocage.

Le snapshot a2 dérive du `native-a1` scellé utilisé pour DEEP1B, avec les mêmes
options de compilation et six fichiers natifs modifiés seulement. Son SHA de
bibliothèque est
`96a461c8b749d87157e63d96a4f79789a438195a95336062d251be3af124608a`.
L’évaluateur, son protocole, ses sources Python et la bibliothèque a1 restent
inchangés. Aucun budget ANN, filtre ou paramètre de recall n’est adapté.

## Produit standard et paquet

Les onze anciens binaires ont été copiés avec vérification SHA avant la
reconstruction standard. Les options expérimentales restent désactivées.
La suite d’intégration passe : **417 tests réussis, huit skips**, sans erreur.
Le wheel reconstruit, installé dans un répertoire isolé, passe les contrôles
CRUD, recherche par pattern, IDs par index, timestamp au-delà de `2**53`,
int64 maximal, idempotence, filtre vide et réouverture.

Bibliothèque standard :
`3ea0ab890bf37d2ca4782926b7cf9fccb8f6b5c77b855978b594171b0a2b3086`.
Wheel ARM64 :
`653917b918ccc5aabd319a0780e5cfdda1233aa572af4e883541a6def7b18f3a`.

Les preuves sélectionnées, les fichiers natifs modifiés, les tests et le contrat
des compteurs sont conservés dans
[`filtering-1b-a2-20261210`](filtering-1b-a2-20261210/manifest.json).
Les bases, vecteurs, anciens binaires et secrets ne sont pas inclus.
