"""Offline presentation tests: synthetic data and stub controls; no service clients."""
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
import importlib
import json
import sys
import time

import ui_run_display as display


class Rerun(BaseException):
    pass


class UI:
    def __init__(self):
        self.session_state = {"_login_until": time.time() + 3600}
        self.calls = []
        self.cleared = 0
        self.cache_data = SimpleNamespace(clear=self.clear)
        self.submit = False
        self.confirm = False
        self.select_all = False
    def clear(self): self.cleared += 1
    def rerun(self): raise Rerun()
    def stop(self): raise AssertionError('Should have rerun before stop')
    def fragment(self, run_every):
        assert run_every == 5
        self.calls.append(('fragment', run_every))
        return lambda fn: fn
    def button(self, label, **kwargs):
        self.calls.append(('button', label, kwargs))
        return False
    def selectbox(self, label, options, **kwargs): return options[0]
    def checkbox(self, label, **kwargs):
        return self.select_all if label.startswith('Select all') else self.confirm
    def form(self, *args, **kwargs): return nullcontext()
    def form_submit_button(self, *args, **kwargs): return self.submit
    def expander(self, *args, **kwargs): return nullcontext()
    def spinner(self, *args, **kwargs): return nullcontext()
    def data_editor(self, rows, **kwargs):
        self.calls.append(('editor', deepcopy(rows), kwargs))
        assert set(kwargs['disabled']) == set(rows[0]) - {'Select'}
        return rows
    def __getattr__(self, name):
        def call(*args, **kwargs): self.calls.append((name, *deepcopy(args), kwargs))
        return call


def rendered(ui, text):
    return text in str(ui.calls)


# Import UI modules with service interfaces stubbed before any project import.
store = ModuleType('automation_store')
store.ZONE = 'America/Toronto'
jobs = []
store.load_jobs = lambda folder, limit=100: deepcopy(jobs[:limit])
store.cycle_active = lambda folder: False
store.load_config = lambda folder: dict(mode='PREVIEW', enabled=False)
store.next_slot = lambda config: None
mutations = []
for name in ('request_run', 'request_stop', 'save_config', 'scope_hash', 'selected_groups'):
    setattr(store, name, lambda *args, _name=name, **kwargs: mutations.append(_name))
sys.modules['automation_store'] = store

guard = ModuleType('review_guard')
proposal = dict(variant_id='v1', model='iPhone 12', storage='64GB', color='Black', condition='Excellent',
                current_shopify_price_cad='311.99', proposed_price_cad='294.49', pricing_basis='EXACT_COLOUR')
snapshot = dict(run_id='new', state='COMPLETE', finished_at='2026-12-03T13:00:00+00:00',
                proposals={'v1': proposal}, reports={'v1': dict(proposal, status='PREVIEW', reason='')})
old = dict(run_id='old', proposals={'v1': dict(proposal, model='Saved old product')}, reports={})
reads = []
def read_snapshot(folder, run_id=None):
    reads.append(run_id)
    return deepcopy(old if run_id == 'old' else snapshot)
guard.read_snapshot = read_snapshot
guard.list_previews = lambda folder: [('new', 'New preview')]
def apply(*args, **kwargs):
    mutations.append(('apply', args))
    return [dict(variant_id='v1', status='APPLIED_AND_VERIFIED', reason='Read back')]
guard.apply_review = apply
guard.set_pin = lambda *args: mutations.append('pin')
sys.modules['review_guard'] = guard
automation = importlib.import_module('automation_ui')
review = importlib.import_module('review_ui')

assert '08:00 AM EST' in display.local_time('2026-12-03T13:00:00+00:00')
assert '08:00 AM EDT' in display.local_time('2026-07-03T12:00:00+00:00')
assert display.money('294.49') == '$294.49'
assert display.price_change('311.99', '294.49') == '-17.50'
assert display.money(None) == 'Unavailable' and display.money('NaN') == 'Unavailable'
assert 'held' in display.hold_reason('Search failed: ReadTimeout')
assert 'applied and verified' in display.summary_text({'APPLIED_AND_VERIFIED': 4})
print('PASS: Toronto timestamps handle both offsets; CAD differences and unavailable values display correctly.')

with TemporaryDirectory() as temp:
    folder = Path(temp)
    (folder/'automation_schedule.json').write_text('{}')
    (folder/'automation_jobs').mkdir()
    (folder/'logs').mkdir()
    jid = 'manual_' + 'a'*32
    def heartbeat(fresh=True):
        stamp = datetime.now(timezone.utc).isoformat() if fresh else '2020-01-01T00:00:00+00:00'
        (folder/'automation_heartbeat.json').write_text(json.dumps(dict(heartbeat_at=stamp, active_job=jid)))
    heartbeat()
    base = dict(job_id=jid, config={'mode':'PREVIEW'}, state='QUEUED', scheduled_at='2026-12-03T13:00:00+00:00')
    jobs[:] = [base]
    ui = UI()
    automation._render_activity(ui, folder)
    assert rendered(ui, 'Queued') and rendered(ui, 'no live price updates')
    run_button = next(c for c in ui.calls if c[0]=='button' and c[1].startswith('Run saved'))
    assert run_button[2]['disabled'] and not mutations
    jobs[0]['state'] = 'RUNNING'
    (folder/'automation_jobs'/f'{jid}.progress.json').write_text('{')
    automation._render_activity(ui, folder)  # Incomplete/missing progress cannot crash the UI.
    jobs[0]['state'] = 'COMPLETED_WITH_HOLDS'
    jobs[0]['summary'] = {'PREVIEW':3, 'HOLD':1}
    try: automation._render_activity(ui, folder)
    except Rerun: pass
    else: raise AssertionError('Completion did not refresh the wider dashboard')
    assert ui.cleared == 1
    automation._render_activity(ui, folder)
    assert ui.cleared == 1 and rendered(ui, 'items needing attention') and not mutations
    print('PASS: queued cycles disable duplicate launches; progress tolerates missing JSON; completion refreshes once without submitting controls.')
    heartbeat(False)
    stale = UI()
    automation._render_activity(stale, folder)
    assert next(c for c in stale.calls if c[0]=='button' and c[1].startswith('Run saved'))[2]['disabled']
    expired = UI(); expired.session_state['_login_until'] = 0
    try: automation._render_activity(expired, folder)
    except Rerun: pass
    else: raise AssertionError('Expired session continued polling')
    assert not expired.calls
    print('PASS: stale workers disable manual queue controls; expired fragment sessions return to the login flow.')

    name = 'run_2026-12-03_13-00-00_123456.log'
    log = folder/'logs'/name
    log.write_text('--- Group 1/4: iPhone 12 ---\n=== Run Finished at earlier-time ===\n')
    manual = UI()
    display.render_manual_progress(manual, folder, name)
    assert rendered(manual, 'Waiting for preview') and not manual.cleared
    with log.open('a') as f: f.write('=== Run Finished: process exit code 1 ===\n')
    try: display.render_manual_progress(manual, folder, name)
    except Rerun: pass
    display.render_manual_progress(manual, folder, name)
    assert manual.cleared == 1 and rendered(manual, 'stopped with an error')
    assert display.preview_log_state('=== Run Finished at time ===') == 'WAITING'
    assert display.preview_log_state('=== Run Finished: process exit code 0 ===') == 'COMPLETE'
    log.write_bytes(b'x'*100000)
    assert len(display.log_tail(log)) == 65536
    print('PASS: manual preview waits for the launcher exit marker, distinguishes errors, and bounds polling reads.')

    ui = UI(); ui.session_state['guarded_review_result'] = dict(run_id='old', rows=[dict(variant_id='v1',status='APPLIED_AND_VERIFIED',reason='Read back')])
    review.render_review(ui, folder)
    assert 'old' in reads and rendered(ui, 'Saved old product')
    assert rendered(ui, '$294.49') and rendered(ui, '-17.50')
    snapshot['reports']['fair'] = dict(model='iPhone 12',storage='64GB', color='Black',condition='Fair',status='HOLD',reason='Search failed: ReadTimeout')
    ui = UI(); ui.submit = True; ui.select_all = True
    review.render_review(ui, folder)
    assert rendered(ui, 'Competitor page could not be verified') and rendered(ui, 'Confirm live application')
    assert not mutations
    ui = UI(); ui.submit = True; ui.select_all = True; ui.confirm = True
    try: review.render_review(ui, folder)
    except Rerun: pass
    else: raise AssertionError('Confirmed application did not rerun')
    assert mutations == [('apply',(folder,'new',[dict(variant_id='v1',price='294.49')]))]
    print('PASS: result names use the applied archive; held items remain excluded; prices stay read-only and only confirmed submission calls the existing guard.')

print('ALL TESTS OFFLINE: no credentials, scraping, scheduler jobs or Shopify calls were used.')
