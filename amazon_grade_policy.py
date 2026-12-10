"""Pure Amazon grade calculations shared by preview and guarded Apply. No I/O."""
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import re

from agent_support import fresh

POLICY = 'AMAZON_THREE_GRADES_V1'
LABELS = {'Excellent': 'Refurbished - Excellent', 'Good': 'Refurbished - Good', 'Fair': 'Refurbished - Acceptable'}
GRADES = ('Excellent', 'Very Good', 'Good', 'Fair')

def money(value, zero=False):
    value = Decimal(str(value))
    if not value.is_finite() or value < 0 or (value == 0 and not zero) or value != value.quantize(Decimal('.01')):
        raise ValueError('Invalid CAD price.')
    return value

def q(value):
    return value.quantize(Decimal('.01'), rounding=ROUND_HALF_UP)

def valid_offer(target, offer, started_at):
    if not offer or offer.get('status') != 'VERIFIED':
        return False
    expected = (target['variant_id'], target['product_title'], target['storage'], target['color'], target['condition'])
    actual = tuple(offer.get(k) for k in ('shopify_variant_id','model','storage','color','condition'))
    if (actual != expected or offer.get('store') != 'Amazon.ca'
            or offer.get('amazon_condition') != LABELS[target['condition']]
            or not re.fullmatch(r'https://www\.amazon\.ca/dp/[A-Z0-9]{10}', offer.get('source_url',''))
            or not offer.get('seller','').strip() or not offer.get('product_title','').strip()):
        raise ValueError('Amazon offer identity, grade or provenance is invalid.')
    fresh(offer['checked_at'], datetime.fromisoformat(started_at))
    money(offer['price_cad'])
    return True

def build_group(targets, offers, variants, undercut, factor, started_at, prepared_at):
    """Excellent is mandatory. Missing lower offers use the fresh Excellent anchor plus caps."""
    by_grade = {t['condition']:t for t in targets}
    if len(by_grade)!=len(targets) or not set(by_grade).issubset(GRADES):
        raise ValueError('Duplicate or unsupported grades in catalogue group.')
    groups = {(t['product_title'],t['storage'],t['color']) for t in targets}
    if len(groups)!=1:raise ValueError('Mixed catalogue group identities.')
    if not (Decimal('0') <= undercut <= Decimal('50') and Decimal('0') < factor < Decimal('1')):
        raise ValueError('Invalid pricing rules.')
    verified={}
    for grade in ('Excellent','Good','Fair'):
        t=by_grade.get(grade)
        if t and valid_offer(t,offers.get(t['variant_id']),started_at):
            verified[grade]=offers[t['variant_id']]
    if 'Excellent' not in verified:
        detail=offers.get(by_grade.get('Excellent',{}).get('variant_id'),{}).get('reason','No exact Excellent variant or verified offer.')
        reports=[dict(model=t['product_title'],storage=t['storage'],color=t['color'],condition=t['condition'],
                      variant_id=t['variant_id'],status='HOLD',reason='Price unchanged: current-run Amazon Excellent not verified. '+detail,
                      candidate_count=0,verified_count=0,proposed_price_cad='',pricing_basis='',source_color='',source_variant_id='') for t in targets]
        return [], reports
    exc_offer=verified['Excellent']; exc=money(exc_offer['price_cad'])-undercut
    if exc<=0:raise ValueError('Excellent offer is below the configured undercut.')
    good_cap=q(q(exc*factor)*factor)
    good_direct=money(verified['Good']['price_cad'])-undercut if 'Good' in verified else None
    if good_direct is not None and good_direct<=0:raise ValueError('Good offer is below the configured undercut.')
    good=min(good_direct,good_cap) if good_direct is not None else good_cap
    good_capped=good_direct is None or good_direct>good_cap
    vg=q(exc*factor) if good_capped else min(q((exc+good)/2),q(exc*factor))
    fair_base=q(q(q(exc*factor)*factor)*factor)
    fair_direct=money(verified['Fair']['price_cad'])-undercut if 'Fair' in verified else None
    if fair_direct is not None and fair_direct<=0:raise ValueError('Acceptable offer is below the configured undercut.')
    fair=min(fair_direct if fair_direct is not None else fair_base,q(good*factor))
    values={'Excellent':exc,'Very Good':vg,'Good':good,'Fair':fair}
    proposals=[];reports=[];product_ids=set()
    for grade in GRADES:
        if grade not in by_grade:continue
        t=by_grade[grade];vid=t['variant_id'];v=variants[vid]
        options={o['name'].casefold():o['value'] for o in v['selectedOptions']}
        if (v['id']!=vid or v['product']['title']!=t['product_title'] or v['product']['status']!='ACTIVE'
                or options.get('size',options.get('storage'))!=t['storage']
                or options.get('color',options.get('colour'))!=t['color'] or options.get('condition')!=grade):
            raise ValueError('Live Shopify identity changed.')
        product_ids.add(v['product']['id'])
        current=money(v['price'],zero=True);price=money(values[grade]);change=price-current
        direct=verified.get(grade)
        if grade=='Excellent':
            basis='EXACT_COLOUR';reason='Amazon-verified Excellent offer minus undercut.';sources=[exc_offer]
        elif grade=='Very Good':
            basis='AMAZON_DERIVED_VERY_GOOD';reason='Calculated Very Good: midpoint of Excellent/Good, capped below Excellent.';sources=[exc_offer]+([verified['Good']] if 'Good' in verified else [])
        elif direct is None:
            basis='AMAZON_FALLBACK_EXCELLENT'
            failed=offers.get(vid,{})
            reason='Calculated fallback from current-run Excellent with grade protection. Amazon '+LABELS[grade]+' unverified: '+failed.get('reason',failed.get('status','not found'))
            sources=[exc_offer]+([verified['Good']] if grade=='Fair' and 'Good' in verified else [])
        elif price!=money(direct['price_cad'])-undercut:
            basis='AMAZON_GRADE_CAPPED';reason='Amazon-verified '+LABELS[grade]+' offer minus undercut, capped to preserve grade gaps.'
            sources=[exc_offer,direct]+([verified['Good']] if grade=='Fair' and 'Good' in verified else [])
        else:
            basis='EXACT_COLOUR';reason='Amazon-verified '+LABELS[grade]+' offer minus undercut.';sources=[direct]
        source_ids=list(dict.fromkeys(o['shopify_variant_id'] for o in sources))
        urls=list(dict.fromkeys(o['source_url'] for o in sources))
        checked=min([exc_offer['checked_at']]+[o['checked_at'] for o in sources],key=datetime.fromisoformat)
        derived=basis!='EXACT_COLOUR'
        proposal=dict(prepared_at=prepared_at,offer_checked_at=checked,model=t['product_title'],storage=t['storage'],color=t['color'],condition=grade,
                      product_id=v['product']['id'],variant_id=vid,current_shopify_price_cad=f'{current:.2f}',
                      competitor_price_cad=f'{price:.2f}' if derived else direct['price_cad'] if direct else exc_offer['price_cad'],
                      discount_cad='0.00' if derived else f'{undercut:.2f}',proposed_price_cad=f'{price:.2f}',change_cad=f'{change:.2f}',
                      action='INCREASE' if change>0 else 'DECREASE' if change<0 else 'NO CHANGE',
                      seller=reason if derived else (direct or exc_offer)['seller'],source_url=' | '.join(urls),
                      status='PROPOSAL ONLY - NOT APPLIED',pricing_basis=basis,source_color=t['color'],source_variant_id='|'.join(source_ids))
        proposals.append(proposal)
        reports.append(dict(model=t['product_title'],storage=t['storage'],color=t['color'],condition=grade,variant_id=vid,
                            status='ALREADY_CORRECT' if change==0 else 'PREVIEW',reason=reason,candidate_count=1 if offers.get(vid) else 0,
                            verified_count=1 if direct else 0,proposed_price_cad=f'{price:.2f}',pricing_basis=basis,source_color=t['color'],source_variant_id=proposal['source_variant_id']))
    if len(product_ids)!=1:raise ValueError('Grades span multiple Shopify products.')
    return proposals,reports
