import json
import unittest
from unittest.mock import patch
import os
from pathlib import Path
import tempfile
from inspection_state import Inspections


class InspectionTests(unittest.TestCase):
    def test_reset_clears_saved_cards_votes_and_changes_session(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'state.json'
            state=Inspections(path)
            state.receive(json.dumps(dict(inspection_id='old',plate='Б')),10)
            old_session=state.session_id
            state.assembler.pending.append('old-frame')
            state.reset()
            self.assertNotEqual(state.session_id,old_session)
            self.assertEqual(state.records,[])
            self.assertEqual(state.assembler.saved(),[])
            self.assertFalse(state.assembler.pending)
            self.assertEqual(Inspections(path).snapshot(20),state.snapshot(20))
            self.assertEqual(json.loads((path.parent/('previous-'+old_session+'.json')).read_text(encoding='utf-8'))['records'][0]['plate'],'Б')
            self.assertNotIn('Табличка: Б',(path.parent/'report.txt').read_text(encoding='utf-8'))
            state.receive(json.dumps(dict(inspection_id='new',plate='А')),21)
            self.assertEqual(state.records[0]['number'],1)

    def test_numbering_and_partial_updates(self):
        state = Inspections()
        state.receive(json.dumps({'inspection_id': 'a', 'plate': 'АГ'}), 10)
        state.receive(json.dumps({'inspection_id': 'a', 'marker': '5'}), 15)
        state.receive(json.dumps({'inspection_id': 'b', 'animal': 'есть, олень'}), 20)
        rows = state.snapshot(25)['records']
        self.assertEqual([r['number'] for r in rows], [1, 2, 3, 4])
        self.assertEqual(rows[0]['age_ms'], 15000)
        self.assertEqual((rows[0]['plate'], rows[0]['marker'], rows[0]['gauge']), ('АГ', '5', None))
        self.assertEqual(rows[0]['field_age_ms'],dict(plate=15000,marker=10000))
        self.assertIsNone(rows[2]['age_ms'])

    def test_invalid_updates_do_not_mutate_and_limit_four(self):
        state = Inspections()
        for i in range(4):
            state.receive(json.dumps({'inspection_id': str(i)}), i)
        before = state.snapshot(10)
        for data in ({'inspection_id': '5'}, {'inspection_id': '0', 'plate': 'A', 'marker': 5},
                     {'inspection_id': '0', 'plate': 'A\nB'}, {'inspection_id': '0', 'unknown': 1}, []):
            with self.assertRaises(ValueError):
                state.receive(json.dumps(data), 10)
            self.assertEqual(state.snapshot(10), before)
        state.receive(json.dumps({'inspection_id': '0', 'plate': 'БК'}), 11)
        self.assertEqual(len(state.records), 4)

    def test_restart_preserves_values_session_and_field_times(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'state.json'
            state=Inspections(path)
            state.receive(json.dumps(dict(inspection_id='a',plate='Б')),10)
            state.receive(json.dumps(dict(inspection_id='a',plate='Б',gauge='зелёный')),12)
            restored=Inspections(path)
            self.assertEqual(restored.snapshot(20),state.snapshot(20))
            self.assertEqual(restored.records[0]['field_times']['plate'],10)
            self.assertEqual(restored.records[0]['field_times']['gauge'],12)
            self.assertEqual((path.parent/'report.txt').read_text(encoding='utf-8').count('Арматура №'),4)

    def test_reset_write_failure_keeps_committed_attempt(self):
        for failing_file in ('report.txt','state.json'):
            with self.subTest(failing_file=failing_file), tempfile.TemporaryDirectory() as folder:
                path=Path(folder)/'state.json';state=Inspections(path)
                state.receive(json.dumps(dict(inspection_id='original',plate='А')),5)
                snapshot=state.snapshot(7)
                replace=os.replace
                def fail_temp(source,target):
                    if Path(target).name==failing_file:raise OSError('disk failure')
                    return replace(source,target)
                with patch('inspection_state.os.replace',side_effect=fail_temp),self.assertRaises(OSError):
                    state.reset()
                self.assertEqual(state.snapshot(7),snapshot)
                self.assertIn('Табличка: А',(path.parent/'report.txt').read_text())
                self.assertEqual(Inspections(path).snapshot(7),snapshot)

    def test_legacy_automatic_negatives_require_new_coverage(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'state.json';state=Inspections(path)
            for identifier in ('auto-test','manual'):
                state.receive(json.dumps(dict(inspection_id=identifier,animal='нет')),10)
            data=json.loads(path.read_text());data.pop('version')
            data['assemblies']=[dict(key=['rus','Б','DICT_6X6_50',2],fields={'animal':'нет'})]
            path.write_text(json.dumps(data))
            reopened=Inspections(path)
            self.assertIsNone(reopened.records[0]['animal'])
            self.assertEqual(reopened.records[1]['animal'],'нет')
            self.assertNotIn('animal',reopened.assembler.cards[0]['fields'])

    def test_new_boot_archives_previous_attempt(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'state.json'
            state=Inspections(path)
            state.receive(json.dumps(dict(inspection_id='a',plate='Б')),10)
            data=json.loads(path.read_text(encoding='utf-8'));data['boot_id']='previous-boot'
            path.write_text(json.dumps(data),encoding='utf-8')
            restored=Inspections(path)
            self.assertEqual(restored.records,[])
            self.assertNotIn('Табличка: Б',(path.parent/'report.txt').read_text())
            self.assertNotEqual(restored.session_id,state.session_id)
            self.assertEqual(len(list(path.parent.glob('previous-*.json'))),1)


if __name__ == '__main__':
    unittest.main()
