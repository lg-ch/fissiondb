#!/usr/bin/env python3
"""Publish the completed 4GB exploration, never launch or modify measured jobs.

Default: validate all final evidence and render a preview only in memory.
--publish creates a new report and selected textual proof bundle. Existing
publications and partial stages are preserved. No measured runner imports this.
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
W2 = HERE.with_name('fission-frozen-graph-113m-20261206')
PROTOTYPE = HERE.with_name('fission-frozen-filter-mask-20261206')
NAME = HERE.name
DESTINATION = ROOT/'docs/validation'/NAME
REPORT = DESTINATION.with_suffix('.md')
MODES = ('graph-only', 'graph-mask')
OLD_SHA = 'eb817fbe46c7ee8eb5464ae994d86ccfe357b2f700ff32445a90e339b200978a'
MASK_SHA = '0ad97c2222ae2286f28dba51c0698954d1f45b6dee7e4cbe7fcc46f3294bd79a'
MAX_FILE = 64*1024*1024
MAX_BUNDLE = 192*1024*1024
ALLOWED_SUFFIXES = {'.json', '.jsonl', '.py', '.c', '.h', '.inc', '.md', '.log', '.patch'}


def require(value, message):
    if not value:
        raise ValueError(message)


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while data := stream.read(1024*1024):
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


def verify_proofs(proofs):
    require(bool(proofs), 'Missing audited proof inventory')
    for source, expected in proofs.items():
        path = Path(source)
        require(path.is_file() and path.stat().st_size == expected['bytes'] and sha(path) == expected['sha256'],
                'Audited proof changed: '+str(path))


def verify_memory(value, cap):
    require(0 < int(value['memory.max']) <= cap and
            0 < int(value['memory.peak']) <= int(value['memory.max']), 'Invalid memory limit or peak')
    require(int(value['memory.swap.max']) == int(value['memory.swap.current']) == 0, 'Swap observed')
    events = value.get('oom', value.get('memory.events'))
    if isinstance(events, str):
        events = dict(line.split() for line in events.splitlines())
    require(all(int(events[k]) == 0 for k in ('oom', 'oom_kill', 'oom_group_kill')), 'OOM observed')


def verify_audit(path, *, four_gb):
    audit = read(path)
    require(audit['status'] == 'pass' and audit['crud_required'] is True,
            'Need passing final audit with --require-crud: '+str(path))
    require(not audit['missing'] and not audit['failures'], 'Audit is incomplete or failed')
    expected_modes = list(MODES) if four_gb else ['baseline', 'graph', 'graph', 'baseline']
    require([r['mode'] for r in audit['runs']] == expected_modes, 'Unexpected run order')
    require(all(r['inserted'] == 65536 for r in audit['runs']), 'Unexpected insertion count')
    modes = MODES if four_gb else ('baseline', 'graph')
    require(all(audit['aggregate'][m]['inserted'] == (65536 if four_gb else 131072) for m in modes),
            'Unexpected aggregate insertion count')
    require(bool(audit['memory_observations']), 'Missing memory observations')
    for observation in audit['memory_observations']:
        verify_memory(observation, 4_000_000_000 if four_gb else 2_000_000_000)
    verify_proofs(audit['proofs'])
    require(sha(Path(path).parent/'audit_comparison.py') == audit['auditor_sha256'], 'Auditor changed after audit')
    if four_gb:
        require(audit['same_snapshot_required'] is True, 'Need --require-same-snapshot on the final 4GB audit')
        source = audit['source_integrity']
        require(source['old_binary_sha256'] == OLD_SHA and source['mask_binary_sha256'] == MASK_SHA and
                source['mask_off_bit_identical'] is True and source['dependencies'] == [26, 27],
                'Measured source/binary identity proof changed')
    return audit


def load_crud():
    run = HERE/'runs/run2-graph-mask'
    ready = read(run/'mutations/ready.json')
    recovery = read(run/'mutations/recovery/report.json')
    ann = read(run/'ann-crud/report.json')
    require(ready['status'] == 'ready_for_controller_sigkill' and recovery['status'] == 'complete' and
            ann['status'] == 'pass', 'CRUD/recovery/ANN evidence is incomplete')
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
    require(recovery['acknowledged_state_preserved'] and recovery['idempotency_receipts_preserved'], 'Recovery lost acknowledged state')
    require(ready['snapshot_audit']['ambiguous_numeric_boundaries'] ==
            recovery['snapshot_audit']['ambiguous_numeric_boundaries'] == 0, 'Ambiguous CRUD oracle boundary')
    for report in (ready, recovery, ann):
        verify_memory(report['memory'], 4_000_000_000)
    return ready, recovery, ann


def load_same_snapshot(audit):
    path = HERE/'same-snapshot/report.json'
    report = read(path)
    # The independent final auditor verifies the comparator's detailed schema,
    # both raw outputs, source hashes and post-CRUD provenance. Require the exact
    # audited report object and hash here, never a separate later "pass" file.
    require(report['status'] == 'pass', 'Same-overlay comparison did not pass')
    require(audit['same_snapshot'] == report, 'Same-overlay report differs from the final audit')
    require(str(path) in audit['proofs'] and audit['proofs'][str(path)]['sha256'] == sha(path),
            'Same-overlay comparison was not included in the audited proof inventory')
    require(report['queries'] == 88 and report['validation_queries'] == 64 and report['crud_self_queries'] == 24,
            'Incomplete same-overlay query coverage')
    require(report['distinct_native_libraries'] and report['identical_ordered_ids_and_float32_score_bits'] and
            report['identical_query_inputs_snapshots_and_scan_counts'] and not report['differences'] and
            report['all_88_queries_used_mask_without_fallback'] and report['journal_unchanged_across_both_children'],
            'Same-overlay exactness or immutability check failed')
    require(report['graph_builds'] == report['explicit_mutations'] == 0 and
            report['served_latency_claim'] is report['recall_claim'] is report['one_billion_qualification'] is False,
            'Same-overlay diagnostic scope changed')
    ann = read(HERE/'runs/run2-graph-mask/ann-crud/report.json')
    require(report['journal_sha256'] == ann['journal_sha256'] and
            report['logical_counters'] == ann['logical_counters_unchanged'], 'Same-overlay comparison is not post-CRUD')
    for mode, expected_sha in (('unmasked', OLD_SHA), ('masked', MASK_SHA)):
        child = report['child_reports'][mode]
        child_path = HERE/'same-snapshot'/mode/'report.json'
        require(Path(child['path']) == child_path and child['sha256'] == sha(child_path) and
                child['native_library_sha256'] == expected_sha, 'Same-overlay child proof changed')
        verify_memory(child['memory'], 4_000_000_000)
    return report


def isolated_diagnostic():
    directory = W2/'isolated-write'
    report_path, audit_path = directory/'ingestion/report.json', directory/'ingestion/journal-audit.json'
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
            audit['all_idempotency_tokens_and_payload_digests_exact'], 'Diagnostic journal integrity check failed')
    verify_memory(report['memory'], 2_000_000_000)
    verify_memory(audit['memory'], 2_000_000_000)
    for phase in ('initialize', 'ingestion', 'journal-audit'):
        final = read(directory/f'final-{phase}-a1.json')['properties']
        require(final['MainPID'] == '0' and final['Result'] == 'success' and final['ExecMainStatus'] == '0',
                'Diagnostic phase not terminal success: '+phase)
    return report


def mask_summary():
    plain = read(HERE/'runs/run1-graph-only/ingestion/report.json')
    masked = read(HERE/'runs/run2-graph-mask/ingestion/report.json')
    require(plain['exact_filter_mask_enabled'] is False and plain['mask_stats_final'] is None and
            plain['mask_stats_after_warmup'] is None, 'Graph-only unexpectedly used mask stats')
    require(masked['exact_filter_mask_enabled'] is True, 'Mask run did not enable the mask')
    before, after = masked['mask_stats_after_warmup'], masked['mask_stats_final']
    require(before['owned_bytes'] == after['owned_bytes'] == after['required_bytes'] == 14_190_096,
            'Unexpected mask allocation')
    cumulative = ('mask_queries', 'budget_fallback_filtered_queries', 'unfiltered_queries',
                  'mask_checked_entries', 'roaring_checked_entries', 'build_ns')
    delta = {key: after[key]-before[key] for key in cumulative}
    require(all(value >= 0 for value in delta.values()) and delta['mask_queries'] > 0, 'Invalid mask counter deltas')
    require(delta['budget_fallback_filtered_queries'] == delta['unfiltered_queries'] ==
            delta['roaring_checked_entries'] == 0, 'Unexpected masked-run fallback path')
    return {'owned_bytes': after['owned_bytes'], 'after_warmup': before, 'final': after, 'delta': delta,
            'build_seconds': delta['build_ns']/1e9,
            'mean_build_ms_per_query': delta['build_ns']/1e6/delta['mask_queries']}


def criteria(audit, cap, modes):
    result = {}
    for mode in modes:
        value = audit['aggregate'][mode]
        panel = value['query_groups']['starts_during_writer']
        checks = {'throughput_above_1000_vps': value['ack_plus_drain_vectors_per_second'] > 1000,
                  'served_p95_below_400_ms': panel['latency'] is not None and panel['latency']['p95_ms'] < 400,
                  'complete_64_query_panel': panel['complete_64_query_panel'],
                  'equal_query_dense_recall_at_least_98pct': panel['equal_query_mean_recall10'] >= .98,
                  'total_cgroup_within_budget': value['cgroup_peak_bytes'] <= cap,
                  'no_oom_no_swap': all(all(int(v) == 0 for v in m['oom'].values()) and
                      int(m['memory.swap.current']) == 0 for m in audit['memory_observations'])}
        result[mode] = dict(checks, all_targets_met=all(checks.values()))
    return result


def render(audit, prior, crud, same, mask, isolated):
    campaign = read(HERE/'campaign.json')
    bottleneck = read(HERE/'post-ingestion-bottleneck-review.json')
    for source in bottleneck['source_evidence']:
        require(sha(source['path']) == source['sha256'], 'Bottleneck input changed: '+source['path'])
    query_costs = {}
    for mode in MODES:
        name = 'run1-graph-only' if mode == 'graph-only' else 'run2-graph-mask'
        directory = HERE/'runs'/name/'ingestion'
        times = read(directory/'report.json')['producer_times']
        rows = [json.loads(line) for line in (directory/'queries.jsonl').read_text().splitlines()]
        rows = [row for row in rows if times['started'] <= row['start_monotonic'] < times['last_ack']]
        require(len(rows) == audit['aggregate'][mode]['query_groups']['starts_during_writer']['calls'],
                'Bottleneck query interval differs from final audit')
        costs = {key: sum(row['stats'][key] for row in rows)/len(rows) for key in ('score_ms', 'io_ms', 'bytes')}
        mapping = {'score_ms':'frozen_residual_score_ms', 'io_ms':'frozen_residual_submit_wait_ms', 'bytes':'recorded_requested_io_bytes'}
        for key, field in mapping.items():
            expected = bottleneck['runs'][name]['query_distributions'][field]['mean']
            require(abs(costs[key]-expected) <= max(1e-8, abs(expected)*1e-12), 'Bottleneck mean differs from raw trace')
        query_costs[mode] = costs
    targets = {'2GB': criteria(prior, 2_000_000_000, ('baseline', 'graph')),
               '4GB': criteria(audit, 4_000_000_000, MODES)}
    groups = [(prior, 'baseline', 'Exhaustif, 2 Go, 2 passes'), (prior, 'graph', 'Graphe, 2 Go, 2 passes'),
              (audit, 'graph-only', 'Graphe, 4 Go, 1 passe'), (audit, 'graph-mask', 'Graphe + masque, 4 Go, 1 passe')]
    value = audit['aggregate']['graph-mask']; panel = value['query_groups']['starts_during_writer']
    speed_ratio = value['ack_plus_drain_vectors_per_second']/audit['aggregate']['graph-only']['ack_plus_drain_vectors_per_second']
    verdict = 'atteints sur cette passe' if targets['4GB']['graph-mask']['all_targets_met'] else 'non tous atteints'
    lines = ['# Ingestion Fission sur 113 millions : exploration sous 4 Go — 6 décembre 2026', '',
        f'La passe **graphe + masque exact**, sous 4 Go, mesure **{n(value["ack_plus_drain_vectors_per_second"])} vecteurs/s** '
        f'avec recherche simultanée, ACK et attente finale des scissions inclus. Son p95 servi est '
        f'**{n(panel["latency"]["p95_ms"])} ms** ; le recall dense@10 à poids égal par requête observée est '
        f'**{pct(panel["equal_query_mean_recall10"])}** ({panel["distinct_queries"]}/64 requêtes distinctes). '
        f'Les objectifs simultanés sont **{verdict}**. Le succès de l’audit d’intégrité ne vaut pas succès des objectifs.', '',
        '## Périmètre', '',
        'La base figée **113 520 750 vecteurs, 1 024 dimensions**, et ses vecteurs existants sont réutilisés en lecture seule. '
        'Deux couches live nouvelles reçoivent chacune **65 536 IDs nouveaux**, avec les vecteurs du même préfixe et les mêmes '
        'métadonnées. Cette expérience mesure 131 072 ajouts ; elle ne réingère pas les 113 millions. '
        '**L’objectif d’un milliard de vecteurs sous 4 Go reste non validé.**', '',
        'Ordre gelé : **graphe seul puis graphe + masque exact**. Une seule passe par mode : comparaison exploratoire, '
        'sans répétition ABBA ni intervalle de confiance. Les deux modes 2 Go proviennent de l’ABBA séparé '
        'exhaustif / graphe / graphe / exhaustif, avec deux passes de 65 536 ajouts par mode. '
        'Ces mesures 2 Go sont conservées et ne sont pas rebaptisées mesures 4 Go.', '',
        'Chaque passe 4 Go utilise un cgroup neuf plafonné à **4 000 000 000 octets**, sans swap, CPU 5/6 ; '
        'un producteur sans temporisation, commits de 256 lignes, un lecteur continu et le worker de scission. '
        'Recherche **12 288 probes / rerank 400**, un contexte de recherche budgété à 1 Go, O_DIRECT vectoriel, '
        'filtres catégorie et date synthétiques identiques. Les 16 requêtes d’échauffement sont exclues des mesures servies. '
        'Aucun réglage sur la validation courante. Le cache reste retenu pendant chaque passe après demandes d’éviction préalables.', '',
        'Le réglage 12 288/400 est hérité de la calibration précédente sur 16 requêtes : son meilleur recall '
        'était **96,875 %**, sans succès conjoint 98 % / p95 inférieur à 400 ms. Il correspond au choix de repli '
        'prévu avant validation ; les résultats du panel de validation ne changent pas ce constat de calibration.', '',
        f'Profil du graphe conservé : degré 32 / build_ef 192 / ef {campaign["profile_ef"]}, choisi lors du '
        'préflight 2 Go et non retouché. Sa construction est faite avant les recherches, chronométrée séparément et '
        'incluse dans le même cgroup. Le masque exact de **14 190 096 octets par contexte** remplace les tests répétés '
        'd’éligibilité figée ; il conserve les mêmes prédicats et exclusions de versions remplacées. '
        'Sa construction à chaque requête est **incluse dans la latence servie**. Le verrou de lecture existant reste en place.', '',
        f'{link("protocol.json", "Protocole 4 Go")} ; {link("independent-comparison-audit.json", "audit final 4 Go")} ; '
        f'{link("prior-2gb/independent-comparison-audit.json", "audit final ABBA 2 Go")}.', '',
        '## Résultats simultanés', '',
        'Les requêtes primaires commencent dans l’intervalle monotone réel **[début producteur, dernier ACK)**. '
        'Le flag hérité « writer actif » ne définit pas ce groupe. Le recall macro donne le même poids à chaque ID de '
        'requête observé ; le recall par appel dépend du nombre de répétitions. La couverture 64/64 est affichée séparément.', '',
        '| Configuration | Débit ACK | ACK + scissions, primaire | Avec construction amortie | Recall macro | Recall par appel | Appels / IDs | Médiane / p95 servis |',
        '|---|---:|---:|---:|---:|---:|---:|---:|']
    for source, mode, label in groups:
        a = source['aggregate'][mode]; p = a['query_groups']['starts_during_writer']; lat = p['latency']
        lines.append(f'| {label} | {n(a["ack_vectors_per_second"])} v/s | {n(a["ack_plus_drain_vectors_per_second"])} v/s | '
            f'{n(a["including_graph_preparation_vectors_per_second"])} v/s | {pct(p["equal_query_mean_recall10"])} | '
            f'{pct(p["call_weighted_recall10"])} | {p["calls"]} / {p["distinct_queries"]} | '
            f'{n(lat["median_ms"])} / {n(lat["p95_ms"])} ms |')
    lines += ['', 'Pour l’ABBA 2 Go, les débits sont calculés par nombre total de vecteurs / somme des durées, '
        'et les distributions sont regroupées depuis les appels bruts : aucune moyenne arithmétique de débits ou de p95. '
        'La colonne avec construction amortie ajoute la préparation du graphe à ACK + scissions, sans inclure '
        'ouverture, échauffement, oracles, hash ou éviction. Le p95 utilise le rang supérieur ceil(0,95 × N).', '',
        f'Le rapport de débit observé masque / graphe seul sous 4 Go est **{n(speed_ratio, 3)}×**. '
        'La différence entre graphe 2 Go et graphe 4 Go explore le plafond mémoire, mais les campagnes ne sont pas '
        'entrelacées ; elle ne démontre pas à elle seule une causalité indépendante des variations entre passes.', '',
        '| Passe 4 Go | ACK + scissions | Débit | Construction graphe | Ouverture | Appels simultanés / IDs | p95 servi |',
        '|---|---:|---:|---:|---:|---:|---:|']
    for r in audit['runs']:
        p = r['query_groups']['starts_during_writer']
        lines.append(f'| {r["name"]} | {n(r["ack_plus_drain_seconds"])} s | {n(r["ack_plus_drain_vectors_per_second"])} v/s | '
            f'{n(r["preparation_seconds"])} s | {n(r["opening_seconds"])} s | {p["calls"]} / {p["distinct_queries"]} | '
            f'{n(p["latency"]["p95_ms"])} ms |')
    lines += ['', 'Les appels après le dernier ACK peuvent recouvrir l’attente des scissions et restent séparés :', '',
        '| Passe 4 Go | Appels après ACK | Médiane / p95 après ACK |', '|---|---:|---:|']
    for r in audit['runs']:
        p = r['query_groups']['after_last_ack']; lat = p['latency']
        lines.append(f'| {r["name"]} | {p["calls"]} | '+
            (f'{n(lat["median_ms"])} / {n(lat["p95_ms"])} ms' if lat else 'aucun')+' |')
    lines += ['', '## Coûts natifs et mémoire', '',
        '| Passe 4 Go | Normalisation | Routage figé | Append natif | Routage / temps ACK | Append / temps ACK |',
        '|---|---:|---:|---:|---:|---:|']
    for r in audit['runs']:
        stage, share = r['stage_seconds'], r['stage_share_of_ack_wall']
        lines.append(f'| {r["name"]} | {n(stage["normalization"])} s | {n(stage["route"])} s | {n(stage["append"])} s | '
            f'{pct(share["route"])} | {pct(share["append"])} |')
    lines += ['', 'Append comprend encodage, attente des verrous, écritures, fsync et publication ; '
        'ce compteur ne mesure pas uniquement l’attente des lecteurs. Les scissions en arrière-plan ne sont pas '
        'un temps à additionner à ces durées.', '',
        f'Après échauffement, les compteurs du masque couvrent **{mask["delta"]["mask_queries"]} requêtes** '
        f'(appels simultanés et après ACK) : **{n(mask["build_seconds"])} s** de construction cumulée, '
        f'soit **{n(mask["mean_build_ms_per_query"])} ms/appel** en moyenne, déjà dans les latences ci-dessus ; '
        f'**{n(mask["delta"]["mask_checked_entries"],0)}** tests de bits. '
        'Aucun fallback budgétaire ni test Roaring du chemin figé n’est observé sur ce panel. '
        'Les compteurs cumulés et leur monotonie sont vérifiés sur les lignes brutes ; ils ne sont pas une mesure '
        'de toute la préparation des filtres.', '',
        '| Configuration | Pic RSS ingestion | Pic cgroup ingestion, cache compris |', '|---|---:|---:|']
    for source, mode, label in groups:
        a = source['aggregate'][mode]
        lines.append(f'| {label} | {n(a["rss_peak_bytes"],0)} octets | {n(a["cgroup_peak_bytes"],0)} octets |')
    lines += ['', 'Les pics cgroup kernel incluent cache, ouverture et préparation du graphe. Le pic RSS seul ne '
        'représente pas la RAM totale. Aucun OOM ni swap n’est observé dans les preuves auditées. '
        'Le budget de contexte 1 Go n’est pas le plafond du processus entier.', '',
        f'Sur **toutes les phases 4 Go auditées**, contrôles hors mesure, CRUD, reprise et comparaison finale compris, '
        f'le maximum cgroup atteint **{n(max(m["memory.peak"] for m in audit["memory_observations"]),0)} octets** '
        f'et le maximum RSS **{n(max(m["rss_peak_bytes"] for m in audit["memory_observations"]),0)} octets**. '
        'Ces maxima sont distincts des seuls pics d’ingestion ci-dessus.', '',
        '| Objectif simultané sous 4 Go | Graphe seul | Graphe + masque |', '|---|---|---|']
    labels = {'throughput_above_1000_vps': 'Débit > 1 000 vecteurs/s, scissions comprises',
              'served_p95_below_400_ms': 'p95 servi < 400 ms',
              'complete_64_query_panel': '64 requêtes distinctes couvertes',
              'equal_query_dense_recall_at_least_98pct': 'Recall dense@10 macro ≥ 98 %',
              'total_cgroup_within_budget': 'Pic cgroup ≤ 4 Go, cache compris',
              'no_oom_no_swap': 'Aucun OOM ni swap'}
    for key, label in labels.items():
        lines.append('| '+label+' | '+' | '.join('atteint' if targets['4GB'][m][key] else 'non atteint' for m in MODES)+' |')
    lines += ['', '## Goulot observé et suites proposées', '',
        '| Mode 4 Go | Scoring figé moyen | Soumission / attente IO figée moyenne | Octets demandés moyens par appel |',
        '|---|---:|---:|---:|']
    for mode in MODES:
        costs = query_costs[mode]
        lines.append(f'| {mode} | {n(costs["score_ms"])} ms | {n(costs["io_ms"])} ms | {n(costs["bytes"],0)} |')
    lines += ['', 'Ces moyennes sont recalculées depuis les requêtes commençant pendant les écritures. '
        'Le pipeline recouvre IO et scoring : réduire le scoring rend davantage d’attente IO visible, '
        'sans démontrer une hausse du trafic disque. Le compteur d’octets décrit les demandes enregistrées, '
        'pas le trafic physique total. Les attentes du writer restent à instrumenter séparément.', '',
        'Le plafond de 4 Go seul apporte peu sur cette comparaison. Une piste de code à qualifier consiste '
        'à capturer les résultats live exacts et l’éligibilité figée sous verrou, puis à parcourir la base '
        'immuable après libération du verrou. La revue propose un tampon dédié de 3 200 octets pour au plus '
        '400 couples ID/score live ; elle conserve les deux budgets actuels de rerank, jusqu’à 400 frozen '
        'et 400 live, puis la fusion finale bornée à 400. Aucun pointeur ni offset live ne doit survivre '
        'à la libération. Les modes non couverts garderaient le chemin verrouillé. '
        '**Cette proposition n’est ni implémentée ni mesurée par la campagne.**', '',
        'Une autre expérience pourrait augmenter la fenêtre et les buffers IO : la fenêtre courante vaut 64 '
        'et l’API accepte 256 ; la cible ordinaire des buffers est 8 Mio chacun, extensible pour une grande cellule. '
        'Relever seulement le budget mémoire ne grossit pas cette cible. Des commits plus grands exigeraient '
        'aussi de revoir les bornes natives et le scratch de scission ; augmenter naïvement le lot Python ne suffit pas. '
        'Aucune de ces pistes ne constitue une promesse de 1 000 vecteurs/s.', '',
        f'{link("post-ingestion-bottleneck-review.json", "Analyse des traces et limites des compteurs")} ; '
        f'{link("query-snapshot-design-review.json", "Revue de la capture cohérente par requête")}.', '']
    ready, recovery, ann = crud
    lines += ['', '## Suppressions, modifications et égalité exacte', '',
        f'La passe graphe + masque est prolongée par **{ready["mutations"]} opérations** avec recherches simultanées ; '
        f'**{ready["overlap_queries"]} appels** recouvrent une écriture. Vecteurs, catégories, dates, reçus idempotents, '
        'suppressions répétées et snapshots sont contrôlés. Le processus reçoit SIGKILL après ACK et création '
        'd’une queue post-checkpoint ; cette interruption volontaire est distincte d’un OOM.', '',
        f'La réouverture contrôle {recovery["validation_queries"]} requêtes de panel et préserve les états acquittés '
        f'et les reçus. Les contrôles ANN indépendants sans allowed_ids retrouvent '
        f'**{ann["outcomes"]["found"]}/{ann["live_targets"]} survivants** et '
        f'**{ann["outcomes"]["deleted_absent"]}/{ann["deleted_targets"]} suppressions absentes**. '
        'Les 24 self-queries portent sur la base, les ajouts de la passe et les ajouts CRUD ; elles ne remplacent '
        'ni le recall du panel ni le test de p95 400 ms.', '',
        '| Phase distincte des passes d’ingestion | Appels | Recall par appel | Médiane / p95 |', '|---|---:|---:|---:|',
        f'| CRUD | {ready["snapshot_audit"]["queries"]} | {pct(ready["snapshot_audit"]["recall10"])} | '
        f'{n(ready["served_latency"]["median_ms"])} / {n(ready["served_latency"]["p95_ms"])} ms |',
        f'| Reprise après SIGKILL | {recovery["validation_queries"]} | {pct(recovery["snapshot_audit"]["recall10"])} | '
        f'{n(recovery["served_latency"]["median_ms"])} / {n(recovery["served_latency"]["p95_ms"])} ms |',
        f'| Self-queries ANN des cibles | {ann["completed_targets"]} | non mesuré sur le panel | '
        f'{n(ann["latency_separate_diagnostic"]["median_ms"])} / {n(ann["latency_separate_diagnostic"]["p95_ms"])} ms |', '',
        'Après ces mutations et leur reprise, les deux bibliothèques sont aussi comparées sur **la même couche '
        'live drainée**, dans des processus séparés : 64 requêtes de validation et 24 requêtes CRUD. '
        'Le contrôle exige les mêmes IDs et les mêmes bits float32 de scores, avec SHA du journal et compteurs '
        'logiques inchangés. Cette égalité stricte ne dépend pas de deux dispositions Fission indépendantes. '
        'Ce diagnostic, sans construction du graphe, est hors latences servies et hors débit d’ingestion.', '',
        f'{link("same-snapshot/report.json", "Comparaison exacte après CRUD")} ; '
        f'{link("runs/run2-graph-mask/mutations/ready.json", "CRUD avant SIGKILL")} ; '
        f'{link("runs/run2-graph-mask/mutations/recovery/report.json", "reprise")} ; '
        f'{link("runs/run2-graph-mask/ann-crud/report.json", "ANN après reprise")}.', '']
    cross = audit['cross_run_comparison']
    lines += [f'La comparaison descriptive entre couches indépendantes trouve {cross["paired_calls"]} paires '
        f'd’appels sur {cross["distinct_queries_paired"]} IDs de requête à compteurs logiques concordants. '
        'Ces couches peuvent avoir des dispositions asynchrones différentes ; seul le contrôle de même couche '
        'ci-dessus établit l’égalité exacte entre bibliothèques.', '']
    if isolated:
        seconds = isolated['ingestion_including_immediate_split_drain_seconds']
        stage = isolated['routing_ingestion_delta']
        lines += ['## Diagnostic 2 Go séparé sans lecteur', '',
            f'Une nouvelle couche reçoit {isolated["inserted"]} ajouts avec graphe, **sans recherche simultanée** : '
            f'**{n(isolated["vectors_per_second_including_split_drain"])} v/s** ACK + scissions, '
            f'**{n(isolated["inserted"]/(seconds+isolated["routing_preparation"]["wall_seconds"]))} v/s** '
            f'avec construction amortie. Routage : {n(stage["route_ns"]/1e9)} s ; append : '
            f'{n(stage["append_ns"]/1e9)} s. Cette passe reste sous 2 Go et ne fournit ni recall, ni latence de '
            'recherche, ni qualification du débit simultané. Elle est présentée séparément, sans être agrégée '
            'aux quatre configurations de la table principale.', '',
            f'{link("prior-2gb/isolated-write/ingestion/report.json", "Rapport sans lecteur")} ; '
            f'{link("prior-2gb/isolated-write/ingestion/journal-audit.json", "audit du journal")}.', '']
    lines += ['## Provenance et limites', '',
        f'Graphe seul (2 et 4 Go) : bibliothèque `{OLD_SHA}`. Graphe + masque : `{MASK_SHA}`. '
        'Le bundle contient le snapshot compilé de 27 fichiers de la bibliothèque avec masque. '
        'Le snapshot de 26 dépendances et la bibliothèque ABBA antérieure restent immuables. '
        'La désactivation de la macro du masque sur les nouvelles sources produit exactement le SHA de '
        'l’ancienne bibliothèque ; les seules différences de sources compilées concernent le masque et ses points d’appel.', '',
        'Les tests natifs du graphe et les quatre tests du masque sur petits index contrôlent insert/update/batch, '
        'réouverture, suppressions, fallback et égalité des résultats ; les preuves 113M viennent des campagnes '
        'et du contrôle de même couche ci-dessus. Les prototypes restent opt-in, sans changement du chemin produit '
        'par défaut. Aucun résultat de test sur petit index n’est transformé en mesure 113M.', '',
        'Les oracles exacts normalisés sur le corpus figé sont combinés avec les ajouts visibles au snapshot atomique '
        'de chaque requête. Journaux, métadonnées et vecteurs normalisés des ajouts sont audités ; les IDs et scores '
        'retournés sont vérifiés. Les temps d’oracle, d’ouverture, d’éviction et de vérification des SHA restent séparés.', '']
    if prior.get('launch_cases_hash_omissions'):
        lines += ['Limite de provenance de l’ABBA 2 Go conservée : ses manifests de lancement omettaient le hash du '
            'fichier de cas. L’audit final l’authentifie avec le hash publié avant la campagne, ses identités '
            'inode/horodatages et une capture complémentaire pendant la première passe ; cette capture '
            'n’est pas présentée comme une preuve initiale de chaque lancement.', '']
    lines += ['La [campagne initiale 113M](fission-live-113m-20261205.md) reste distincte. '
        'Le diagnostic 2 Go et les deux passes exploratoires 4 Go n’établissent ni une capacité à un milliard '
        'de vecteurs, ni la stabilité à long terme du débit et de la latence, ni une garantie multi-producteur.', '',
        f'Les fichiers sélectionnés et leurs SHA-256 sont dans {link("manifest.json", "le manifeste")}. '
        'Aucune base, bibliothèque binaire, vecteur source ou secret n’est copié. Les références binaires '
        'd’oracle restent locales et sont identifiées par leur hash dans les audits.', '']
    return '\n'.join(lines), targets


def selected_sources(audit_path, prior_path, isolated):
    sources = {}
    def add(source, relative):
        source, relative = Path(source), Path(relative)
        require(source.is_file() and not source.is_symlink(), 'Missing or linked publication source: '+str(source))
        require(source.suffix in ALLOWED_SUFFIXES and source.stat().st_size <= MAX_FILE, 'Unsupported/oversized proof: '+str(source))
        require(not relative.is_absolute() and '..' not in relative.parts, 'Unsafe evidence path')
        require(str(relative) not in sources, 'Duplicate evidence path: '+str(relative))
        sources[str(relative)] = source
    add(audit_path, 'independent-comparison-audit.json')
    add(prior_path, 'prior-2gb/independent-comparison-audit.json')
    for name in ('protocol.json', 'campaign.json', 'native/source-verification.json', 'dependencies-ready.json',
                 'snapshot-temporal-audit-amendment-20261206.json', 'independent-auditor-review.json',
                 'independent-publisher-review.json', 'next-step-review.json',
                 'post-ingestion-bottleneck-review.json', 'next-step-observed-diagnostic.json',
                 'query-snapshot-design-review.json', 'calibration-report-clarification-20261206.json',
                 'controller-launch.json', 'controller-started.json'):
        add(HERE/name, name)
    # Include a terminal controller capture if the controller generated one;
    # terminal worker success and audited completed reports remain mandatory.
    if (HERE/'controller-final.json').exists():
        add(HERE/'controller-final.json', 'controller-final.json')
    campaign = read(HERE/'campaign.json')
    names = set(campaign['runner_sources']) | {'setup.py', 'build_native.py', 'audit_comparison.py', 'publish_results.py'}
    names.update(p.name for p in HERE.glob('*same_snapshot*.py'))
    for name in sorted(names):
        add(HERE/name, name)
    build = read(HERE/'native/source-verification.json')
    snapshot = (HERE/'native/source').resolve()
    compiled = set()
    for item in build['files']:
        source = (snapshot/item['path']).resolve()
        require(source.is_relative_to(snapshot) and source.stat().st_size == item['bytes'] and sha(source) == item['sha256'],
                'Compiled dependency changed: '+str(source))
        compiled.add(source)
    require(len(compiled) == 27 and build['library_sha256'] == MASK_SHA, 'Unexpected compiled source snapshot')
    for source in sorted(compiled):
        add(source, 'native/source'/source.relative_to(snapshot))
    for run in campaign['runs']:
        directory = HERE/'runs'/run['name']
        for source in sorted(directory.glob('*.json')):
            if source.name != 'progress.json':
                add(source, source.relative_to(HERE))
        for sub in ('ingestion', 'mutations', 'mutations/recovery', 'ann-crud'):
            for source in sorted((directory/sub).glob('*')):
                if source.suffix in {'.json', '.jsonl'} and source.name not in {'progress.json', 'crash-wait-queries.jsonl'}:
                    add(source, source.relative_to(HERE))
    # Comparator's raw child outputs are textual proof, not data directories.
    for source in sorted((HERE/'same-snapshot').rglob('*')):
        if source.is_file() and source.suffix in {'.json', '.jsonl', '.py', '.log'} and 'data' not in source.relative_to(HERE).parts:
            add(source, source.relative_to(HERE))
    for name in ('protocol.json', 'campaign.json', 'routing-choice.json', 'routing-preflight.json', 'routing-raw.jsonl',
                 'native/source-verification.json', 'audit_comparison.py', 'snapshot-temporal-audit-amendment-20261206.json'):
        add(W2/name, 'prior-2gb/'+name)
    for run in read(W2/'campaign.json')['runs']:
        for name in ('config.json', 'ingestion/report.json', 'ingestion/journal-audit.json'):
            add(W2/'runs'/run['name']/name, Path('prior-2gb/runs')/run['name']/name)
    for source in sorted((W2/'native-tests').glob('*')):
        if source.suffix in {'.json', '.log'}:
            add(source, Path('native-tests/graph')/source.name)
    graph_test = ROOT/'tests/test_frozen_ingest_graph.py'
    require(sha(graph_test) == read(W2/'native-tests/verification.json')['test_source_sha256'], 'Graph test source changed')
    add(graph_test, 'native-tests/test_frozen_ingest_graph.py')
    proto = read(PROTOTYPE/'prototype-verification.json')
    require(proto['status'] == 'pass', 'Missing exact-mask test verification')
    add(PROTOTYPE/'prototype-verification.json', 'native-tests/mask/prototype-verification.json')
    for group in ('test_outputs', 'proofs'):
        for name, expected in proto[group].items():
            source = ROOT/name
            require(source.stat().st_size == expected['bytes'] and sha(source) == expected['sha256'], 'Mask supporting proof changed: '+name)
            add(source, Path('native-tests/mask')/source.relative_to(PROTOTYPE))
    for name in ('tests/test_frozen_filter_mask.py', 'experiments/frozen_filter_mask/README.md'):
        source = ROOT/name
        require(sha(source) == proto['sources'][name]['sha256'], 'Mask test/README changed: '+name)
        add(source, Path('native-tests/mask')/name)
    cases = Path(read(HERE/'runs/run1-graph-only/config.json')['cases'])
    add(cases, 'shared/cases.json')
    if isolated:
        for source in sorted((W2/'isolated-write').rglob('*')):
            if source.is_file() and source.suffix in {'.json', '.jsonl', '.py'} and 'data' not in source.relative_to(W2).parts and source.name != 'progress.json':
                add(source, Path('prior-2gb')/source.relative_to(W2))
    require(sum(p.stat().st_size for p in sources.values()) <= MAX_BUNDLE, 'Selected proof bundle is too large')
    return sources


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audit', type=Path, default=HERE/'independent-comparison-audit.json')
    parser.add_argument('--prior-audit', type=Path, default=W2/'independent-comparison-audit.json')
    parser.add_argument('--publish', action='store_true', help='Create new report and proof bundle after all final gates pass')
    args = parser.parse_args()
    audit = verify_audit(args.audit, four_gb=True)
    prior = verify_audit(args.prior_audit, four_gb=False)
    crud, same, mask, isolated = load_crud(), load_same_snapshot(audit), mask_summary(), isolated_diagnostic()
    report, targets = render(audit, prior, crud, same, mask, isolated)
    sources = selected_sources(args.audit, args.prior_audit, isolated)
    inventory = []
    for relative, source in sorted(sources.items()):
        data = source.read_bytes()
        require((b'PRIVATE ' + b'KEY-----') not in data, 'Private key material in selected evidence')
        if source.suffix == '.json':
            json.loads(data)
        elif source.suffix == '.jsonl':
            for line in data.splitlines():
                json.loads(line)
        inventory.append({'path': relative, 'sha256': hashlib.sha256(data).hexdigest(),
                          'bytes': len(data), 'source': str(source)})
    manifest = {'status': 'audited_publication', 'created_utc': datetime.now(timezone.utc).isoformat(),
        'scope': 'Two ordered exploratory 4GB passes on frozen113M; historical 2GB ABBA aggregates and optional isolated diagnostic separate',
        'comparison_audit_sha256': sha(args.audit), 'prior_comparison_audit_sha256': sha(args.prior_audit),
        'same_snapshot_report_sha256': sha(HERE/'same-snapshot/report.json'),
        'native_libraries_sha256': {'graph-only': OLD_SHA, 'graph-mask': MASK_SHA},
        'compiled_mask_snapshot_files': 27, 'binary_and_data_files_excluded': True,
        'targets': targets, 'mask_counter_summary': mask, 'one_billion_qualified': False, 'files': inventory}
    preview = {'status': 'ready_to_publish', 'files': len(inventory), 'bytes': sum(v['bytes'] for v in inventory),
        'report': str(REPORT), 'bundle': str(DESTINATION), 'targets': targets,
        'same_snapshot_required': True, 'isolated_diagnostic_included': isolated is not None}
    if not args.publish:
        print(json.dumps(preview, indent=2, ensure_ascii=False))
        return
    require(not DESTINATION.exists() and not REPORT.exists() and not (HERE/'publication.json').exists(),
            'Publication destination already exists; preserve and inspect before retry')
    stage = Path(tempfile.mkdtemp(prefix='.publication-stage-', dir=HERE))
    for item in inventory:
        source, target = sources[item['path']], stage/item['path']
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        require(sha(source) == sha(target) == item['sha256'], 'Proof changed during copy: '+str(source))
    (stage/'manifest.json').write_bytes(json_bytes(manifest))
    manifest_sha = sha(stage/'manifest.json')
    # Preserve partial stages or partial publication if interrupted; never clean
    # them up automatically or overwrite a prior record on a later invocation.
    stage.rename(DESTINATION)
    with REPORT.open('x') as out:
        out.write(report)
    receipt = dict(preview, status='published', completed_utc=datetime.now(timezone.utc).isoformat(),
        manifest_sha256=manifest_sha, report_sha256=sha(REPORT), publisher_sha256=sha(__file__),
        comparison_audit_sha256=sha(args.audit), prior_comparison_audit_sha256=sha(args.prior_audit),
        same_snapshot_report_sha256=sha(HERE/'same-snapshot/report.json'))
    with (HERE/'publication.json').open('x') as out:
        out.write(json_bytes(receipt).decode())
    print(json.dumps(receipt, indent=2, ensure_ascii=False))


if __name__ == '__main__':
    main()
