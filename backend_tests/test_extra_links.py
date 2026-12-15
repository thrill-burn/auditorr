"""Extra links (2026-12-14): a library file an arr holds, at a second library
path no arr holds.

One record stands for an inode, named after the first library path the walk
reached, so a second path went nowhere: a movie hardlinked into a folder named
for another film, which a media server lists as that film, showed nowhere in
auditorr. The scan names the record after the arr's path and lists the others
(`extra_links`), only on a whole answer from every arr (R1), skipping a path a
rule excludes. Every test runs the real walk and `_assemble_records`, and the
naming tests run once with each path as the arr's, so whichever order the
filesystem lists the folders in, one of them names a record after a path the
walk reached second.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import arr
import audit
from exclusions import compile_exclusions
from media_server_exclusions import expand_exclusion_patterns

FILM = 'movies/Film (1994)/Film.1994.2160p.mkv'
STRAY = 'movies/Film (2019)/Film.1994.2160p.mkv'


def _scan(tmp_path, held, *, seeded=True, patterns=(), arrs=True, copy=False, spell=str):
    """The walk and the assemble over a library holding FILM and its second
    link STRAY (and, with `copy`, an unlinked copy of it), with the arrs
    holding `held`. Returns (torrent records, library records, counts)."""
    media, torrents = tmp_path / 'media', tmp_path / 'torrents'
    data = b'f' * 4096
    (media / FILM).parent.mkdir(parents=True)
    (media / FILM).write_bytes(data)
    (media / STRAY).parent.mkdir(parents=True)
    os.link(media / FILM, media / STRAY)
    (media / 'movies/Other (2001)').mkdir(parents=True)
    (media / 'movies/Other (2001)/Other.mkv').write_bytes(b'o' * 512)
    if copy:
        (media / 'movies/Copy').mkdir(parents=True)
        (media / 'movies/Copy/Film.copy.mkv').write_bytes(data)
    (torrents / 'radarr').mkdir(parents=True)
    if seeded:
        os.link(media / FILM, torrents / 'radarr/Film.mkv')
    managed = arr.ManagedPaths(arr.media_path_key(os.path.join(str(media), r))
                               for r in list(held) + ['movies/Other (2001)/Other.mkv'])
    expanded = expand_exclusion_patterns({'EXCLUSION_PATTERNS': list(patterns)})
    compiled = compile_exclusions(expanded)
    (media / 'x').mkdir()
    root = spell(media)
    inode_map = {}
    tko, _, _, _ = audit._walk_directory(str(torrents), 'Torrent', inode_map, {}, 0, 0,
                                         exclusion_patterns=expanded, compiled_exclusions=compiled)
    mko, _, _, _ = audit._walk_directory(root, 'Media', inode_map, {}, 0, 0,
                                         exclusion_patterns=expanded, compiled_exclusions=compiled)
    counts = {'unmanaged': 0, 'extra_links': 0}
    dup = audit._build_duplicate_map(inode_map) if copy else {}
    tor, lib = audit._assemble_records(
        tko, mko, inode_map, dup, compiled_exclusions=compiled,
        unmanaged=audit.unmanaged_test(managed, root) if arrs else None, counts=counts)
    return tor, lib, counts, root


def _rel(p):
    return os.path.normpath(p).replace('\\', '/')


def _full(root, rel):
    return os.path.join(root, rel)


def _film(lib):
    """The one record for FILM's inode."""
    rows = [f for f in lib if 'Film.1994' in f['path']]
    assert len(rows) == 1
    return rows[0]


@pytest.mark.parametrize('held, other', [(FILM, STRAY), (STRAY, FILM)])
def test_the_record_is_named_after_the_arrs_path_and_lists_the_other(tmp_path, held, other):
    tor, lib, counts, root = _scan(tmp_path, [held])
    f = _film(lib)
    assert _rel(f['path']) == held
    assert [_rel(p) for p in f['extra_links']] == [_rel(_full(root, other))]
    assert counts['extra_links'] == 1
    assert not f['excluded']
    # The torrent record still names both library paths, as it did.
    t = [r for r in tor if r['path'].endswith('Film.mkv')][0]
    assert sorted(_rel(p) for p in t['linked_paths']) == sorted(
        _rel(_full(root, r)) for r in (FILM, STRAY))
    # A file at one path carries nothing new.
    assert all('extra_links' not in r for r in lib if r is not f)


@pytest.mark.parametrize('held', [FILM, STRAY])
def test_an_unseeded_file_loses_the_stamp_its_stray_path_earned(tmp_path, held):
    """With no torrent, the record is Unmanaged if named after the stray path.
    Named after the arr's, it isn't, and the count says so."""
    _, lib, counts, _ = _scan(tmp_path, [held], seeded=False)
    f = _film(lib)
    assert _rel(f['path']) == held
    assert 'unmanaged' not in f
    assert counts == {'unmanaged': 0, 'extra_links': 1}
    assert len(f['extra_links']) == 1


@pytest.mark.parametrize('held', [FILM, STRAY])
def test_a_second_path_a_rule_covers_is_not_listed(tmp_path, held):
    """How a deliberate second folder (a curated library of hardlinks) is kept
    off the list."""
    stray_folder = (STRAY if held == FILM else FILM).rsplit('/', 1)[0]
    _, lib, counts, _ = _scan(tmp_path, [held], patterns=[f'contains:{stray_folder.split("/")[1]}'])
    f = _film(lib)
    assert _rel(f['path']) == held
    assert not f['excluded']
    assert 'extra_links' not in f
    assert counts['extra_links'] == 0


@pytest.mark.parametrize('held', [FILM, STRAY])
def test_an_excluded_arr_path_excludes_the_record_and_lists_nothing(tmp_path, held):
    """Whether an exclusion hides the arr's file no longer depends on which path
    the walk reached first."""
    _, lib, counts, _ = _scan(tmp_path, [held], patterns=[f'contains:{held.split("/")[1]}'])
    f = _film(lib)
    assert _rel(f['path']) == held
    assert f['excluded']
    assert 'extra_links' not in f
    assert counts['extra_links'] == 0


def test_nothing_without_a_whole_answer_from_the_arrs(tmp_path):
    _, lib, counts, _ = _scan(tmp_path, [FILM], arrs=False)
    f = _film(lib)
    assert 'extra_links' not in f
    assert counts == {'unmanaged': 0, 'extra_links': 0}


def test_every_path_an_arrs_lists_nothing(tmp_path):
    """Two arrs (a 4K and a 1080p Radarr) may share a file."""
    _, lib, counts, _ = _scan(tmp_path, [FILM, STRAY])
    assert 'extra_links' not in _film(lib)
    assert counts['extra_links'] == 0


def test_no_path_an_arrs_is_unmanaged_and_lists_nothing(tmp_path):
    _, lib, counts, _ = _scan(tmp_path, [], seeded=False)
    f = _film(lib)
    assert f.get('unmanaged') is True
    assert 'extra_links' not in f
    assert counts == {'unmanaged': 1, 'extra_links': 0}


@pytest.mark.parametrize('held, other', [(FILM, STRAY), (STRAY, FILM)])
def test_dedupe_paths_follow_the_record_s_name(tmp_path, held, other):
    """A record's `dedupe_paths` are its own tree's other paths (DEDUPE F18):
    never the path it's named after."""
    _, lib, _, root = _scan(tmp_path, [held, 'movies/Copy/Film.copy.mkv'], seeded=False, copy=True)
    f = _film(lib)
    assert _rel(f['path']) == held
    assert f['duplicate_paths']
    assert [_rel(p) for p in f['dedupe_paths']] == [_rel(_full(root, other))]


def test_the_count_rides_the_details_and_a_config_save():
    assert 'extra_link_count' in audit.SCAN_ONLY_DETAILS


def test_the_test_carries_its_root():
    assert audit.unmanaged_test(arr.ManagedPaths([]), '/data/media').root == '/data/media'


# The root as a user may spell MEDIA_PATH: the relative paths are cut off the
# walk's full paths, so they must be the walk's own whatever the spelling.
SPELLINGS = [str, lambda m: str(m) + '/', lambda m: str(m) + '//', lambda m: os.path.join(str(m), '.'),
             lambda m: os.path.join(str(m), 'x', '..')]


@pytest.mark.parametrize('spell', SPELLINGS)
@pytest.mark.parametrize('held, other', [(FILM, STRAY), (STRAY, FILM)])
def test_any_spelling_of_the_root_names_the_same_paths(tmp_path, spell, held, other):
    _, lib, counts, root = _scan(tmp_path, [held], spell=spell)
    f = _film(lib)
    assert _rel(f['path']) == held
    assert [_rel(p) for p in f['extra_links']] == [_rel(_full(root, other))]
    assert counts['extra_links'] == 1
