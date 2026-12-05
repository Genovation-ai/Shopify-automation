"""Manually launched, bounded device previews. No Shopify mutations or scheduler hooks."""
from datetime import datetime
import json
import os
import re
from pathlib import Path
import subprocess
import sys
from urllib.parse import quote_plus
from uuid import uuid4

from device_catalogue import atomic_json, sync_devices, utcnow, load_targets
from device_offers import search_urls, verify_amazon, verify_bestbuy, propose
from run_lock import exclusive_run



def discovery_query(row, store):
    """Retailers do not consistently index UPCs in search; verify UPC on the product."""
    name=re.sub(r'\(\s*(?:brand new|open[ -]?box|renewed|refurbished)\s*\)', '', row['title'], flags=re.I)
    name=re.sub(r'\b(?:brand new|open[ -]?box|renewed|refurbished)\b', '', name, flags=re.I)
    name=' '.join(name.replace('–',' ').replace('—',' ').split()).strip(' -')
    suffix={'New':'','Open Box':'open box','Refurbished':'renewed' if store=='Amazon.ca' else 'refurbished'}[row['condition']]
    return ' '.join(part for part in (name,suffix) if part)


def preview_rows(rows, handles, fetch):
    if not handles or len(handles)>3 or len(set(handles))!=len(handles):raise ValueError('Select one to three distinct devices.')
    selected=[r for r in rows if r['handle'] in handles]
    if len(selected)!=len(handles):raise ValueError('Device selection is not in the current catalogue.')
    results=[]
    for row in selected:
        result=dict(handle=row['handle'],title=row['title'],variant_id=row['variant_id'],condition=row['condition'],
                    current_price_cad=row['price_cad'],status='HOLD',reason=row['reason'],offers=[],checks=[])
        if row['status']!='READY_FOR_PREVIEW':results.append(result);continue
        issues=[]
        for store in ('Amazon.ca','BestBuy.ca'):
            query=quote_plus(discovery_query(row,store))
            url=('https://www.amazon.ca/s?k='+query if store=='Amazon.ca'
                 else 'https://www.bestbuy.ca/en-ca/search?search='+query)
            check=dict(store=store,search_url=url,status='SEARCHING')
            result['checks'].append(check)
            try:
                candidates=search_urls(fetch(url),store)
                product=candidates[0]
                check.update(product_url=product,status='VERIFYING')
                verify=verify_amazon if store=='Amazon.ca' else verify_bestbuy
                result['offers'].append(verify(fetch(product),product,row))
                check['status']='VERIFIED'
            except ValueError as error:
                check.update(status='HOLD',reason=str(error))
                issues.append(store+': '+str(error))
        if issues:result['reason']=' '.join(issues)
        else:
            result.update(propose(result['offers']),status='PREVIEW',reason='CAD $3 below the lower of the two verified same-condition offers. No store update requested.')
        results.append(result)
    return results


def run_preview(folder,handles,fetch=None,sync=None):
    folder=Path(folder)
    snapshot=(sync or sync_devices)(folder)
    if fetch is None:
        from fetcher import fetch_html
        fetch=fetch_html
    with exclusive_run(folder/'.repricer.lock'):
        results=preview_rows(snapshot['rows'],handles,fetch)
        report=dict(id=uuid4().hex,checked_at=utcnow(),mode='DEVICE_PREVIEW_ONLY',
                    catalogue_checked_at=snapshot['checked_at'],results=results)
        atomic_json(folder/'device_previews'/(report['id']+'.json'),report)
        return report


def _alive(pid):
    if type(pid) is not int or pid<=0:return False
    try:os.kill(pid,0);return True
    except OSError:return False


def job_state(folder):
    path=Path(folder)/'device_preview_job.json'
    if not path.exists():return {}
    state=json.loads(path.read_text())
    if state.get('state') in {'QUEUED','RUNNING'} and not _alive(state.get('pid')):
        state=dict(state,state='INTERRUPTED',reason='Preview process stopped. Inspect the saved report before launching again.')
    return state


def launch_preview(folder,handles):
    folder=Path(folder)
    if not handles or len(handles)>3 or len(set(handles))!=len(handles):raise ValueError('Select one to three distinct devices.')
    if not set(handles).issubset({i['handle'] for i in load_targets()}):raise ValueError('Unknown device selection.')
    with exclusive_run(folder/'.device-launch.lock'):
        if job_state(folder).get('state') in {'QUEUED','RUNNING'}:raise ValueError('A device preview is already running.')
        # Check for existing iPhone/catalogue work before queuing any requests.
        with exclusive_run(folder/'.repricer.lock'):pass
        path=folder/'device_preview_job.json';identifier=uuid4().hex
        state=dict(id=identifier,state='QUEUED',started_at=utcnow(),handles=handles)
        atomic_json(path,state)
        logdir=folder/'logs';logdir.mkdir(parents=True,exist_ok=True)
        try:
            with (logdir/('device_preview_'+identifier+'.log')).open('w') as log:
                process=subprocess.Popen([sys.executable,'-u',str(Path(__file__).resolve()),'--job',identifier,
                    '--folder',str(folder),'--handles',*handles],cwd=folder,stdout=log,stderr=subprocess.STDOUT,
                    start_new_session=True)
            state['pid']=process.pid;atomic_json(path,state)
        except OSError:
            atomic_json(path,dict(state,state='FAILED',reason='Could not start the device preview.'))
            raise ValueError('Could not start the device preview.') from None


def main():
    import argparse
    from runtime_paths import get_data_dir
    parser=argparse.ArgumentParser()
    parser.add_argument('--job',required=True)
    parser.add_argument('--folder',required=True)
    parser.add_argument('--handles',nargs='+',required=True)
    args=parser.parse_args();folder=Path(args.folder)
    if folder.resolve()!=get_data_dir().resolve():raise ValueError('Device data folder differs from configured DATA_DIR.')
    path=folder/'device_preview_job.json'
    with exclusive_run(folder/'.device-launch.lock'):
        state=json.loads(path.read_text())
        if state.get('id')!=args.job or state.get('handles')!=args.handles:raise ValueError('Queued device job does not match.')
        state.update(state='RUNNING',pid=os.getpid());atomic_json(path,state)
    try:
        report=run_preview(folder,args.handles)
        state.update(state='COMPLETED',report_id=report['id'],finished_at=utcnow())
    except Exception as error:
        # Raw transport/auth errors can include credentials. Keep only a fixed category.
        state.update(state='FAILED',reason='Device preview could not complete ('+type(error).__name__+'). Refresh the device catalogue and inspect provider diagnostics.',finished_at=utcnow())
    atomic_json(path,state)
    print(json.dumps({k:v for k,v in state.items() if k not in {'handles'}}))


if __name__=='__main__':main()
