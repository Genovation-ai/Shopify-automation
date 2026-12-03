"""Offline checks of exact search aliases and unchanged product identities."""
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
import io
import runpy
import sys
import tempfile
import types

from agent_support import search_model_name, model_matches, approve_targets, approval_records, choose_offer

ALIASES = {
    'iPhone 11, Black, 64GB, Very good Condition': 'iPhone 11',
    'iPhone 12, Black, 64GB, Very Good condition': 'iPhone 12',
    'iPhone 12, Blue, 64GB, Very Good Condition': 'iPhone 12',
    'iPhone 13 Pro, Graphite, 128GB, Very Good Condition': 'iPhone 13 Pro',
    'iPhone 13,Starlight , 128GB, Good Condition': 'iPhone 13',
    'iPhone XR, Black, 64GB, Good Condition': 'iPhone XR',
}
for alias, canonical in ALIASES.items():
    assert search_model_name(alias) == canonical
    assert model_matches(f'Apple {canonical} 128GB Unlocked', alias)
    if canonical.endswith(' Pro'):
        assert not model_matches('Apple iPhone 13 128GB', alias)
        assert not model_matches('Apple iPhone 13 Pro-Max 128GB', alias)
    else:
        assert not model_matches(f'Apple {canonical}-Pro 128GB', alias)
    assert not model_matches('Apple iPhone 16 128GB', alias)
for unknown in ('iPhone 13 sale','iPhone 12, Pink, 64GB, Good Condition', 'iPhone 13 Pro - Christmas Deal!'):
    assert search_model_name(unknown) == unknown
    assert not model_matches('Apple iPhone 13 128GB',unknown)
assert search_model_name('iPhone 13 - Christmas Deal!') == 'iPhone 13'
print('PASS: all six exact descriptive titles match their correct model; wrong suffixes and unreviewed aliases remain rejected.')

with tempfile.TemporaryDirectory() as tmp:
    folder=Path(tmp)
    targets=[]
    for i,alias in enumerate(ALIASES,1):
        targets.append(dict(variant_id=f'gid://shopify/ProductVariant/{i}', product_id=f'gid://shopify/Product/{i}',
                            product_title=alias,storage='128GB' if '128GB' in alias else '64GB',
                            color='Starlight' if 'Starlight' in alias else 'Graphite' if 'Graphite' in alias else 'Blue' if 'Blue' in alias else 'Black',
                            condition='Good' if alias.startswith('iPhone XR') else 'Very Good',
                            competitor_source='BestBuy.ca' if alias.startswith('iPhone XR') else 'DERIVED_MIDPOINT'))
    original=deepcopy(targets)
    checked=types.ModuleType('catalog_check');checked.rows=targets;checked.issues=[]
    runtime=types.ModuleType('runtime_paths');runtime.get_data_dir=lambda:folder
    sys.modules['catalog_check']=checked;sys.modules['runtime_paths']=runtime
    with redirect_stdout(io.StringIO()):
        prepared=runpy.run_path(str(Path(__file__).resolve().parent/'prepare_searches.py'))['prepared']
    assert targets==original
    for source,result in zip(targets,prepared):
        assert all(result[k]==value for k,value in source.items())
        assert result['search_query'] == f"refurbished {ALIASES[source['product_title']]} {source['storage']} {source['color']} {source['condition']} unlocked"
    starlight=next(r for r in prepared if r['color']=='Starlight')
    assert starlight['condition']=='Very Good' and starlight['search_query'].endswith('Very Good unlocked')
    print('PASS: search queries use original option values, including Very Good when the product title says Good.')
    approve_targets(folder,targets)
    approved=approval_records(folder)
    assert [r['model'] for r in approved] == [r['product_title'] for r in targets]
    assert [r['variant_id'] for r in approved] == [r['variant_id'] for r in targets]
    target=targets[1]
    # A source offer from the separate canonical product cannot cross into this
    # descriptive product's group, even though their search names are equal.
    offer=dict(status='VERIFIED',shopify_variant_id='gid://shopify/ProductVariant/999',model='iPhone 12',storage=target['storage'],color=target['color'],condition=target['condition'],price_cad='100',source_url='fixture')
    assert choose_offer(target,[offer]) is None
    print('PASS: approvals retain original Shopify identities; aliases do not merge separate products or supply cross-product grade anchors.')
print('ALL TESTS OFFLINE: no credentials, scraper requests, pricing jobs or Shopify access were used.')
