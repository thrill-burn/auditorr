import unittest
from unittest.mock import patch

import app
from arr import (
    parse_trump_pm, match_trump_release, match_trumped_torrent, _norm_release_name, _release_name_key,
    rank_release_matches, score_release_match, _audio_codec, title_soft_match,
    indexer_key, tracker_matches_indexer, _release_group_tag, _release_match_features,
    rank_trump_replacements, rank_trumped_candidates, trump_replacements_held, _title_core_tokens,
)


class TrumpReplacementRankingTests(unittest.TestCase):
    """The replacement on the tracker that sent the PM is the one to grab
    — first, and pre-selected — and another tracker's copy never is (TR31).
    Fixtures from a real PM (QA-5)."""

    NEW = "Monsoon Front 1979 Theatrical REPACK 2160p UHD BluRay TrueHD 7.1 Atmos DV HDR x265-ATELiER"
    OLD = "Monsoon Front 1979 Theatrical 2160p UHD BluRay TrueHD 7.1 Atmos DV HDR x265-ATELiER"
    PM  = "Arvel (API) (Prowlarr)"

    def test_the_exact_release_on_the_pm_tracker_leads_whatever_the_seeders(self):
        rels = [{'guid': 'b', 'title': self.NEW, 'indexer': 'Bramble', 'seeders': 90},
                {'guid': 'a', 'title': self.NEW.replace(' ', '.'), 'indexer': 'Arvel', 'seeders': 3}]
        release, cands = rank_trump_replacements(rels, self.NEW, self.PM)
        self.assertEqual(release['guid'], 'a')
        self.assertEqual([c['guid'] for c in cands], ['a', 'b'])
        self.assertEqual([c['pm_tracker'] for c in cands], [True, False])

    def test_the_trumped_original_never_outranks_its_replacement(self):
        """The fuzzy score cannot tell a REPACK from the release it trumped, so
        tracker preference over it would pre-select the trumped copy. Since
        TR19 the PM's tracker leads the list whole, so it is the old names —
        which the endpoint always sends — that put the cached original last."""
        self.assertEqual(score_release_match(self.NEW, self.OLD)[0],
                         score_release_match(self.NEW, self.NEW)[0])
        rels = [{'guid': 'old', 'title': self.OLD, 'indexer': 'Arvel', 'seeders': 200},
                {'guid': 'new', 'title': self.NEW, 'indexer': 'Bramble', 'seeders': 5}]
        release, cands = rank_trump_replacements(rels, self.NEW, self.PM, [self.OLD])
        self.assertIsNone(release)
        self.assertEqual([c['guid'] for c in cands], ['new', 'old'])
        self.assertFalse(cands[0]['pm_tracker'])
        self.assertEqual([c['trumped'] for c in cands], [False, True])

    def test_without_the_old_names_a_cached_original_is_never_preselected_past(self):
        """Not knowing the old names, the cached original is just a release on
        the PM's tracker — so another tracker's exact copy is offered, not
        chosen: pre-selecting it would give up the PM's freeleech."""
        rels = [{'guid': 'old', 'title': self.OLD, 'indexer': 'Arvel', 'seeders': 200},
                {'guid': 'new', 'title': self.NEW, 'indexer': 'Bramble', 'seeders': 5}]
        release, cands = rank_trump_replacements(rels, self.NEW, self.PM)
        self.assertIsNone(release)
        self.assertEqual(len(cands), 2)

    def test_with_no_pm_tracker_the_exact_release_leads_and_is_not_chosen(self):
        rels = [{'guid': 'old', 'title': self.OLD, 'indexer': 'X', 'seeders': 200},
                {'guid': 'new', 'title': self.NEW, 'indexer': 'Y', 'seeders': 5}]
        release, cands = rank_trump_replacements(rels, self.NEW)
        self.assertIsNone(release, 'nothing says it is on the tracker that sent the PM')
        self.assertEqual(cands[0]['guid'], 'new')
        self.assertFalse(any(c['pm_tracker'] for c in cands))

    def test_no_exact_release_means_nothing_is_preselected(self):
        rels = [{'guid': 'old', 'title': self.OLD, 'indexer': 'Arvel', 'seeders': 1}]
        release, cands = rank_trump_replacements(rels, self.NEW, self.PM)
        self.assertIsNone(release)
        self.assertEqual([c['guid'] for c in cands], ['old'])


class TrumpReleaseBrowseTests(unittest.TestCase):
    """TR19 — the search lists every release the arr returned, the PM's tracker
    first. Fixtures from two of the user's PMs (2026-09-28): an anime film the
    PM's tracker lists group-first, and a REPACK Radarr lists by file name."""

    NEW = 'Late Summer AKA Natsu Hiro Hiro 1991 1080p BluRay Dual-Audio FLAC 2.0 Hi10P x264-Kametsu'
    OLD = 'Late Summer AKA Natsu Hiro Hiro 1991 1080p BluRay Dual-Audio Opus 2.0 AV1-TiZU'
    PM  = 'Arvel (API) (Prowlarr)'
    # What Radarr's search listed for NEW, pasted by the user.
    REAL = '[Kametsu] Late Summer (1991) (BD 1080p Hi10 FLACx2) [079DB0B4].mkv'

    def test_radarrs_listing_of_the_replacement_is_the_same_title_and_group(self):
        score, brk = score_release_match(self.NEW, self.REAL)
        self.assertEqual(score, 1.0)
        self.assertEqual((brk['title'], brk['group'], brk['year'], brk['res']),
                         ('same', 'same', 'same', 'same'))

    def test_a_checksum_and_a_track_count_are_not_title_words(self):
        """`[079DB0B4]` is the file's CRC32 and `FLACx2` two FLAC tracks; as
        title words they held the listing at a partial title match."""
        self.assertEqual(_release_match_features(self.REAL)['core'], {'late', 'summer'})
        self.assertEqual(_title_core_tokens(_norm_release_name('[GRP] Show 01 (BD 1080p AACx2) [ABCDEF12]'), 'grp'),
                         {'show'})
        self.assertIn('deadbeef', _title_core_tokens('deadbeef 2020 1080p'),
                      'only a bracketed checksum is dropped')

    def test_a_plain_rendering_of_the_title_clears_the_gate(self):
        """`aka`, `dual`, `audio` and `hi10p` were title words, so Radarr's
        plain `Late Summer 1991 …` shared 2 of the PM's 8 and was dropped."""
        for name in ('Late Summer 1991 1080p BluRay FLAC 2.0 x264-Kametsu',
                     'Natsu Hiro Hiro 1991 1080p BluRay FLAC2.0 x264-Kametsu'):
            score, brk = score_release_match(self.NEW, name)
            self.assertGreater(score, 0.9, name)
            self.assertEqual(brk['title'], 'same', name)

    def test_a_leading_bracket_group_is_the_group(self):
        self.assertEqual(_release_group_tag('[Kametsu] Late Summer (BD 1080p Hi10 FLAC)'), 'kametsu')
        self.assertEqual(_release_group_tag('[Kametsu] Late Summer (BD 1080p Hi10 FLAC) [Dual-Audio]'), 'kametsu')
        self.assertEqual(_release_group_tag('Movie 2020 1080p BluRay x264 [Dual-Audio]'), '')
        self.assertEqual(_release_group_tag('[1080p] Movie 2020'), '')
        _, brk = score_release_match(self.NEW, '[Kametsu] Late Summer (Natsu Hiro Hiro) (BD 1080p Hi10 FLAC)')
        self.assertEqual(brk['group'], 'same')

    def test_each_side_of_an_aka_is_a_title(self):
        new = 'Hidden Forest AKA Mori to Kaze no Utagoe 2001 1080p BluRay FLAC x264-GRP'
        for name in ('Hidden.Forest.2001.1080p.BluRay.x264-GRP',
                     'Mori to Kaze no Utagoe 2001 1080p BluRay'):
            score, brk = score_release_match(new, name)
            self.assertGreater(score, 0.9, name)
            self.assertEqual(brk['title'], 'same', name)

    def test_dual_on_its_own_is_still_a_title(self):
        self.assertGreater(score_release_match('Dual 2022 1080p WEB-DL x264-GRP',
                                               'Dual.2022.1080p.WEB.h264-OTHER')[0], 0)
        self.assertGreater(score_release_match('AKA 2023 1080p NF WEB-DL DDP5.1 x264-GRP',
                                               'AKA.2023.1080p.WEB.h264-OTHER')[0], 0)

    def test_a_file_name_listing_is_the_exact_release(self):
        """Radarr listed `….x265-NCmt.mkv` for a PM naming `… x265-NCmt`, every
        field agreeing, and said no exact match."""
        new = 'Peony 1998 REPACK 1080p UHD BluRay Opus 7.1 HDR x265-NCmt'
        rels = [{'guid': 'a', 'title': 'Peony.1998.REPACK.1080p.UHD.BluRay.Opus.7.1.HDR.x265-NCmt.mkv',
                 'indexer': 'Arvel (API) (Prowlarr)', 'seeders': 36}]
        release, cands = rank_trump_replacements(rels, new, self.PM)
        self.assertEqual(release['guid'], 'a')
        self.assertTrue(cands[0]['exact'])

    def test_every_release_is_returned_with_the_pm_tracker_first(self):
        rels = [{'guid': f'x{i}', 'title': f'Late.Summer.1991.1080p.BluRay.x264-G{i}',
                 'indexer': 'Bramble', 'seeders': 100 + i} for i in range(12)]
        rels += [{'guid': 'kam', 'title': self.REAL, 'indexer': 'Arvel', 'seeders': 1},
                 {'guid': 'junk', 'title': 'Something Else Entirely 2004 DVDRip', 'indexer': 'Bramble', 'seeders': 0},
                 {'guid': 'old', 'title': self.OLD.replace(' ', '.'), 'indexer': 'Arvel', 'seeders': 50}]
        release, cands = rank_trump_replacements(rels, self.NEW, self.PM, [self.OLD])
        self.assertIsNone(release, 'only an exact name is ever pre-selected')
        self.assertEqual(len(cands), len(rels), 'nothing is cut to a top N or gated out')
        self.assertEqual(cands[0]['guid'], 'kam')
        self.assertEqual(cands[-1]['guid'], 'old')
        self.assertTrue(cands[-1]['trumped'])
        junk = next(c for c in cands if c['guid'] == 'junk')
        self.assertIsNone(junk['match_score'])
        self.assertEqual(cands[-2]['guid'], 'junk', 'a gated-out release follows every scored one')

    def test_an_exact_copy_elsewhere_waits_behind_the_pm_trackers_own_listing(self):
        """The PM's tracker may list the replacement under its own spelling, so
        its releases come first and another tracker's exact copy is not chosen."""
        rels = [{'guid': 'else', 'title': self.NEW, 'indexer': 'Bramble', 'seeders': 90},
                {'guid': 'kam', 'title': self.REAL, 'indexer': 'Arvel', 'seeders': 2}]
        release, cands = rank_trump_replacements(rels, self.NEW, self.PM, [self.OLD])
        self.assertIsNone(release)
        self.assertEqual([c['guid'] for c in cands], ['kam', 'else'])

    def test_an_exact_copy_elsewhere_is_never_chosen(self):
        """TR31. A trump happens on one tracker: a replacement it doesn't list
        means the tracker or the name is wrong. It was chosen until the page
        ran the searches by itself, with one click left between it and a grab."""
        rels = [{'guid': 'else', 'title': self.NEW, 'indexer': 'Bramble', 'seeders': 90}]
        release, cands = rank_trump_replacements(rels, self.NEW, self.PM, [self.OLD])
        self.assertIsNone(release)
        self.assertTrue(cands[0]['exact'], 'still listed, and said to be the exact name')

    def test_the_new_name_is_never_marked_trumped(self):
        """A replacement already saved onto the old paths joins the group, and
        its name arrives among the names being removed."""
        rels = [{'guid': 'new', 'title': self.NEW, 'indexer': 'Arvel', 'seeders': 5}]
        release, cands = rank_trump_replacements(rels, self.NEW, self.PM, [self.OLD, self.NEW])
        self.assertEqual(release['guid'], 'new')
        self.assertFalse(cands[0]['trumped'])


class ReplacementHeldTests(unittest.TestCase):
    """TR31 — the replacement already in the client, which stops the grab."""

    OLD = 'Late Summer 1991 1080p BluRay DD+ 5.1 x264-GRP'
    NEW = 'Late Summer 1991 REPACK 1080p BluRay DD+ 5.1 x264-GRP'

    def _held(self, names, new=None, olds=None):
        rows = [{'hash': str(i), 'name': n, 'tracker': t} for i, (n, t) in enumerate(names)]
        return trump_replacements_held(rows, new or self.NEW, olds or [self.OLD], 'Arvel (API) (Prowlarr)')

    def test_only_the_exact_name_and_the_pm_tracker_first(self):
        held = self._held([(self.OLD, 'arvel.test'),
                           ('Late.Summer.1991.REPACK.1080p.BluRay.DDP5.1.x264-GRP.mkv', 'bramble.test'),
                           (self.NEW, 'arvel.test'),
                           (self.NEW.replace('GRP', 'OTHER'), 'arvel.test')])
        self.assertEqual([(h['hash'], h['pm_tracker']) for h in held], [('2', True), ('1', False)])

    def test_a_release_replaced_under_its_own_name_is_not_called_held(self):
        self.assertEqual(self._held([(self.OLD, 'arvel.test')], new=self.OLD), [])
        self.assertEqual(self._held([(self.OLD, 'arvel.test')], new=' '), [])


class ReleaseNameSpellingTests(unittest.TestCase):
    """TR29 — a PM and a file spell one format two ways, and "exact" means the
    same release, not the same characters."""

    PM  = 'Arvel (API) (Prowlarr)'
    OLD = 'THE PAPER LANTERN 2024 2160p NF WEB-DL DD+ 5.1 Atmos DV HDR H.265-OLDGRP'
    NEW = 'THE PAPER LANTERN 2024 2160p NF WEB-DL DD+ 5.1 Atmos DV HDR H.265-NEWGRP'
    FILE = 'The.Paper.Lantern.2024.2160p.NF.WEB-DL.DDP5.1.Atmos.DV.HDR.H.265-NEWGRP.mkv'

    def test_the_pms_release_is_preselected_under_the_files_spelling(self):
        titles = [self.FILE.replace('.HDR', ''), self.FILE.replace('.DV.HDR', ''),
                  self.FILE.replace('2160p', '1080p'), self.FILE.replace('2024', '2024.REPACK'),
                  self.FILE.replace('NEWGRP', 'OLDGRP'), self.FILE]
        rels = [{'guid': t, 'title': t, 'indexer': self.PM, 'seeders': 99 - i} for i, t in enumerate(titles)]
        rels.append({'guid': 'else', 'title': self.FILE, 'indexer': 'Bramble', 'seeders': 500})
        release, cands = rank_trump_replacements(rels, self.NEW, self.PM, [self.OLD])
        self.assertEqual(release['guid'], self.FILE)
        self.assertEqual(cands[0]['guid'], self.FILE)
        self.assertEqual([c['guid'] for c in cands if c['exact']], [self.FILE, 'else'])
        self.assertEqual([c['guid'] for c in cands if c['trumped']], [titles[4]])

    def test_spellings_of_one_format_are_one_name(self):
        for a, b in (('X DD+ 5.1-G', 'X.DDP5.1-G'), ('X E-AC-3 5.1-G', 'X.EAC3.5.1-G'),
                     ('X DDP 5.1-G', 'X.EAC3.5.1-G'), ('X AAC 2.0-G', 'X.AAC2.0-G'),
                     ('X DTS-HD MA 5.1-G', 'X.DTS-HD.MA5.1-G'), ('X TrueHD 7.1-G', 'X.TrueHD7.1-G'),
                     ('X HDR10+ x265-G', 'X.HDR10P.x265-G'), ('X HDR10Plus x265-G', 'X.HDR10+.x265-G'),
                     ('X H.265-G', 'X.H265-G')):
            self.assertEqual(_release_name_key(a), _release_name_key(b), (a, b))

    def test_title_punctuation_a_file_name_drops_is_folded(self):
        for a, b in (('Paper Lantern: The Long Way 2024 DD+ 5.1-G', 'Paper.Lantern.The.Long.Way.2024.DDP5.1-G.mkv'),
                     ("It's Late 2024-G", 'Its.Late.2024-G'), ('It\u2019s Late 2024-G', 'Its.Late.2024-G'),
                     ('Red, White 2024-G', 'Red.White.2024-G'), ('Lantern! 2024-G', 'Lantern.2024-G'),
                     ('Who? 2024-G', 'Who.2024-G')):
            self.assertEqual(_release_name_key(a), _release_name_key(b), (a, b))

    def test_a_colon_in_the_pms_title_still_picks_the_torrent_by_name(self):
        title = 'Paper Lantern: The Long Way 2024 2160p AMZN WEB-DL DD+ 5.1 {} H.265-GRP'
        file = 'Paper.Lantern.The.Long.Way.2024.2160p.AMZN.WEB-DL.DDP5.1.{}.H.265-GRP.mkv'
        rows = [{'hash': h, 'name': file.format(h), 'tracker': 'arvel.test'} for h in ('HDR', 'HDR10+')]
        auto, cands = rank_trumped_candidates(rows, title.format('HDR10+'), self.PM, '')
        self.assertEqual(auto['hash'], 'HDR10+')
        self.assertEqual({c['hash']: c['exact'] for c in cands}, {'HDR10+': True, 'HDR': False})

    def test_what_tells_two_releases_apart_is_never_folded(self):
        for a, b in (('X DD 5.1-G', 'X DDP5.1-G'), ('X DDP5.1-G', 'X DDP7.1-G'), ('X DDP5.1-G', 'X DDPA5.1-G'),
                     ('X HDR-G', 'X HDR10+-G'), ('X HDR10-G', 'X HDR10+-G'), ('X H.264-G', 'X H.265-G'),
                     ('X x265-G', 'X H265-G'), ('X-G', 'X REPACK-G'), ('X DV-G', 'X DV HDR-G')):
            self.assertNotEqual(_release_name_key(a), _release_name_key(b), (a, b))


class TrumpedCandidatesTests(unittest.TestCase):
    """TR20 — the torrent picker: every client torrent that clears the title gate,
    the PM's tracker first, and never the replacement pre-selected for deletion.
    Asked for by the user, 2026-09-28: "PMs tracker should always lead"."""

    OLD = 'HALCYON S04E01 The Landing 2160p AMZN WEB-DL DDP5.1 H.265-Kitsune'
    NEW = 'HALCYON S04E01 The Landing REPACK 2160p AMZN WEB-DL DDP5.1 H.265-Kitsune'
    PM  = 'Arvel (API) (Prowlarr)'

    @staticmethod
    def _row(h, name, tracker):
        return {'hash': h, 'name': name, 'tracker': tracker}

    def test_the_pm_trackers_torrents_lead_whatever_another_scored(self):
        rows = [self._row('b', self.OLD.replace(' ', '.'), 'bramble.test'),
                self._row('a', 'HALCYON S04E01 1080p WEB h264-OTHER', 'arvel.test')]
        auto, cands = rank_trumped_candidates(rows, self.OLD, self.PM, self.NEW)
        self.assertGreater(cands[1]['match_score'], cands[0]['match_score'])
        self.assertEqual([c['hash'] for c in cands], ['a', 'b'])
        self.assertEqual([c['pm_tracker'] for c in cands], [True, False])
        self.assertEqual(auto['hash'], 'b', 'the confident name elsewhere, not the guess')

    def test_nothing_that_clears_the_gate_is_cut(self):
        rows = [self._row(str(i), f'HALCYON.S04E01.2160p.WEB.h265-G{i}', 'x.org') for i in range(12)]
        rows.append(self._row('z', 'Unrelated S04E01 2160p WEB h265-G1', 'x.org'))
        _, cands = rank_trumped_candidates(rows, self.OLD, self.PM, self.NEW)
        self.assertEqual(len(cands), 12)

    def test_a_replacement_in_the_client_is_never_preselected(self):
        """The REPACK scores exactly what the original does, and sits on the PM's
        tracker where it was grabbed — listed first by the client."""
        rows = [self._row('r', self.NEW.replace(' ', '.'), 'arvel.test'),
                self._row('o', self.OLD.replace(' ', '.'), 'arvel.test'),
                self._row('x', self.OLD.replace(' ', '.'), 'bramble.test')]
        self.assertEqual(score_release_match(self.OLD, rows[0]['name'])[0],
                         score_release_match(self.OLD, rows[1]['name'])[0])
        auto, cands = rank_trumped_candidates(rows, self.OLD, self.PM, self.NEW)
        self.assertEqual(auto['hash'], 'o')
        self.assertEqual([c['hash'] for c in cands], ['o', 'x', 'r'])
        self.assertEqual([c['replacement'] for c in cands], [False, False, True])

    def test_a_drifted_original_is_chosen_over_the_replacements_superset(self):
        """Only the REPACK holds every word of the PM's old name, so the matcher's
        subset tier alone would pick it."""
        rows = [self._row('r', self.NEW.replace(' ', '.'), 'arvel.test'),
                self._row('o', 'HALCYON.S04E01.2160p.AMZN.WEB-DL.DDP5.1.H.265-Kitsune', 'arvel.test')]
        self.assertEqual(match_trumped_torrent(rows, self.OLD)['hash'], 'r')
        auto, cands = rank_trumped_candidates(rows, self.OLD, self.PM, self.NEW)
        self.assertEqual(auto['hash'], 'o')
        self.assertEqual(cands[-1]['hash'], 'r')

    def test_the_exact_name_on_the_pm_tracker_beats_the_same_name_elsewhere(self):
        rows = [self._row('b', self.OLD, 'bramble.test'), self._row('a', self.OLD, 'arvel.test')]
        auto, cands = rank_trumped_candidates(rows, self.OLD, self.PM, self.NEW)
        self.assertEqual((auto['hash'], cands[0]['hash']), ('a', 'a'))
        self.assertTrue(cands[0]['exact'])

    def test_with_nothing_confident_the_pm_trackers_best_is_offered(self):
        rows = [self._row('b', 'HALCYON S04E01 720p HDTV x264-B', 'bramble.test'),
                self._row('a', 'HALCYON S04E01 1080p WEB h264-A', 'arvel.test')]
        auto, _ = rank_trumped_candidates(rows, self.OLD, self.PM, self.NEW)
        self.assertEqual(auto['hash'], 'a')

    LS_OLD = 'Late Summer AKA Natsu Hiro Hiro 1991 1080p BluRay Dual-Audio Opus 2.0 AV1-TiZU'
    LS_NEW = 'Late Summer AKA Natsu Hiro Hiro 1991 1080p BluRay Dual-Audio FLAC 2.0 Hi10P x264-Kametsu'

    def test_the_pm_trackers_own_spelling_is_preselected_over_the_exact_name_elsewhere(self):
        rows = [self._row('s', self.LS_OLD.replace(' ', '.'), 'sorrel.test'),
                self._row('a', '[TiZU] Late Summer (1991) (BD 1080p AV1 Opus)', 'arvel.test')]
        self.assertIsNone(match_trumped_torrent(rows[1:], self.LS_OLD), 'not a confident match')
        auto, cands = rank_trumped_candidates(rows, self.LS_OLD, self.PM, self.LS_NEW)
        self.assertEqual(auto['hash'], 'a')
        self.assertEqual([c['hash'] for c in cands], ['a', 's'])

    def test_another_group_on_the_pm_tracker_is_not_preselected_past_the_exact_name(self):
        """It scored 1.0 too while the score was capped — title, year,
        resolution and source outweighed the group — so the old equal-score
        swap to the PM's tracker picked it. It scores below 1.0 now."""
        rows = [self._row('s', self.LS_OLD.replace(' ', '.'), 'sorrel.test'),
                self._row('h', 'Late.Summer.1991.1080p.BluRay.x264-HANDJOB', 'arvel.test')]
        self.assertLess(score_release_match(self.LS_OLD, rows[1]['name'])[0], 0.8)
        auto, cands = rank_trumped_candidates(rows, self.LS_OLD, self.PM, self.LS_NEW)
        self.assertEqual(auto['hash'], 's')
        self.assertEqual(cands[0]['hash'], 'h', 'still listed first')

    def test_a_third_groups_release_is_not_named_like_the_replacement(self):
        """HANDJOB shares `x264` with the new name and not the old, which on raw
        words alone put it beside the replacement."""
        rows = [self._row('k', '[Kametsu] Late Summer (1991) (BD 1080p Hi10 FLACx2) [079DB0B4].mkv', 'arvel.test'),
                self._row('h', 'Late.Summer.1991.1080p.BluRay.x264-HANDJOB', 'tovey.org'),
                self._row('t', self.LS_OLD, 'arvel.test')]
        _, cands = rank_trumped_candidates(rows, self.LS_OLD, self.PM, self.LS_NEW)
        self.assertEqual({c['hash']: c['replacement'] for c in cands}, {'k': True, 'h': False, 't': False})

    def test_without_a_new_title_or_an_indexer_nothing_is_flagged(self):
        rows = [self._row('r', self.NEW, 'arvel.test'), self._row('o', self.OLD, 'arvel.test')]
        auto, cands = rank_trumped_candidates(rows, self.OLD)
        self.assertEqual(auto['hash'], 'o')
        self.assertFalse(any(c['replacement'] or c['pm_tracker'] for c in cands))

    def test_a_trump_that_keeps_its_name_flags_nothing(self):
        rows = [self._row('o', self.OLD, 'arvel.test')]
        auto, cands = rank_trumped_candidates(rows, self.OLD, self.PM, self.OLD)
        self.assertEqual(auto['hash'], 'o')
        self.assertFalse(cands[0]['replacement'])


class ReleaseMatchCacheTests(unittest.TestCase):
    """TR11 — features are cached by name, so what is cached must not be editable.

    A cached dict or set that any caller mutated would corrupt every later match
    in the process, silently. No caller mutates today; this keeps it that way.
    """

    NAME = "Rattlewood 1995 2160p UHD BluRay TrueHD 7.1 Atmos HDR x265-HQMUX"

    def test_the_same_name_is_parsed_once(self):
        self.assertIs(_release_match_features(self.NAME), _release_match_features(self.NAME))

    def test_cached_features_cannot_be_edited(self):
        f = _release_match_features(self.NAME)
        self.assertIsInstance(f['core'], frozenset)
        with self.assertRaises(TypeError):
            f['core'] = set()


class TrumpPMParseTests(unittest.TestCase):
    def test_standard_pm(self):
        pm = (
            "The following torrent(s) have been trumped\n\n"
            "    Rattlewood 1995 2160p UHD BluRay TrueHD 7.1 Atmos HDR x265-HQMUX\n\n"
            "and will be replaced by\n"
            "Rattlewood 1995 2160p UHD BluRay TrueHD 7.1 Atmos DV HDR x265-RandomBytes.\n\n"
            "Reason: DV/HDR replacing HDR"
        )
        old, new = parse_trump_pm(pm)
        self.assertEqual(old, ["Rattlewood 1995 2160p UHD BluRay TrueHD 7.1 Atmos HDR x265-HQMUX"])
        self.assertEqual(new, "Rattlewood 1995 2160p UHD BluRay TrueHD 7.1 Atmos DV HDR x265-RandomBytes")

    def test_dotted_names_without_and_or_reason(self):
        pm = (
            "Your torrent has been trumped\n"
            "Show.S01E01.1080p.WEB-DL.x264-OLD\n"
            "will be replaced by Show.S01E01.1080p.WEB-DL.x265-NEW"
        )
        old, new = parse_trump_pm(pm)
        self.assertEqual(old, ["Show.S01E01.1080p.WEB-DL.x264-OLD"])
        self.assertEqual(new, "Show.S01E01.1080p.WEB-DL.x265-NEW")

    def test_season_pack_lists_every_trumped_episode(self):
        # N episodes trumped by one season pack — all N old titles must be kept.
        pm = (
            "The following torrent(s) have been trumped\n\n"
            "    HALCYON S04E01 The Landing REPACK 2160p AMZN WEB-DL DD+ 5.1 H.265-Kitsune\n"
            "    HALCYON S04E02 Drift 2160p AMZN WEB-DL DD+ 5.1 H.265-Kitsune\n"
            "    HALCYON S04E03 Episode 3 2160p AMZN WEB-DL DD+ 5.1 H.265-Kitsune\n\n\n"
            "and will be replaced by\n"
            "HALCYON S04 2160p AMZN WEB-DL DD+ 5.1 H.265-Kitsune.\n\n"
            "Reason:\nSeason Pack"
        )
        old, new = parse_trump_pm(pm)
        self.assertEqual(old, [
            "HALCYON S04E01 The Landing REPACK 2160p AMZN WEB-DL DD+ 5.1 H.265-Kitsune",
            "HALCYON S04E02 Drift 2160p AMZN WEB-DL DD+ 5.1 H.265-Kitsune",
            "HALCYON S04E03 Episode 3 2160p AMZN WEB-DL DD+ 5.1 H.265-Kitsune",
        ])
        self.assertEqual(new, "HALCYON S04 2160p AMZN WEB-DL DD+ 5.1 H.265-Kitsune")

    def test_no_delimiter_returns_empty(self):
        self.assertEqual(parse_trump_pm("just some random text"), ([], ""))
        self.assertEqual(parse_trump_pm(""), ([], ""))

    def test_crlf_normalized(self):
        pm = "Trumped\r\nOld.Release-A\r\nwill be replaced by\r\nNew.Release-B."
        old, new = parse_trump_pm(pm)
        self.assertEqual(old, ["Old.Release-A"])
        self.assertEqual(new, "New.Release-B")


# Real trump PMs, pasted from the field for QA-5 (2026-09-13). All three are one
# tracker's automated template: indented old title, three blank lines, the
# delimiter on its own line, the new title with a sentence period, a "Reason:"
# block, then boilerplate. Kept verbatim, whitespace included — the layout is
# the fixture. The other delimiter phrases below are NOT yet backed by a real PM.
_FIELD_TAIL = (
    "Our system shows that you were either the uploader, a seeder or a leecher on said "
    "trumped torrent. We just wanted to let you know you can safely remove it from your client,\n"
    "and please consider seeding the replacement. It has been granted 100% FreeLeech for 7 days!\n\n"
    "THIS IS AN AUTOMATED SYSTEM MESSAGE, PLEASE DO NOT REPLY!"
)


def _field_pm(old, new, reason):
    return ("The following torrent(s) have been trumped\n\n"
            f"    {old}\n\n\n\n"
            "and will be replaced by\n"
            f"{new}.\n\n"
            f"{reason}"
            f"{_FIELD_TAIL}")


FIELD_PMS = [
    ("Outpost S12 1080p AMZN WEB-DL DD+ 5.1 H.264-RAWR",
     "Outpost S12 1080p AMZN WEB-DL DD+ 5.1 H.264-Kitsune",
     "Reason:\nInternal\n\n"),
    ("Monsoon Front 1979 Theatrical 2160p UHD BluRay TrueHD 7.1 Atmos DV HDR x265-ATELiER",
     "Monsoon Front 1979 Theatrical REPACK 2160p UHD BluRay TrueHD 7.1 Atmos DV HDR x265-ATELiER",
     "Reason:\nRepack: Removed Commentary which is intended for Redux Cut\n\n"),
    ("Reef Story 2003 2160p UHD BluRay DD+ 5.1 HDR AV1-TiZU",
     "Reef Story 2003 2160p UHD BluRay TrueHD 7.1 Atmos DV HDR x265-W4NK3R",
     "Reason:\nNo slot for AV1\n\n"),
]


class TrumpPMFieldTests(unittest.TestCase):
    """TR6 — written against real PMs (QA-5), not only the TRUMP.md example."""

    def test_real_pms_parse(self):
        for old, new, reason in FIELD_PMS:
            with self.subTest(old=old):
                self.assertEqual(parse_trump_pm(_field_pm(old, new, reason)), ([old], new))

    def test_a_pm_without_a_reason_block_stops_at_the_blank_line(self):
        """The only terminator was a literal `Reason:` line, so everything after
        the delimiter — here the tracker's own boilerplate — joined the title."""
        for old, new, _reason in FIELD_PMS:
            with self.subTest(old=old):
                self.assertEqual(parse_trump_pm(_field_pm(old, new, '')), ([old], new))

    def test_a_sign_off_on_the_next_line_is_not_part_of_the_title(self):
        pm = ("Trumped\nOld.Release-A\nwill be replaced by\nNew.Release-B.\n"
              "Please remove the old torrent within 48 hours. Thanks for seeding!")
        self.assertEqual(parse_trump_pm(pm), (["Old.Release-A"], "New.Release-B"))

    def test_a_greeting_above_the_delimiter_is_not_a_trumped_release(self):
        """With no header line every line above the delimiter became a title,
        and phase 1 ranked every torrent in the client against `Hi there,`."""
        pm = "Hi there,\nShow.S01E01.1080p-OLD\nwill be replaced by\nShow.S01E01.1080p-NEW"
        self.assertEqual(parse_trump_pm(pm), (["Show.S01E01.1080p-OLD"], "Show.S01E01.1080p-NEW"))

    def test_the_delimiter_may_carry_a_colon(self):
        pm = "Trumped\nOld.Release-A\nwill be replaced by: New.Release-B"
        self.assertEqual(parse_trump_pm(pm), (["Old.Release-A"], "New.Release-B"))

    def test_a_missing_new_title_is_not_the_reason_line(self):
        pm = "Trumped\nOld.Release-A\nwill be replaced by\n\nReason: dupe"
        self.assertEqual(parse_trump_pm(pm), (["Old.Release-A"], ""))

    def test_the_other_delimiter_phrases_in_circulation(self):
        """Not yet backed by a real PM — QA-5 stays open for these."""
        for phrase in ("has been trumped by", "has been superseded by", "superseded by",
                       "replaced with", "has been replaced by"):
            with self.subTest(phrase=phrase):
                pm = f"Your torrent\nOld.Release-A\n{phrase}\nNew.Release-B."
                self.assertEqual(parse_trump_pm(pm), (["Old.Release-A"], "New.Release-B"))


class TrumpedTorrentMatchTests(unittest.TestCase):
    def _rows(self, *names):
        return [{"name": n, "hash": n, "size": 1} for n in names]

    def test_exact_normalized_match(self):
        rows = self._rows("HALCYON.S04E01.The.Landing.REPACK.2160p.AMZN.WEB-DL.DDP5.1.H.265-Kitsune")
        m = match_trumped_torrent(rows, "HALCYON.S04E01.The.Landing.REPACK.2160p.AMZN.WEB-DL.DDP5.1.H.265-Kitsune")
        self.assertIsNotNone(m)

    def test_strong_overlap_tolerates_audio_rendering(self):
        # PM prints "DD+ 5.1"; the actual torrent says "DDP5.1" — neither exact
        # nor subset, but the overlap fallback finds it.
        rows = self._rows("HALCYON.S04E01.The.Landing.REPACK.2160p.AMZN.WEB-DL.DDP5.1.H.265-Kitsune")
        m = match_trumped_torrent(rows, "HALCYON S04E01 The Landing REPACK 2160p AMZN WEB-DL DD+ 5.1 H.265-Kitsune")
        self.assertIsNotNone(m)

    def test_never_crosses_to_a_different_episode(self):
        rows = self._rows("HALCYON.S04E02.Drift.2160p.AMZN.WEB-DL.DDP5.1.H.265-Kitsune")
        m = match_trumped_torrent(rows, "HALCYON S04E01 The Landing REPACK 2160p AMZN WEB-DL DD+ 5.1 H.265-Kitsune")
        self.assertIsNone(m)

    def test_never_crosses_to_a_different_group(self):
        # Same episode, different encode group — distinct payload, must not match.
        rows = self._rows("HALCYON.S04E01.The.Landing.2160p.AMZN.WEB-DL.DDP5.1.H.265-NTb")
        m = match_trumped_torrent(rows, "HALCYON S04E01 The Landing REPACK 2160p AMZN WEB-DL DD+ 5.1 H.265-Kitsune")
        self.assertIsNone(m)

    def test_episode_does_not_match_season_pack(self):
        rows = self._rows("HALCYON.S04.2160p.AMZN.WEB-DL.DDP5.1.H.265-Kitsune")
        m = match_trumped_torrent(rows, "HALCYON S04E01 The Landing REPACK 2160p AMZN WEB-DL DD+ 5.1 H.265-Kitsune")
        self.assertIsNone(m)

    def test_no_match_returns_none(self):
        rows = self._rows("Completely.Different.Show.S01E01.1080p-XYZ")
        self.assertIsNone(match_trumped_torrent(rows, "HALCYON S04E01 The Landing 2160p-Kitsune"))
        self.assertIsNone(match_trumped_torrent(rows, ""))

    def test_never_crosses_to_a_different_title(self):
        # Field report: two unrelated movies, same group and identical quality
        # tags. Quality tokens alone cleared the 0.6 overlap bar, so the wizard
        # offered a stranger's film for deletion. The title must gate.
        rows = self._rows("Shutters.2025.2160p.UHD.BluRay.HDR10+.DoVi.TrueHD 7.1.Atmos.x265-SPHD.mkv")
        m = match_trumped_torrent(
            rows, "The Quarrel 2026 2160p UHD BluRay TrueHD 7.1 Atmos DV HDR10+ x265-SPHD")
        self.assertIsNone(m)

    def test_never_crosses_to_a_remake_from_the_same_group(self):
        # Same title and group, years far apart — a different film.
        rows = self._rows("Tidewater.1984.2160p.UHD.BluRay.TrueHD.7.1.Atmos.x265-GRP")
        self.assertIsNone(match_trumped_torrent(
            rows, "Tidewater 2021 2160p UHD BluRay TrueHD 7.1 Atmos x265-GRP"))

    def test_year_drift_of_one_still_matches(self):
        # Premiere vs wide-release rendering — same film, must still resolve.
        rows = self._rows("Rose.Red.1937.2160p.UHD.BluRay.TrueHD.7.1.Atmos.x265-GRP")
        self.assertIsNotNone(match_trumped_torrent(
            rows, "Rose Red 1938 2160p UHD BluRay TrueHD 7.1 Atmos x265-GRP"))

    def test_a_named_group_does_not_disqualify_a_groupless_copy(self):
        # The PM names its group; the client's copy of the same payload is named
        # without one and ends in WEB-DL. That used to parse as group 'dl', and
        # a mismatched group is a hard `continue` in the overlap tier — so the
        # correct torrent was disqualified outright and the pre-selection lost.
        rows = self._rows("HALCYON.S04E01.The.Landing.2160p.AMZN.WEB-DL")
        m = match_trumped_torrent(
            rows, "HALCYON.S04E01.The.Landing.2160p.AMZN.WEB-DL.DDP5.1.H.265-Kitsune")
        self.assertIsNotNone(m)

    def test_two_groupless_names_are_not_a_group_agreement(self):
        # The quieter inverse: both sides reduce to 'ray', which scores as a
        # group *match* neither release ever declared. Different titles, so the
        # title gate must still be what decides — not a manufactured agreement.
        rows = self._rows("Shutters 2025 2160p Blu-Ray")
        self.assertIsNone(match_trumped_torrent(rows, "The Quarrel 2026 2160p Blu-Ray"))


class ReleaseGroupTagTests(unittest.TestCase):
    """A trailing hyphen is not proof of a release group."""

    def test_quality_tokens_are_not_groups(self):
        self.assertEqual(_release_group_tag("Show.S01E01.1080p.AMZN.WEB-DL"), "")
        self.assertEqual(_release_group_tag("Movie 2020 2160p Blu-Ray"), "")

    def test_real_groups_survive(self):
        self.assertEqual(_release_group_tag("A.Movie.2020-GRP"), "grp")
        self.assertEqual(
            _release_group_tag("HALCYON.S04E01.2160p.AMZN.WEB-DL.DDP5.1.H.265-Kitsune"),
            "kitsune")


class TrumpReleaseMatchTests(unittest.TestCase):
    def setUp(self):
        self.releases = [
            {"title": "Rattlewood 1995 2160p UHD BluRay TrueHD 7.1 Atmos DV HDR x265-RandomBytes",
             "indexer": "Arvel", "seeders": 12},
            {"title": "Rattlewood.1995.2160p.UHD.BluRay.x265-OTHER",
             "indexer": "Arvel", "seeders": 50},
        ]

    def test_exact_title_wins_over_seeders(self):
        # The near-match has far more seeders but the exact normalized title wins
        m = match_trump_release(
            self.releases, "Rattlewood 1995 2160p UHD BluRay TrueHD 7.1 Atmos DV HDR x265-RandomBytes")
        self.assertIsNotNone(m)
        self.assertTrue(m["title"].endswith("RandomBytes"))

    def test_dots_vs_spaces_equivalent(self):
        m = match_trump_release(
            self.releases, "Rattlewood.1995.2160p.UHD.BluRay.TrueHD.7.1.Atmos.DV.HDR.x265-RandomBytes")
        self.assertIsNotNone(m)
        self.assertTrue(m["title"].endswith("RandomBytes"))

    def test_indexer_filter(self):
        m = match_trump_release(
            self.releases, "Rattlewood 1995 2160p UHD BluRay TrueHD 7.1 Atmos DV HDR x265-RandomBytes",
            indexer="OtherTracker")
        self.assertIsNone(m)

    def test_indexer_filter_reconciles_names_like_the_rest_of_the_flow(self):
        """Indexer names are pooled across every arr, so the same tracker can
        arrive as "Arvel (API) (Prowlarr)" and "Arvel". Exact lowercase
        equality fell through to the any-indexer retry."""
        m = match_trump_release(
            self.releases, "Rattlewood 1995 2160p UHD BluRay TrueHD 7.1 Atmos DV HDR x265-RandomBytes",
            indexer="Arvel (API) (Prowlarr)")
        self.assertIsNotNone(m)

    def test_no_match_returns_none(self):
        self.assertIsNone(match_trump_release(self.releases, "Completely Different Release-XYZ"))
        self.assertIsNone(match_trump_release(self.releases, ""))

    def test_multiple_exact_picks_highest_seeders(self):
        rels = [
            {"title": "A.Movie.2020.1080p-GRP", "indexer": "X", "seeders": 3},
            {"title": "A.Movie.2020.1080p-GRP", "indexer": "Y", "seeders": 99},
        ]
        m = match_trump_release(rels, "A Movie 2020 1080p-GRP")
        self.assertEqual(m["seeders"], 99)


class TrackerIndexerMatchTests(unittest.TestCase):
    def test_arr_indexer_name_matches_tracker_host(self):
        self.assertTrue(tracker_matches_indexer("arvel.test", "Arvel (API) (Prowlarr)"))
        self.assertTrue(tracker_matches_indexer("tracker.bexley-hd.test", "Bexley-HD"))
        self.assertTrue(tracker_matches_indexer("https://hadley.test/announce", "Hadley.test (API)"))

    def test_other_trackers_do_not_match(self):
        self.assertFalse(tracker_matches_indexer("hadley.test", "Arvel (API) (Prowlarr)"))
        self.assertFalse(tracker_matches_indexer("", "Arvel"))
        self.assertFalse(tracker_matches_indexer("arvel.test", ""))

    def test_short_names_need_an_exact_key(self):
        # 3-char keys can't match by containment, or 'HD' swallows everything.
        self.assertFalse(tracker_matches_indexer("hdq.test", "HDQuarry"))
        self.assertTrue(tracker_matches_indexer("hdq.test", "HDQ (API)"))

    def test_key_normalization(self):
        self.assertEqual(indexer_key("Arvel (API) (Prowlarr)"), "arvel")
        self.assertEqual(indexer_key("arvel.test"), "arvel")
        self.assertEqual(indexer_key("https://tracker.bexley-hd.test:2053/announce"), "bexleyhd")


class AudioCodecTests(unittest.TestCase):
    def test_renderings_normalize_to_one_family(self):
        for name in ("Show DD+ 5.1", "Show DDP5.1", "Show.E-AC3.5.1", "Show EAC3"):
            self.assertEqual(_audio_codec(name), 'ddp', name)
        self.assertEqual(_audio_codec("Show TrueHD 7.1 Atmos"), 'truehd')
        self.assertEqual(_audio_codec("Show DTS-HD MA 5.1"), 'dtshd')
        self.assertEqual(_audio_codec("Show DTS 5.1"), 'dts')
        self.assertEqual(_audio_codec("Show x265 no audio"), '')


class RankReleaseMatchesTests(unittest.TestCase):
    def _rows(self, *names):
        return [{"name": n, "hash": n, "size": 1, "seeders": 0} for n in names]

    def test_exact_match_scores_top(self):
        rows = self._rows(
            "HALCYON.S04E01.The.Landing.REPACK.2160p.AMZN.WEB-DL.DDP5.1.H.265-Kitsune",
            "Completely.Different.Show.S01E01.1080p-XYZ",
        )
        ranked = rank_release_matches(
            rows, "HALCYON S04E01 The Landing REPACK 2160p AMZN WEB-DL DD+ 5.1 H.265-Kitsune", "name")
        self.assertTrue(ranked[0]["name"].startswith("HALCYON.S04E01"))
        self.assertEqual(ranked[0]["match_score"], 1.0)

    def test_audio_rendering_does_not_break_the_top_match(self):
        # PM prints "DD+ 5.1"; torrent says "DDP5.1" — still the #1 candidate.
        rows = self._rows("HALCYON.S04E01.The.Landing.REPACK.2160p.AMZN.WEB-DL.DDP5.1.H.265-Kitsune")
        ranked = rank_release_matches(
            rows, "HALCYON S04E01 The Landing REPACK 2160p AMZN WEB-DL DD+ 5.1 H.265-Kitsune", "name")
        self.assertEqual(ranked[0]["match"]["audio"], "same")
        self.assertEqual(ranked[0]["match"]["anchor"], "same")

    def test_codec_notation_difference_does_not_penalize_title(self):
        # PM writes "H.265", torrent writes "x265" — title core must still match.
        score, brk = score_release_match(
            "Movie 2020 2160p BluRay H.265-GRP", "Movie 2020 2160p BluRay x265-GRP")
        self.assertEqual(brk["title"], "same")

    def test_different_episode_is_kept_out_of_the_top(self):
        rows = self._rows(
            "HALCYON.S04E01.The.Landing.2160p.AMZN.WEB-DL.DDP5.1.H.265-Kitsune",
            "HALCYON.S04E02.Drift.2160p.AMZN.WEB-DL.DDP5.1.H.265-Kitsune",
        )
        ranked = rank_release_matches(
            rows, "HALCYON S04E01 The Landing 2160p AMZN WEB-DL DD+ 5.1 H.265-Kitsune",
            "name", min_score=0.2)
        self.assertTrue(ranked[0]["name"].startswith("HALCYON.S04E01"))
        self.assertTrue(all("S04E02" not in r["name"] for r in ranked))

    def test_symbol_quality_token_is_not_a_title_word(self):
        # 'HDR10+' kept its '+', missed the quality-noise set, and became a
        # shared *title* token — one junk word was enough to clear the gate.
        score, brk = score_release_match(
            "The Quarrel 2026 2160p UHD BluRay TrueHD 7.1 Atmos DV HDR10+ x265-SPHD",
            "Shutters.2025.2160p.UHD.BluRay.HDR10+.DoVi.TrueHD 7.1.Atmos.x265-SPHD.mkv")
        self.assertEqual(score, 0.0)
        self.assertEqual(brk["title"], "diff")

    def test_unrelated_title_is_dropped_from_the_candidate_list(self):
        rows = self._rows("Shutters.2025.2160p.UHD.BluRay.HDR10+.DoVi.TrueHD 7.1.Atmos.x265-SPHD.mkv")
        ranked = rank_release_matches(
            rows, "The Quarrel 2026 2160p UHD BluRay TrueHD 7.1 Atmos DV HDR10+ x265-SPHD", "name")
        self.assertEqual(ranked, [])

    def test_same_title_other_quality_still_surfaces(self):
        # Same movie/year, different encode — a genuine title match, so it shows
        # (ranked lower via the quality diffs), letting the user vet it.
        rows = self._rows("Rattlewood.1995.1080p.BluRay.DTS.x264-GRP")
        ranked = rank_release_matches(
            rows, "Rattlewood 1995 2160p UHD BluRay TrueHD Atmos DV HDR x265-RandomBytes", "name")
        self.assertEqual(len(ranked), 1)

    def test_unrelated_titles_drop_out(self):
        rows = self._rows("Totally.Unrelated.Movie.2001.1080p-ABC")
        ranked = rank_release_matches(rows, "Rattlewood 1995 2160p BluRay x265-XYZ", "name")
        self.assertEqual(ranked, [])

    def test_unrelated_title_with_matching_quality_is_excluded(self):
        # The screenshot bug: quality (1080p WEB-DL) agrees but the titles have
        # nothing in common — must NOT be offered as a match.
        rows = self._rows(
            "Current.2019.1080p.WEB-DL.ARTE.AAC.H264.AYAKO.mkv",
            "Glowworm.2021.1080p.iP.WEB-DL.H264.AAC2.0.SNAKE.mkv",
        )
        ranked = rank_release_matches(
            rows, "Fixation 2026 Director's Cut 1080p AMZN WEB-DL DD+ 5.1 H.264-KyoGo", "name")
        self.assertEqual(ranked, [])

    def test_real_title_matches_despite_edition_and_audio_rendering(self):
        # Same title/year; PM has "Director's Cut" + "DD+", torrent has neither
        # spelled the same — still the match.
        rows = self._rows("Fixation.2026.1080p.AMZN.WEB-DL.DDP5.1.H.264-KyoGo")
        ranked = rank_release_matches(
            rows, "Fixation 2026 Director's Cut 1080p AMZN WEB-DL DD+ 5.1 H.264-KyoGo", "name")
        self.assertEqual(len(ranked), 1)
        self.assertEqual(ranked[0]["match"]["title"], "same")

    def test_year_gate_blocks_remakes(self):
        rows = self._rows("Fixation.1976.1080p.BluRay.x264-OLD")
        ranked = rank_release_matches(
            rows, "Fixation 2026 1080p WEB-DL DD+ 5.1 H.264-KyoGo", "name")
        self.assertEqual(ranked, [])

    def test_year_off_by_one_is_the_same_film(self):
        # Real trump: the PM says 1938, Arvel's API renders the same release as
        # 1937 (premiere vs wide-release year) plus a .mkv file-name suffix.
        # Must rank first — flagged 'partial' on year, not disqualified.
        rows = self._rows(
            "Rose.Red.and.the.Seven.Ravens.1937.Hybrid.2160p.BluRay.DD.1.0.DV.HDR10.x265-Softboat.mkv",
            "Rose Red and the Seven Ravens 1938 2160p BluRay HDR10 DDP 7 1 x265-edge2020",
        )
        ranked = rank_release_matches(
            rows, "Rose Red and the Seven Ravens 1938 Hybrid 2160p UHD BluRay DD 1.0 DV HDR x265-Softboat",
            "name")
        self.assertTrue(ranked[0]["name"].endswith("Softboat.mkv"))
        self.assertEqual(ranked[0]["match"]["year"], "partial")
        # .mkv is not a title word — the cores are identical despite the suffix
        self.assertEqual(ranked[0]["match"]["title"], "same")

    def test_exact_year_outranks_off_by_one_twin(self):
        rows = self._rows(
            "A.Movie.2019.1080p.WEB-DL.DDP5.1.H.264-GRP",
            "A.Movie.2020.1080p.WEB-DL.DDP5.1.H.264-GRP",
        )
        ranked = rank_release_matches(
            rows, "A Movie 2020 1080p WEB-DL DD+ 5.1 H.264-GRP", "name")
        self.assertEqual(len(ranked), 2)
        self.assertIn("2020", ranked[0]["name"])
        self.assertEqual(ranked[0]["match"]["year"], "same")
        self.assertEqual(ranked[1]["match"]["year"], "partial")

    def test_a_field_that_differs_is_never_a_full_score(self):
        """The sum was capped at 1.0, and an identical title alone is 1.0, so
        the same film at another resolution from the same group read 100%
        beside its RES✗ — as did nearly every same-title release."""
        q = "Rattlewood 1995 1080p BluRay DTS x264-GRP"
        self.assertEqual(score_release_match(q, "Rattlewood.1995.1080p.BluRay.DTS.x264-GRP.mkv")[0], 1.0)
        for name, key in (("Rattlewood.1995.720p.BluRay.DTS.x264-GRP.mkv", "res"),
                          ("Rattlewood.1995.1080p.WEB-DL.DTS.x264-GRP.mkv", "source"),
                          ("Rattlewood.1995.1080p.BluRay.DTS.x264-OTHER.mkv", "group"),
                          ("Rattlewood.1995.1080p.BluRay.FLAC.x264-GRP.mkv", "audio")):
            score, brk = score_release_match(q, name)
            self.assertEqual(brk[key], "diff", name)
            self.assertLess(score, 1.0, name)
        s720, _ = score_release_match(q, "Rattlewood.1995.720p.BluRay.DTS.x264-GRP.mkv")
        self.assertLess(s720, 0.8, "a resolution that differs isn't shown green")
        worst, _ = score_release_match(q, "Rattlewood.1995.2160p.WEB-DL.FLAC.x265-OTHER.mkv")
        self.assertLess(worst, 0.5, "the same title in another encode on every count is shown red")

    def test_a_field_one_name_doesnt_state_neither_helps_nor_hurts(self):
        q = "Rattlewood 1995 1080p BluRay DTS x264-GRP"
        self.assertEqual(score_release_match(q, "Rattlewood.1995.1080p.BluRay")[0], 1.0)
        self.assertEqual(score_release_match("Rattlewood 1995", "Rattlewood.1995.720p.BluRay.x264-GRP")[0], 1.0)


class TitleSoftMatchTests(unittest.TestCase):
    def test_stray_season_token_still_matches_series(self):
        # The step-4 bug: parsed new title keeps "S01"; the series has none.
        self.assertEqual(
            title_soft_match("The Paper Kite Rides Again S01",
                             "The Paper Kite Rides Again"), 1.0)

    def test_unrelated_titles_score_zero(self):
        self.assertEqual(title_soft_match("Fixation", "The Paper Kite"), 0.0)

    def test_empty_is_safe(self):
        self.assertEqual(title_soft_match("", "Anything"), 0.0)
        self.assertEqual(title_soft_match("2160p 1080p", "Anything"), 0.0)

    def test_a_different_or_missing_hdr_is_never_a_full_score(self):
        """TR30 — DV alone read as DV HDR, and no HDR at all as not stated, so
        both scored 100% beside the release the PM named."""
        name = 'The Paper Lantern 2024 2160p NF WEB-DL DDP5.1 {} H.265-GRP'.format
        for a, b in (('DV HDR', 'DV'), ('DV HDR', ''), ('DV HDR', 'HDR'), ('HDR', ''),
                     ('DV HDR', 'DV HDR10+'), ('HDR10', 'HDR10+'), ('HDR', 'HLG')):
            for q, c in ((a, b), (b, a)):
                score, brk = score_release_match(name(q), name(c))
                self.assertLess(round(score, 3), 1.0, (q, c))
                self.assertEqual(brk['hdr'], 'diff', (q, c))
        for a, b in (('DV HDR', 'DV.HDR10'), ('DV HDR', 'HDR DoVi'), ('DV HDR10+', 'DV HDR10P'),
                     ('HDR10+', 'HDR10Plus'), ('DV', 'Dolby Vision')):
            score, brk = score_release_match(name(a), name(b))
            self.assertEqual((round(score, 3), brk['hdr']), (1.0, 'same'), (a, b))
        score, brk = score_release_match(name(''), name('SDR'))
        self.assertEqual((round(score, 3), brk['hdr']), (1.0, ''))

    def test_hdr_difference_is_reported(self):
        # The classic trump: same encode chain, HDR → DV. Breakdown must flag it.
        score, brk = score_release_match(
            "Rattlewood 1995 2160p UHD BluRay TrueHD Atmos HDR x265-HQMUX",
            "Rattlewood 1995 2160p UHD BluRay TrueHD Atmos DV HDR x265-RandomBytes")
        self.assertEqual(brk["hdr"], "diff")
        self.assertEqual(brk["group"], "diff")
        self.assertEqual(brk["title"], "same")


class MetadataBlockNameTests(unittest.TestCase):
    """TR26 — a tracker that names a release `Title (Year) (…metadata… - Encoder
    GRP)`. The PM spells the same release scene-style, and the encoder, the
    language and the group were title words, so a one-word title shared 1 of 4
    words, under the gate, and the page found no torrent."""

    PM = 'Lantern 1962 2160p UHD BluRay DD+ 5.1 DV HDR x265-GRP'
    NEW = 'Lantern 1962 Hybrid 2160p UHD BluRay FLAC 1.0 DV HDR10+ x265-OTHER'
    CLIENT = 'Lantern (1962) (2160p UHD BluRay x265 DV HDR DDP 5.1 English - Wisp GRP).mkv'

    def test_the_clients_name_is_the_pms_release(self):
        score, brk = score_release_match(self.PM, self.CLIENT)
        self.assertEqual(score, 1.0)
        self.assertEqual((brk['title'], brk['group']), ('same', 'same'))

    def test_step_three_finds_and_preselects_it(self):
        rows = [{'hash': 'a', 'name': self.CLIENT, 'tracker': 'arvel.test'},
                # Another film, same year and same encoder: the metadata words
                # are no longer shared title words.
                {'hash': 'b', 'name': 'Quiet Harbour (1962) (2160p UHD BluRay x265 DV HDR DDP 5.1 English - Wisp GRP).mkv',
                 'tracker': 'arvel.test'}]
        auto, cands = rank_trumped_candidates(rows, self.PM, 'Arvel (API) (Prowlarr)', self.NEW)
        self.assertEqual(auto and auto['hash'], 'a')
        self.assertEqual([c['hash'] for c in cands], ['a'])

    def test_the_group_is_the_last_word_after_the_dash(self):
        self.assertEqual(_release_group_tag(self.CLIENT), 'grp')
        self.assertEqual(_release_group_tag('Hollow Lantern (1962) (1080p WEB-DL H265 DDP 5.1 English - GRP)'), 'grp')
        self.assertEqual(_release_group_tag('Hollow Lantern (1962) (1080p BluRay x265 10bit Wisp)'), '',
                         'no dash in the block, no group')
        self.assertEqual(_release_group_tag('Hollow Lantern (1962) (1080p BluRay x265 DDP 5.1 - English)'), 'english',
                         'only quality words are refused')
        self.assertEqual(_release_group_tag('Hollow Lantern (Director - Cut Edition)'), '',
                         'a block with no resolution or source is not metadata')
        self.assertEqual(app._display_group(self.CLIENT), 'GRP')

    def test_the_block_ends_the_title(self):
        def core(name):
            return _release_match_features(name)['core']
        self.assertEqual(core(self.CLIENT), {'lantern'})
        self.assertEqual(core('Hollow Lantern (1962) (1080p WEBRip x265 10bit EAC3 2.0 - Wisp)[TAG].mkv'),
                         {'hollow', 'lantern'}, 'a tag after the block is not a title word')
        self.assertEqual(core('Hollow Lantern (1962) S02 (2160p WEB-DL H265 DDP 5.1 English - GRP) [REPACK]'),
                         {'hollow', 'lantern'})
        self.assertEqual(core('(500) Lanterns (1962) Theatrical (1080p BluRay x265 - Wisp GRP)'),
                         {'500', 'lanterns', 'theatrical'}, 'a block with no metadata stays title')
        self.assertEqual(core('[1080p] Hollow Lantern 1962'), {'hollow', 'lantern'},
                         'a leading block is skipped, not the cut')
        self.assertEqual(core('(Hollow Lantern 1962 1080p BluRay x265-GRP)'), {'hollow', 'lantern'},
                         'a name that is all one block keeps its title')


class NormalizeReleaseNameTests(unittest.TestCase):
    def test_normalization(self):
        self.assertEqual(_norm_release_name("Show.S01E01.WEB-DL"), "show s01e01 web-dl")
        self.assertEqual(_norm_release_name("A__B  C"), "a b c")


class TrumpSeedFileListRuleTests(unittest.TestCase):
    """Phase 2 must refuse a seed whose file list could not be read.

    `fetch_torrent_file_paths` now answers `None` for "could not ask" and `[]`
    for "the client says there are none" (it returned `[]` for both until the
    R1 pass, documented as deliberate). Either way the seed has no usable paths,
    and `_cross_seed_group` tests siblings against the seed's paths — so an
    unusable one short-circuits every test and the group collapses to the seed
    alone. `execute` then deletes that torrent's files while its cross-seed
    siblings stay registered and keep seeding on top of the hole. A smaller
    group is not a degraded answer here, it is a wrong one. Both spellings are
    exercised below.
    """

    ROWS = [
        {'hash': 'aaa', 'name': 'Rel.1080p.WEB-DL-GRP', 'size': 100,
         'tracker': 't1', 'instance_id': 1, 'instance_name': 'main'},
        {'hash': 'bbb', 'name': 'Rel.1080p.WEB-DL-GRP', 'size': 100,
         'tracker': 't2', 'instance_id': 1, 'instance_name': 'main'},
        {'hash': 'ccc', 'name': 'Rel.1080p.WEB-DL-GRP', 'size': 100,
         'tracker': 't3', 'instance_id': 1, 'instance_name': 'main'},
    ]

    def _resolve(self, paths_map):
        # Registration-keyed since S05; these rows all sit on instance 1.
        paths_map = {app.sources.registration_key(1, h): v for h, v in paths_map.items()}
        with patch.object(app, 'db_load_config', return_value={}), \
             patch.object(app.sources, 'list_torrents', return_value=list(self.ROWS)), \
             patch.object(app.sources, 'fetch_torrent_file_paths', return_value=paths_map), \
             patch.object(app.sources, 'fetch_torrent_details', return_value={}):
            return app.app.test_client().post('/api/workflows/trump/resolve_group', json={
                'old_titles': ['Rel.1080p.WEB-DL-GRP'], 'seed_hashes': ['aaa']})

    def test_healthy_lookup_resolves_the_whole_group(self):
        resp = self._resolve({'aaa': ['j.mkv'], 'bbb': ['j.mkv'], 'ccc': ['j.mkv']})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body['status'], 'success')
        self.assertEqual(sorted(t['hash'] for t in body['torrents']), ['aaa', 'bbb', 'ccc'])

    def test_an_unreadable_seed_refuses_instead_of_returning_one_torrent(self):
        resp = self._resolve({'aaa': [], 'bbb': ['j.mkv'], 'ccc': ['j.mkv']})
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.get_json()['status'], 'error')

    def test_a_seed_whose_listing_failed_refuses(self):
        """The `None` spelling — the source layer could not ask at all."""
        resp = self._resolve({'aaa': None, 'bbb': ['j.mkv'], 'ccc': ['j.mkv']})
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.get_json()['status'], 'error')

    def test_an_unreadable_candidate_does_not_refuse_but_is_reported(self):
        """A candidate whose list is unknown only narrows the group, so it must
        not fail the request — and since Phase 7 it must not pass as a confident
        answer either (TR1c). The two spellings resolve differently, on purpose:
        `None` ("could not ask") marks the group `partial`; `[]` ("the client
        says there are none") does not, because a torrent holding no files has
        nothing on disk to share or to lose."""
        resp = self._resolve({'aaa': ['j.mkv'], 'bbb': ['j.mkv'], 'ccc': None})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(sorted(t['hash'] for t in body['torrents']), ['aaa', 'bbb'])
        self.assertTrue(body['partial'])
        self.assertEqual(body['unknown_listings'], 1)

        resp = self._resolve({'aaa': ['j.mkv'], 'bbb': ['j.mkv'], 'ccc': []})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(sorted(t['hash'] for t in body['torrents']), ['aaa', 'bbb'])
        self.assertFalse(body['partial'])
        self.assertEqual(body['unknown_listings'], 0)


if __name__ == "__main__":
    unittest.main()
