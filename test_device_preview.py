"""Offline device catalogue and offer regression tests. No credentials or real HTTP."""
import ast
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from device_catalogue import gtin, load_targets, reconcile, sync_devices
from device_offers import (check_identity, product_url, search_urls, verify_amazon,
                           verify_bestbuy, propose)
from device_preview import preview_rows, run_preview, discovery_query

TARGET=dict(handle='fixture-camera',title='Google Nest Cam Outdoor Battery – 2 Pack',upc='193575008264',
 category='Security Cameras',condition='New',condition_conflict=False,condition_source='fixture')
AMAZON='https://www.amazon.ca/dp/B000000001'
BESTBUY='https://www.bestbuy.ca/en-ca/product/fixture-camera/17079223'


def amazon(condition='Buy new:',price='100.00',upc=TARGET['upc'],stock='In Stock',currency='CAD',seller='Fixture Seller'):
    return f'''<html><head><title>Amazon.ca camera</title><link rel="canonical" href="{AMAZON}">
<meta itemprop="priceCurrency" content="{currency}"></head><body>
<span id="productTitle">Google Nest Cam Outdoor Battery 2 Pack</span>
<table id="productDetails_detailBullets_sections1"><tr><th>UPC</th><td>{upc}</td></tr></table>
<div id="desktop_buybox"><div id="newAccordionRow_1">{condition}\n{stock}\nSold by\n{seller}\n
<span class="a-price"><span class="a-offscreen">${price}</span></span>
<input name="submit.add-to-cart" type="submit"></div></div></body></html>'''


def bb(condition='New',price='110.00',upc=TARGET['upc'],stock='InStock'):
    title='Google Nest Cam Outdoor Battery 2 Pack'
    data={'@type':'Product','sku':'17079223','name':title,'gtin12':upc,'offers':{
        '@type':'Offer','url':BESTBUY,'price':price,'priceCurrency':'CAD','availability':'https://schema.org/'+stock}}
    return f'''<html><head><title>Best Buy Canada</title></head><body>
<section data-automation="layout-product-summary"><h1>{title}</h1><div data-automation="SKU_ID">17079223</div>
<div data-testid="SoldByBestBuyOrMarketplaceSellerTestId">Sold and shipped by Fixture Seller</div></section>
<section data-automation="layout-product-offer-details"><div class="pricingContainer_fixture">${price}</div>
<div data-testid="shipping-container">Available online</div><button data-automation="add-to-cart-button">Add to cart</button></section>
<div><button data-automation="specifications-expandable-button">Specifications</button><div>Product Condition</div><div>{condition}</div><div>UPC</div><div>{upc}</div></div>
<script id="product-json-ld" type="application/ld+json">{json.dumps(data)}</script></body></html>'''


def variant(item=TARGET,price='120.00',quantity=2,status='ACTIVE',condition='new'):
    return dict(id='gid://shopify/ProductVariant/1',barcodes={'nodes':[{'value':item['upc']}]},price=price,inventoryQuantity=quantity,
        selectedOptions=[{'name':'Title','value':'Default Title'}],product=dict(id='gid://shopify/Product/1',
        handle=item['handle'],title=item['title'],status=status,productType=item['category'],googleCondition={'value':condition}))


class DeviceTests(unittest.TestCase):
    def setUp(self):
        # Prevent bestbuy_auto's runtime-path import from touching the real .env/data folder.
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        runtime=types.ModuleType('runtime_paths');runtime.get_data_dir=lambda:Path(self.tmp.name)
        fake_fetcher=types.ModuleType('fetcher')
        for name in ('fetch_html','load_url_cache','record_verified_mapping'):setattr(fake_fetcher,name,lambda *a,**k: (_ for _ in ()).throw(AssertionError('Real fetch/cache must not be called')))
        modules=patch.dict(sys.modules,{'runtime_paths':runtime,'fetcher':fake_fetcher})
        modules.start();self.addCleanup(modules.stop)

    def test_manifest_has_exactly_40_unique_existing_products(self):
        items=load_targets();self.assertEqual(len(items),40)
        self.assertEqual(len({gtin(x['upc']) for x in items}),40)
        self.assertEqual(sum(x['condition_conflict'] for x in items),1)
        self.assertEqual(gtin('081023078740'),gtin('0081023078740'))
        with self.assertRaises(ValueError):gtin('81023078740')

    def test_fresh_catalogue_checks_status_price_stock_condition_and_identity(self):
        self.assertEqual(reconcile([TARGET],[variant()])[0]['status'],'READY_FOR_PREVIEW')
        bads=[variant(price='0'),variant(quantity=0),variant(status='DRAFT'),variant(condition='used'),variant(condition='')]
        changed=variant();changed['product']['title']='Another camera';bads.append(changed)
        for v in bads:self.assertEqual(reconcile([TARGET],[v])[0]['status'],'HOLD')
        self.assertEqual(reconcile([dict(TARGET,condition_conflict=True)],[variant()])[0]['status'],'HOLD')
        self.assertEqual(reconcile([TARGET],[variant(),variant()])[0]['status'],'HOLD')
        self.assertEqual(reconcile([TARGET],[])[0]['status'],'HOLD')

    def test_sync_is_allowlisted_read_only_and_currency_checked(self):
        item=load_targets()[0]
        def api(variables):
            self.assertIn('barcode:',variables['search'])
            return {'shop':{'currencyCode':'CAD'},'productVariants':{'nodes':[variant(item,condition='refurbished')],
                      'pageInfo':{'hasNextPage':False,'endCursor':None}}}
        result=sync_devices(self.tmp.name,api=api)
        self.assertEqual(len(result['rows']),40)
        path=Path(self.tmp.name)/'device_catalogue.json';before=path.read_bytes()
        def invalid(_):return {'shop':{'currencyCode':'USD'}}
        with self.assertRaises(ValueError):sync_devices(self.tmp.name,api=invalid)
        self.assertEqual(path.read_bytes(),before)

    def test_amazon_primary_offer_verifies_and_rejects_bad_evidence(self):
        self.assertEqual(verify_amazon(amazon(),AMAZON,TARGET)['price_cad'],'100.00')
        for html in [amazon(upc='193575008158'),amazon(upc=''),amazon(stock='Out of Stock'),
                     amazon(condition='Used - Like New'),amazon(currency='USD'),
                     amazon().replace('Sold by','Seller unavailable'),
                     amazon().replace('name="submit.add-to-cart"','name="other"')]:
            with self.assertRaises(ValueError):verify_amazon(html,AMAZON,TARGET)
        # A matching UPC on a recommendation does not replace a primary UPC.
        h=amazon(upc='193575008158').replace('</body>','<aside>UPC:193575008264</aside></body>')
        with self.assertRaises(ValueError):verify_amazon(h,AMAZON,TARGET)

    def test_expanded_amazon_details_and_asin_bound_currency(self):
        h=amazon().replace('id="productDetails_detailBullets_sections1"','id="productDetails_expanderSectionTables"')
        h=h.replace('<meta itemprop="priceCurrency" content="CAD">','')
        fields=('<input name="items[0.base][asin]" value="B000000001">'
                '<input name="items[0.base][customerVisiblePrice][currencyCode]" value="CAD">'
                '<input name="items[0.base][customerVisiblePrice][amount]" value="100.00">')
        h=h.replace('Buy new:',fields+'Buy new:')
        self.assertEqual(verify_amazon(h,AMAZON,TARGET)['price_cad'],'100.00')
        for bad in [h.replace('value="B000000001"','value="B000000002"'),
                    h.replace('value="100.00"','value="99.00"'),
                    h.replace('value="CAD"','value="USD"'),h.replace('Buy new:',''),
                    h.replace('items[0.base][asin]','unrelatedAsin')]:
            with self.assertRaises(ValueError):verify_amazon(bad,AMAZON,TARGET)

    def test_bestbuy_list_gtin_keeps_exact_identity(self):
        h=bb().replace('"gtin12": "'+TARGET['upc']+'"','"gtin12": ["'+TARGET['upc']+'"]')
        self.assertEqual(verify_bestbuy(h,BESTBUY,TARGET)['upc'],TARGET['upc'])
        for val in ('["193575007922"]','[]','[["'+TARGET['upc']+'"]]',
                    '["'+TARGET['upc']+'", "193575007922"]'):
            bad=h.replace('["'+TARGET['upc']+'"]',val)
            with self.assertRaises(ValueError):verify_bestbuy(bad,BESTBUY,TARGET)

    def test_open_box_never_matches_used_like_new_or_new(self):
        t=dict(TARGET,condition='Open Box')
        self.assertEqual(verify_amazon(amazon(condition='Open Box'),AMAZON,t)['condition'],'Open Box')
        for condition in ('Used - Like New','Buy new:','Refurbished - Excellent'):
            with self.assertRaises(ValueError):verify_amazon(amazon(condition=condition),AMAZON,t)
        t=dict(TARGET,condition='Refurbished')
        self.assertEqual(verify_amazon(amazon(condition='Refurbished - Excellent'),AMAZON,t)['condition'],'Refurbished')

    def test_bestbuy_primary_offer_requires_upc_condition_currency_stock_seller_and_price_agreement(self):
        self.assertEqual(verify_bestbuy(bb(),BESTBUY,TARGET)['price_cad'],'110.00')
        for html in [bb(upc='193575008158'),bb(condition='Open Box'),bb(stock='OutOfStock'),
                     bb().replace('"CAD"','"USD"'),bb().replace('$110.00','$120.00'),
                     bb().replace('Sold and shipped by Fixture Seller','Seller unavailable'),
                     bb().replace('data-automation="add-to-cart-button"','disabled data-automation="add-to-cart-button"')]:
            with self.assertRaises(ValueError):verify_bestbuy(html,BESTBUY,TARGET)

    def test_identity_rejects_wrong_pack_capacity_generation_and_watch_size(self):
        with self.assertRaises(ValueError):check_identity('Google Nest Cam Outdoor Battery 3 Pack',TARGET)
        cases=[('WD My Passport 4TB','WD My Passport 8TB'),
               ('WD My Passport 4TB','WD My Passport 4TB or 8TB'),
               ('Google Pixel Watch 3 41mm Obsidian','Google Pixel Watch 3 45mm Obsidian'),
               ('Google Nest Learning Thermostat 4th Gen Silver','Google Nest Learning Thermostat 3rd Gen Silver')]
        for expected,actual in cases:
            with self.assertRaises(ValueError):check_identity(actual,dict(TARGET,title=expected))

    def test_canadian_product_url_validation_and_search_budget(self):
        for url in ('https://amazon.ca.evil.test/dp/B000000001','https://www.amazon.com/dp/B000000001','https://key@www.amazon.ca/dp/B000000001'):
            with self.assertRaises(ValueError):product_url(url,'Amazon.ca')
        h='<html><head><title>Amazon.ca search</title></head><body>'+''.join(f'<div data-component-type="s-search-result" data-asin="B00000000{i}"></div>' for i in range(3))+'</body></html>'
        self.assertEqual(len(search_urls(h,'Amazon.ca')),1)
        with self.assertRaises(ValueError):search_urls('<html><title>Robot Check</title></html>','Amazon.ca')
        with self.assertRaises(ValueError):search_urls('<html><title>Amazon.ca search</title></html>','Amazon.ca')

    def test_lowest_same_condition_offer_minus_three_and_missing_store_hold(self):
        offers=[verify_amazon(amazon(),AMAZON,TARGET),verify_bestbuy(bb(),BESTBUY,TARGET)]
        self.assertEqual(propose(offers)['proposed_price_cad'],'97.00')
        self.assertEqual(propose(offers)['source'],'Amazon.ca')
        offers[1]['price_cad']='90.00'
        self.assertEqual(propose(offers)['proposed_price_cad'],'87.00')
        with self.assertRaises(ValueError):propose(offers[:1])
        offers[1]['condition']='Open Box'
        with self.assertRaises(ValueError):propose(offers)

    def test_preview_checks_both_stores_with_four_fetch_calls_and_saves_separately(self):
        calls=[]
        row=reconcile([TARGET],[variant()])[0]
        def fetch(url):
            calls.append(url)
            if '/s?' in url:return '<html><title>Amazon.ca search</title><body><div data-component-type="s-search-result" data-asin="B000000001"></div></body></html>'
            if '/search?' in url:return f'<html><title>Best Buy Canada</title><body><a href="{BESTBUY}">Camera</a></body></html>'
            return amazon() if 'amazon.ca' in url else bb()
        result=run_preview(self.tmp.name,[TARGET['handle']],fetch=fetch,sync=lambda _:{'checked_at':'fixture','rows':[row]})
        self.assertEqual(len(calls),4)
        self.assertEqual(result['results'][0]['status'],'PREVIEW')
        self.assertEqual(len(list((Path(self.tmp.name)/'device_previews').glob('*.json'))),1)
        self.assertFalse((Path(self.tmp.name)/'batch_price_proposals.csv').exists())
        self.assertFalse((Path(self.tmp.name)/'review_previews').exists())

    def test_held_devices_send_no_scraper_calls_and_budget_is_bounded(self):
        held=reconcile([TARGET],[variant(price='0')])[0]
        def no_fetch(_):raise AssertionError('Held device must not scrape')
        self.assertEqual(preview_rows([held],[TARGET['handle']],no_fetch)[0]['status'],'HOLD')
        for handles in ([],['x']*4,[TARGET['handle']]*2):
            with self.assertRaises(ValueError):preview_rows([held],handles,no_fetch)

    def test_name_discovery_keeps_configuration_and_condition_without_upc_only_search(self):
        from urllib.parse import parse_qs, urlsplit
        new_query=discovery_query(TARGET,'Amazon.ca')
        self.assertIn('Google Nest Cam Outdoor Battery',new_query)
        self.assertIn('2 Pack',new_query)
        self.assertNotIn(TARGET['upc'],new_query)
        self.assertNotIn('New',new_query)
        for store,word in [('Amazon.ca','renewed'),('BestBuy.ca','refurbished')]:
            query=discovery_query(dict(TARGET,title=TARGET['title']+' (Renewed)',condition='Refurbished'),store)
            self.assertEqual(query.lower().count(word),1)
        self.assertIn('open box',discovery_query(dict(TARGET,condition='Open Box'),'Amazon.ca'))
        row=reconcile([TARGET],[variant()])[0];urls=[]
        def fail(url):urls.append(url);raise ValueError('Fixture search failure')
        result=preview_rows([row],[row['handle']],fail)[0]
        self.assertEqual(len(urls),2)
        self.assertEqual(len(result['checks']),2)
        self.assertTrue(all(check['status']=='HOLD' for check in result['checks']))
        for url in urls:
            values=parse_qs(urlsplit(url).query)
            query=next(iter(values.values()))[0]
            self.assertIn('Google Nest Cam',query)
            self.assertNotIn(TARGET['upc'],query)

    def test_two_store_failures_hold_instead_of_guessing_a_price(self):
        row=reconcile([TARGET],[variant()])[0]
        def fail(_):raise ValueError('Fixture provider failure')
        result=preview_rows([row],[row['handle']],fail)[0]
        self.assertEqual(result['status'],'HOLD');self.assertNotIn('proposed_price_cad',result)
        self.assertIn('Amazon.ca',result['reason']);self.assertIn('BestBuy.ca',result['reason'])

    def test_background_launch_is_bounded_and_duplicate_launch_is_blocked(self):
        import device_preview
        from device_catalogue import atomic_json
        handle=load_targets()[0]['handle']
        with patch.object(device_preview.subprocess,'Popen') as launch:
            launch.return_value.pid=123456
            device_preview.launch_preview(self.tmp.name,[handle])
            args=launch.call_args.args[0]
            self.assertIn('--job',args)
            self.assertEqual(args[-1],handle)
            self.assertNotIn('--apply',args)
            with patch.object(device_preview,'_alive',return_value=True):
                with self.assertRaises(ValueError):device_preview.launch_preview(self.tmp.name,[handle])
            self.assertEqual(launch.call_count,1)
            with patch.object(device_preview,'_alive',return_value=False):
                self.assertEqual(device_preview.job_state(self.tmp.name)['state'],'INTERRUPTED')

    def test_stalled_pagination_does_not_replace_saved_catalogue(self):
        def api(_):return {'shop':{'currencyCode':'CAD'},'productVariants':{'nodes':[],
                           'pageInfo':{'hasNextPage':True,'endCursor':'same'}}}
        with self.assertRaises(ValueError):sync_devices(self.tmp.name,api=api)
        self.assertFalse((Path(self.tmp.name)/'device_catalogue.json').exists())

    def test_new_workflow_has_no_store_writer_or_automatic_scheduler_hook(self):
        root=Path(__file__).parent
        from device_catalogue import QUERY
        self.assertTrue(QUERY.startswith('query '));self.assertNotIn('mutation',QUERY)
        for name in ('device_catalogue.py','device_offers.py','device_preview.py','device_ui.py'):
            tree=ast.parse((root/name).read_text())
            imports=[n.module for n in ast.walk(tree) if isinstance(n,ast.ImportFrom)]
            self.assertFalse(set(imports)&{'shopify_update','batch_update','review_shopify','scheduled_run','automation_store'})
        dashboard=(root/'dashboard.py').read_text()
        self.assertEqual(dashboard.count('"Devices",'),2)
        self.assertIn('render_devices(st, DATA_DIR)',dashboard)


if __name__=='__main__':unittest.main(verbosity=2)
