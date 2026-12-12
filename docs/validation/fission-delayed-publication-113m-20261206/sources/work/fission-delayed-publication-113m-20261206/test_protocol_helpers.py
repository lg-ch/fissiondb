"""Independent boundary and interrupted-publication checks; no native workload."""
import importlib.util
import json
from pathlib import Path
import pytest

SPEC = importlib.util.spec_from_file_location('delayed_protocol_helpers', Path(__file__).with_name('protocol_helpers.py'))
helpers = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helpers)


def test_exact_arrival_boundary_and_final_offer_cap():
    start = 10_000_000_000
    assert helpers.offered_count(start-1, start, 1000, 262144) == 0
    assert helpers.offered_count(start+999_999, start, 1000, 262144) == 0
    assert helpers.offered_count(start+1_000_000, start, 1000, 262144) == 1
    assert helpers.offered_count(start+256_000_000-1, start, 1000, 262144) == 255
    assert helpers.offered_count(start+256_000_000, start, 1000, 262144) == 256
    assert helpers.offered_count(start+900_000_000_000, start, 1000, 262144) == 262144
    assert helpers.arrival_ns(0,start,1000) == start+1_000_000
    assert helpers.arrival_ns(255,start,1000) == start+256_000_000
    assert helpers.arrival_ns(262143,start,1000) == start+262_144_000_000


def test_offered_input_keeps_growing_during_blocked_ack():
    start = 10_000_000_000
    a = helpers.backlog(start+1_000_000_000,start,1000,262144,256,0)
    b = helpers.backlog(start+3_000_000_000,start,1000,262144,256,0)
    assert (a['offered'],b['offered']) == (1000,3000)
    assert (a['not_acknowledged'],b['not_acknowledged']) == (744,2744)
    assert (a['not_visible'],b['not_visible']) == (1000,3000)
    assert b['oldest_unacknowledged_age_seconds'] == pytest.approx(2.743)
    assert b['oldest_not_visible_age_seconds'] == pytest.approx(2.999)
    c = helpers.backlog(start+4_000_000_000,start,1000,262144,4000,2048)
    assert c['not_acknowledged'] == 0 and c['oldest_unacknowledged_age_seconds'] == 0
    assert c['not_visible'] == 1952 and c['oldest_not_visible_age_seconds'] == pytest.approx(1.951)


@pytest.mark.parametrize('ack,visible',[(1001,0),(500,501),(-1,0),(10,-1)])
def test_invalid_ack_or_visibility_prefix_refused(ack,visible):
    with pytest.raises(AssertionError):
        helpers.backlog(1_000_000_000,0,1000,262144,ack,visible)


def test_current_changes_only_after_complete_json_written(tmp_path,monkeypatch):
    path = tmp_path/'CURRENT.json'
    helpers.publish(path,{'generation':1})
    original_replace = helpers.os.replace
    observed = []
    def checked_replace(source,destination):
        assert json.loads(path.read_text()) == {'generation':1}
        assert json.loads(Path(source).read_text()) == {'generation':2,'count':65536}
        observed.append(True)
        original_replace(source,destination)
    monkeypatch.setattr(helpers.os,'replace',checked_replace)
    helpers.publish(path,{'generation':2,'count':65536},replace=True)
    assert observed == [True]
    assert json.loads(path.read_text()) == {'generation':2,'count':65536}
    assert not (tmp_path/'.CURRENT.json.tmp').exists()


def test_failure_before_current_replace_preserves_old_and_staging(tmp_path,monkeypatch):
    path = tmp_path/'CURRENT.json'
    helpers.publish(path,{'generation':1})
    before = path.read_bytes()
    def failed_replace(*args):
        raise OSError('injected pre-switch interruption')
    monkeypatch.setattr(helpers.os,'replace',failed_replace)
    with pytest.raises(OSError,match='pre-switch'):
        helpers.publish(path,{'generation':2},replace=True)
    assert path.read_bytes() == before
    assert json.loads((tmp_path/'.CURRENT.json.tmp').read_text()) == {'generation':2}
    with pytest.raises(FileExistsError):
        helpers.publish(path,{'generation':3},replace=True)
    assert path.read_bytes() == before


def test_failure_after_replace_leaves_complete_new_current_without_success(tmp_path,monkeypatch):
    path = tmp_path/'CURRENT.json'
    helpers.publish(path,{'generation':1})
    def fail_directory_sync(*args):
        raise OSError('injected directory fsync failure')
    monkeypatch.setattr(helpers,'sync_directory',fail_directory_sync)
    with pytest.raises(OSError,match='fsync'):
        helpers.publish(path,{'generation':2,'count':65536},replace=True)
    assert json.loads(path.read_text()) == {'generation':2,'count':65536}
    assert not (tmp_path/'.CURRENT.json.tmp').exists()


def test_new_artifact_never_overwrites_existing_proof(tmp_path):
    path = tmp_path/'manifest.json'
    helpers.publish(path,{'generation':1})
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        helpers.publish(path,{'generation':2})
    assert path.read_bytes() == before
    assert json.loads((tmp_path/'.manifest.json.tmp').read_text()) == {'generation':2}
