"""Offline integration coverage for read-only automation-cycle exports."""
import csv
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
import cycle_review as c

class CycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.folder=Path(self.tmp.name)
        for name in ('automation_jobs','review_previews'):(self.folder/name).mkdir()
        self.job='manual_'+'a'*32;self.job_data=dict(job_id=self.job,state='COMPLETED_WITH_HOLDS',started_at='2026-12-10T14:00:00+00:00',finished_at='2026-12-10T15:00:00+00:00',config={'mode':'PREVIEW'})
        self.put('automation_jobs/'+self.job+'.json',self.job_data);self.progress(3)
    def put(self,name,data):(self.folder/name).write_text(json.dumps(data))
    def progress(self,n):self.put('automation_jobs/'+self.job+'.progress.json',dict(total_groups=n,completed_groups=n))
    def snap(self,n,status='PREVIEW',job=None):
        run=f'{n:032x}';reports={};proposals={}
        for index,grade in enumerate(('Excellent','Very Good','Good','Fair')):
            vid=f'gid://shopify/ProductVariant/{n*4+index}'
            identity=dict(model='iPhone '+str(n),storage='128GB',color='Black',condition=grade,variant_id=vid)
            reports[vid]=dict(identity,status=status,reason='Saved reason',pricing_basis='EXACT_COLOUR' if index==0 else 'AMAZON_DERIVED_EXCELLENT',source_variant_id=f'gid://shopify/ProductVariant/{n*4}')
            if status!='HOLD':proposals[vid]=dict(identity,current_shopify_price_cad='100.00',proposed_price_cad='100.00' if status=='ALREADY_CORRECT' else '95.00',source_url='https://www.amazon.ca/dp/B08PP5MSVB',source_variant_id=reports[vid]['source_variant_id'],offer_checked_at='2026-12-10T14:10:00+00:00')
        d=dict(schema_version=1,run_id=run,automation_job_id=job or self.job,state='COMPLETE',reports=reports,proposals=proposals,finished_at='2026-12-10T14:10:01+00:00')
        self.put('review_previews/'+run+'.json',d);return d
    def fill(self):self.snap(1);self.snap(2,'ALREADY_CORRECT');self.snap(3,'HOLD')
    def test_large_cycle_has_no_preview_cap_and_no_other_cycle_rows(self):
        self.progress(462)
        for n in range(1,463):self.snap(n,'HOLD' if n>259 else 'PREVIEW')
        for n in range(463,505):self.snap(n,job='manual_'+'b'*32)
        self.put('review_snapshot.json',{'bad':'never use latest pointer'})
        (self.folder/'catalogue_report.csv').write_text('unrelated global report')
        r=c.load_cycle(self.folder,self.job)
        self.assertEqual((r['snapshot_count'],r['group_count'],len(r['rows'])),(462,462,1848))
        self.assertFalse(any('Partial archive' in w for w in r['warnings']))
    def test_calculations_provenance_unchanged_and_hold_blanks(self):
        self.fill();rows=c.load_cycle(self.folder,self.job)['rows'];self.assertEqual(len(rows),12)
        for r in rows:
            actual=[r[k] for k in ('Previous (CAD)','Proposed (CAD)','Change (CAD)','Change (%)')]
            expected=['','','',''] if r['Status']=='HOLD' else ['100.00','100.00','+0.00','+0.00'] if r['Status']=='ALREADY_CORRECT' else ['100.00','95.00','-5.00','-5.00']
            self.assertEqual(actual,expected);self.assertEqual(r['Cycle ID'],self.job)
    def test_unconfirmed_updates_never_claim_success(self):
        self.fill();d=json.loads((self.folder/'review_previews'/f'{1:032x}.json').read_text());vid=next(iter(d['proposals']))
        d.update(state='BLOCKED',results={vid:dict(status='UPDATE_UNCONFIRMED',reason='timeout')});self.put('review_previews/'+d['run_id']+'.json',d)
        rows=c.load_cycle(self.folder,self.job)['rows'];r=next(r for r in rows if r['Variant ID']==vid)
        self.assertEqual((r['Status'],r['Application reason']),('UPDATE_UNCONFIRMED','timeout'))
        self.assertNotIn('APPLIED_AND_VERIFIED',{r['Status'] for r in rows})
    def test_missing_corrupt_duplicate_archive_warnings(self):
        first=self.snap(1);r=c.load_cycle(self.folder,self.job);self.assertTrue(any('Partial archive' in w for w in r['warnings']))
        (self.folder/'review_previews'/('e'*32+'.json')).write_text('{broken')
        self.assertTrue(any('unreadable' in w for w in c.load_cycle(self.folder,self.job)['warnings']))
        second=self.snap(2);second.update(reports=first['reports'],proposals=first['proposals']);self.put('review_previews/'+second['run_id']+'.json',second)
        r=c.load_cycle(self.folder,self.job);self.assertFalse(r['rows']);self.assertTrue(any('duplicate variant' in w for w in r['warnings']))
    def test_malformed_identity_and_running_cycle_rejected(self):
        d=self.snap(1);d['run_id']='f'*32;self.put('review_previews/'+f'{1:032x}'+'.json',d)
        self.assertFalse(c.load_cycle(self.folder,self.job)['rows'])
        with self.assertRaises(ValueError):c.load_cycle(self.folder,'../../other')
        self.job_data['state']='RUNNING';self.put('automation_jobs/'+self.job+'.json',self.job_data)
        self.assertFalse(c.list_cycles(self.folder))
        with self.assertRaises(ValueError):c.load_cycle(self.folder,self.job)
    def test_csv_roundtrip_and_readonly_files(self):
        self.fill()
        def digest():return {str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in self.folder.rglob('*') if p.is_file()}
        before=digest();rows=c.load_cycle(self.folder,self.job)['rows'];payload=c.csv_bytes(rows)
        self.assertEqual(list(csv.DictReader(io.StringIO(payload.decode('utf-8-sig')))),rows);self.assertEqual(before,digest())
        rows[0]['Model']='=HYPERLINK("bad")';self.assertIn("'=HYPERLINK",c.csv_bytes(rows).decode('utf-8-sig'))
    def test_ui_download_contains_every_group_and_has_no_apply_controls(self):
        self.fill()
        class UI:
            def expander(self,*a,**k):return __import__('contextlib').nullcontext()
            def selectbox(self,label,options,**kw):return options[0]
            def caption(self,*a,**k):pass
            def warning(self,*a,**k):pass
            def download_button(self,label,**kw):self.download=kw
            def dataframe(self,rows,**kw):self.table=rows
        ui=UI();c.render_cycle_review(ui,self.folder)
        self.assertEqual(len(ui.table),12);self.assertEqual(len(list(csv.DictReader(io.StringIO(ui.download['data'].decode('utf-8-sig'))))),12)
        source=(Path(__file__).parent/'review_ui.py').read_text()
        self.assertLess(source.index('render_cycle_review(st, folder)'),source.index('data = read_snapshot(folder)'))
        # The fake UI deliberately exposes no buttons/forms/application or network methods.

if __name__=='__main__':unittest.main(verbosity=2)
