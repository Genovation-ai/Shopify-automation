"""Offline fixtures only; provider and cache functions are replaced before import."""
import contextlib,io,sys,types,unittest
from pathlib import Path
from unittest.mock import patch
runtime=types.ModuleType('runtime_paths');runtime.get_data_dir=lambda:Path('/tmp');sys.modules['runtime_paths']=runtime
f=types.ModuleType('fetcher')
def forbidden(*a,**kw):raise AssertionError('Unexpected network/cache access')
for n in ('fetch_html','invalidate_mapping','load_url_cache','record_verified_mapping'):setattr(f,n,forbidden)
sys.modules['fetcher']=f
import amazon_auto as a
from agent_support import model_matches,search_model_name
from test_amazon_discovery_regression import html as product_html, target as parser_target

def target(model='iPhone 12',colour='Black'):
 return dict(product_title=model,storage='64GB',color=colour,condition='Excellent',variant_id='gid://shopify/ProductVariant/1')
def card(title='Apple iPhone 12 64GB Black Unlocked Renewed',asin='B08PP5MSVB'):
 return f'<div data-component-type="s-search-result" data-asin="{asin}"><h2>{title}</h2></div>'
class DiscoveryTests(unittest.TestCase):
 def search(self,pages,t=None):
  with patch.object(a,'fetch_html',side_effect=pages) as fetch,contextlib.redirect_stdout(io.StringIO()) as log:
   result=a.search_candidates(t or target())
  return result,fetch.call_count,log.getvalue()
 def test_second_query_only_when_first_empty(self):
  result,n,log=self.search(['<html></html>',card()]);self.assertEqual(n,2);self.assertEqual(result,['https://www.amazon.ca/dp/B08PP5MSVB']);self.assertIn('query=2',log)
 def test_first_success_never_runs_fallback(self):
  result,n,_=self.search([card()]);self.assertEqual(n,1);self.assertEqual(len(result),1)
 def test_two_empty_pages_are_bounded(self):
  result,n,_=self.search(['','']);self.assertEqual((result,n),([],2))
 def test_three_candidate_cap_preserved(self):
  page=''.join(card(asin=f'B00000000{i}') for i in range(8));result,n,_=self.search([page]);self.assertEqual((len(result),n),(3,1))
 def test_wrong_model_storage_colour_accessory_rejected(self):
  page=''.join(card(t,asin=f'B00000000{i}') for i,t in enumerate(['iPhone 12 Pro 64GB Black','iPhone 12 128GB Black','iPhone 12 64GB Blue','Case for iPhone 12 64GB Black']))
  result,n,log=self.search([page,page]);self.assertEqual(result,[]);self.assertIn('model:1',log);self.assertIn('storage:1',log);self.assertIn('colour:1',log);self.assertIn('accessory:1',log)
 def test_duplicate_and_invalid_asins_rejected(self):
  result,n,log=self.search([card()+card()+card(asin='../bad')]);self.assertEqual(len(result),1);self.assertIn('invalid_or_duplicate_asin:2',log)
 def test_fetch_failure_not_relabelled_no_match(self):
  with patch.object(a,'fetch_html',side_effect=ValueError('fetch failure')) as fetch:
   with self.assertRaisesRegex(ValueError,'fetch failure'):a.search_candidates(target())
   self.assertEqual(fetch.call_count,1)
 def test_iphone14_search_budget_preserved(self):
  qs=a.queries_for(target('iPhone 14'));self.assertEqual(len(qs),2);self.assertIn('nano SIM eSIM',qs[0]);self.assertIn('physical SIM',qs[1])
 def test_iphone14_preserves_second_search_with_shared_cap(self):
  t=target('iPhone 14');page=card('iPhone 14 64GB Black Unlocked nano SIM eSIM');second=card('iPhone 14 64GB Black Unlocked nano SIM eSIM',asin='B000000001')
  result,n,_=self.search([page,second],t);self.assertEqual(n,2);self.assertEqual(len(result),2)
 def test_fallback_removes_grade_only_from_search(self):
  qs=a.queries_for(target());self.assertIn('Excellent',qs[0]);self.assertNotIn('Excellent',qs[1]);self.assertEqual(a.GRADE_LABELS['Excellent'],'Refurbished - Excellent')
 def test_air_duo_recognized_without_base_suffix_confusion(self):
  for name in ['iPhone Air','iPhone Duo']:
   self.assertTrue(model_matches(name+' 256GB Black',name));self.assertFalse(model_matches(name+' Pro 256GB Black',name));self.assertFalse(model_matches('iPhone 12 64GB Black',name))
 def test_existing_model_and_generation_boundaries(self):
  self.assertFalse(model_matches('iPhone 12 Pro Max 64GB Black','iPhone 12'));self.assertFalse(model_matches('iPhone SE 2022 64GB Black','iPhone SE 2nd Generation'));self.assertTrue(model_matches('iPhone SE 2020 64GB Black','iPhone SE 2nd Generation'));self.assertFalse(model_matches('iPhone Air and iPhone Duo','iPhone Air'))
 def test_search_alias_does_not_rewrite_target(self):
  t=target('iPhone 13 - Christmas Deal!');before=dict(t);self.assertIn('iPhone 13 ',a.queries_for(t)[0]);self.assertEqual(t,before)
 def test_candidate_has_no_offer_acceptance(self):
  result,_,_=self.search([card()]);self.assertEqual(len(result),1)
  with self.assertRaisesRegex(ValueError,'title missing'):a.parse_and_verify_product(card(),result[0],target())
 def test_process_fallback_still_requires_exact_grade(self):
  t=target();pages=['',card(),product_html(grade='Good')]
  with patch.object(a,'load_url_cache',return_value={}),patch.object(a,'fetch_html',side_effect=pages),patch.object(a,'record_verified_mapping') as record,contextlib.redirect_stdout(io.StringIO()):
   result=a.process_targets([t])[0]
  self.assertEqual(result['status'],'HOLD');record.assert_not_called();self.assertEqual(result['price_cad'],'')
 def test_process_success_uses_product_price_and_provenance(self):
  t=target();pages=['',card(),product_html(price='400.00')]
  with patch.object(a,'load_url_cache',return_value={}),patch.object(a,'fetch_html',side_effect=pages),patch.object(a,'record_verified_mapping') as record,contextlib.redirect_stdout(io.StringIO()):
   result=a.process_targets([t])[0]
  self.assertEqual(result['status'],'VERIFIED');self.assertEqual(result['price_cad'],'400.00');self.assertEqual(result['source_url'],'https://www.amazon.ca/dp/B08PP5MSVB');record.assert_called_once()
 def test_cached_verified_product_still_avoids_search(self):
  t=target();url='https://www.amazon.ca/dp/B08PP5MSVB'
  with patch.object(a,'load_url_cache',return_value={t['variant_id']:{'store':'Amazon.ca','url':url}}),patch.object(a,'fetch_html',return_value=product_html()) as fetch,patch.object(a,'search_candidates') as search,patch.object(a,'record_verified_mapping'),contextlib.redirect_stdout(io.StringIO()):
   result=a.process_targets([t])[0]
  self.assertEqual(result['status'],'VERIFIED');self.assertEqual(fetch.call_count,1);search.assert_not_called()
if __name__=='__main__':unittest.main(verbosity=2)
