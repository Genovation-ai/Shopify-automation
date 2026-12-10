"""Offline catalogue-to-search integration. Shopify HTTP is replaced with a fixed fixture."""
import contextlib,csv,io,json,runpy,sys,tempfile,types
from pathlib import Path
ROOT=Path(__file__).resolve().parent
with tempfile.TemporaryDirectory() as d:
 folder=Path(d)
 runtime=types.ModuleType('runtime_paths');runtime.get_data_dir=lambda:folder;sys.modules['runtime_paths']=runtime
 shop=types.ModuleType('shopify_check');shop.domain='shop-techgenius.myshopify.com';shop.get_access_token=lambda:'FAKE';shop.data={'shop':{'currencyCode':'CAD'}};sys.modules['shopify_check']=shop
 nodes=[]
 for i,grade in enumerate(('Excellent','Very Good','Good','Fair'),1):
  nodes.append(dict(id=f'gid://shopify/ProductVariant/{i}',title=grade,sku='',price='400.00',selectedOptions=[{'name':'Size','value':'64GB'},{'name':'Color','value':'Black'},{'name':'Condition','value':grade}],product=dict(id='gid://shopify/Product/1',title='iPhone 12',status='ACTIVE',productType='Phone')))
 calls=[]
 def post(*a,**kw):
  calls.append((a,kw));return types.SimpleNamespace(status_code=200,json=lambda:{'data':{'productVariants':{'nodes':nodes,'pageInfo':{'hasNextPage':False,'endCursor':None}}}})
 request=types.ModuleType('requests');request.post=post;request.RequestException=RuntimeError;sys.modules['requests']=request
 with contextlib.redirect_stdout(io.StringIO()):
  runpy.run_path(str(ROOT/'shopify_catalog.py'))
  checked=runpy.run_path(str(ROOT/'catalog_check.py'))
  assert not checked['issues']
  mod=types.ModuleType('catalog_check');mod.__dict__.update(checked);sys.modules['catalog_check']=mod
  runpy.run_path(str(ROOT/'prepare_searches.py'))
 rows=list(csv.DictReader((folder/'competitor_searches.csv').open(encoding='utf-8-sig')))
 assert len(calls)==1 and len(rows)==4
 assert {r['condition']:r['competitor_source'] for r in rows}=={'Excellent':'Amazon.ca','Very Good':'DERIVED_MIDPOINT','Good':'Amazon.ca','Fair':'Amazon.ca'}
 assert 'Acceptable' in next(r['search_query'] for r in rows if r['condition']=='Fair')
 assert 'Good' in next(r['search_query'] for r in rows if r['condition']=='Good')
 print('PASS: read-only catalogue sync routes three grades to Amazon; Fair discovery searches Acceptable; no Best Buy assignments.')
