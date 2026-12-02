"""Offline scheduler tests. All files and child processes use temporary directories."""
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

ROOT=Path.cwd()
if not (ROOT/'automation_worker.py').exists():
    raise SystemExit('Run this from the patched Shopify-automation project folder.')
sys.path.insert(0,str(ROOT))
import automation_store as store
from automation_worker import claim_due
from automation_run import run_cycle
import review_guard as guard
from agent_support import REPORT_FIELDS, approve_targets, read_rows, write_rows
from run_lock import exclusive_run, RunAlreadyActive
UTC=timezone.utc

with tempfile.TemporaryDirectory() as tmp:
    root=Path(tmp)
    folder=root/'schedule';folder.mkdir()
    cfg=store.defaults()
    assert not cfg['enabled'] and cfg['mode']=='PREVIEW' and cfg['timezone']=='America/Toronto'
    cfg.update(enabled=True,effective_from='2026-01-01T00:00:00+00:00')
    winter=store.next_slot(cfg,datetime(2026,1,12,12,0,tzinfo=UTC))
    summer=store.next_slot(cfg,datetime(2026,7,12,11,0,tzinfo=UTC))
    assert winter.hour==13 and summer.hour==12
    print('PASS: 8 AM Toronto remains 8 AM through winter/summer UTC offset changes.')
    dst=dict(cfg,times=['02:30','20:00'])
    candidates=store.slots(dst,datetime(2026,3,8,0,tzinfo=UTC),datetime(2026,3,9,0,tzinfo=UTC))
    assert all('0230' not in key for key,_ in candidates)
    dst=dict(cfg,times=['01:30','20:00'])
    candidates=store.slots(dst,datetime(2026,11,1,0,tzinfo=UTC),datetime(2026,11,2,0,tzinfo=UTC))
    assert sum('0130' in key for key,_ in candidates)==1
    print('PASS: nonexistent spring times are skipped and repeated autumn wall times run once.')
    start=datetime(2026,12,2,12,59,tzinfo=UTC);now=start+timedelta(minutes=2)
    claim_due(folder,cfg,start,now);claim_due(folder,cfg,start,now)
    jobs=store.load_jobs(folder);assert len(jobs)==1 and jobs[0]['state']=='QUEUED'
    print('PASS: repeated scheduler ticks claim a daily slot only once.')
    busy=dict(cfg,times=['08:02','20:00'])
    claim_due(folder,busy,now,now+timedelta(minutes=2))
    assert any(j['state']=='SKIPPED_BUSY' for j in store.load_jobs(folder))
    print('PASS: a slot overlapping a queued/running cycle is skipped.')
    offline=root/'offline';offline.mkdir()
    claim_due(offline,cfg,start,now+timedelta(hours=1))
    assert store.load_jobs(offline)[0]['state']=='MISSED'
    print('PASS: a late restart records a missed slot without creating a catch-up update.')
    paused=root/'paused';paused.mkdir()
    claim_due(paused,dict(cfg,enabled=False),start,now)
    assert not store.load_jobs(paused)
    print('PASS: a paused schedule creates no jobs.')
    auth=root/'auth';auth.mkdir()
    automatic=dict(store.defaults(),enabled=True,mode='AUTOMATIC')
    try:store.save_config(auth,automatic)
    except ValueError:pass
    else:raise AssertionError('Unauthorized automatic updates enabled')
    saved=store.save_config(auth,automatic,authorize_live=True)
    assert saved['live_scope_hash']==store.scope_hash(saved)
    store.save_config(auth,dict(saved,enabled=False))
    store.save_config(auth,dict(saved,enabled=True))
    try:store.save_config(auth,dict(saved,colors=['White']))
    except ValueError:pass
    else:raise AssertionError('Authorization reused for another colour')
    manual=store.request_run(auth)
    try:store.request_run(auth)
    except ValueError:pass
    else:raise AssertionError('Duplicate run queued')
    print('PASS: live authorization is scoped; pause/resume preserves it and duplicate manual queues are blocked.')

    # Fixture catalogue: two colours, four grades each; no actual Shopify modules.
    def setup(name,mode='PREVIEW'):
        data=root/name;data.mkdir()
        (data/'pricing_config.json').write_text(json.dumps(dict(undercut_cad=3,step_down_pct=5)))
        targets=[]
        for color in ('Black','White'):
            for index,grade in enumerate(('Excellent','Very Good','Good','Fair')):
                targets.append(dict(variant_id=f'gid://shopify/ProductVariant/{len(targets)+1}',product_title='iPhone 12',storage='64GB',color=color,condition=grade,competitor_source='Amazon.ca' if grade=='Excellent' else 'BestBuy.ca'))
        write_rows(data/'competitor_searches.csv',targets,list(targets[0]))
        approve_targets(data,targets)
        config=dict(store.defaults(),mode=mode,all_models=True,models=[],storage=[],colors=[])
        config['live_scope_hash']=store.scope_hash(config)
        job=store.create_job(data,'manual_'+'a'*32,config,'MANUAL',store.now_utc(),state='RUNNING')
        return data,targets,job

    prices={'Excellent':'294.99','Very Good':'280.24','Good':'266.23','Fair':'252.92'}
    current={'Excellent':'311.99','Very Good':'283.00','Good':'254.00','Fair':'241.30'}
    source={'Excellent':'297.99','Good':'279.99','Fair':'289.99'}
    class Client:
        def __init__(self,targets):
            self.live={t['variant_id']:dict(id=t['variant_id'],price=current[t['condition']],product=dict(id='gid://shopify/Product/1',title=t['product_title'],status='ACTIVE'),selectedOptions=[dict(name='Size',value=t['storage']),dict(name='Color',value=t['color']),dict(name='Condition',value=t['condition'])]) for t in targets};self.writes=[]
        def check_store(self):pass
        def read_variant(self,vid):return deepcopy(self.live[vid])
        def update_variants(self,pid,proposals):
            self.writes.append(deepcopy(proposals))
            for p in proposals:self.live[p['variant_id']]['price']=p['proposed_price_cad']
            return [dict(id=p['variant_id'],price=p['proposed_price_cad']) for p in proposals]

    def executor(data,targets,job,client,commands):
        def execute(command):
            commands.append(command)
            script=Path(command[2]).name
            if script!='scheduled_run.py':
                assert script in {'shopify_catalog.py','catalog_check.py','prepare_searches.py'}
                return 0
            assert '--apply' not in command
            color=command[command.index('--colors')+1]
            group=[t for t in targets if t['color']==color]
            now=store.now_utc().isoformat(timespec='seconds')
            previous=os.environ.get('AUTOMATION_JOB_ID');os.environ['AUTOMATION_JOB_ID']=job['job_id']
            try:guard.begin_preview(data)
            finally:
                if previous is None:os.environ.pop('AUTOMATION_JOB_ID',None)
                else:os.environ['AUTOMATION_JOB_ID']=previous
            offers=[];proposals=[];reports=[]
            ids={t['condition']:t['variant_id'] for t in group}
            for t in group:
                grade=t['condition'];vid=t['variant_id'];change=Decimal(prices[grade])-Decimal(client.live[vid]['price']);derived=grade!='Excellent'
                url='https://www.amazon.ca/dp/B08PP5MSVB' if grade=='Excellent' else 'https://www.bestbuy.ca/en-ca/product/fixture-phone/17079223'
                if grade!='Very Good':offers.append(dict(checked_at=now,shopify_variant_id=vid,model=t['product_title'],storage=t['storage'],color=color,condition=grade,store=t['competitor_source'],product_title='Verified fixture',price_cad=source[grade],seller='Fixture seller',source_url=url,status='VERIFIED',reason=''))
                proposals.append(dict(variant_id=vid,model=t['product_title'],storage=t['storage'],color=color,condition=grade,product_id='gid://shopify/Product/1',current_shopify_price_cad=client.live[vid]['price'],proposed_price_cad=prices[grade],competitor_price_cad=prices[grade] if derived else source[grade],discount_cad='0.00' if derived else '3.00',pricing_basis='ESTIMATED_GRADE_PRICE' if derived else 'EXACT_COLOUR',source_variant_id=ids['Good']+'|'+ids['Excellent'] if grade=='Very Good' else vid,source_color=color,seller='Fixture seller',source_url=url,offer_checked_at=now,action='INCREASE' if change>0 else 'DECREASE' if change<0 else 'NO CHANGE',change_cad=str(change),capped='1' if grade in {'Good','Fair'} else '0'))
                reports.append(dict(model=t['product_title'],storage=t['storage'],color=color,condition=grade,variant_id=vid,status='PREVIEW',reason='',candidate_count=1,verified_count=1,proposed_price_cad=prices[grade],pricing_basis='ESTIMATED_GRADE_PRICE' if derived else 'EXACT_COLOUR',source_color=color,source_variant_id=vid))
            guard.capture_offers(data,offers);guard.capture_proposals(data,proposals,reports)
            guard.finish_preview(data,{r['variant_id']:r for r in reports})
            write_rows(data/'catalogue_report.csv',reports,REPORT_FIELDS)
            return 0
        return execute

    data,targets,job=setup('preview');client=Client(targets);commands=[]
    code=run_cycle(data,job['job_id'],execute=executor(data,targets,job,client,commands))
    assert code==0 and not client.writes and len([c for c in commands if Path(c[2]).name=='scheduled_run.py'])==2
    assert len(list((data/'review_previews').glob('*.json')))==2
    assert len(read_rows(data/'catalogue_report.csv'))==8 and all(r['status']=='PREVIEW' for r in read_rows(data/'catalogue_report.csv'))
    print('PASS: full-selection preview refreshes once, batches complete grades, archives both previews and merges all eight results without writes.')
    data,targets,job=setup('automatic','AUTOMATIC');client=Client(targets);commands=[]
    def apply(folder,run_id,selections,already_locked=False):return guard.apply_review(folder,run_id,selections,client=client,already_locked=already_locked)
    code=run_cycle(data,job['job_id'],execute=executor(data,targets,job,client,commands),apply=apply)
    assert code==0 and len(client.writes)==2 and all(len(rows)==4 for rows in client.writes)
    assert all(r['status']=='APPLIED_AND_VERIFIED' for r in read_rows(data/'catalogue_report.csv'))
    print('PASS: automatic mode applies both whole grade groups through the real guard without per-variant checkboxes.')
    # Failed preview creation must never copy successful rows from an older run.
    failed,ftargets,fjob=setup('failed-preview');fclient=Client(ftargets);fcommands=[]
    old=[dict(variant_id=t['variant_id'],status='APPLIED_AND_VERIFIED',reason='OLD RUN') for t in ftargets]
    write_rows(failed/'catalogue_report.csv',old,REPORT_FIELDS)
    def fail_preview(command):
        return 7 if Path(command[2]).name=='scheduled_run.py' else 0
    assert run_cycle(failed,fjob['job_id'],execute=fail_preview)==1
    failure_rows=read_rows(failed/'catalogue_report.csv')
    assert not any(r['status']=='APPLIED_AND_VERIFIED' for r in failure_rows)
    assert sum(r['status']=='ERROR' for r in failure_rows)==4
    print('PASS: failed preview creation cannot relabel historical updates as current-cycle results.')
    # An uncertain live response stops the cycle before the next colour group.
    uncertain,utargets,ujob=setup('uncertain','AUTOMATIC');uclient=Client(utargets);ucommands=[]
    def uncertain_apply(folder,run_id,selections,already_locked=False):
        snap=guard.read_snapshot(folder,run_id);snap['state']='BLOCKED';guard.save_snapshot(folder,snap)
        return [dict(status='UNCONFIRMED')]
    assert run_cycle(uncertain,ujob['job_id'],execute=executor(uncertain,utargets,ujob,uclient,ucommands),apply=uncertain_apply)==1
    assert sum(Path(c[2]).name=='scheduled_run.py' for c in ucommands)==1
    assert guard.read_snapshot(uncertain)['state']=='BLOCKED'
    print('PASS: an uncertain application stops later groups and preserves its blocked preview.')
    pins={targets[0]['variant_id']:{}}
    guard.atomic_json(data/'pinned_variants.json',pins)
    assert len(store.selected_groups(data,job['config']))==1
    print('PASS: a pinned sibling excludes its complete grade group.')
    data,targets,job=setup('cancel');client=Client(targets);commands=[]
    store.request_stop(data,job['job_id'])
    assert run_cycle(data,job['job_id'],execute=executor(data,targets,job,client,commands))==0 and not commands
    assert json.loads(store.job_path(data,job['job_id']).with_suffix('.progress.json').read_text())['state']=='CANCELLED'
    print('PASS: a stop request prevents new pricing work.')
    with exclusive_run(data/'.automation-run.lock'):
        assert store.cycle_active(data)
        try:guard.apply_review(data,'b'*32,[],client=client)
        except RunAlreadyActive:pass
        else:raise AssertionError('Manual apply entered an active automation cycle')
    print('PASS: manual application cannot overlap a cloud automation cycle.')

    # A real worker subprocess is isolated to a temporary DATA_DIR with scheduling paused.
    worker_data=root/'worker';worker_data.mkdir()
    stale=store.create_job(worker_data,'manual_'+'c'*32,store.defaults(),'MANUAL',store.now_utc(),state='RUNNING')
    env=dict(os.environ,DATA_DIR=str(worker_data))
    worker=subprocess.Popen([sys.executable,str(ROOT/'automation_worker.py')],cwd=ROOT,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,start_new_session=True)
    try:
        for _ in range(100):
            if (worker_data/'automation_heartbeat.json').exists():break
            if worker.poll() is not None:raise AssertionError(worker.stdout.read())
            time.sleep(.05)
        heartbeat=json.loads((worker_data/'automation_heartbeat.json').read_text())
        assert not heartbeat['active_job'] and not heartbeat['error']
        assert json.loads(store.job_path(worker_data,stale['job_id']).read_text())['state']=='INTERRUPTED'
    finally:
        worker.terminate()
        try:worker.wait(timeout=5)
        except subprocess.TimeoutExpired:os.killpg(worker.pid,signal.SIGKILL);worker.wait()
    print('PASS: isolated worker starts paused, reports a heartbeat, and marks old running jobs interrupted without retrying.')

    # The supervisor must also clean up descendants whose process-group leader exited.
    import cloud_start
    pidfile=root/'descendant.pid'
    script="import subprocess,sys; from pathlib import Path; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); Path(sys.argv[1]).write_text(str(p.pid))"
    parent=subprocess.Popen([sys.executable,'-c',script,str(pidfile)],start_new_session=True)
    parent.wait(timeout=5);descendant=int(pidfile.read_text())
    cloud_start.stop_children([parent],timeout=.3)
    state=subprocess.run(['ps','-p',str(descendant),'-o','stat='],capture_output=True,text=True).stdout.strip()
    assert not state or state.startswith('Z')
    print('PASS: supervisor cleanup terminates orphaned pricing-process descendants.')

print('ALL TESTS OFFLINE: no real scraper, Shopify API or credentials were used.')
