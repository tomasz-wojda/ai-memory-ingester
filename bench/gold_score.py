import argparse
import csv
import json
import re
import statistics
import sys
from pathlib import Path

import common
import stats

ROOT = common.REPO / 'data/eval/real'
WEIGHTS = {'coverage': 25, 'retrieval_precision': 20, 'freshness': 15, 'authority': 10}
CORE_WEIGHTS = {'coverage': 25, 'retrieval_precision': 20, 'authority': 10}
TIER_B = ['claim_precision', 'temporal_correctness', 'traceability', 'contradictions']
FACT_SCORES = {'1': 1.0, '0.5': 0.5, '0': 0.0}
VERDICTS = {'useful', 'not useful', 'derivative'}
AUTHORITY = {'worklog:chunks': 80, 'worklog:state': 80, 'chat:turns': 70, 'prompt.log': 70, 'chat:artifacts': 50}
NOT_MEASURED = 'Not measured'
BASELINE = '02-engine-current'
SCORED_METHODS = ['01a-prompt-log-as-done', '01b-prompt-log', '02-engine-current', '02b-engine-ticket', '03-bm25', '04-mmarco', '05-bge']


def test_dir(folder):
    return ROOT / folder


def read_rows(path):
    if not path.exists():
        return []
    with open(path, newline='', encoding='utf-8') as handle:
        return [row for row in csv.DictReader(handle) if any((value or '').strip() for value in row.values())]


def write_rows(path, fields, rows):
    with open(path, 'w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def parse_ledger(path):
    facts = []
    for line in path.read_text(encoding='utf-8').splitlines():
        cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
        if not cells or not re.fullmatch(r'F\d+', cells[0]):
            continue
        basis = cells[3].lower() if len(cells) > 4 else 'memory'
        facts.append({'id': cells[0], 'weight': float(cells[1]), 'latest': bool(cells[2]), 'eligible': 'memory' in basis})
    return facts


def blind_map(base):
    return json.loads((base / 'phase2' / 'blind-map.json').read_text(encoding='utf-8'))


def item_ranks(method_dir):
    path = method_dir / 'results.json'
    if not path.exists():
        return []
    return [(item['rank'], item['source_archive']) for item in json.loads(path.read_text(encoding='utf-8'))]


def strip_scores(text):
    return re.sub(r'(?m)^(## \d+\. [^|\n]+\|[^|\n]+\|[^|\n]+)\|.*$', r'\1', text)


def pack(base, folder):
    phase = base / 'phase2'
    ledger = phase / 'ledger.md'
    if not ledger.exists():
        print(base.name, 'no ledger.md: write the ledger first, nothing prepared')
        return
    facts = [fact for fact in parse_ledger(ledger) if fact['eligible']]
    mapping = blind_map(base)
    (phase / 'pack').mkdir(exist_ok=True)
    fact_rows, item_rows, recency_rows = [], [], []
    for label, method in sorted(mapping.items()):
        context = (base / method / 'context.md').read_text(encoding='utf-8')
        (phase / 'pack' / f'{label}.md').write_text(strip_scores(context), encoding='utf-8')
        fact_rows += [{'label': label, 'fact_id': fact['id'], 'score': ''} for fact in facts]
        item_rows += [{'label': label, 'rank': rank, 'verdict': '', 'archive': archive} for rank, archive in item_ranks(base / method)]
        recency_rows.append({'label': label, 'score': ''})
    for name, fields, rows in (('facts.csv', ['label', 'fact_id', 'score'], fact_rows), ('items.csv', ['label', 'rank', 'verdict', 'archive'], item_rows), ('recency.csv', ['label', 'score'], recency_rows)):
        if not (phase / name).exists():
            write_rows(phase / name, fields, rows)
    print(base.name, 'pack ready:', len(mapping), 'labels, fill facts.csv, items.csv (method 1 windows: add rows with archive prompt.log), recency.csv')


def percent(numerator, denominator):
    return round(100 * numerator / denominator, 1) if denominator else None


def label_scores(label, facts, fact_rows, item_rows, recency_rows, judged=False):
    eligible = [fact for fact in facts if fact['eligible']]
    given = {row['fact_id']: row['score'].strip() for row in fact_rows if row['label'] == label}
    out = {}
    if eligible and all(given.get(fact['id'], '') in FACT_SCORES for fact in eligible):
        total = sum(fact['weight'] for fact in eligible)
        got = sum(fact['weight'] * FACT_SCORES[given[fact['id']]] for fact in eligible)
        out['coverage'] = (percent(got, total), f'{got}/{total}')
        latest = [fact for fact in eligible if fact['latest']]
        recency = [row['score'].strip() for row in recency_rows if row['label'] == label]
        if latest and recency and recency[0]:
            latest_total = sum(fact['weight'] for fact in latest)
            latest_got = sum(fact['weight'] * FACT_SCORES[given[fact['id']]] for fact in latest)
            coverage = percent(latest_got, latest_total)
            out['freshness'] = (round((float(recency[0]) + coverage) / 2, 1), f'recency {recency[0]}, latest {latest_got}/{latest_total}')
    items = [row for row in item_rows if row['label'] == label]
    if items and all(row['verdict'].strip() in VERDICTS for row in items):
        useful = [row for row in items if row['verdict'].strip() == 'useful']
        out['retrieval_precision'] = (percent(len(useful), len(items)), f'{len(useful)}/{len(items)}')
        scale = [AUTHORITY[row['archive'].strip()] for row in useful]
        out['authority'] = (round(statistics.fmean(scale), 1) if scale else 0.0, f'mean of {len(scale)} useful items')
    elif judged and not items:
        out['retrieval_precision'] = (0.0, 'no items returned')
        out['authority'] = (0.0, 'no items returned')
    if all(key in out for key in CORE_WEIGHTS):
        out['core_overall'] = (round(sum(out[key][0] * weight for key, weight in CORE_WEIGHTS.items()) / sum(CORE_WEIGHTS.values()), 1), 'coverage, precision, authority; weights 25, 20, 10 rescaled to 100')
    if all(key in out for key in WEIGHTS):
        overall = sum(out[key][0] * weight for key, weight in WEIGHTS.items()) / sum(WEIGHTS.values())
        out['tier_a_overall'] = (round(overall, 1), 'weights 25, 20, 15, 10 rescaled to 100')
    return out


def score_query(base):
    phase = base / 'phase2'
    if not (phase / 'ledger.md').exists():
        return None
    facts = parse_ledger(phase / 'ledger.md')
    fact_rows, item_rows, recency_rows = (read_rows(phase / name) for name in ('facts.csv', 'items.csv', 'recency.csv'))
    mapping = blind_map(base)
    judged = (phase / 'judged-by.txt').exists()
    result = {label: label_scores(label, facts, fact_rows, item_rows, recency_rows, judged) for label in sorted(mapping)}
    rows = []
    for label, scores in result.items():
        for dimension in list(WEIGHTS) + ['tier_a_overall', 'core_overall']:
            value, basis = scores.get(dimension, (NOT_MEASURED, 'judgments incomplete'))
            rows.append({'label': label, 'dimension': dimension, 'value': value, 'basis': basis})
        rows += [{'label': label, 'dimension': name, 'value': NOT_MEASURED, 'basis': 'Tier B not done'} for name in TIER_B]
    write_rows(phase / 'scores.csv', ['label', 'dimension', 'value', 'basis'], rows)
    return result


def ranks(values):
    ordered = sorted(values.items(), key=lambda pair: -pair[1])
    out = {}
    index = 0
    while index < len(ordered):
        end = index
        while end + 1 < len(ordered) and ordered[end + 1][1] == ordered[index][1]:
            end += 1
        for position in range(index, end + 1):
            out[ordered[position][0]] = (index + end) / 2 + 1
        index = end + 1
    return out


def table_lines(per_query, dimensions, headline):
    lines = ['| Method | ' + ' | '.join(f'{d} mean (rank)' for d in dimensions) + ' |', '|---|' + '---|' * len(dimensions)]
    means = {}
    for method in SCORED_METHODS:
        cells = []
        for dimension in dimensions:
            values = [per_query[q][method][dimension][0] for q in per_query if method in per_query[q]]
            query_ranks = [ranks({m: per_query[q][m][dimension][0] for m in per_query[q]})[method] for q in per_query if method in per_query[q]]
            means[(method, dimension)] = {q: per_query[q][method][dimension][0] for q in per_query if method in per_query[q]}
            cells.append(f'{statistics.fmean(values):.1f} ({statistics.fmean(query_ranks):.2f})' if values else NOT_MEASURED)
        count = sum(1 for q in per_query if method in per_query[q])
        if count:
            lines.append(f'| {method} (n={count}) | ' + ' | '.join(cells) + ' |')
    lines += ['', f'Paired bootstrap against {BASELINE} on {headline} (10,000 resamples, seed 1):', '']
    for method in SCORED_METHODS:
        if method == BASELINE or not means[(method, headline)]:
            continue
        baseline = {(q,): value for q, value in means[(BASELINE, headline)].items()}
        candidate = {(q,): value for q, value in means[(method, headline)].items()}
        paired = stats.paired_report(baseline, candidate)
        lines.append(f'- {method}: ' + (f"mean difference {paired['mean_difference']}, interval {paired['ci95']}, {'significant' if paired['ci_excludes_zero'] else 'not significant'}, wins {paired['wins']}, losses {paired['losses']}, ties {paired['ties']}" if paired['pairs'] else 'no pairs'))
    return lines


def complete_queries(scored_by_query, key):
    out = {}
    for query, (base, scored) in scored_by_query.items():
        complete = {label: scores for label, scores in scored.items() if key in scores}
        if complete and len(complete) == len(scored):
            out[query] = {blind_map(base)[label]: scores for label, scores in complete.items()}
    return out


def report(folder, queries, unblind):
    scored_by_query = {}
    for query in queries:
        base = test_dir(folder) / query
        scored = score_query(base) if base.exists() else None
        if scored is None:
            print(query, 'skipped: no ledger.md')
            continue
        scored_by_query[query] = (base, scored)
        print(query, f"{sum(1 for s in scored.values() if 'tier_a_overall' in s)} of {len(scored)} labels with tier_a_overall, {sum(1 for s in scored.values() if 'core_overall' in s)} with core_overall")
    if not unblind:
        print('Blind: scores.csv written per query; rerun with --unblind after all queries are judged.')
        return
    per_query = complete_queries(scored_by_query, 'tier_a_overall')
    core_queries = complete_queries(scored_by_query, 'core_overall')
    if not per_query and not core_queries:
        print('No query is fully judged; nothing to report.')
        return
    notes = 'Tier B dimensions (claim precision, temporal correctness, traceability, contradictions): Not measured.'
    lines = [f'# Tier A report (tier_a_overall: {len(per_query)} queries: {", ".join(sorted(per_query))})', '', notes, '']
    lines += table_lines(per_query, list(WEIGHTS) + ['tier_a_overall'], 'tier_a_overall') if per_query else ['No query has all four dimensions.']
    lines += ['', f'# Core report (core_overall: {len(core_queries)} queries: {", ".join(sorted(core_queries))})', '',
              'core_overall = coverage, retrieval precision and authority, rescaled to 100. Queries without an eligible fact (controls) are not included. Freshness is not part of it.', '']
    lines += table_lines(core_queries, list(CORE_WEIGHTS) + ['core_overall'], 'core_overall') if core_queries else ['No query has the three dimensions.']
    target = ROOT / f'report-tier-a-{folder}.md'
    target.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print('\n'.join(lines))
    print(target)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['pack', 'score'])
    parser.add_argument('--queries', default='')
    parser.add_argument('--folder', default='test')
    parser.add_argument('--unblind', action='store_true')
    args = parser.parse_args()
    root = test_dir(args.folder)
    queries = [q for q in args.queries.split(',') if q] or sorted(path.name for path in root.iterdir() if path.is_dir())
    if args.command == 'pack':
        for query in queries:
            pack(root / query, args.folder)
    else:
        report(args.folder, queries, args.unblind)


if __name__ == '__main__':
    sys.exit(main())
