from copy import deepcopy
import unittest

from object_consensus import ObjectConsensus


def reading(code='А', x=10, name='nameplate'):
    return dict(name=name, roi_xyxy=[x, 10, x+30, 40], value=None if code is None else dict(code=code, language='rus'))


def frame(index, readings=None, profile='profile'):
    return dict(frame_id=str(index), reader_profile_sha256=profile,
                readings=deepcopy(readings if readings is not None else [reading()]))


class ConsensusTests(unittest.TestCase):
    def test_majority_is_emitted_once_and_frozen_despite_later_errors(self):
        tracker = ObjectConsensus()
        events = []
        for i, code in enumerate(['А', 'А', 'Б', 'А', 'А'] + ['Б']*20):
            data = frame(i, [reading(code)])
            events.extend(tracker.update(data, i*.5))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['value'], dict(code='А', language='rus'))
        self.assertEqual((events[0]['votes'], events[0]['samples']), (4, 5))
        self.assertEqual(data['readings'][0]['object_result'], events[0])
        self.assertEqual(tracker.finish(13), [])
        self.assertEqual(len(tracker.tracks), 0)

    def test_two_objects_do_not_mix_when_detection_order_changes(self):
        tracker = ObjectConsensus()
        events = []
        for i in range(5):
            items = [reading('А', 10+i), reading('Б', 100+i)]
            events.extend(tracker.update(frame(i, items[::(-1 if i % 2 else 1)]), i*.5))
        self.assertEqual({e['value']['code'] for e in events}, {'А', 'Б'})
        self.assertEqual(len({e['object_id'] for e in events}), 2)

    def test_unknowns_count_against_majority_and_timeout_is_one_unknown(self):
        tracker = ObjectConsensus()
        events = []
        for i in range(15):
            events.extend(tracker.update(frame(i, [reading('А' if i % 2 else None)]), i*.5))
        self.assertEqual(len(events), 1)
        self.assertIsNone(events[0]['value'])
        self.assertEqual(events[0]['reason'], 'no_consensus')

    def test_tie_does_not_choose_first_value(self):
        tracker = ObjectConsensus()
        for i in range(4):
            self.assertEqual(tracker.update(frame(i, [reading('А' if i % 2 else 'Б')]), i*.7), [])
        event, = tracker.finish(3)
        self.assertIsNone(event['value'])

    def test_duplicates_do_not_vote_or_stretch_evidence_time(self):
        tracker = ObjectConsensus()
        for i, (key, now) in enumerate([(0, 0), (1, .1), (2, .2), (2, 1), (2, 2), (2, 3), (2, 4)]):
            self.assertEqual(tracker.update(frame(key), now), [])
        self.assertIsNone(tracker.finish(4)[0]['value'])

    def test_track_loss_and_revisit_have_separate_ids_and_votes(self):
        tracker = ObjectConsensus()
        tracker.update(frame(0), 0)
        lost, = tracker.update(frame(1, []), 2)
        self.assertIsNone(lost['value'])
        self.assertEqual(lost['reason'], 'object_lost')
        data = frame(2)
        tracker.update(data, 2.5)
        self.assertNotEqual(data['readings'][0]['object_result']['object_id'], lost['object_id'])
        self.assertEqual(tracker.finish(3)[0]['samples'], 1)

    def test_stream_and_profile_resets_discard_votes(self):
        for profile, epoch in [('profile', 1), ('changed', 0)]:
            with self.subTest(profile=profile):
                tracker = ObjectConsensus()
                tracker.update(frame(0), 0)
                tracker.update(frame(1), .5)
                events = tracker.update(frame(2, profile=profile), 1, epoch=epoch)
                self.assertEqual(events[0]['reason'], 'stream_or_profile_changed')
                self.assertIsNone(events[0]['value'])
                self.assertEqual(tracker.finish(1.5)[0]['samples'], 1)

    def test_ambiguous_overlap_does_not_assign_a_vote(self):
        tracker = ObjectConsensus()
        tracker.update(frame(0), 0)
        data = frame(1, [reading('А', 11), reading('Б', 12)])
        tracker.update(data, .5)
        self.assertTrue(all(r['object_result']['status'] == 'ambiguous' for r in data['readings']))
        self.assertEqual(tracker.finish(1)[0]['samples'], 1)
        tracker = ObjectConsensus()
        tracker.update(data, 0)
        self.assertEqual(tracker.tracks, [])

    def test_state_is_bounded_on_long_stream(self):
        tracker = ObjectConsensus()
        for i in range(2000):
            tracker.update(frame(i, [reading(None, x*100) for x in range(50)]), i*.5)
            self.assertLessEqual(len(tracker.tracks), 50)
            self.assertTrue(all(len(t['votes']) <= 12 for t in tracker.tracks))

    def test_invalid_time_roi_and_count_are_rejected(self):
        for now in [float('nan'), float('inf')]:
            with self.assertRaises(ValueError):
                ObjectConsensus().update(frame(0), now)
        data = frame(0)
        data['readings'][0]['roi_xyxy'][2] = 0
        with self.assertRaises(ValueError):
            ObjectConsensus().update(data, 0)
        with self.assertRaises(ValueError):
            ObjectConsensus().update(frame(0, [reading()]*51), 0)
        tracker = ObjectConsensus()
        tracker.update(frame(0), 1)
        with self.assertRaises(ValueError):
            tracker.update(frame(1), 0)


if __name__ == '__main__':
    unittest.main()
