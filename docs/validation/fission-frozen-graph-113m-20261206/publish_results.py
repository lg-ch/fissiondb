#!/usr/bin/env python3
"""Publish audited results only; never launches workers or changes source data.

The default mode validates prerequisites and renders a preview in memory.
--publish explicitly creates the selected proof bundle and Markdown report. No
existing report/bundle/publication record is overwritten. This publisher is not
imported by the sealed measured runners.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
NAME = 'fission-frozen-graph-113m-20261206'
DESTINATION = ROOT/'docs/validation'/NAME
REPORT = DESTINATION.with_suffix('.md')
PRIOR = ROOT/'docs/validation/fission-live-113m-20261205.md'
MAX_FILE = 64 * 1024 * 1024
MAX_BUNDLE = 128 * 1024 * 1024
ALLOWED_SUFFIXES = {'.json', '.jsonl', '.py', '.c', '.h', '.inc', '.md', '.log'}


def require(value, message):
    if not value:
        raise ValueError(message)


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while data := stream.read(1024 * 1024):
            digest.update(data)
    return digest.hexdigest()


def read(path):
    return json.loads(Path(path).read_text())


def json_bytes(value):
    return (json.dumps(value, indent=2, allow_nan=False, ensure_ascii=False)+'\n').encode()


def n(value, digits=2):
    return f'{value:,.{digits}f}'.replace(',', '\u202f').replace('.', ',')


def pct(value):
    return n(value*100, 4)+' %'


def link(relative, label=None):
    return f'[{label or relative}]({NAME}/{relative})'


def memory(value):
    result = value.copy()
    events = result['memory.events']
    if isinstance(events, str):
        events = dict(line.split() for line in events.splitlines())
    require(0 < int(result['memory.max']) <= 2_000_000_000, 'Runtime memory limit invalid')
    require(int(result['memory.swap.max']) == int(result['memory.swap.current']) == 0, 'Runtime swap observed')
    require(all(int(events[key]) == 0 for key in ('oom', 'oom_kill', 'oom_group_kill')), 'Runtime OOM observed')
    return result


def verify_audit(path):
    audit = read(path)
    require(audit['status'] == 'pass' and audit['crud_required'] is True, 'Need passing comparison audit with --require-crud')
    require(not audit['missing'] and not audit['failures'], 'Audit is incomplete or failed')
    require([r['mode'] for r in audit['runs']] == ['baseline', 'graph', 'graph', 'baseline'], 'Expected four ABBA runs')
    require(all(r['inserted'] == 65536 for r in audit['runs']), 'Unexpected insertion count')
    require(audit['aggregate']['baseline']['inserted'] == audit['aggregate']['graph']['inserted'] == 131072, 'Unexpected grouped count')
    require(len(audit['memory_observations']) > 0, 'Missing memory observations')
    # Detect a result changing between audit and publication, including small
    # binary truth references. Those references are verified, never copied.
    for source, expected in audit['proofs'].items():
        p = Path(source)
        require(p.is_file() and p.stat().st_size == expected['bytes'] and sha(p) == expected['sha256'],
                f'Audited proof changed: {source}')
    require(sha(HERE/'audit_comparison.py') == audit['auditor_sha256'], 'Auditor changed after this audit')
    return audit


def load_crud():
    run = HERE/'runs/run3-graph'
    ready = read(run/'mutations/ready.json')
    recovery = read(run/'mutations/recovery/report.json')
    ann = read(run/'ann-crud/report.json')
    require(ready['status'] == 'ready_for_controller_sigkill' and recovery['status'] == 'complete' and ann['status'] == 'pass',
            'CRUD/recovery/ANN evidence is incomplete')
    require(ready['ledger_sha256'] == sha(run/'mutations/ledger.jsonl') == ann['ledger_sha256'], 'CRUD ledger changed')
    require(ready['raw_queries_sha256'] == sha(run/'mutations/queries.jsonl'), 'CRUD query trace changed')
    require(recovery['worker_ready_sha256'] == sha(run/'mutations/ready.json'), 'Recovery uses another ready state')
    require(ann['recovery_report_sha256'] == sha(run/'mutations/recovery/report.json'), 'ANN uses another recovery')
    require(ann['raw_queries_sha256'] == sha(run/'ann-crud/queries.jsonl') and
            ann['audit_sha256'] == sha(run/'ann-crud/audit.jsonl'), 'ANN traces changed')
    require(ann['all_snapshots_broad_ann'] and ann['all_returned_ids_and_scores_verified'] and ann['journal_unchanged'],
            'ANN/CRUD integrity checks failed')
    require(ann['live_targets'] == 16 and ann['deleted_targets'] == 8 and ann['outcomes']['found'] == 16 and
            ann['outcomes']['deleted_absent'] == 8, 'Expected 16 surviving and 8 deleted targets')
    require(recovery['acknowledged_state_preserved'] and recovery['idempotency_receipts_preserved'], 'Recovery did not preserve acknowledged state')
    require(ready['snapshot_audit']['ambiguous_numeric_boundaries'] == recovery['snapshot_audit']['ambiguous_numeric_boundaries'] == 0, 'Ambiguous CRUD oracle boundary')
    for report in (ready, recovery, ann):
        memory(report['memory'])
    return ready, recovery, ann


def isolated_diagnostic():
    directory = HERE/'isolated-write'
    report_path = directory/'ingestion/report.json'
    audit_path = directory/'ingestion/journal-audit.json'
    if not report_path.exists() and not audit_path.exists():
        return None
    require(report_path.exists() and audit_path.exists(), 'Write-only diagnostic exists but is not fully audited')
    report, audit = read(report_path), read(audit_path)
    require(report['status'] == 'complete' and audit['status'] == 'pass', 'Write-only diagnostic did not pass')
    require(report['concurrent_search'] is False and report['search_queries'] == 0 and
            report['recall_measured'] is False and report['query_latency_measured'] is False, 'Diagnostic scope changed')
    require(audit['ledger_sha256'] == sha(directory/'ingestion/batches.jsonl'), 'Diagnostic ledger changed')
    require(audit['insertions_verified'] == audit['normalized_vectors_bit_identical'] == report['inserted'] == 65536,
            'Diagnostic journal coverage incomplete')
    require(audit['all_checksums_exact'] and audit['all_metadata_exact'] and audit['routing_previous_chains_exact'] and
            audit['all_idempotency_tokens_and_payload_digests_exact'], 'Diagnostic journal validation incomplete')
    memory(report['memory']);memory(audit['memory'])
    # Require terminal success rather than publishing an intermediate report.
    for phase in ('initialize', 'ingestion', 'journal-audit'):
        final = read(directory/f'final-{phase}-a1.json')['properties']
        require(final['MainPID'] == '0' and final['Result'] == 'success' and final['ExecMainStatus'] == '0',
                f'Diagnostic phase not terminal success: {phase}')
    return report


def criteria(audit):
    result = {}
    for mode in ('baseline', 'graph'):
        value = audit['aggregate'][mode]
        panel = value['query_groups']['starts_during_writer']
        checks = {'throughput_above_1000_vps': value['ack_plus_drain_vectors_per_second'] > 1000,
                  'served_p95_below_400_ms': panel['latency']['p95_ms'] < 400,
                  'complete_64_query_panel': panel['complete_64_query_panel'],
                  'equal_query_dense_recall_at_least_98pct': panel['equal_query_mean_recall10'] >= .98,
                  'total_cgroup_at_most_2GB': value['cgroup_peak_bytes'] <= 2_000_000_000,
                  'no_oom_no_swap': all(all(v == 0 for v in m['oom'].values()) and m['memory.swap.current'] == 0
                      for m in audit['memory_observations'])}
        result[mode] = dict(checks, all_targets_met=all(checks.values()))
    return result


def render(audit, crud, isolated):
    campaign, protocol, preflight = read(HERE/'campaign.json'), read(HERE/'protocol.json'), read(HERE/'routing-preflight.json')
    aggregate, tests = audit['aggregate'], read(HERE/'native-tests/verification.json')
    chosen = next(row for row in preflight['qualification'] if row['ef'] == campaign['profile_ef'])
    c = criteria(audit)
    baseline, graph = aggregate['baseline'], aggregate['graph']
    change = (graph['ack_plus_drain_vectors_per_second']/baseline['ack_plus_drain_vectors_per_second']-1)*100
    q = graph['query_groups']['starts_during_writer']
    lines = [f'# Routage par graphe et ingestion Fission sur 113 millions — 6 décembre 2026', '',
        f'Le graphe atteint **{n(graph["ack_plus_drain_vectors_per_second"])} vecteurs/s** avec recherche simultanée, '
        f'ACK et attente finale des scissions inclus, contre **{n(baseline["ack_plus_drain_vectors_per_second"])} vecteurs/s** '
        f'pour le routage exhaustif ({n(change)} %). Le p95 servi est **{n(q["latency"]["p95_ms"])} ms** ; '
        f'le recall dense@10, moyenné à poids égal par requête observée, est **{pct(q["equal_query_mean_recall10"])}** '
        f'({q["distinct_queries"]}/64 requêtes distinctes).', '',
        f'Le verdict des objectifs est **{"atteint" if c["graph"]["all_targets_met"] else "non atteint"}**. '
        'Un audit d’intégrité réussi ne signifie pas que les objectifs de débit, latence et recall sont atteints.', '',
        '## Périmètre et méthode', '',
        'Base figée de **113 520 750 vecteurs MS MARCO, 1 024 dimensions**, réutilisée en lecture seule. '
        'Quatre nouvelles couches live indépendantes reçoivent chacune **65 536 nouveaux IDs**, utilisant les mêmes vecteurs '
        'existants du préfixe [0, 65 536), et les mêmes métadonnées. Ordre **exhaustif / graphe / graphe / exhaustif** ; '
        '262 144 insertions mesurées au total. Cela ne réingère pas les 113 millions de vecteurs et ne qualifie pas un milliard.', '',
        'Un producteur sans temporisation, commits de 256 lignes, un lecteur continu et le worker de scission partagent '
        'les CPU 5/6 et un cgroup plafonné à **2 000 000 000 octets**, sans swap. '
        'Recherche à **12 288 probes / rerank 400**, vecteurs en O_DIRECT, filtres catégorie et date synthétiques inchangés. '
        'Ce réglage de recherche provient de la campagne précédente ; aucun réglage sur la validation courante. '
        'Le cache reste retenu pendant chaque passe après les demandes d’éviction préalables ; '
        '16 requêtes de calibration servent d’échauffement hors mesure.', '',
        'La calibration précédente sur 16 requêtes avait plafonné à **96,875 %** de recall : '
        'aucun réglage de sa grille n’atteignait simultanément 98 % et un p95 inférieur à 400 ms. '
        'Le réglage 12 288/400 est donc le choix de repli prévu avant validation, pas une calibration réussie '
        'à ces seuils. Le recall du panel de validation ci-dessus reste une mesure distincte.', '',
        f'Le profil **degré 32 / build_ef 192 / ef {campaign["profile_ef"]}** est choisi avant validation : '
        f'accord ordonné des deux ancres **{pct(chosen["pair_agreement"])}** sur {chosen["samples"]} vecteurs indépendants '
        'des insertions, seuil prévu de 99,5 %. Le graphe conserve les octets A8 et le score entier du chemin exhaustif '
        '(échelles constantes à 1, égalités départagées par ID). Cet accord de routage n’est pas le recall documentaire. '
        f'La préparation initiale prend **{n(chosen["prepare_seconds"])} s** et le graphe possède '
        f'**{n(chosen["native_stats"][8],0)} octets**, hors ancres empruntées. '
        'Les temps du diagnostic de qualification contiennent graphe **et** référence exhaustive ; ils ne sont pas un débit d’ingestion.', '',
        f'Protocole : {link("protocol.json")}. Profil gelé : {link("routing-choice.json")}. '
        f'Qualification : {link("routing-preflight.json")}. Audit indépendant : {link("independent-comparison-audit.json")}.', '',
        '## Résultats simultanés', '',
        'Les requêtes primaires commencent dans l’intervalle monotone réel **[début producteur, dernier ACK)**. '
        'Les indicateurs hérités « writer actif » ne définissent pas ce groupe. Le recall pondéré par appel et '
        'celui à poids égal par ID de requête sont distincts : une passe plus lente répète davantage le panel.', '',
        '| Mode, deux passes | Débit ACK | Débit ACK + scissions | Débit avec construction amortie | Recall macro | Recall par appel | Appels / IDs distincts | Médiane / p95 servis |',
        '|---|---:|---:|---:|---:|---:|---:|---:|']
    for mode, label in [('baseline','Exhaustif'),('graph','Graphe')]:
        value=aggregate[mode];panel=value['query_groups']['starts_during_writer'];lat=panel['latency']
        lines.append(f'| {label} | {n(value["ack_vectors_per_second"])} v/s | {n(value["ack_plus_drain_vectors_per_second"])} v/s | '
            f'{n(value["including_graph_preparation_vectors_per_second"])} v/s | {pct(panel["equal_query_mean_recall10"])} | '
            f'{pct(panel["call_weighted_recall10"])} | {panel["calls"]} / {panel["distinct_queries"]} | '
            f'{n(lat["median_ms"])} / {n(lat["p95_ms"])} ms |')
    lines += ['', 'Les débits regroupés sont le nombre total de vecteurs divisé par la somme des durées ; '
        'ils ne sont pas une moyenne arithmétique des débits. « Avec construction amortie » ajoute la construction '
        'du graphe de chaque passe au temps ACK + scissions ; ouverture, échauffement et oracles restent séparés. '
        'Le délai ACK inclut les travaux du producteur et l’écriture de sa trace. Le p95 est le rang supérieur '
        'ceil(0,95 × N), sans interpolation.', '',
        '| Passe | ACK + scissions | Débit | Construction graphe | Ouverture | Requêtes simultanées / IDs | Recall macro | p95 servi |',
        '|---|---:|---:|---:|---:|---:|---:|---:|']
    for run in audit['runs']:
        panel=run['query_groups']['starts_during_writer']
        lines.append(f'| {run["name"]} | {n(run["ack_plus_drain_seconds"])} s | {n(run["ack_plus_drain_vectors_per_second"])} v/s | '
            f'{n(run["preparation_seconds"])} s | {n(run["opening_seconds"])} s | '
            f'{panel["calls"]} / {panel["distinct_queries"]} | {pct(panel["equal_query_mean_recall10"])} | {n(panel["latency"]["p95_ms"])} ms |')
    lines += ['', 'Les résultats après le dernier ACK sont exclus des latences simultanées ci-dessus. '
        'Ils peuvent recouvrir l’attente finale des scissions :', '',
        '| Mode | Appels après ACK | Médiane / p95 après ACK |', '|---|---:|---:|']
    for mode,label in [('baseline','Exhaustif'),('graph','Graphe')]:
        panel=aggregate[mode]['query_groups']['after_last_ack'];lat=panel['latency']
        lines.append(f'| {label} | {panel["calls"]} | '+(f'{n(lat["median_ms"])} / {n(lat["p95_ms"])} ms' if lat else 'aucun')+' |')
    lines += ['', '## Coûts natifs et mémoire', '',
        '| Passe | Normalisation | Routage figé | Append natif | Part routage / temps ACK | Part append / temps ACK |',
        '|---|---:|---:|---:|---:|---:|']
    for run in audit['runs']:
        stages, shares=run['stage_seconds'],run['stage_share_of_ack_wall']
        lines.append(f'| {run["name"]} | {n(stages["normalization"])} s | {n(stages["route"])} s | {n(stages["append"])} s | '
                     f'{pct(shares["route"])} | {pct(shares["append"])} |')
    lines += ['', 'Le temps append regroupe encodage, attentes des verrous, écritures, fsync et publication. '
        'Il n’isole pas à lui seul l’attente des lecteurs. Les scissions en arrière-plan ne sont pas un coût à additionner '
        'à ces durées. Le code conserve actuellement un verrou de lecture pendant filtres, I/O et reranking ; '
        'l’append prend un verrou exclusif pour réservation puis publication. Une prochaine optimisation peut utiliser '
        'une génération stable par requête avec récupération différée, après mesure séparée des attentes. '
        'Supprimer simplement ce verrou compromettrait la cohérence des suppressions et modifications.', '',
        '| Mode | Pic RSS ingestion | Pic cgroup ingestion, cache compris |', '|---|---:|---:|']
    for mode,label in [('baseline','Exhaustif'),('graph','Graphe')]:
        value=aggregate[mode]
        lines.append(f'| {label} | {n(value["rss_peak_bytes"],0)} octets | {n(value["cgroup_peak_bytes"],0)} octets |')
    lines += ['', 'Les observations kernel en cours de processus incluent le cache de fichiers et toute la phase '
        'd’ouverture/préparation. Aucun OOM ni swap n’est observé dans les preuves auditées. '
        'Le pic RSS seul ne représente pas la RAM totale. Les éventuels compteurs systemd terminaux après disparition '
        'du cgroup ne remplacent pas ces observations.', '',
        '| Objectif simultané | Graphe |', '|---|---|']
    labels={'throughput_above_1000_vps':'Débit > 1 000 vecteurs/s, scissions comprises',
            'served_p95_below_400_ms':'p95 servi < 400 ms','complete_64_query_panel':'64 requêtes distinctes couvertes',
            'equal_query_dense_recall_at_least_98pct':'Recall dense@10 macro ≥ 98 %',
            'total_cgroup_at_most_2GB':'Pic cgroup ≤ 2 Go, cache compris','no_oom_no_swap':'Aucun OOM ni swap'}
    lines += [f'| {label} | {"atteint" if c["graph"][key] else "non atteint"} |' for key,label in labels.items()]
    ready,recovery,ann=crud
    lines += ['', '## Modifications, suppressions et reprise', '',
        f'La troisième passe, avec graphe, est prolongée par **{ready["mutations"]} opérations** '
        f'et **{ready["overlap_queries"]} requêtes recouvrant un appel d’écriture**. '
        'Les vecteurs, catégories et dates, les reçus idempotents, les suppressions répétées et les états de snapshot '
        'sont contrôlés. Le processus reçoit SIGKILL après ACK et après création d’une queue post-checkpoint ; '
        'ce signal volontaire est conservé comme tel dans les preuves, sans être présenté comme un OOM.', '',
        f'Après réouverture, {recovery["validation_queries"]} requêtes de panel sont auditées. '
        f'Les contrôles ANN indépendants sans allowed_ids retrouvent **{ann["outcomes"]["found"]}/{ann["live_targets"]} survivants** '
        f'et constatent **{ann["outcomes"]["deleted_absent"]}/{ann["deleted_targets"]} suppressions absentes**. '
        'Ces 24 cibles comprennent base figée, ajouts de la passe et ajouts CRUD. IDs et scores renvoyés sont vérifiés ; '
        'ces self-queries diagnostiques ne remplacent ni le recall du panel ni le test de latence 400 ms.', '',
        '| Phase distincte du panel ABBA | Requêtes | Recall dense@10 par appel | Médiane / p95 |',
        '|---|---:|---:|---:|',
        f'| CRUD, ensemble de la phase | {ready["snapshot_audit"]["queries"]} | {pct(ready["snapshot_audit"]["recall10"])} | '
        f'{n(ready["served_latency"]["median_ms"])} / {n(ready["served_latency"]["p95_ms"])} ms |',
        f'| Reprise après SIGKILL | {recovery["validation_queries"]} | {pct(recovery["snapshot_audit"]["recall10"])} | '
        f'{n(recovery["served_latency"]["median_ms"])} / {n(recovery["served_latency"]["p95_ms"])} ms |',
        f'| Self-queries ANN des cibles | {ann["completed_targets"]} | sans mesure de recall du panel | '
        f'{n(ann["latency_separate_diagnostic"]["median_ms"])} / {n(ann["latency_separate_diagnostic"]["p95_ms"])} ms |', '',
        f'Preuves : {link("runs/run3-graph/mutations/ready.json", "CRUD avant SIGKILL")}, '
        f'{link("runs/run3-graph/mutations/recovery/report.json", "reprise")}, '
        f'{link("runs/run3-graph/ann-crud/report.json", "ANN après reprise")}.', '']
    if isolated:
        stage=isolated['routing_ingestion_delta'];seconds=isolated['ingestion_including_immediate_split_drain_seconds']
        lines += ['## Diagnostic séparé sans lecteur', '',
            f'Une nouvelle couche indépendante reçoit {isolated["inserted"]:,} insertions avec le même graphe, '
            f'**sans recherche simultanée**. Débit ACK + scissions : **{n(isolated["vectors_per_second_including_split_drain"])} v/s** ; '
            f'avec construction amortie : **{n(isolated["inserted"]/(seconds+isolated["routing_preparation"]["wall_seconds"]))} v/s**. '
            f'Routage natif : {n(stage["route_ns"]/1e9)} s ; append natif : {n(stage["append_ns"]/1e9)} s. '
            'Cette passe n’a ni lecteur, ni échauffement de requêtes ; elle ne qualifie pas le débit simultané, '
            'le recall ou le p95. L’écart est un diagnostic de contention et de charge, sans attribution exclusive '
            'aux verrous en l’absence de chronométrage individuel des attentes.', '',
            f'{link("isolated-write/ingestion/report.json", "Rapport sans lecteur")} ; '
            f'{link("isolated-write/ingestion/journal-audit.json", "audit du journal")}.', '']
    else:
        lines += ['Le diagnostic optionnel sans lecteur n’a pas de résultat complet audité dans cette publication.', '']
    limitations=list(audit.get('panel_authentication',{}).values())
    lines += ['## Provenance et limites', '',
        f'Bibliothèque mesurée : `{campaign["native_library_sha256"]}`. '
        f'{tests["distinct_tests_passed"]} tests natifs distincts passent ; une première tentative sandbox refusait '
        'la création de contextes io_uring et reste conservée séparément. Compilation normale sans macro inchangée '
        'en comportement ; prototype non activé par défaut.', '',
        'Les mêmes vecteurs normalisés, métadonnées, reçus et filtres sont prouvés pour les quatre couches ; '
        'les chaînes de routage sont vérifiées dans chaque journal. Les oracles combinent la référence exacte '
        'normalisée sur 113 millions et les ajouts visibles au snapshot atomique de chaque requête. '
        'Les chronométrages des oracles, contrôles de hash et évictions ne sont pas des latences servies.', '']
    if limitations:
        lines += ['Limite de provenance conservée : les manifests de lancement omettaient le hash du fichier de cas. '
            'L’authentification s’appuie sur son hash déjà publié avant cette campagne, l’identité inode/horodatages '
            'inchangée et une capture complémentaire pendant la première passe ; cette capture n’est pas antidatée '
            'comme un hash initial par lancement.', '']
    lines += [f'La [campagne précédente](fission-live-113m-20261205.md) mesurait environ 90,8 vecteurs/s '
        'sur 131 072 ajouts. La comparaison causale ici est l’ABBA courant, sur 65 536 ajouts par passe, '
        'avec instrumentation identique des deux modes. Les anciens résultats sont conservés sans réécriture.', '',
        f'Les preuves sélectionnées sont listées dans {link("manifest.json", "le manifeste SHA-256")}. '
        'Aucune base, bibliothèque binaire, clé ou donnée d’accès n’est publiée. '
        'Les références binaires d’oracle restent locales et sont identifiées par leur hash dans les audits.', '']
    return '\n'.join(lines), c


def selected_sources(audit_path, isolated):
    result={}
    def add(source, relative=None):
        source=Path(source);relative=relative or source.relative_to(HERE)
        require(source.is_file() and not source.is_symlink(), f'Unexpected missing or linked publication source: {source}')
        require(source.suffix in ALLOWED_SUFFIXES and source.stat().st_size <= MAX_FILE, f'Unsupported/oversized proof: {source}')
        destination=Path(relative)
        require(not destination.is_absolute() and '..' not in destination.parts, 'Unsafe evidence path')
        require(str(destination) not in result, 'Duplicate evidence path: '+str(destination))
        result[str(destination)]=source
    add(audit_path, 'independent-comparison-audit.json')
    roots=['protocol.json','campaign.json','routing-choice.json','routing-preflight.json','routing-raw.jsonl',
           'shared-inputs-identity.json','preflight-launch.json','preflight-started.json','preflight-final.json',
           'native/source-verification.json','snapshot-temporal-audit-amendment-20261206.json']
    for name in roots:add(HERE/name)
    script_names=set(read(HERE/'campaign.json')['runner_sources']) | {
        'routing_preflight.py', 'setup.py', 'audit_comparison.py', 'publish_results.py'}
    for name in sorted(script_names):add(HERE/name)
    # Preserve the measured dependency snapshot, not mutable current source.
    for source in sorted((HERE/'native/source').rglob('*')):
        if source.is_file():add(source)
    for source in sorted((HERE/'native-tests').glob('*')):
        if source.suffix in ALLOWED_SUFFIXES:add(source)
    test_source=ROOT/'tests/test_frozen_ingest_graph.py'
    require(sha(test_source)==read(HERE/'native-tests/verification.json')['test_source_sha256'], 'Native test source changed after verification')
    add(test_source,'tests/test_frozen_ingest_graph.py')
    add(ROOT/'experiments/frozen_ingest_graph/README.md','experiment-README.md')
    for run in read(HERE/'campaign.json')['runs']:
        directory=HERE/'runs'/run['name']
        for source in sorted(directory.glob('*.json')):
            if source.name not in {'progress.json'}:add(source)
        for sub in ('ingestion','mutations','mutations/recovery','ann-crud'):
            for source in sorted((directory/sub).glob('*')):
                if source.suffix in {'.json','.jsonl'} and source.name not in {'progress.json','crash-wait-queries.jsonl'}:
                    add(source)
    if isolated:
        for source in sorted((HERE/'isolated-write').rglob('*')):
            if source.is_file() and source.suffix in {'.json','.jsonl','.py'} and 'data' not in source.relative_to(HERE).parts and source.name!='progress.json':
                add(source)
    # The exact filter cases are small JSON already authenticated by the audit.
    cases=Path(read(HERE/'runs/run1-baseline/config.json')['cases'])
    add(cases,'shared/cases.json')
    require(sum(p.stat().st_size for p in result.values()) <= MAX_BUNDLE, 'Evidence selection exceeds bounded size')
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audit',type=Path,default=HERE/'independent-comparison-audit.json')
    parser.add_argument('--publish',action='store_true',help='Create new report and proof bundle after all gates pass')
    args=parser.parse_args()
    audit=verify_audit(args.audit);crud=load_crud();isolated=isolated_diagnostic()
    report,targets=render(audit,crud,isolated)
    sources=selected_sources(args.audit,isolated)
    inventory=[]
    for relative,source in sorted(sources.items()):
        data=source.read_bytes()
        require((b'PRIVATE ' + b'KEY-----') not in data,
                'Private key material in selected evidence')
        if source.suffix=='.json':json.loads(data)
        elif source.suffix=='.jsonl':
            for line in data.splitlines():json.loads(line)
        inventory.append({'path':relative,'sha256':hashlib.sha256(data).hexdigest(),'bytes':len(data),
                          'source':str(source)})
    manifest={'created_utc':datetime.now(timezone.utc).isoformat(),'status':'audited_publication',
              'scope':'Four ABBA113M overlays with concurrent search plus graph CRUD/crash/recovery; optional isolated diagnostic separate',
              'comparison_audit_sha256':sha(args.audit),'native_library_sha256':read(HERE/'campaign.json')['native_library_sha256'],
              'source_binaries_excluded':True,'targets':targets,'files':inventory}
    preview={'status':'ready_to_publish','files':len(inventory),'bytes':sum(item['bytes'] for item in inventory),
             'report':str(REPORT),'bundle':str(DESTINATION),'targets':targets,'isolated_diagnostic_included':isolated is not None}
    if not args.publish:
        print(json.dumps(preview,indent=2,ensure_ascii=False));return
    require(not DESTINATION.exists() and not REPORT.exists() and not (HERE/'publication.json').exists(),
            'Publication destination already exists; preserve it and inspect before attempting any retry')
    stage=Path(tempfile.mkdtemp(prefix='.publication-stage-',dir=HERE))
    try:
        for item in inventory:
            source=sources[item['path']];target=stage/item['path'];target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(source,target)
            require(sha(target)==item['sha256'] and sha(source)==item['sha256'], 'Source changed during copy: '+str(source))
        (stage/'manifest.json').write_bytes(json_bytes(manifest))
        manifest_sha=sha(stage/'manifest.json')
        # Atomic directory publication; report and receipt use exclusive creation.
        stage.rename(DESTINATION)
        with REPORT.open('x') as out:out.write(report)
        receipt=dict(preview,status='published',completed_utc=datetime.now(timezone.utc).isoformat(),
                     manifest_sha256=manifest_sha,report_sha256=sha(REPORT),
                     publisher_sha256=sha(__file__),comparison_audit_sha256=sha(args.audit))
        with (HERE/'publication.json').open('x') as out:json.dump(receipt,out,indent=2,ensure_ascii=False);out.write('\n')
        print(json.dumps(receipt,indent=2,ensure_ascii=False))
    except BaseException:
        # Preserve any partial stage/destination as evidence; never erase it.
        raise


if __name__=='__main__':main()
