"""Separate preview controls for the allowlisted non-iPhone devices."""
import json
from pathlib import Path
from device_catalogue import load_targets, sync_devices
from device_preview import job_state, launch_preview
from ui_run_display import check_session, refresh_fragment, local_time


def render_devices(st,folder):
    folder=Path(folder)
    st.subheader('Devices — catalogue and previews')
    st.caption('40 existing products · Amazon.ca and BestBuy.ca · CAD $3 below the lowest verified same-condition offer.')
    st.info('Device prices are preview only. New, Open Box and Refurbished are kept separate. These devices are not included in the iPhone daily schedule or live Review updates.')
    try:state=job_state(folder)
    except (ValueError,OSError):state={}
    active=state.get('state') in {'QUEUED','RUNNING'}
    if st.button('Refresh device catalogue from Shopify',key='device_sync',disabled=active):
        try:
            with st.spinner('Reading the 40 existing products from Shopify…'):
                sync_devices(folder)
            st.success('Device catalogue refreshed. No scraping or price changes ran.')
        except Exception as error:
            st.error('Device catalogue refresh failed ('+type(error).__name__+'). No saved catalogue was replaced; check Shopify read permissions and configuration.')
    path=folder/'device_catalogue.json'
    rows=[]
    if path.exists():
        try:
            snapshot=json.loads(path.read_text());rows=snapshot['rows']
            st.caption('Last catalogue refresh: '+local_time(snapshot['checked_at']))
        except (OSError,ValueError,KeyError):st.error('Saved device catalogue is invalid. Refresh it before previewing.')
    else:st.caption('Refresh the device catalogue to obtain current variant IDs, prices, conditions and stock.')
    if rows:
        st.dataframe([dict(Product=r['title'],Condition=r['condition'],Price=r['price_cad'],Stock=r['quantity'],
             Status=r['status'],Details=r['reason']) for r in rows],hide_index=True,width='stretch')
    else:
        st.dataframe([dict(Product=i['title'],UPC=i['upc'],Condition=i['condition'],Category=i['category']) for i in load_targets()],hide_index=True,width='stretch')
    choices={r['handle']:r['title'] for r in rows if r['status']=='READY_FOR_PREVIEW'}
    selected=st.multiselect('Devices to preview (maximum 3)',options=list(choices),format_func=lambda h:choices[h],key='device_selection',disabled=active)
    st.caption('Each device checks one search and at most one product page per store: at most 4 fetch calls, or 8 HTTP attempts with the existing retry limit. Scraper credits may vary. A proposal requires verified offers from both stores; missing evidence stays held.')
    acknowledged=st.checkbox('Run the selected competitor checks using scraper credits.',key='device_credit_ack',disabled=active)
    if st.button('Run selected device preview',key='device_preview_start',disabled=active or not acknowledged or not 1<=len(selected)<=3):
        try:
            launch_preview(folder,selected)
            st.rerun()
        except Exception as error:st.error('Could not launch device preview ('+type(error).__name__+'). Another run may be active.')
    refresh_fragment(st,_show_results,folder)


def _show_results(st,folder):
    check_session(st)
    try:
        state=job_state(folder)
        if state:
            if state.get('state') in {'COMPLETED','FAILED','INTERRUPTED'}:
                done_key='_device_finished_'+state.get('id','unknown')
                if not st.session_state.get(done_key):
                    st.session_state[done_key]=True
                    st.rerun()
            st.write('Latest device preview: '+state.get('state','Unknown'))
            if state.get('reason'):st.warning(state['reason'])
        reports=sorted((Path(folder)/'device_previews').glob('*.json'),key=lambda p:p.stat().st_mtime,reverse=True)[:10]
        if not reports:return
        choice=st.selectbox('Saved device preview',reports,format_func=lambda p:p.stem[:12],key='saved_device_preview')
        report=json.loads(choice.read_text())
        st.caption('Completed: '+local_time(report['checked_at'])+' · saved proposals only')
        st.dataframe([dict(Product=r['title'],Condition=r['condition'],Current=r['current_price_cad'],
              Proposed=r.get('proposed_price_cad',''),Source=r.get('source',''),Status=r['status'],Details=r['reason']) for r in report['results']],hide_index=True,width='stretch')
        with st.expander('Verified offers and evidence'):
            for r in report['results']:
                st.write(r['title'])
                if r['offers']:st.dataframe(r['offers'],hide_index=True,width='stretch')
        st.download_button('Download device preview',data=choice.read_bytes(),file_name='device_preview_'+report['id']+'.json',mime='application/json',key='download_device_preview')
    except (ValueError,OSError,KeyError):st.warning('Device status or saved report could not be read. Refresh the catalogue before launching another preview.')
