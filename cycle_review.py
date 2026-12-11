"""Read-only review/export of snapshots belonging to one automation cycle. No HTTP or writes."""
from collections import Counter
from decimal import Decimal, InvalidOperation
import csv
import io
import json
from pathlib import Path
import re

JOB_ID = re.compile(r'(?:\d{4}-\d{2}-\d{2}_\d{4}|manual_[a-f0-9]{32})')
RUN_ID = re.compile(r'[a-f0-9]{32}')
TERMINAL = {'SUCCESS', 'COMPLETED_WITH_HOLDS', 'FAILED', 'CANCELLED', 'INTERRUPTED'}
FIELDS = ['Model', 'Storage', 'Colour', 'Condition', 'Previous (CAD)', 'Proposed (CAD)',
          'Change (CAD)', 'Change (%)', 'Status', 'Rule', 'Reason', 'Application reason',
          'Variant ID', 'Source variant ID', 'Source URL', 'Preview ID', 'Preview state',
          'Offer checked at', 'Preview completed at', 'Cycle ID']

def _json(path):
    with path.open(encoding='utf-8-sig') as handle:
        return json.load(handle)

def list_cycles(folder):
    """No preview-count cap: large catalogue cycles can exceed 500 snapshots."""
    jobs = []
    for path in (Path(folder) / 'automation_jobs').glob('*.json'):
        if not JOB_ID.fullmatch(path.stem):
            continue
        try:
            job = _json(path)
            if (job.get('job_id') == path.stem and job.get('state') in TERMINAL
                    and job.get('started_at')):
                jobs.append(job)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return sorted(jobs, key=lambda j: j['started_at'], reverse=True)

def _amount(value):
    try:
        number = Decimal(str(value))
        if number.is_finite() and number >= 0:
            return number
    except (InvalidOperation, ValueError, TypeError):
        pass
    return None

def load_cycle(folder, job_id):
    """Combine only archived evidence explicitly owned by this cycle, never latest/global CSVs."""
    if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
        raise ValueError('Invalid automation cycle ID.')
    folder = Path(folder)
    job = _json(folder / 'automation_jobs' / (job_id + '.json'))
    if job.get('job_id') != job_id or job.get('state') not in TERMINAL:
        raise ValueError('Choose a finished automation cycle.')
    warnings = []
    snapshots = []
    unreadable = 0
    for path in sorted((folder / 'review_previews').glob('*.json')):
        if not RUN_ID.fullmatch(path.stem):
            continue
        try:
            data = _json(path)
        except (OSError, ValueError):
            unreadable += 1
            continue
        if not isinstance(data, dict):
            unreadable += 1
            continue
        if data.get('automation_job_id') != job_id:
            continue
        if (data.get('schema_version') != 1 or data.get('run_id') != path.stem
                or not all(isinstance(data.get(k), dict) for k in ('proposals', 'reports'))):
            warnings.append('A cycle snapshot is malformed and was excluded: ' + path.stem)
            continue
        snapshots.append(data)
    if unreadable:
        warnings.append(f'{unreadable} unreadable archive file(s) could not be assigned to a cycle.')
    progress_path = folder / 'automation_jobs' / (job_id + '.progress.json')
    try:
        progress = _json(progress_path)
        expected = progress.get('total_groups')
        completed = progress.get('completed_groups')
    except (OSError, ValueError, AttributeError):
        expected = completed = None
    if type(expected) is not int or expected < 1:
        warnings.append('Expected group count is unavailable; export completeness cannot be confirmed.')
    elif len(snapshots) != expected:
        warnings.append(f'Partial archive: {len(snapshots)} snapshots available for {expected} selected groups. Missing groups are not invented.')
    if type(completed) is int and type(expected) is int and completed < expected:
        warnings.append(f'This cycle processed {completed} of {expected} selected groups.')
    entries = {}; duplicates = set(); group_keys = set()
    for data in snapshots:
        if data.get('state') not in {'COMPLETE', 'APPLIED', 'BLOCKED'}:
            warnings.append('Unfinished snapshot excluded: ' + data['run_id'])
            continue
        reports = data['reports']; proposals = data['proposals']
        keys = {(r.get('model'), r.get('storage'), r.get('color')) for r in reports.values()
                if isinstance(r, dict) and r.get('status') != 'NOT_PROCESSED'}
        group_keys.update(keys)
        for vid, r in reports.items():
            if not isinstance(r, dict) or r.get('status') == 'NOT_PROCESSED':
                continue
            if r.get('variant_id') != vid:
                warnings.append('Mismatched report identity excluded: ' + str(vid))
                continue
            p = proposals.get(vid, {})
            identity = ('model', 'storage', 'color', 'condition', 'variant_id')
            if not isinstance(p, dict) or (p and any(p.get(k) != r.get(k) for k in identity)):
                warnings.append('Mismatched proposal identity excluded: ' + str(vid))
                continue
            previous = _amount(p.get('current_shopify_price_cad'))
            proposed = _amount(p.get('proposed_price_cad'))
            delta = proposed - previous if previous is not None and proposed is not None else None
            result = data.get('results', {}).get(vid, {})
            if not isinstance(result, dict):
                result = {}
            row = dict(zip(FIELDS, [''] * len(FIELDS)))
            row.update({'Model': r.get('model', ''), 'Storage': r.get('storage', ''),
                'Colour': r.get('color', ''), 'Condition': r.get('condition', ''),
                'Previous (CAD)': f'{previous:.2f}' if previous is not None else '',
                'Proposed (CAD)': f'{proposed:.2f}' if proposed is not None else '',
                'Change (CAD)': f'{delta:+.2f}' if delta is not None else '',
                'Change (%)': f'{delta / previous * 100:+.2f}' if delta is not None and previous else '',
                'Status': result.get('status', r.get('status', 'UNKNOWN')),
                'Rule': r.get('pricing_basis', ''), 'Reason': r.get('reason', ''),
                'Application reason': result.get('reason', ''), 'Variant ID': vid,
                'Source variant ID': p.get('source_variant_id', r.get('source_variant_id', '')),
                'Source URL': p.get('source_url', ''), 'Preview ID': data['run_id'],
                'Preview state': data.get('state', ''), 'Offer checked at': p.get('offer_checked_at', ''),
                'Preview completed at': data.get('finished_at', ''), 'Cycle ID': job_id})
            if vid in entries:
                duplicates.add(vid)
            entries[vid] = row
    for vid in duplicates:
        entries.pop(vid, None)
    if duplicates:
        warnings.append(f'{len(duplicates)} duplicate variant ID(s) across snapshots were excluded; no arbitrary result was selected.')
    if type(expected) is int and len(group_keys) != expected:
        warnings.append(f'Archive contains {len(group_keys)} distinct groups; expected {expected}.')
    rows = sorted(entries.values(), key=lambda r: tuple(r[k] for k in ('Model', 'Storage', 'Colour', 'Condition')))
    if any(not r['Previous (CAD)'] for r in rows):
        warnings.append('Blank previous/change amounts were not captured in those snapshots (usually HOLDs). Current Shopify prices were not fetched or substituted.')
    if rows:
        warnings.append('Saved prices are historical preview values. This export does not reverify offers or authorize applying stale previews.')
    else:
        warnings.append('No usable archived rows found for this cycle.')
    return dict(job=job, rows=rows, warnings=list(dict.fromkeys(warnings)),
                snapshot_count=len(snapshots), group_count=len(group_keys), expected_groups=expected)

def csv_bytes(rows):
    buffer = io.StringIO(newline='')
    writer = csv.DictWriter(buffer, fieldnames=FIELDS)
    writer.writeheader()
    for row in rows:
        # Preserve numeric change cells while neutralizing formula-like free text.
        safe = {k: ("'" + str(v) if k not in {'Previous (CAD)', 'Proposed (CAD)', 'Change (CAD)', 'Change (%)'}
                    and str(v).lstrip().startswith(('=', '+', '-', '@')) else v) for k, v in row.items() if k in FIELDS}
        writer.writerow(safe)
    return buffer.getvalue().encode('utf-8-sig')

def render_cycle_review(st, folder):
    jobs = list_cycles(folder)
    if not jobs:
        return
    from ui_run_display import local_time, pricing_rule_label
    with st.expander('Full automation cycle review and export', expanded=True):
        job_map = {j['job_id']: j for j in jobs}
        chosen = st.selectbox('Automation cycle', list(job_map), key='review_cycle_export',
            format_func=lambda key: f"{local_time(job_map[key].get('finished_at', job_map[key]['started_at']))} · {job_map[key]['config'].get('mode', '')} · {job_map[key]['state']} · {key[-8:]}")
        try:
            report = load_cycle(folder, chosen)
        except (OSError, ValueError, TypeError, KeyError) as error:
            st.error('Cannot assemble cycle export: ' + str(error))
            return
        rows = report['rows']; counts = Counter(r['Status'] for r in rows)
        st.caption(f"{report['group_count']:,} groups · {len(rows):,} saved variant results · " +
                   ' · '.join(f'{count:,} {status}' for status, count in sorted(counts.items())))
        st.caption('Previous means the Shopify price captured during that preview. Positive change is an increase; negative change is a decrease. All amounts are CAD.')
        for warning in report['warnings']:
            if warning.startswith(('Saved prices', 'Blank previous')):
                st.caption(warning)
            else:
                st.warning(warning)
        if rows:
            st.download_button('Download full cycle CSV', data=csv_bytes(rows),
                file_name=f'pricing_cycle_{chosen}.csv', mime='text/csv', key='download_cycle_' + chosen)
            display = [{k: pricing_rule_label(v) if k == 'Rule' else v for k, v in row.items()} for row in rows]
            st.dataframe(display, hide_index=True, width='stretch',
                         column_config={k: None for k in ('Variant ID', 'Source variant ID', 'Source URL', 'Preview ID', 'Cycle ID')})
    st.caption('Open one saved group below to use the existing guarded application controls.')
