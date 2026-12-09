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
        targets.append(dict(variant_id=vid,product_title='iPhone 12',storage='64GB',color='Black',condition=grade,competitor_source='Amazon.ca' if grade=='Excellent' else 'BestBuy.ca'))
        live[vid]=dict(id=vid,price=CURRENT[grade],product=dict(id='gid://shopify/Product/1',title='iPhone 12',status='ACTIVE'),selectedOptions=[dict(name='Size',value='64GB'),dict(name='Color',value='Black'),dict(name='Condition',value=grade)])
    write_rows(folder/'competitor_searches.csv',targets,list(targets[0]))
    def offers_for(group):
        return [dict(checked_at=NOW,shopify_variant_id=t['variant_id'],model=t['product_title'],storage=t['storage'],color=t['color'],condition=t['condition'],store=t['competitor_source'],product_title='Verified listing',price_cad=OFFERS[t['condition']],seller='Verified Seller',source_url='https://www.amazon.ca/dp/B08PP5MSVB' if t['condition']=='Excellent' else 'https://www.bestbuy.ca/en-ca/product/verified-phone/17079223',status='VERIFIED',reason='') for t in group]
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
    ns=dict(folder=folder,CODE_DIR=folder,STEP_FACTOR=Decimal('.95'),datetime=datetime,Decimal=Decimal,ROUND_HALF_UP=ROUND_HALF_UP,read_rows=read_rows,write_rows=write_rows,REPORT_FIELDS=REPORT_FIELDS,PROPOSAL_FIELDS=fields,OFFER_FIELDS=list(offers_for([targets[0]])[0]),approve_targets=approve_targets,report_rows=report_rows,run_amazon=offers_for,run_bestbuy=offers_for,read_variant=lambda vid:deepcopy(live[vid]),validate_identity=lambda *args:None,subprocess=types.SimpleNamespace(run=fake_run),sys=sys,json=json,argparse=__import__('argparse'),__doc__='Test runner')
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
assert len(base['proposals'])==4 and len(base['offers'])==3 and base['state']=='COMPLETE'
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

# The public scheduled --apply entry uses the same guard after building its preview.
_,_,auto=build(fixture_root/'auto',apply=True)
assert len(auto.writes)==1 and len(auto.writes[0][1])==4
print('PASS: scheduled --apply validates a complete preview and uses one guarded product update.')

# Exercise the other calculation branches using the existing grade builders.
saved_offers=OFFERS.copy()
OFFERS.update(Good='253.00',Fair='200.00')
uncapped_data,uncapped_selection,uncapped_client=build(fixture_root/'uncapped')
assert {p['condition']:p['proposed_price_cad'] for p in uncapped_data['proposals'].values()}=={'Excellent':'294.99','Good':'250.00','Very Good':'272.50','Fair':'197.00'}
guard.apply_review(fixture_root/'uncapped',uncapped_data['run_id'],uncapped_selection,client=uncapped_client)
assert len(uncapped_client.writes)==1
OFFERS.clear();OFFERS.update(saved_offers)
print('PASS: uncapped competitor prices and a rounded Very Good midpoint validate against source evidence.')
old_fair=CURRENT['Fair'];CURRENT['Fair']='252.92'
unchanged_data,unchanged_selection,unchanged_client=build(fixture_root/'unchanged')
assert len(unchanged_selection)==3
guard.apply_review(fixture_root/'unchanged',unchanged_data['run_id'],unchanged_selection,client=unchanged_client)
assert len(unchanged_client.writes)==1 and len(unchanged_client.writes[0][1])==3
CURRENT['Fair']=old_fair
print('PASS: an unchanged condition stays in grade validation without needing a mutation.')

# Confirm a successful no-match fallback recalculates correctly from the older anchor evidence.
dest,data,choices,fake=case()
fair_id='gid://shopify/ProductVariant/4'
data['offers'][fair_id].update(status='NO_MATCH',price_cad='',source_url='',seller='',product_title='')
proposal=data['proposals'][fair_id]
proposal.update(source_url=data['proposals']['gid://shopify/ProductVariant/2']['source_url'],source_variant_id='gid://shopify/ProductVariant/2',capped='1')
guard.save_snapshot(dest,data)
guard.apply_review(dest,data['run_id'],choices,client=fake)
assert len(fake.writes)==1
print('PASS: eligible Fair fallback keeps its anchor provenance and grade cap.')

# Simulate two products: the first verifies, then a timeout leaves only the second unconfirmed.
dest,data,choices,fake=case()
new_targets=read_rows(dest/'competitor_searches.csv')
new_approvals=guard.approval_records(dest)
for old_id,old_p in list(data['proposals'].items()):
    new_id=old_id+'0';p=deepcopy(old_p);p.update(variant_id=new_id,product_id='gid://shopify/Product/2',model='iPhone 13')
    p['source_variant_id']=p['source_variant_id'].replace('ProductVariant/','ProductVariant/X')
    for number in ('1','2','3','4'):p['source_variant_id']=p['source_variant_id'].replace('ProductVariant/X'+number,'ProductVariant/'+number+'0')
    data['proposals'][new_id]=p
    row=deepcopy(data['reports'][old_id]);row.update(variant_id=new_id,model='iPhone 13');data['reports'][new_id]=row
    if old_id in data['offers']:
        offer=deepcopy(data['offers'][old_id]);offer.update(shopify_variant_id=new_id,model='iPhone 13');data['offers'][new_id]=offer
    target=dict(variant_id=new_id,product_title='iPhone 13',storage='64GB',color='Black',condition=p['condition'],competitor_source='Amazon.ca' if p['condition']=='Excellent' else 'BestBuy.ca');new_targets.append(target)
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


# Single-variant manual mode: all live siblings are read, only Excellent is written.
exc_id='gid://shopify/ProductVariant/1'
def single_case():
    dest,data,choices,fake=case()
    # Good/Fair are held; unrelated stale source evidence is deliberately ignored.
    for vid in ('gid://shopify/ProductVariant/2','gid://shopify/ProductVariant/4'):
        data['proposals'].pop(vid,None)
        data['reports'][vid].update(status='HOLD',proposed_price_cad='')
        data['offers'][vid].update(status='ERROR',checked_at='2000-01-01T00:00:00+00:00')
    # Leave enough gap under the Excellent proposal, without modifying live values during apply.
    for vid,price in [('2','250.00'),('3','275.00'),('4','230.00')]:
        fake.live['gid://shopify/ProductVariant/'+vid]['price']=price
    guard.save_snapshot(dest,data)
    write_rows(dest/'catalogue_report.csv',list(data['reports'].values()),REPORT_FIELDS)
    return dest,data,[dict(variant_id=exc_id,price=data['proposals'][exc_id]['proposed_price_cad'])],fake

def single_rejected(label,mutate=lambda *args:None):
    dest,data,choices,fake=single_case()
    mutate(dest,data,choices,fake);guard.save_snapshot(dest,data)
    try:
        results=guard.apply_review(dest,data['run_id'],choices,client=fake,single_amazon=True)
        assert results and all(r['status']=='HOLD' for r in results),label+' accepted'
    except (ValueError,KeyError):pass
    assert not fake.writes,label+' mutated Shopify'
    print('PASS: single Amazon',label,'blocked before mutation.')

single_rejected('multiple selections',lambda p,d,c,f:c.append(dict(c[0])))
single_rejected('held selection',lambda p,d,c,f:d['reports'][exc_id].update(status='HOLD'))
single_rejected('edited amount',lambda p,d,c,f:c[0].update(price='1.00'))
single_rejected('stale Amazon offer',lambda p,d,c,f:d['offers'][exc_id].update(checked_at='2000-01-01T00:00:00+00:00'))
single_rejected('wrong selected Shopify price',lambda p,d,c,f:f.live[exc_id].update(price='1.00'))
single_rejected('grade gap violation',lambda p,d,c,f:f.live['gid://shopify/ProductVariant/3'].update(price='283.00'))
single_rejected('pinned held sibling',lambda p,d,c,f:(p/'pinned_variants.json').write_text(json.dumps({'gid://shopify/ProductVariant/2':{}})))
single_rejected('colour fallback',lambda p,d,c,f:d['proposals'][exc_id].update(pricing_basis='OTHER_COLOUR'))
single_rejected('wrong currency',lambda p,d,c,f:setattr(f,'currency','USD'))
single_rejected('changed settings',lambda p,d,c,f:(p/'pricing_config.json').write_text(json.dumps(dict(undercut_cad=4,step_down_pct=5))))
single_rejected('unapproved identity',lambda p,d,c,f:(p/'approved_targets.json').unlink())
single_rejected('duplicate live grade',lambda p,d,c,f:f.live['gid://shopify/ProductVariant/2']['selectedOptions'][-1].update(value='Very Good'))
single_rejected('missing live sibling',lambda p,d,c,f:f.live.pop('gid://shopify/ProductVariant/2'))
def extra_live(p,d,c,f):
    v=deepcopy(f.live[exc_id]);v['id']='gid://shopify/ProductVariant/99';f.live[v['id']]=v
single_rejected('unsynced live sibling',extra_live)

dest,data,choices,fake=single_case();before=deepcopy(fake.live)
results=guard.apply_review(dest,data['run_id'],choices,client=fake,single_amazon=True)
assert len(fake.writes)==1 and len(fake.writes[0][1])==1
assert results[0]['status']=='APPLIED_AND_VERIFIED'
assert all(v==fake.live[k] for k,v in before.items() if k!=exc_id)
assert guard.read_snapshot(dest)['application_mode']=='SINGLE_AMAZON_EXCELLENT'
assert sum(r['status']=='HOLD' for r in read_rows(dest/'catalogue_report.csv'))==2
try:guard.apply_review(dest,data['run_id'],choices,client=fake,single_amazon=True)
except ValueError:pass
else:raise AssertionError('Single mode replay permitted')
assert len(fake.writes)==1
print('PASS: one Amazon variant written/read back; held siblings unchanged; replay blocked.')

for failure in ('timeout','reject','sibling_change'):
    dest,data,choices,fake=single_case()
    if failure=='sibling_change':
        original=fake.update_variants
        def changed(pid,proposals):
            returned=original(pid,proposals)
            fake.live['gid://shopify/ProductVariant/2']['price']='249.99'
            return returned
        fake.update_variants=changed
    else:fake.fail=failure
    results=guard.apply_review(dest,data['run_id'],choices,client=fake,single_amazon=True)
    assert results[0]['status']==('REJECTED' if failure=='reject' else 'UPDATE_UNCONFIRMED')
    assert guard.read_snapshot(dest)['state']=='BLOCKED'
    print('PASS: single Amazon',failure,'does not claim successful verification.')

# Simulate a concurrent price change between initial and final product enumeration.
def race(p,d,c,f):
    original=f.read_product_variants;calls=[0]
    def read(pid):
        calls[0]+=1
        if calls[0]==2:f.live['gid://shopify/ProductVariant/2']['price']='249.99'
        return original(pid)
    f.read_product_variants=read
single_rejected('sibling change during preflight',race)

# Confirm the UI cannot submit a held/lower grade in single mode.
class SingleUI(UI):
    def checkbox(self,*a,**kw):
        if a[0]=='Update only one Amazon Excellent variant':return True
        return self.confirmed
called.clear()
def capture_single(folder,run_id,selections,**kwargs):
    called.append((selections,kwargs));return []
review_ui.apply_review=capture_single
ui=SingleUI(True);review_ui.render_review(ui,folder)
assert len(called)==1 and len(called[0][0])==1 and called[0][1]=={'single_amazon':True}
assert called[0][0][0]['variant_id']==exc_id
print('PASS: single Amazon UI filters to Excellent and explicitly requests manual mode.')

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
