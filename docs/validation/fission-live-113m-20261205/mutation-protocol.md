# Qualification Fission 113M : mutations, recherche et reprise

Proposition de protocole du 5 décembre 2026. Ce document et ses tests génériques
ne constituent pas des résultats 113M. Aucun index ni corpus n'a été ouvert ou
modifié pour les produire. La dernière qualification synthétique à 110 592
vecteurs faisait les insertions pendant les recherches ; son update et son
delete intervenaient après l'arrêt du lecteur. Elle utilisait une fermeture
propre. La nouvelle campagne doit explicitement couvrir les trois lacunes.

## Sources et couverture

- Base immuable : exactement 113 520 750 IDs `[0, N)`, dimension 1024, mêmes
  fichiers vectoriels et index existants vérifiés par identités/manifests.
- État mutable privé neuf : métadonnées disque, journal, tombstones, overrides,
  codes/cellules de fission, schéma ordonné ; aucun lien vers un état mutable de
  référence. Les fichiers sources doivent rester inchangés après la campagne.
- Nouvelles insertions : IDs `[N, N+L)`, sans collision ni réutilisation d'ID
  supprimé. Publier séparément `allocated_count`, `deleted_count`, `active_count`.
- Catégories et dates synthétiques indépendamment calculables pour TOUS les IDs
  de base. Le manifest doit attester la couverture complète ; ajouter des tags
  uniquement aux mutants ne qualifie pas les filtres sur le corpus 113M.
- Dates : contrat `timestamp`, microsecondes UTC int64 ; catégories scalaires.
  Garder les filtres représentatifs ~0,5 % du corpus, plus des filtres larges et
  rares documentés. Les filtres de cardinalité ≤4096 empruntent un parcours
  exact natif : les sentinelles très sélectives prouvent CRUD, pas le p95 ANN
  des filtres usuels. Publier la cardinalité et la route de chaque requête.

## Driver et traces

Un processus moteur possède l'unique handle writable, un thread écrivain et
au moins un thread lecteur avec son contexte propre. Un contrôleur extérieur
orchestré ne modifie aucun fichier moteur. Toutes les requêtes/mutations ont
des timestamps `monotonic_ns` avant appel et après retour, ainsi que l'ID
requête, filtre exact, IDs/scores retournés, statistiques natives et epoch.
Chronométrer l'appel public complet, compilation de filtre et attente de verrou
comprises. Tracer ACK d'écriture, checkpoints et pauses séparément.

L'écrivain est séquentiel. Une ligne d'intention durable décrit l'opération et
le payload/source+SHA AVANT appel ; une ligne ACK durable est écrite après le
retour. Le contrôleur conserve l'ACK reçu hors du processus qu'il tuera. Les
vectors des mutations et leurs métadonnées sont rejouables depuis des fichiers
bornés, pas depuis l'index moteur. Une insertion groupée ne dépasse pas 256
éléments par événement : le wrapper découpe les plus grands lots en appels
natifs distincts. Un échec partiel ne doit jamais être journalisé comme succès
atomique du lot entier. Aucun retry aveugle sur timeout/SSH.

## Matrice de mutations obligatoire

Exécuter chaque cas sur des IDs de base répartis entre cellules et sur des IDs
live, avant/après split et checkpoint. Une partie des IDs de base provient des
vrais top10 exacts afin d'exercer les anciens candidats, pas seulement des
documents artificiels faciles à retrouver.

| Cas | Avant | Après ACK et après réouverture |
| --- | --- | --- |
| Insertion | ID absent | ID unique, vecteur courant et catégorie/date présents |
| Changement de catégorie | filtre A satisfait | absent de A, admissible dans B |
| Changement de date | intérieur de la fenêtre | extérieur, puis retour avec bornes ±1 µs |
| Changement de vecteur | voisin d'une requête ancienne | ancien score supprimé, score du nouveau vecteur |
| Update combiné | ancien vecteur + A + date ancienne | nouveau vecteur + B + date nouvelle atomiques |
| `set_metadata` | catégories/dates base ou live | remplacement complet, aucun ancien tag hérité |
| Date manquante | date présente | exclu des plages et d'`exists`, catégorie reste correcte |
| Suppression | ID courant, parfois déjà mis à jour | jamais retourné aux appels commencés après ACK |
| Suppression répétée | tombstone existant | succès sans changement de compte ni résurrection |
| Update après suppression | tombstone existant | refus, tombstone conservé |
| Retry insert identique | reçu durable | même ID, aucun append supplémentaire |
| Retry insert conflictuel | même clé, payload différent | conflit, aucun changement |

Une absence dans top10 ANN ne prouve pas une suppression ou un changement de
filtre : compléter avec `documents(where=...)`/`get_vector`, sentinelles exactes
`allowed_ids`, ancienne/nouvelle fenêtre et un oracle. Inversement, toute
réapparition d'un ID supprimé après ACK est une erreur même si le recall moyen
reste bon. Tester les retries d'insertion après update et après suppression :
le reçu conserve l'ID original et ne doit pas restaurer l'ancien contenu.

## Concurrence et oracle indépendant

La lecture native prend un verrou partagé pour toute la recherche. Une réponse
qui chevauche un update/delete peut légitimement refléter l'état entier avant
ou après. Il est incorrect de forcer rétroactivement l'absence d'un ID dont la
suppression a été acquittée PENDANT la requête. En revanche un appel commencé
après l'ACK doit voir la suppression.

`mutation_audit.Ledger` vérifie les transitions et calcule les epochs
admissibles à partir des intervalles. `verify_query` exige qu'UN SEUL état
admissible explique tous les hits et, si fourni, leurs scores de version. Ceci
détecte un mélange impossible de vieux/nouveaux tags ou vecteurs. Cela valide
l'appartenance, pas le recall ni la complétude d'une réponse vide.

Créer des barrières reproductibles avant ingestion, au milieu avec une queue
fission éventuelle, après mutations, après drain/checkpoint, après réouverture
et après crash. Geler les mutations seulement pendant ces validations ; ne pas
relancer les passes précédentes. Pour chaque epoch, produire un oracle dense
indépendant depuis la référence exhaustive, en supprimant anciens overrides et
tombstones, puis en ajoutant les versions live courantes.

`stream_exact_cosine` propose un calcul indépendant float64, en blocs, avec
prédicat calculé sans le moteur. Il vérifie la continuité des blocs reçus ; le
driver doit aussi vérifier premier ID=0, nombre final=N, SHA/identités sources,
et couverture des vecteurs live. Comparaison numérique : la base native
normalise les f16 en f32, les mutations sont normalisées par norme float64 puis
stockées en f32 et le score natif s'accumule en f32. Fixer la tolérance avant
validation, publier les écarts et traiter explicitement les égalités autour
du 10e rang. L'oracle mathématique n'est pas annoncé comme bit-identique au
natif. Un top100 exhaustif antérieur peut être réutilisé avec une preuve de
couverture : après retrait de TOUS les IDs base modifiés, au moins dix voisins
de la fenêtre doivent survivre. Aucun document initialement au-delà du rang100
ne peut alors entrer dans le top10 des voisins inchangés. Fusionner ensuite
TOUS les voisins live admissibles et TOUS les overrides actuels. Sans cette
preuve, une suppression/déplacement peut nécessiter un document au-delà de la
fenêtre : un nouveau scan exhaustif est alors obligatoire.

Mesurer recall@10 seulement sur des epochs stables avec oracle correspondant.
Pendant les mutations, publier latence et audit de snapshot, ou bornes de
recall sur TOUS les epochs admissibles ; ne pas comparer au seul oracle final.

## Crash, snapshot et reprise

1. Démarrer depuis un état privé, réaliser insert/update/delete de base et live,
   recevoir et fsync leurs ACK dans le contrôleur, laisser les lecteurs actifs.
2. Tuer le processus moteur par SIGKILL sans `close()`, puis attendre sa mort et
   la libération du verrou. Ne pas supprimer ni « réparer » le journal à la main.
3. Rouvrir dans un cgroup neuf ≤2 Go sans swap, en rechargeant le schéma enregistré.
   Vérifier tous les ACK, dates, catégories, vecteurs, reçus et tombstones.
4. Réconcilier toute intention sans ACK : elle peut être durable ou absente.
   Inserts : même clé+payload. Updates : lire la version avant réémission du
   même remplacement. Deletes : répétition idempotente. Ne pas inventer d'ACK.
5. Répéter avant/après checkpoint, avec mise à jour après checkpoint puis delete.
   Les hooks natifs de panne peuvent compléter les tests petits ; un SIGKILL
   au hasard ne prouve pas à lui seul un crash au milieu d'un checkpoint.
6. Snapshot/backup inclut journal cohérent, schéma ordonné ET métadonnées base
   readonly. Restauration dans un nouveau répertoire ; vérification identique
   avant et après compaction. Retrait du fichier base-tags/empreinte incorrecte
   doit faire échouer explicitement, jamais fournir silencieusement des filtres
   live seuls. Les anciens backups sans base-tags restent compatibles.

## Admission et critères

Fixer configuration, jeu de calibration séparé, requêtes de validation,
sélectivités, débit d'écriture et seuil de recall AVANT les mesures. Le cgroup
de service neuf plafonne 2 000 000 000 octets, cache et ouverture inclus, swap=0.
Le producteur, le thread lecteur, les journaux, les splits et checkpoints
nécessaires au service font partie de ce coût ; l'oracle exhaustif séparé est
hors mesure et ses ressources sont publiées comme préparation.

Critères : zéro hit supprimé/stale/incompatible avec un snapshot, zéro mutation
ACK perdue après crash/restauration, zéro doublon/reçu conflictuel accepté,
zéro OOM/swap, p95 servi <400 ms à charge d'écriture documentée, recall selon
seuil gelé. Un échec mémoire ou latence est conservé comme échec mesuré, sans
abaisser a posteriori le corpus, la sélectivité ou la cadence. Publier médiane,
p95/max, temps ouverture/checkpoint/reprise, débit et ACK d'écriture, profondeur
de queue fission, RSS et pic cgroup. Ne rien extrapoler à 1B.

## Programme concret livré, à exécuter uniquement par le contrôleur

`mutations.py worker` exige la calibration gelée et corrigée pour la
normalisation native, les 131 072 insertions `ID=N+i, source=i`, leurs reçus
`113m-live-i`, et `live-oracle.npz` couvrant tous leurs candidats admissibles.
Il refuse un répertoire de résultats existant. Huit IDs base pris dans les
voisins exacts, huit live et huit nouvelles insertions subissent les opérations
ci-dessus pendant une boucle des 64 requêtes de validation. Les 100 voisins
exacts base conservent donc au moins 92 IDs inchangés par requête ; le programme
vérifie néanmoins la borne pour chaque snapshot. Les derniers changements
sont acquittés APRÈS le checkpoint pour tester la reprise de son suffixe.

La version native ajoute à chaque réponse `snapshot.count`, `journal_bytes`,
`deleted_count` et `filter_cardinality`, capturés sous le verrou de lecture.
L'audit rattache précisément cette frontière à un état du ledger, vérifie
filtre, suppression, version du score, cardinalité et recall. Les suppressions
répétées peuvent partager un offset de journal : leurs timestamps empêchent de
choisir artificiellement un événement futur. Les latences pendant la phase de
mutations et celles chevauchant un appel d'écriture sont publiées séparément.

Après fsync des intentions, ACK, vecteurs actuels de contrôle, traces et audit,
le worker écrit `mutations/ready.json`, garde le moteur ouvert et continue à
lire. Le contrôleur vérifie PID/unité/invocation, conserve une preuve du signal
SIGKILL et attend la libération du verrou. `mutations.py recovery` ouvre alors
le même état privé dans un cgroup neuf et vérifie tous les objets modifiés,
les reçus d'insertion (y compris les IDs supprimés), puis les 64 requêtes et
leur oracle au snapshot final. Le programme ne peut pas prouver lui-même le
signal reçu : la preuve de terminaison appartient au contrôleur.
