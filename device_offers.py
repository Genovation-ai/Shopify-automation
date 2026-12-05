"""Conservative general-device verification; UPC, condition and primary offer must agree."""
from decimal import Decimal, InvalidOperation
import json
import re
from urllib.parse import urlsplit, urljoin
from bs4 import BeautifulSoup
from device_catalogue import gtin, title_condition


def clean(value):
    text=' '.join(str(value).lower().replace('western digital','wd').replace('wi-fi','wifi').split())
    text=re.sub(r'(\d+)(?:st|nd|rd|th)?\s*(?:generation|gen)\b',r'\1 gen',text)
    text=re.sub(r'(\d+)\s*(?:pk|pack)\b',r'\1 pack',text)
    return ' '.join(re.findall(r'[a-z0-9]+',text))


def check_identity(title, target):
    # Exact GTIN is also mandatory below. Title tokens independently detect conflicting
    # capacities, generations, pack sizes and accessories; missing tokens fail closed.
    remove={'google','with','for','the','or','and','brand','new','renewed','refurbished','open','box'}
    expected=set(clean(target['title']).split())-remove
    actual=set(clean(title).split())-remove
    if not expected.issubset(actual):raise ValueError('Product title does not confirm the requested model, colour and configuration.')
    pack=lambda t:set(re.findall(r'\b(\d+) pack\b',clean(t))) or {'1'}
    if pack(title)!=pack(target['title']):raise ValueError('Pack size does not match.')
    for pattern in (r'\b(\d+\s*(?:gb|tb|mm|ft))\b', r'\b(\d+ gen)\b'):
        expected_attributes={v.replace(' ','') for v in re.findall(pattern,clean(target['title']))}
        actual_attributes={v.replace(' ','') for v in re.findall(pattern,clean(title))}
        if expected_attributes!=actual_attributes:raise ValueError('Capacity, size or generation evidence conflicts.')
    colours={'snow','ash','hazel','linen','charcoal','porcelain','obsidian','gold','silver','black','white'}
    wanted=set(clean(target['title']).split()) & colours
    if wanted and (set(clean(title).split()) & colours)!=wanted:raise ValueError('Colour evidence conflicts.')
    if target['category']=='Smartphones' and not re.search(r'\bunlocked\b',title,re.I):raise ValueError('Phone unlocked status is not confirmed in the product title.')


def product_url(url, store):
    p=urlsplit(url)
    hosts={'Amazon.ca':{'amazon.ca','www.amazon.ca'},'BestBuy.ca':{'bestbuy.ca','www.bestbuy.ca'}}
    if (p.scheme!='https' or p.hostname not in hosts[store] or p.port not in {None,443}
            or p.username or p.password):raise ValueError('Use a canonical Canadian product URL.')
    if store=='Amazon.ca':
        m=re.fullmatch(r'/(?:[^/]+/)?dp/([A-Z0-9]{10})/?',p.path)
        if not m:raise ValueError('Amazon product ASIN is missing.')
        return 'https://www.amazon.ca/dp/'+m[1]
    from bestbuy_support import canonical_url
    return canonical_url(url)


def search_urls(html,store):
    soup=BeautifulSoup(html,'lxml')
    title=soup.title.get_text(' ',strip=True) if soup.title else ''
    if re.search(r'captcha|robot check|access denied|just a moment',title,re.I):raise ValueError('Search challenge page.')
    urls=[]
    if store=='Amazon.ca':
        if 'amazon' not in title.lower():raise ValueError('Unrecognised Amazon search page.')
        for card in soup.select('[data-component-type="s-search-result"][data-asin]'):
            asin=card.get('data-asin','')
            if re.fullmatch('[A-Z0-9]{10}',asin):urls.append('https://www.amazon.ca/dp/'+asin)
    else:
        if not re.search(r'best\s*buy',title,re.I):raise ValueError('Unrecognised Best Buy search page.')
        for a in soup.select('a[href]'):
            try:url=product_url(urljoin('https://www.bestbuy.ca',a['href']),'BestBuy.ca')
            except ValueError:continue
            urls.append(url)
    urls=list(dict.fromkeys(urls))
    if not urls:raise ValueError('Search did not provide a verifiable candidate; no price assumed.')
    return urls[:1]  # Fixed pilot budget: at most one product page per store.


def money(value):
    try:p=Decimal(str(value).replace(',','').replace('$','').strip())
    except InvalidOperation:raise ValueError('Invalid primary price.') from None
    if not p.is_finite() or p<=3 or p!=p.quantize(Decimal('.01')):raise ValueError('Invalid primary price.')
    return p


def _gtins_from_pairs(roots):
    values=[]
    for root in roots:
        for row in root.select('tr'):
            cells=row.select('th,td')
            if len(cells)==2 and clean(cells[0].get_text()) in {'upc','ean','gtin','gtin12','gtin13','gtin14'}:
                values.extend(re.findall(r'(?<!\d)\d{12,14}(?!\d)',cells[1].get_text()))
        for li in root.select('li'):
            text=li.get_text(' ',strip=True)
            m=re.search(r'\b(?:UPC|EAN|GTIN)\s*[:：]?\s*[\u200e\u200f]*\s*(\d{12,14})\b',text,re.I)
            if m:values.append(m[1])
    return values


def _confirm_gtins(values,target):
    flattened=[]
    for value in values:
        entries=value if isinstance(value,list) else [value]
        if not entries:raise ValueError('Primary product UPC is missing, ambiguous or does not match.')
        for entry in entries:
            try:flattened.append(gtin(entry))
            except (ValueError,TypeError):raise ValueError('Primary product UPC is missing, ambiguous or does not match.') from None
    if not flattened or set(flattened)!={gtin(target['upc'])}:raise ValueError('Primary product UPC is missing, ambiguous or does not match.')


def verify_amazon(html,url,target):
    url=product_url(url,'Amazon.ca');soup=BeautifulSoup(html,'lxml')
    title_el=soup.select_one('#productTitle');canonical=soup.select_one('link[rel="canonical"]')
    if not title_el or not canonical or product_url(canonical.get('href',''),'Amazon.ca')!=url:raise ValueError('Primary Amazon identity or canonical URL is missing.')
    title=title_el.get_text(' ',strip=True);check_identity(title,target)
    roots=soup.select('#productDetails_detailBullets_sections1, #productDetails_techSpec_section_1, #productDetails_techSpec_section_2, #detailBullets_feature_div, #productDetails_expanderSectionTables')
    _confirm_gtins(_gtins_from_pairs(roots),target)
    buybox=soup.select_one('#desktop_buybox') or soup.select_one('#buybox')
    if buybox is None:raise ValueError('Primary Amazon buybox is missing.')
    blocks=buybox.select('[id^="newAccordionRow_"]') or [buybox]
    matching=[]
    for block in blocks:
        text=block.get_text('\n',strip=True)
        conditions=title_condition(text)
        if re.search(r'\bBuy new\s*:|\bCondition\s*:\s*New\b',text,re.I):conditions.add('New')
        if conditions=={target['condition']}:matching.append(block)
    if len(matching)!=1:raise ValueError('A unique same-condition Amazon offer is required; Used Like New is not treated as Open Box.')
    block=matching[0];text=block.get_text('\n',strip=True)
    if re.search(r'currently unavailable|out of stock|temporarily unavailable',text,re.I):raise ValueError('Amazon offer is unavailable.')
    if not re.search(r'\bin stock\b|\bonly \d+ left\b',text,re.I):raise ValueError('Amazon stock is unconfirmed.')
    if not block.select('input[name="submit.add-to-cart"]:not([disabled]), #add-to-cart-button:not([disabled])'):raise ValueError('Primary Amazon offer has no enabled Add to Cart control.')
    currency={n.get('content','').upper() for n in soup.select('[itemprop="priceCurrency"]')}
    currency.update(n.get('value','').upper() for n in soup.select('input[name="currencyCode"]'))
    prices={money(n.get_text(strip=True)) for n in block.select('.a-price:not(.a-text-price) .a-offscreen')}
    if len(prices)!=1:raise ValueError('Amazon primary price is missing or ambiguous.')
    # New buybox format binds currency and amount to the same primary ASIN.
    fields={}
    for name in ('asin','customerVisiblePrice][currencyCode','customerVisiblePrice][amount'):
        fields[name]=[n.get('value','') for n in block.select('input') if n.get('name')=='items[0.base]['+name+']']
    if any(fields.values()):
        if any(len(v)!=1 for v in fields.values()) or fields['asin']!=[url.rsplit('/',1)[-1]]:
            raise ValueError('Amazon primary currency evidence is not bound to its ASIN.')
        if money(fields['customerVisiblePrice][amount'][0])!=next(iter(prices)):
            raise ValueError('Amazon visible and primary form prices disagree.')
        currency.add(fields['customerVisiblePrice][currencyCode'][0].upper())
    if currency!={'CAD'} or re.search(r'USD|US\$',text):raise ValueError('Amazon offer currency is not explicitly CAD.')
    seller=re.search(r'(?im)^\s*(?:Sold by|Shipper / Seller)\s*[:\n]\s*([^\n]+)',text)
    if not seller:raise ValueError('Amazon offer seller is unconfirmed.')
    return dict(store='Amazon.ca',url=url,title=title,price_cad=f'{prices.pop():.2f}',seller=seller[1].strip(),condition=target['condition'],upc=target['upc'])


def verify_bestbuy(html,url,target):
    from bestbuy_auto import build_snapshot_from_html
    from bestbuy_support import web_code, seller_from_header, price_from_offer
    url=product_url(url,'BestBuy.ca');snap=build_snapshot_from_html(html,url)
    title=snap['title'];check_identity(title,target)
    if not re.search(r'\b'+web_code(url)+r'\b',snap['sku_text']):raise ValueError('Primary Best Buy Web Code mismatch.')
    soup=BeautifulSoup(html,'lxml');nodes=soup.select('script#product-json-ld[type="application/ld+json"]')
    if len(nodes)!=1:raise ValueError('Primary Best Buy structured product is missing.')
    try:
        data=json.loads(nodes[0].string or nodes[0].get_text())
        if data.get('@type')!='Product' or str(data.get('sku'))!=web_code(url) or clean(data.get('name',''))!=clean(title):raise ValueError('Structured Best Buy identity mismatch.')
        values=[data[k] for k in ('gtin','gtin12','gtin13','gtin14') if k in data]
        lines=[x.strip() for x in snap['specs_text'].splitlines() if x.strip()]
        for i,label in enumerate(lines[:-1]):
            if clean(label) in {'upc','ean','gtin'}:values.extend(re.findall(r'(?<!\d)\d{12,14}(?!\d)',lines[i+1]))
        _confirm_gtins(values,target)
        conditions=title_condition(title)
        for i,label in enumerate(lines[:-1]):
            if clean(label)=='product condition':
                val=lines[i+1]
                conditions.update(title_condition(val))
                if clean(val)=='new':conditions.add('New')
        offer=data['offers']
        if not isinstance(offer,dict) or offer.get('@type')!='Offer':raise ValueError('Best Buy aggregate or ambiguous offer.')
        if product_url(offer.get('url',''),'BestBuy.ca')!=url:raise ValueError('Best Buy offer URL mismatch.')
        schema=str(offer.get('itemCondition',data.get('itemCondition',''))).rsplit('/',1)[-1]
        if schema=='NewCondition':conditions.add('New')
        if schema=='RefurbishedCondition':conditions.add('Refurbished')
        if conditions!={target['condition']}:raise ValueError('Best Buy condition is missing or conflicting.')
        if offer.get('priceCurrency')!='CAD':raise ValueError('Best Buy currency is not CAD.')
        if not str(offer.get('availability','')).endswith('/InStock') or not snap['cart_enabled']:raise ValueError('Best Buy primary offer is not confirmed purchasable.')
        price=money(offer['price']);seller=seller_from_header(snap['seller_text'])
        if snap.get('embedded_primary_offer'):
            verified=snap['embedded_primary_offer']
            if money(verified['price_cad'])!=price or clean(verified['seller'])!=clean(seller):raise ValueError('Best Buy offer sources disagree.')
        elif price_from_offer(snap['offer_text'])!=price:raise ValueError('Best Buy visible and structured prices disagree.')
    except (KeyError,TypeError,json.JSONDecodeError):raise ValueError('Best Buy primary evidence is incomplete.') from None
    return dict(store='BestBuy.ca',url=url,title=title,price_cad=f'{price:.2f}',seller=seller,condition=target['condition'],upc=target['upc'])


def propose(offers):
    if {o['store'] for o in offers}!={'Amazon.ca','BestBuy.ca'} or len(offers)!=2:raise ValueError('Both stores need verified offers before proposing the lowest comparison.')
    if len({(gtin(o['upc']),o['condition']) for o in offers})!=1:raise ValueError('Offer identities or conditions differ.')
    winner=min(offers,key=lambda o:money(o['price_cad']))
    price=money(winner['price_cad'])-Decimal('3.00')
    if price<=0:raise ValueError('Proposal is not positive.')
    return dict(proposed_price_cad=f'{price:.2f}',source=winner['store'],source_url=winner['url'])
