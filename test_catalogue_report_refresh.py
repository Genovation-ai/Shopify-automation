"""Offline regression tests; all sync subprocesses are mocked."""
import sys
import types
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import nullcontext

runtime = types.ModuleType('runtime_paths')
runtime.CODE_DIR = Path(__file__).resolve().parent
runtime.get_data_dir = lambda: runtime.CODE_DIR
# Never load credentials or the real runtime during these tests.
sys.modules['runtime_paths'] = runtime
import catalogue_sync as sync
from agent_support import REPORT_FIELDS, read_rows, write_rows


def target(key='1', title='iPhone 13', condition='Good', color='Black'):
    return dict(variant_id=key, product_title=title, storage='128GB', color=color, condition=condition)


def report(t):
    r = {k: '' for k in REPORT_FIELDS}
    r.update(model=t['product_title'], **{k:t[k] for k in ('variant_id','storage','color','condition')},
             status='PREVIEW', proposed_price_cad='300.00', verified_count='1')
    return r


class RefreshTests(unittest.TestCase):
    def test_unchanged_results_are_preserved(self):
        t = target(); r = report(t)
        self.assertEqual(sync.reconcile_report([t], [r]), [r])

    def test_title_change_refreshes_and_clears_old_proposal(self):
        t = target(title='iPhone 13 Starlight Very Good Condition')
        old = report(target(title='iPhone 13 Starlight Good Condition'))
        r = sync.reconcile_report([t], [old])[0]
        self.assertEqual(r['model'], t['product_title'])
        self.assertEqual(r['status'], 'NOT_PROCESSED')
        self.assertEqual(r['proposed_price_cad'], '')

    def test_changed_grade_resets_siblings_but_not_other_groups(self):
        a, b, c = target(), target('2', condition='Very Good'), target('3', color='Blue')
        old = [report(t) for t in (a,b,c)]
        changed = dict(a, condition='Fair')
        result = sync.reconcile_report([changed,b,c], old)
        self.assertEqual([r['status'] for r in result], ['NOT_PROCESSED','NOT_PROCESSED','PREVIEW'])

    def test_addition_and_removal_refresh_membership_and_siblings(self):
        a,b,c = target(),target('2',condition='Fair'),target('3',color='Blue')
        result = sync.reconcile_report([b,c], [report(a),report(c)])
        self.assertEqual([r['variant_id'] for r in result], ['2','3'])
        self.assertEqual(result[0]['status'], 'NOT_PROCESSED')
        self.assertEqual(result[1]['status'], 'PREVIEW')

    def test_source_dependencies_are_invalidated_transitively(self):
        a,b,c = target(),target('2',color='Blue'),target('3',color='White')
        old = [report(t) for t in (a,b,c)]
        old[1]['source_variant_id']='1'; old[2]['source_variant_id']='2'
        result=sync.reconcile_report([b,c],old)
        self.assertTrue(all(r['status']=='NOT_PROCESSED' for r in result))

    def test_duplicate_ids_fail_closed(self):
        t=target()
        for args in (([t,t],[]),([t],[report(t),report(t)])):
            with self.assertRaises(ValueError):sync.reconcile_report(*args)

    def test_sync_backs_up_report_and_runs_only_catalogue_commands(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d); t=target(); old=report(target(title='Old title'))
            path=folder/'catalogue_report.csv';write_rows(path,[old],REPORT_FIELDS)
            original=path.read_bytes()
            write_rows(folder/'competitor_searches.csv',[t],list(t))
            with patch.object(sync,'get_data_dir',return_value=folder), patch.object(sync,'exclusive_run',return_value=nullcontext()), patch.object(sync.subprocess,'run') as run:
                count, log=sync.sync_catalogue()
            self.assertEqual(count,1)
            self.assertEqual([Path(c.args[0][-1]).name for c in run.call_args_list],['shopify_catalog.py','catalog_check.py','prepare_searches.py'])
            self.assertEqual(read_rows(path)[0]['model'],t['product_title'])
            backups=list((folder/'logs').glob('catalogue_report_before_sync_*.csv'))
            self.assertEqual(len(backups),1);self.assertEqual(backups[0].read_bytes(),original)

    def test_failed_sync_keeps_previous_report(self):
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d);path=folder/'catalogue_report.csv'
            write_rows(path,[report(target())],REPORT_FIELDS); original=path.read_bytes()
            with patch.object(sync,'get_data_dir',return_value=folder),patch.object(sync,'exclusive_run',return_value=nullcontext()),patch.object(sync.subprocess,'run',side_effect=RuntimeError('mock failure')):
                with self.assertRaises(RuntimeError):sync.sync_catalogue()
            self.assertEqual(path.read_bytes(),original)


if __name__=='__main__':unittest.main(verbosity=2)
