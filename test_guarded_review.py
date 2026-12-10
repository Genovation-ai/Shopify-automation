"""Offline integration tests. Project modules that contact services are never imported."""
import ast
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import types

ROOT=Path.cwd()
if not (ROOT / "review_guard.py").exists():
    raise SystemExit("Run this test from the patched Shopify-automation project folder.")
fixture=tempfile.TemporaryDirectory()
fixture_root=Path(fixture.name)
sys.path.insert(0,str(ROOT))
# These imports are pure helpers; service-calling application modules are never imported.
from run_lock import exclusive_run as exclusive, RunAlreadyActive
import review_guard as guard
from agent_support import read_rows, write_rows, REPORT_FIELDS, approve_targets, report_rows, choose_offer

patched=(ROOT/'scheduled_run.py').read_text(encoding='utf-8-sig')
# Load only function definitions into a controlled test namespace. No application imports run.
definitions=[node for node in ast.parse(patched).body if isinstance(node,ast.FunctionDef)]
fields=['prepared_at','offer_checked_at','model','storage','color','condition','product_id','variant_id','current_shopify_price_cad','competitor_price_cad','discount_cad','proposed_price_cad','change_cad','action','seller','source_url','status','pricing_basis','source_color','source_variant_id']
from decimal import ROUND_HALF_UP
NOW=datetime.now(timezone.utc).isoformat(timespec='seconds')
GRADES=['Excellent','Good','Very Good','Fair']
CURRENT={'Excellent':'311.99','Good':'254.00','Very Good':'283.00','Fair':'241.30'}
OFFERS={'Excellent':'297.99','Good':'279.99','Fair':'289.99'}
OFFER_STATUS={}
SCRAPER_CALLS=[]

def base_proposal(target,variant,offer):
    price=Decimal(offer['price_cad'])-3;current=Decimal(variant['price']);change=price-current
    return dict(prepared_at=NOW,offer_checked_at=offer['checked_at'],model=target['product_title'],storage=target['storage'],color=target['color'],condition=target['condition'],product_id=variant['product']['id'],variant_id=target['variant_id'],current_shopify_price_cad=str(current),competitor_price_cad=offer['price_cad'],discount_cad='3.00',proposed_price_cad=str(price),change_cad=str(change),action='INCREASE' if change>0 else 'DECREASE' if change<0 else 'NO CHANGE',seller=offer['seller'],source_url=offer['source_url'],status='PROPOSAL ONLY - NOT APPLIED',pricing_basis='EXACT_COLOUR',source_color=target['color'],source_variant_id=target['variant_id'])

class Client:
    def __init__(self,live):self.live=deepcopy(live);self.writes=[];self.fail=None;self.mismatch=False;self.currency='CAD'
    def check_store(self):
        if self.currency!='CAD':raise ValueError('Wrong currency')
    def read_variant(self,vid):
        value=deepcopy(self.live[vid])
        if self.mismatch and self.writes and value['selectedOptions'][-1]['value']=='Fair':value['price']='1.00'
        return value
    def read_product_variants(self,pid):
        values=[deepcopy(v) for v in self.live.values() if v['product']['id']==pid]
        return dict(values[0]['product'],variants=values)
    def update_variants(self,pid,proposals):
        self.writes.append((pid,deepcopy(proposals)))
        if self.fail=='reject':raise guard.UpdateRejected('Fake Shopify user error')
        if self.fail=='timeout':raise TimeoutError('Fake connection loss')
        for p in proposals:self.live[p['variant_id']]['price']=p['proposed_price_cad']
        return [dict(id=p['variant_id'],price=p['proposed_price_cad']) for p in proposals]


def build(folder,apply=False):
    folder.mkdir();(folder/'pricing_config.json').write_text(json.dumps(dict(undercut_cad=3,step_down_pct=5)))
    targets=[];live={}
    for i,grade in enumerate(GRADES,1):
        vid=f'gid://shopify/ProductVariant/{i}'
        targets.append(dict(variant_id=vid,product_title='iPhone 12',storage='64GB',color='Black',condition=grade,competitor_source='Amazon.ca' if grade=='Excellent' else 'DERIVED_EXCELLENT'))
        live[vid]=dict(id=vid,price=CURRENT[grade],product=dict(id='gid://shopify/Product/1',title='iPhone 12',status='ACTIVE'),selectedOptions=[dict(name='Size',value='64GB'),dict(name='Color',value='Black'),dict(name='Condition',value=grade)])
    write_rows(folder/'competitor_searches.csv',targets,list(targets[0]))
    def offers_for(group):
        SCRAPER_CALLS.extend(t["condition"] for t in group)
        return [dict(checked_at=datetime.now(timezone.utc).isoformat(),shopify_variant_id=t['variant_id'],model=t['product_title'],storage=t['storage'],color=t['color'],condition=t['condition'],store=t['competitor_source'],product_title='Verified listing',price_cad=OFFERS[t['condition']],seller='Verified Seller',source_url='https://www.amazon.ca/dp/B08PP5MSVB',amazon_condition={'Excellent':'Refurbished - Excellent','Good':'Refurbished - Good','Fair':'Refurbished - Acceptable'}[t['condition']],status=OFFER_STATUS.get(t['condition'],'VERIFIED'),reason='Synthetic missing/failed offer' if t['condition'] in OFFER_STATUS else '') for t in group]
    def fake_run(cmd,**kwargs):
        name=Path(cmd[2]).name
        if name=='batch_proposals.py':
            ts=read_rows(folder/'batch_targets.csv');offers=read_rows(folder/'verified_offers.csv')
            proposals=[base_proposal(t,live[t['variant_id']],choose_offer(t,offers)[0]) for t in ts]
            write_rows(folder/'batch_price_proposals.csv',proposals,fields)
        elif name=='batch_update.py':
            assert '--apply' not in cmd,'Per-grade live write was requested'
            proposals=read_rows(folder/'batch_price_proposals.csv')
            write_rows(folder/'batch_update_results.csv',[dict(variant_id=p['variant_id'],status='ALREADY_CORRECT' if p['action']=='NO CHANGE' else 'PREVIEW',reason='') for p in proposals],['variant_id','status','reason'])
        else:raise AssertionError(name)
        return types.SimpleNamespace(returncode=0)
    ns=dict(Path=Path,folder=folder,CODE_DIR=folder,STEP_FACTOR=Decimal('.95'),datetime=datetime,Decimal=Decimal,ROUND_HALF_UP=ROUND_HALF_UP,read_rows=read_rows,write_rows=write_rows,REPORT_FIELDS=REPORT_FIELDS,PROPOSAL_FIELDS=fields,OFFER_FIELDS=list(offers_for([targets[0]])[0]),approve_targets=approve_targets,report_rows=report_rows,run_amazon=offers_for,run_bestbuy=offers_for,read_variant=lambda vid:deepcopy(live[vid]),validate_identity=lambda *args:None,subprocess=types.SimpleNamespace(run=fake_run),sys=sys,json=json,argparse=__import__('argparse'),__doc__='Test runner')
    exec(compile(ast.Module(body=definitions,type_ignores=[]),'scheduled-functions','exec'),ns)
    argv=sys.argv;sys.argv=['scheduled_run.py','--skip-catalog-refresh','--approve-all']+(['--apply'] if apply else [])
    client=Client(live)
    transport=types.ModuleType('review_shopify');transport.ShopifyReviewClient=lambda:client;sys.modules['review_shopify']=transport
    try:ns['_main_unlocked']()
    finally:sys.argv=argv
    data=guard.read_snapshot(folder)
    selections=[dict(variant_id=vid,price=p['proposed_price_cad']) for vid,p in data['proposals'].items() if p['action']!='NO CHANGE']
    return data,selections,client

folder=fixture_root/'base';base,selected,client=build(folder)
assert len(base['proposals'])==4 and len(base['offers'])==1 and base['state']=='COMPLETE'
assert {p['condition']:p['proposed_price_cad'] for p in base['proposals'].values()}=={'Excellent':'294.99','Good':'266.23','Very Good':'280.24','Fair':'252.92'}
print('PASS: real patched orchestration captures all four grades and raw sources across CSV overwrites.')
assert '--apply' not in str(client.writes)

counter=0
def case(change=None,choice=None,client_change=None):
    global counter
    counter+=1;dest=fixture_root/f'case{counter}';__import__('shutil').copytree(folder,dest)
    data=deepcopy(base)
    if change:change(data,dest)
    guard.save_snapshot(dest,data)
    fake=Client(client.live)
    if client_change:client_change(fake)
    return dest,data,deepcopy(selected if choice is None else choice),fake

def rejected(label,change=None,choice=None,client_change=None):
    dest,data,choices,fake=case(change,choice,client_change)
    try:guard.apply_review(dest,data['run_id'],choices,client=fake)
    except (ValueError,KeyError):pass
    else:raise AssertionError(label+' accepted')
    assert not fake.writes,label+' mutated Shopify'
    print('PASS:',label,'blocked before any mutation.')

rejected('partial grade selection',choice=selected[:1])
rejected('edited Review amount',choice=[dict(selected[0],price='1.00')]+selected[1:])
rejected('stale source',change=lambda d,p:d['offers'][next(iter(d['offers']))].update(checked_at=(datetime.now(timezone.utc)-timedelta(hours=2)).isoformat()))
rejected('changed settings',change=lambda d,p:(p/'pricing_config.json').write_text(json.dumps(dict(undercut_cad=4,step_down_pct=5))))
rejected('pinned sibling',change=lambda d,p:(p/'pinned_variants.json').write_text(json.dumps({selected[0]['variant_id']:{}})))
rejected('unapproved identity',change=lambda d,p:(p/'approved_targets.json').unlink())
rejected('changed Shopify price',client_change=lambda c:c.live[selected[0]['variant_id']].update(price='312.00'))
rejected('inactive Shopify product',client_change=lambda c:c.live[selected[0]['variant_id']]['product'].update(status='DRAFT'))
rejected('wrong currency',client_change=lambda c:setattr(c,'currency','USD'))
def tamper(d,p):
    vid=next(vid for vid,x in d['proposals'].items() if x['condition']=='Good')
    d['proposals'][vid]['proposed_price_cad']='270.00';d['reports'][vid]['proposed_price_cad']='270.00'
rejected('tampered derived price despite matching report',change=tamper)
def missing(d,p):
    vid=next(vid for vid,x in d['proposals'].items() if x['condition']=='Fair');del d['proposals'][vid];d['reports'][vid].update(status='HOLD',proposed_price_cad='')
rejected('held or missing grade',change=missing,choice=[x for x in selected if x['variant_id']!='gid://shopify/ProductVariant/4'])
rejected('incomplete run snapshot',change=lambda d,p:d.update(state='RUNNING'))

# Success is one product mutation, followed by independent readback of every grade.
dest,data,choices,fake=case();results=guard.apply_review(dest,data['run_id'],choices,client=fake)
assert len(fake.writes)==1 and len(fake.writes[0][1])==4
assert all(r['status']=='APPLIED_AND_VERIFIED' for r in results)
assert all(r['status']=='APPLIED_AND_VERIFIED' for r in read_rows(dest/'catalogue_report.csv'))
assert guard.read_snapshot(dest)['state']=='APPLIED'
try:guard.apply_review(dest,data['run_id'],choices,client=fake)
except ValueError:pass
else:raise AssertionError('Repeated application permitted')
assert len(fake.writes)==1
print('PASS: one product batch verifies four grades, updates the report, and cannot be replayed.')
for mode,status in [('reject','REJECTED'),('timeout','UPDATE_UNCONFIRMED'),('mismatch','UPDATE_UNCONFIRMED')]:
    dest,data,choices,fake=case()
    if mode=='mismatch':fake.mismatch=True
    else:fake.fail=mode
    results=guard.apply_review(dest,data['run_id'],choices,client=fake)
    assert all(r['status']==status for r in results) and guard.read_snapshot(dest)['state']=='BLOCKED'
    try:guard.apply_review(dest,data['run_id'],choices,client=fake)
    except ValueError:pass
    else:raise AssertionError('Failed batch retried')
    assert len(fake.writes)==1
    print('PASS:',mode,'does not claim verification and cannot be retried from the same snapshot.')

# Mock fetches must timestamp each request, even when the suite-start clock is old.
NOW=(datetime.now(timezone.utc)-timedelta(minutes=2)).isoformat()
# The public scheduled --apply entry uses the same guard after building its preview.
_,_,auto=build(fixture_root/'auto',apply=True)
assert len(auto.writes)==1 and len(auto.writes[0][1])==4
print('PASS: scheduled --apply validates a complete preview and uses one guarded product update.')

# Exercise the other calculation branches using the existing grade builders.
saved_offers=OFFERS.copy()
OFFERS.update(Good='253.00',Fair='200.00')
uncapped_data,uncapped_selection,uncapped_client=build(fixture_root/'uncapped')
assert {p['condition']:p['proposed_price_cad'] for p in uncapped_data['proposals'].values()}=={'Excellent':'294.99','Good':'266.23','Very Good':'280.24','Fair':'252.92'}
guard.apply_review(fixture_root/'uncapped',uncapped_data['run_id'],uncapped_selection,client=uncapped_client)
assert len(uncapped_client.writes)==1
OFFERS.clear();OFFERS.update(saved_offers)
print('PASS: lower-grade market prices cannot affect Excellent-only calculations.')
old_fair=CURRENT['Fair'];CURRENT['Fair']='252.92'
unchanged_data,unchanged_selection,unchanged_client=build(fixture_root/'unchanged')
assert len(unchanged_selection)==3
guard.apply_review(fixture_root/'unchanged',unchanged_data['run_id'],unchanged_selection,client=unchanged_client)
assert len(unchanged_client.writes)==1 and len(unchanged_client.writes[0][1])==3
CURRENT['Fair']=old_fair
print('PASS: an unchanged condition stays in grade validation without needing a mutation.')

# Simulate two products: the first verifies, then a timeout leaves only the second unconfirmed.
dest,data,choices,fake=case()
new_targets=read_rows(dest/'competitor_searches.csv')
new_approvals=guard.approval_records(dest)
for old_id,old_p in list(data['proposals'].items()):
    new_id=old_id+'0';p=deepcopy(old_p);p.update(variant_id=new_id,product_id='gid://shopify/Product/2',model='iPhone 13')
    p['source_variant_id']=p['source_variant_id'].replace('ProductVariant/','ProductVariant/X')
    for number in ('1','2','3','4'):p['source_variant_id']=p['source_variant_id'].replace('ProductVariant/X'+number,'ProductVariant/'+number+'0')
    data['proposals'][new_id]=p
    row=deepcopy(data['reports'][old_id]);row.update(variant_id=new_id,model='iPhone 13',source_variant_id=p['source_variant_id']);data['reports'][new_id]=row
    if old_id in data['offers']:
        offer=deepcopy(data['offers'][old_id]);offer.update(shopify_variant_id=new_id,model='iPhone 13');data['offers'][new_id]=offer
    target=dict(variant_id=new_id,product_title='iPhone 13',storage='64GB',color='Black',condition=p['condition'],competitor_source='Amazon.ca' if p['condition']=='Excellent' else 'Amazon.ca');new_targets.append(target)
    new_approvals.append(dict(variant_id=new_id,model='iPhone 13',storage='64GB',color='Black',condition=p['condition']))
    value=deepcopy(fake.live[old_id]);value.update(id=new_id);value['product'].update(id='gid://shopify/Product/2',title='iPhone 13');fake.live[new_id]=value
    choices.append(dict(variant_id=new_id,price=p['proposed_price_cad']))
write_rows(dest/'competitor_searches.csv',new_targets,list(new_targets[0]))
guard.atomic_json(dest/'approved_targets.json',dict(schema_version=1,targets=new_approvals))
write_rows(dest/'catalogue_report.csv',list(data['reports'].values()),REPORT_FIELDS)
guard.save_snapshot(dest,data)
original_update=fake.update_variants
def second_fails(pid,proposals):
    if pid.endswith('/2'):
        fake.writes.append((pid,deepcopy(proposals)));raise TimeoutError('Fake second-product timeout')
    return original_update(pid,proposals)
fake.update_variants=second_fails
results=guard.apply_review(dest,data['run_id'],choices,client=fake)
assert sum(r['status']=='APPLIED_AND_VERIFIED' for r in results)==4 and sum(r['status']=='UPDATE_UNCONFIRMED' for r in results)==4
print('PASS: multi-product failure preserves confirmed results and clearly isolates unconfirmed updates.')

# Pin changes do not mutate Shopify and cannot overwrite other pins.
dest,data,choices,fake=case();guard.set_pin(dest,choices[0]['variant_id'],True);guard.set_pin(dest,choices[1]['variant_id'],True)
guard.set_pin(dest,choices[0]['variant_id'],False)
assert set(json.loads((dest/'pinned_variants.json').read_text()))=={choices[1]['variant_id']}
with exclusive(dest/'.repricer.lock'):
    try:guard.set_pin(dest,choices[0]['variant_id'],True)
    except (BlockingIOError, RunAlreadyActive):pass
    else:raise AssertionError('Active-run pin edit accepted')
print('PASS: pin controls preserve unrelated pins and respect the active-run lock.')

# Exercise the form with a fake Streamlit adapter. No application is imported.
import review_ui
class UI:
    def __init__(self,confirmed):self.session_state={};self.confirmed=confirmed;self.errors=[];self.rerun_called=False;self.cache_data=types.SimpleNamespace(clear=lambda:None)
    def __getattr__(self,name):
        if name=='error':return lambda msg:self.errors.append(msg)
        if name in {'subheader','caption','info','success','warning','dataframe'}:return lambda *a,**kw:None
        raise AttributeError(name)
    def form(self,*a):return __import__('contextlib').nullcontext()
    def spinner(self,*a):return __import__('contextlib').nullcontext()
    def data_editor(self,rows,**kwargs):
        assert 'Proposed' in kwargs['disabled'] and 'variant_id' in kwargs['disabled']
        return [dict(row,Select=True) for row in rows]
    def checkbox(self,*a,**kw):return False if a[0]=="Update only one Amazon Excellent variant" else self.confirmed
    def form_submit_button(self,*a):return True
    def rerun(self):self.rerun_called=True
called=[];review_ui.apply_review=lambda folder,run_id,selections:called.append((run_id,selections)) or [dict(variant_id=s['variant_id'],status='APPLIED_AND_VERIFIED',reason='fake') for s in selections]
ui=UI(False);review_ui.render_review(ui,folder);assert ui.errors and not called
ui=UI(True);review_ui.render_review(ui,folder);assert len(called)==1 and len(called[0][1])==4 and ui.rerun_called
print('PASS: Review amounts are read-only and submitting without live confirmation never invokes application.')



# New Amazon-only policy integration checks, with zero actual scraper/network calls.
SCRAPER_CALLS.clear()
OFFER_STATUS.update(Good='HOLD',Fair='ERROR')
fallback_dir=fixture_root/'amazon_fallback'
fallback_data,fallback_selection,fallback_client=build(fallback_dir)
assert len(fallback_data['proposals'])==4
assert SCRAPER_CALLS==['Excellent','Excellent']
assert len(fallback_data['offers'])==1
assert {p['condition']:p['proposed_price_cad'] for p in fallback_data['proposals'].values()}=={'Excellent':'294.99','Very Good':'280.24','Good':'266.23','Fair':'252.92'}
assert all(r['verified_count']==0 and 'Calculated from verified current-run Excellent' in r['reason'] for r in fallback_data['reports'].values() if r['condition'] in ('Good','Fair'))
results=guard.apply_review(fallback_dir,fallback_data['run_id'],fallback_selection,client=fallback_client)
assert all(r['status']=='APPLIED_AND_VERIFIED' for r in results)
print('PASS: calculated lower grades are labelled and guarded Apply succeeds without lower-grade fetches.')
OFFER_STATUS.clear();OFFER_STATUS['Fair']='NO_MATCH'
saved_good=OFFERS['Good'];OFFERS['Good']='253.00'
fd,fs,fc=build(fixture_root/'amazon_one_missing')
assert next(p['proposed_price_cad'] for p in fd['proposals'].values() if p['condition']=='Fair')=='252.92'
assert next(p['pricing_basis'] for p in fd['proposals'].values() if p['condition']=='Good')=='AMAZON_DERIVED_EXCELLENT'
guard.apply_review(fixture_root/'amazon_one_missing',fd['run_id'],fs,client=fc)
print('PASS: lower-grade offer changes are ignored by the Excellent-only workflow.')
OFFERS['Good']=saved_good;OFFER_STATUS.clear();OFFER_STATUS['Excellent']='HOLD'
SCRAPER_CALLS.clear()
hd,hs,hc=build(fixture_root/'amazon_no_anchor')
# Fixture setup asks for fields once; actual orchestration makes only the Excellent request.
assert SCRAPER_CALLS==['Excellent','Excellent']
assert not hd['proposals'] and len(hd['reports'])==4 and all(r['status']=='HOLD' and 'Price unchanged' in r['reason'] for r in hd['reports'].values())
assert not hc.writes
try:guard.apply_review(fixture_root/'amazon_no_anchor',hd['run_id'],[],client=hc)
except ValueError:pass
else:raise AssertionError('Missing Excellent allowed application')
print('PASS: missing Excellent holds the entire group and skips Good/Acceptable fetches.')
OFFER_STATUS.clear()
# Failed anchor retries on the next run, with no old snapshot used as a price source.
rd,rs,rc=build(fixture_root/'amazon_recovered')
assert len(rd['proposals'])==4 and not rc.writes
print('PASS: a later run independently retries and recovers after an Excellent HOLD.')
# New-policy fallback metadata and exact colour must survive independent recalculation.
dest,data,choices,fake=case()
first=next(iter(data['proposals']));data['proposals'][first]['source_color']='Blue';guard.save_snapshot(dest,data)
try:guard.apply_review(dest,data['run_id'],choices,client=fake)
except ValueError:pass
else:raise AssertionError('Cross-colour source accepted')
assert not fake.writes
print('PASS: cross-colour/tampered source provenance cannot be applied.')
# The manual single demo cannot bypass group approval in the new policy.
dest,data,choices,fake=case()
try:guard.apply_review(dest,data['run_id'],choices[:1],client=fake,single_amazon=True)
except ValueError:pass
else:raise AssertionError('Single demo bypass accepted')
assert not fake.writes
print('PASS: new Amazon grade policy requires full-group Review even in legacy single-demo mode.')
# Previous three-grade previews cannot be applied after migration.
dest,data,choices,fake=case()
data['pricing_policy']='AMAZON_THREE_GRADES_V1'
data['config_digest']=__import__('hashlib').sha256(b'AMAZON_THREE_GRADES_V1\0'+(dest/'pricing_config.json').read_bytes()).hexdigest()
guard.save_snapshot(dest,data)
try:guard.apply_review(dest,data['run_id'],choices,client=fake)
except ValueError:pass
else:raise AssertionError('Earlier policy snapshot accepted')
assert not fake.writes
print('PASS: old three-grade saved previews require a fresh Excellent-only preview.')
# Public iPhone orchestration imports no Best Buy scraper and never invokes it.
assert not any(isinstance(n,(ast.Import,ast.ImportFrom)) and ('bestbuy_auto' in ast.unparse(n)) for n in ast.walk(ast.parse(patched)))
main=next(n for n in ast.parse(patched).body if isinstance(n,ast.FunctionDef) and n.name=='_main_unlocked')
assert 'run_bestbuy' not in ast.unparse(main)
print('PASS: public iPhone workflow has no Best Buy scraper import or call.')

# All-model scheduler scope preserves pin exclusions.
import automation_store
scope_dir=fixture_root/'scope';scope_dir.mkdir()
scope_rows=[]
for i,(model,size,colour) in enumerate([('iPhone 12','64GB','Black'),('iPhone 13','256GB','Red'),('iPhone 14','128GB','Blue')]):
    for j,grade in enumerate(GRADES):
        scope_rows.append(dict(variant_id=f'gid://shopify/ProductVariant/{100+i*4+j}',product_title=model,storage=size,color=colour,condition=grade,competitor_source='Amazon.ca' if grade=='Excellent' else 'DERIVED_EXCELLENT'))
write_rows(scope_dir/'competitor_searches.csv',scope_rows,list(scope_rows[0]))
cfg=dict(all_models=True,models=[],storage=[],colors=[])
assert len(automation_store.selected_groups(scope_dir,cfg))==3
(scope_dir/'pinned_variants.json').write_text(json.dumps({scope_rows[0]['variant_id']:True}))
assert len(automation_store.selected_groups(scope_dir,cfg))==2
cfg['storage']=['256GB'];assert len(automation_store.selected_groups(scope_dir,cfg))==1
print('PASS: full-catalogue schedule scope spans models, sizes and colours and excludes pinned groups.')

# Check transport request semantics using fake HTTP objects, with no real requests module.
sys.modules.pop('review_shopify',None)
requests=types.ModuleType('requests');sys.modules['requests']=requests
spec=importlib.util.spec_from_file_location('review_shopify',ROOT/'review_shopify.py');transport=importlib.util.module_from_spec(spec);spec.loader.exec_module(transport)
auth=types.ModuleType('shopify_auth');auth.get_access_token=lambda:'FAKE_TEST_TOKEN';sys.modules['shopify_auth']=auth
import os
os.environ['SHOPIFY_STORE_DOMAIN']=guard.EXPECTED_STORE
seen=[]
class Response:
    status_code=200
    def json(self):return {'data':{'productVariantsBulkUpdate':{'productVariants':[{'id':'v','price':'1.00'}],'userErrors':[]}}}
def post(*a,**kw):seen.append(kw);return Response()
requests.post=post
transport.ShopifyReviewClient().update_variants('p',[dict(variant_id='v',proposed_price_cad='1.00')])
assert 'allowPartialUpdates: false' in seen[0]['json']['query'] and seen[0]['allow_redirects'] is False
for payload in ({'errors':[{'message':'fake'}]}, {}, {'data':None}):
    requests.post=lambda *a,**kw:types.SimpleNamespace(status_code=200,json=lambda:payload)
    try:transport.ShopifyReviewClient().api('query',{})
    except ValueError:pass
    else:raise AssertionError('Bad response accepted')
requests.post=lambda *a,**kw:types.SimpleNamespace(status_code=200,json=lambda:{'data':{'productVariantsBulkUpdate':{'productVariants':[],'userErrors':[{'message':'Fake invalid value'}]}}})
try:transport.ShopifyReviewClient().update_variants('p',[dict(variant_id='v',proposed_price_cad='1.00')])
except guard.UpdateRejected:pass
else:raise AssertionError('Shopify user error ignored')
print('PASS: transport disables partial product updates and rejects GraphQL errors or missing confirmations.')
# Bounded complete product enumeration, with no HTTP.
client=transport.ShopifyReviewClient()
responses=iter([
    {'product':dict(id='p',title='iPhone 12',status='ACTIVE',variants={'nodes':[{'id':'a'}],'pageInfo':{'hasNextPage':True,'endCursor':'next'}})},
    {'product':dict(id='p',title='iPhone 12',status='ACTIVE',variants={'nodes':[{'id':'b'}],'pageInfo':{'hasNextPage':False,'endCursor':'end'}})},
])
client.api=lambda *a:next(responses)
assert [v['id'] for v in client.read_product_variants('p')['variants']]==['a','b']
client.api=lambda *a:{'product':dict(id='p',title='iPhone 12',status='ACTIVE',variants={'nodes':[],'pageInfo':{'hasNextPage':True,'endCursor':'next'}})}
try:client.read_product_variants('p')
except ValueError:pass
else:raise AssertionError('Stalled pagination accepted')
print('PASS: product pagination collects all pages and fails closed on incomplete enumeration.')
print('ALL TESTS OFFLINE: no credentials, scraping or real Shopify access were used.')
fixture.cleanup()
