"""Offline HTML fixtures: condition-specific price/seller/stock and SIM regressions."""
import sys,types,unittest
from pathlib import Path
from decimal import Decimal
r=types.ModuleType('runtime_paths');r.get_data_dir=lambda:Path('/tmp');sys.modules['runtime_paths']=r
f=types.ModuleType('fetcher')
def forbidden(*a,**kw):raise AssertionError('Network/cache access attempted')
for n in ('fetch_html','invalidate_mapping','load_url_cache','record_verified_mapping'):setattr(f,n,forbidden)
sys.modules['fetcher']=f
import amazon_auto as amazon
URL='https://www.amazon.ca/dp/B08PP5MSVB'
def html(grade='Excellent',price='400.00',seller='Seller A',stock='In Stock',currency='CAD',extra='',model='12',sim=''):
 return f'''<span id="productTitle">Apple iPhone {model}, 64GB, Black - Unlocked (Renewed)</span>
 <input name="currencyCode" value="{currency}"><div id="feature-bullets"><li>{sim}</li></div>
 <div id="desktop_buybox"><div id="newAccordionRow_1"><p>Refurbished - {grade}</p><p>${price}</p><p>{stock}</p><p>Sold by</p><p>{seller}</p></div>{extra}</div>'''
def target(grade='Excellent',model='12'):
 return dict(product_title='iPhone '+model,storage='64GB',color='Black',condition=grade,variant_id='v')
class ParserTests(unittest.TestCase):
 def test_exact_grade_prices_are_separate(self):
  extra='<div id="newAccordionRow_2"><p>Refurbished - Good</p><p>$350.00</p><p>In Stock</p><p>Sold by</p><p>Seller B</p></div>'
  page=html(extra=extra)
  self.assertEqual(amazon.parse_and_verify_product(page,URL,target())[1:],(Decimal('400.00'),'Seller A'))
  self.assertEqual(amazon.parse_and_verify_product(page,URL,target('Good'))[1:],(Decimal('350.00'),'Seller B'))
 def test_fair_requires_refurbished_acceptable(self):
  self.assertEqual(amazon.parse_and_verify_product(html('Acceptable'),URL,target('Fair'))[1],Decimal('400.00'))
  for label in ('Fair','Good','Excellent','Used - Acceptable'):
   with self.assertRaises(ValueError):amazon.parse_and_verify_product(html(label),URL,target('Fair'))
 def test_used_condition_is_not_renewed_good(self):
  with self.assertRaises(ValueError):amazon.parse_and_verify_product(html('Used - Good'),URL,target('Good'))
 def test_missing_seller_does_not_borrow_other_panel(self):
  page=html(extra='<div id="newAccordionRow_2"><p>Refurbished - Good</p><p>$350.00</p><p>In Stock</p></div>')
  with self.assertRaises(ValueError):amazon.parse_and_verify_product(page,URL,target('Good'))
 def test_out_of_stock_and_ambiguous_prices_reject(self):
  with self.assertRaises(ValueError):amazon.parse_and_verify_product(html(stock='Out of Stock'),URL,target())
  with self.assertRaises(ValueError):amazon.parse_and_verify_product(html(price='400.00 $350.00'),URL,target())
 def test_duplicate_grade_panels_reject(self):
  with self.assertRaises(ValueError):amazon.parse_and_verify_product(html(extra='<div id="newAccordionRow_2"><p>Refurbished - Excellent</p></div>'),URL,target())
 def test_currency_must_be_explicit_CAD(self):
  for currency in ('USD',''):
   with self.assertRaises(ValueError):amazon.parse_and_verify_product(html(currency=currency),URL,target())
 def test_hidden_currency_is_bound_to_matching_asin(self):
  page=html().replace('<input name="currencyCode" value="CAD">','<input name="items[0.base][customerVisiblePrice][currencyCode]" value="CAD"><input name="items[0.base][asin]" value="B08PP5MSVB">')
  self.assertEqual(amazon.parse_and_verify_product(page,URL,target())[1],Decimal('400.00'))
  with self.assertRaises(ValueError):amazon.parse_and_verify_product(page.replace('B08PP5MSVB','B08PNM1LNZ'),URL,target())
 def test_non_canadian_or_non_product_url_rejects(self):
  for url in ('https://www.amazon.com/dp/B08PP5MSVB','https://amazon.ca/s?k=iphone'):
   with self.assertRaises(ValueError):amazon.parse_and_verify_product(html(),url,target())
 def test_configuration_and_unlock_reject(self):
  for page in (html().replace('64GB','128GB'),html().replace('Black','Blue'),html().replace('Unlocked','Locked'),html(model='13')):
   with self.assertRaises(ValueError):amazon.parse_and_verify_product(page,URL,target())
 def test_iphone14_sim_rule_preserved_for_all_grades(self):
  for grade,label in [('Excellent','Excellent'),('Good','Good'),('Fair','Acceptable')]:
   for sim in ('','eSIM only'):
    with self.assertRaises(ValueError):amazon.parse_and_verify_product(html(label,model='14',sim=sim),URL,target(grade,'14'))
   self.assertEqual(amazon.parse_and_verify_product(html(label,model='14',sim='nano SIM and eSIM'),URL,target(grade,'14'))[1],Decimal('400.00'))
 def test_fair_search_uses_acceptable(self):
  self.assertIn('Acceptable',amazon.queries_for(target('Fair'))[0])
  self.assertNotIn('Fair',amazon.queries_for(target('Fair'))[0])
if __name__=='__main__':unittest.main(verbosity=2)
