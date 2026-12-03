"""Offline checks of model identity and catalogue exclusions. No API clients."""
from contextlib import redirect_stdout
from pathlib import Path
import csv
import io
import json
import runpy
import sys
import tempfile
import types

from agent_support import model_matches, choose_offer

ROOT = Path(__file__).resolve().parent
for number in (12, 13, 14, 15, 16):
    for suffix in ('', ' Pro', ' Pro Max', ' Plus', ' Mini'):
        model = f'iPhone {number}{suffix}'
        assert model_matches(f'Apple {model} 128GB Unlocked', model)
        if suffix:
            assert not model_matches(f'Apple {model} 128GB', f'iPhone {number}')
    for hyphen in ('-', '\u2010', '\u2011', '\u2013', '\u2014'):
        assert not model_matches(f'Apple iPhone {number}{hyphen}Pro 128GB', f'iPhone {number}')
        assert model_matches(f'Apple iPhone {number}{hyphen}Pro 128GB', f'iPhone {number} Pro')
        assert not model_matches(f'iPhone {number} Pro{hyphen}Max 256GB', f'iPhone {number} Pro')
        assert model_matches(f'iPhone {number} Pro{hyphen}Max 256GB', f'iPhone {number} Pro Max')
assert model_matches('Apple iPhone 16e 128GB', 'iPhone 16e')
assert not model_matches('Apple iPhone 16e 128GB', 'iPhone 16')
assert not model_matches('iPhone 15 or iPhone 16', 'iPhone 16')
assert not model_matches('iPhone XS Max 64GB', 'iPhone XS')
assert model_matches('iPhone SE 2020 64GB', 'iPhone SE 2nd Generation')
assert not model_matches('iPhone SE 2020 64GB', 'iPhone SE 3rd Generation')
assert not model_matches('iPhone SE 64GB', 'iPhone SE 3rd Generation')
assert not model_matches('iPhone SE 3rd Generation 2020 64GB', 'iPhone SE 3rd Generation')
assert model_matches('Apple iPhone 13 128GB', 'iPhone 13 - Christmas Deal!')
assert not model_matches('iPhone 13 Pro', 'iPhone 13 - Christmas Deal!')
assert not model_matches('iPhone 13', 'iPhone 13 sale')
print('PASS: base/Pro/Pro Max remain distinct with plain and hyphenated titles; SE generation and known aliases remain strict.')

target=dict(variant_id='v1',product_title='iPhone 16',storage='128GB',color='Black',condition='Good')
base=dict(status='VERIFIED',shopify_variant_id='v2',model='iPhone 16',storage='128GB',color='White',condition='Good',price_cad='100',source_url='fixture')
assert choose_offer(target,[base])[1]=='COLOUR_FALLBACK'
for field,value in [('model','iPhone 16 Pro'),('storage','256GB'),('condition','Fair'),('status','ERROR')]:
    assert choose_offer(target,[dict(base,**{field:value})]) is None
print('PASS: offer selection never crosses model, storage or condition; unverified offers cannot become prices.')

with tempfile.TemporaryDirectory() as tmp:
    folder=Path(tmp)
    def row(vid,grade='Excellent',status='ACTIVE'):
        source={'Excellent':'Amazon.ca','Very Good':'DERIVED_MIDPOINT','Good':'BestBuy.ca','Fair':'BestBuy.ca'}[grade]
        return dict(product_title='iPhone 16',product_type='Phone',product_status=status,storage='128GB',color='Black',condition=grade,current_price='100',currency='CAD',product_id='gid://shopify/Product/1',variant_id=f'gid://shopify/ProductVariant/{vid}',competitor_source=source,
                    options_json=json.dumps([dict(name='Size',value='128GB'),dict(name='Color',value='Black'),dict(name='Condition',value=grade)]))
    records=[row(i,grade) for i,grade in enumerate(('Excellent','Very Good','Good','Fair'),1)]
    records.extend([row(5,status='DRAFT'),dict(row(6),product_type=''),dict(row(7),storage='256GB'),dict(row(8),product_type='Computer Accessories')])
    with (folder/'iphone_catalog.csv').open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(records[0]));w.writeheader();w.writerows(records)
    # Supply a local-only DATA_DIR stub before loading the real catalogue scripts.
    runtime=types.ModuleType('runtime_paths');runtime.get_data_dir=lambda:folder
    sys.modules['runtime_paths']=runtime
    capture=io.StringIO()
    with redirect_stdout(capture):
        checked=runpy.run_path(str(ROOT/'catalog_check.py'))
        module=types.ModuleType('catalog_check');module.__dict__.update(checked);sys.modules['catalog_check']=module
        prepared=runpy.run_path(str(ROOT/'prepare_searches.py'))
    accepted={r['variant_id'] for r in prepared['prepared']}
    assert accepted=={r['variant_id'] for r in records[:4]} and checked['ready']==4
    assert 'Amazon Excellent searches: 1' in capture.getvalue()
    assert 'Best Buy searches: 2' in capture.getvalue()
    assert 'Derived Very Good prices (no direct search): 1' in capture.getvalue()
    print('PASS: draft, missing-type, option-mismatch and non-phone rows stay excluded; direct-search and derived counts are separate.')
    # Simulate the next successful export after activation: the exporter assigns
    # the condition source again. This fixture is never written to Shopify.
    records=[row(5,status='ACTIVE')]
    with (folder/'iphone_catalog.csv').open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(records[0]));w.writeheader();w.writerows(records)
    with redirect_stdout(io.StringIO()):checked=runpy.run_path(str(ROOT/'catalog_check.py'))
    assert checked['ready']==1 and not checked['issues']
    print('PASS: a newly active iPhone 16 fixture qualifies after export when all required fields and its condition source are valid.')
print('ALL TESTS OFFLINE: no credentials, scraper requests, pricing jobs or Shopify access were used.')
