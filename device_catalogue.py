"""Allowlisted device catalogue and read-only Shopify refresh. No price mutations."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re

EXPECTED_STORE = 'shop-techgenius.myshopify.com'
QUERY = '''query DeviceCatalogue($cursor: String, $search: String!) {
 shop { currencyCode }
 productVariants(first: 100, after: $cursor, query: $search) {
  nodes { id barcodes(first: 20) { nodes { value } } price inventoryQuantity selectedOptions { name value }
   product { id handle title status productType
    googleCondition: metafield(namespace: "mm-google-shopping", key: "condition") { value }
   }
  }
  pageInfo { hasNextPage endCursor }
 }
}'''


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def atomic_json(path, value):
    path=Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False)+'\n',encoding='utf-8')
    tmp.replace(path)


def load_targets():
    data=json.loads(Path(__file__).with_name('device_targets.json').read_text())
    items=data['items']
    if (data.get('undercut_cad')!='3.00' or len(items)!=40
            or len({i['handle'] for i in items})!=40 or len({i['upc'] for i in items})!=40):
        raise ValueError('Device target list is invalid.')
    return items


def gtin(value):
    value=str(value or '').strip().lstrip("'")
    if not re.fullmatch(r'\d{12,14}',value):
        raise ValueError('A 12 to 14 digit UPC/GTIN is required.')
    return value.zfill(14)


def title_condition(title):
    labels=set()
    if re.search(r'\bopen[ -]?box\b',title,re.I):labels.add('Open Box')
    if re.search(r'\b(?:renewed|refurbished)\b',title,re.I):labels.add('Refurbished')
    if re.search(r'\b(?:brand new|new condition)\b',title,re.I):labels.add('New')
    return labels


def reconcile(items, variants):
    rows=[]
    for item in items:
        matches=[]
        for v in variants:
            if v['product']['handle']!=item['handle']:continue
            values=[b.get('value') for b in (v.get('barcodes') or {}).get('nodes',[])]
            try:equal=gtin(item['upc']) in {gtin(value) for value in values}
            except ValueError:equal=False
            if equal:matches.append(v)
        row=dict(item,variant_id='',product_id='',price_cad='',quantity='',status='HOLD',reason='Unique Shopify handle and UPC match not found.')
        if len(matches)==1:
            v=matches[0];p=v['product'];reasons=[]
            row.update(variant_id=v['id'],product_id=p['id'],price_cad=v['price'],quantity=v.get('inventoryQuantity'))
            if p['status']!='ACTIVE':reasons.append('Product is not active.')
            if ' '.join(p['title'].split()).casefold()!=' '.join(item['title'].split()).casefold():reasons.append('Shopify title changed; review target identity.')
            try:
                price=Decimal(str(v['price']))
                if not price.is_finite() or price<=0:reasons.append('Current Shopify price is zero or invalid.')
            except (InvalidOperation,ValueError):reasons.append('Current Shopify price is invalid.')
            if type(v.get('inventoryQuantity')) is not int or v['inventoryQuantity']<=0:reasons.append('Stock is zero or unconfirmed.')
            if item['condition_conflict']:reasons.append('Condition conflict in supplied catalogue; review required.')
            if item['condition'] not in {'New','Open Box','Refurbished'}:reasons.append('Target condition is unconfirmed.')
            declared=title_condition(p['title'])
            if declared and declared!={item['condition']}:reasons.append('Current title condition conflicts with the target.')
            live=(p.get('googleCondition') or {}).get('value','').strip().lower()
            expected={'New':'new','Open Box':'used','Refurbished':'refurbished'}.get(item['condition'])
            if live and live!=expected:reasons.append('Current Shopify condition metadata conflicts with the target.')
            if not declared and live!=expected:reasons.append('Condition metadata must be confirmed on the current Shopify product.')
            row.update(status='READY_FOR_PREVIEW' if not reasons else 'HOLD',reason=' '.join(reasons))
        rows.append(row)
    return rows


def sync_devices(folder, api=None):
    from run_lock import exclusive_run
    items=load_targets()
    if api is None:
        import requests
        from shopify_auth import get_access_token
        if os.getenv('SHOPIFY_STORE_DOMAIN','').strip()!=EXPECTED_STORE:raise ValueError('Unexpected Shopify store.')
        def api(variables):
            try:
                response=requests.post(f'https://{EXPECTED_STORE}/admin/api/2026-10/graphql.json',
                    headers={'X-Shopify-Access-Token':get_access_token()},
                    json={'query':QUERY,'variables':variables},timeout=30,allow_redirects=False)
                if response.status_code!=200:raise ValueError('Device catalogue read failed.')
                payload=response.json()
                if payload.get('errors') or not isinstance(payload.get('data'),dict):raise ValueError('Device catalogue query failed; check Shopify read permissions/schema.')
                return payload['data']
            except requests.RequestException:raise ValueError('Device catalogue connection failed.') from None
    folder=Path(folder)
    with exclusive_run(folder/'.repricer.lock'):
        cursor=None;seen=set();variants=[]
        search=' OR '.join('barcode:'+item['upc'] for item in items)
        for _ in range(20):
            data=api({'cursor':cursor,'search':search})
            if data['shop']['currencyCode']!='CAD':raise ValueError('Shopify currency must be CAD.')
            connection=data['productVariants']
            variants.extend(connection['nodes'])
            page=connection['pageInfo']
            if not page['hasNextPage']:break
            cursor=page['endCursor']
            if not cursor or cursor in seen:raise ValueError('Device catalogue pagination did not advance.')
            seen.add(cursor)
        else:raise ValueError('Device catalogue exceeded the pagination limit.')
        ids=[v['id'] for v in variants]
        if len(ids)!=len(set(ids)):raise ValueError('Duplicate Shopify variants in catalogue response.')
        snapshot=dict(checked_at=utcnow(),rows=reconcile(items,variants))
        atomic_json(folder/'device_catalogue.json',snapshot)
        return snapshot
