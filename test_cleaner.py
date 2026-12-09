"""
Base level cleaner tests
- test_record_liveness_tracks_current_block_pointer:
    An overwritten data record is stale; the current one is live.

- test_clean_segment_preserves_live_data_after_reopen:
    Cleaning a segment containing current data relocates it safely.

- test_cleaning_does_not_resurrect_overwritten_data:
    Cleaning a segment with an obsolete block must not restore it.

- test_cleaning_preserves_directory_lookup:
    Cleaning a segment containing directory data preserves its entry.

- test_segment_live_bytes_excludes_overwritten_data:
    Live-byte accounting excludes an overwritten data record.

- test_greedy_selects_segment_with_fewest_live_bytes:
    Greedy selects the eligible segment with the smallest live-byte count.

- test_greedy_does_not_select_active_segment:
    Greedy skips the active segment even when it has the fewest live bytes.

- test_cost_benefit_prefers_old_segment_with_good_reclaim_ratio:
    Cost-benefit considers both utilization and age, not just live bytes.

- test_clean_dispatches_to_selected_policy_victim:
    clean() passes the chosen victim to clean_segments().
"""

import pytest
from lfs import *


def make_block(value: int) -> bytes:
    return bytes([value]) * BLOCK_SIZE


def create_file_with_block(log: LFS_Log, name: str, value: int) -> int:
    log.creat(ROOT_INUM, LFS_REGULAR_FILE, name)
    inum = log.lookup(ROOT_INUM, name)
    log.write(inum, make_block(value), 0)
    return inum


def current_block_address(log: LFS_Log, inum: int, block: int = 0) -> int:
    return log._load_inode(inum).blockaddr[block]


def segment_index_for_address(address: int) -> int:
    return (address - LOG_START) // SEGMENT_SIZE


def test_record_liveness_tracks_current_block_pointer(tmp_path):
    """An overwritten data record is stale; the current one is live."""
    path = tmp_path / "liveness.log"
    log = LFS_Log(str(path))

    inum = create_file_with_block(log, "testfile.bin", 0x11)
    old_address = current_block_address(log, inum)

    log.write(inum, make_block(0x22), 0)
    new_address = current_block_address(log, inum)

    assert old_address != new_address

    old_record = {
        "record_type": LFS_RECORD_DATA,
        "inode_num": inum,
        "block_num": 0,
        "address": old_address,
    }
    new_record = {
        "record_type": LFS_RECORD_DATA,
        "inode_num": inum,
        "block_num": 0,
        "address": new_address,
    }

    assert not log._record_is_live(old_record)
    assert log._record_is_live(new_record)

    log._close()


def test_clean_segment_preserves_live_data_after_reopen(tmp_path):
    """Cleaning a segment containing current data relocates it safely."""
    path = tmp_path / "clean-live-data.log"
    log = LFS_Log(str(path))

    inum = create_file_with_block(log, "testfile.bin", 0x33)
    old_address = current_block_address(log, inum)
    victim = segment_index_for_address(old_address)

    assert log.read(inum, 0) == make_block(0x33)

    log.clean_segments([victim])

    new_address = current_block_address(log, inum)
    assert new_address != old_address
    assert log.read(inum, 0) == make_block(0x33)

    log._close()

    reopened = LFS_Log(str(path))
    reopened_inum = reopened.lookup(ROOT_INUM, "testfile.bin")

    assert reopened_inum == inum
    assert reopened.read(reopened_inum, 0) == make_block(0x33)

    reopened._close()


def test_cleaning_does_not_resurrect_overwritten_data(tmp_path):
    """Cleaning a segment with an obsolete block must not restore it."""
    path = tmp_path / "clean-stale-data.log"
    log = LFS_Log(str(path))

    inum = create_file_with_block(log, "testfile.bin", 0x44)
    old_address = current_block_address(log, inum)
    old_segment = segment_index_for_address(old_address)

    log.write(inum, make_block(0x55), 0)
    current_address = current_block_address(log, inum)

    assert current_address != old_address
    assert log.read(inum, 0) == make_block(0x55)

    log.clean_segments([old_segment])

    # The stale segment should not change the current block reference.
    assert log.read(inum, 0) == make_block(0x55)
    assert current_block_address(log, inum) != old_address

    log._close()

    reopened = LFS_Log(str(path))
    reopened_inum = reopened.lookup(ROOT_INUM, "testfile.bin")

    assert reopened.read(reopened_inum, 0) == make_block(0x55)

    reopened._close()


def test_cleaning_preserves_directory_lookup(tmp_path):
    """Cleaning a segment containing directory data preserves its entry."""
    path = tmp_path / "clean-directory.log"
    log = LFS_Log(str(path))

    log.creat(ROOT_INUM, LFS_REGULAR_FILE, "keep-me.bin")
    inum = log.lookup(ROOT_INUM, "keep-me.bin")

    # The latest root directory block is referenced by the root inode.
    root = log._load_inode(ROOT_INUM)
    directory_address = root.blockaddr[0]
    victim = segment_index_for_address(directory_address)

    log.clean_segments([victim])

    assert log.lookup(ROOT_INUM, "keep-me.bin") == inum

    log._close()

    reopened = LFS_Log(str(path))
    assert reopened.lookup(ROOT_INUM, "keep-me.bin") == inum
    reopened._close()


def test_segment_live_bytes_excludes_overwritten_data(tmp_path):
    """Live-byte accounting excludes an overwritten data record."""
    path = tmp_path / "live-bytes.log"
    log = LFS_Log(str(path))

    inum = create_file_with_block(log, "testfile.bin", 0x11)
    old_address = current_block_address(log, inum)
    old_segment = segment_index_for_address(old_address)

    log.write(inum, make_block(0x22), 0)

    records = log._read_segment_summary(LOG_START + old_segment * SEGMENT_SIZE)
    expected_live_bytes = sum(
        record["record_size"] for record in records if log._record_is_live(record)
    )

    assert log._segment_live_bytes(old_segment) == expected_live_bytes
    assert log._segment_live_bytes(old_segment) < sum(
        record["record_size"] for record in records
    )

    log._close()


def test_greedy_selects_segment_with_fewest_live_bytes(tmp_path, monkeypatch):
    """Greedy selects the eligible segment with the smallest live-byte count."""
    path = tmp_path / "greedy-policy.log"
    log = LFS_Log(str(path))

    # Three candidate segments with deliberately different live-byte counts.
    log.segment_usage.segment_count = 3
    live_bytes = [20_000, 5_000, 12_000]

    for i, count in enumerate(live_bytes):
        log.segment_usage.entries[i].live_bytes = count

    monkeypatch.setattr(
        log,
        "_segment_live_bytes",
        lambda segment_index: live_bytes[segment_index],
    )

    assert log._choose_greedy_victim() == 1

    log._close()


def test_greedy_does_not_select_active_segment(tmp_path, monkeypatch):
    """Greedy skips the active segment even when it has the fewest live bytes."""
    path = tmp_path / "greedy-active.log"
    log = LFS_Log(str(path))

    log.segment_usage.segment_count = 3
    live_bytes = [1_000, 5_000, 12_000]

    for i, count in enumerate(live_bytes):
        log.segment_usage.entries[i].live_bytes = count

    # Mark segment 0 as active.
    log._segment_start = LOG_START

    monkeypatch.setattr(
        log,
        "_segment_live_bytes",
        lambda segment_index: live_bytes[segment_index],
    )

    assert log._choose_greedy_victim() == 1

    log._close()


def test_cost_benefit_prefers_old_segment_with_good_reclaim_ratio(
    tmp_path, monkeypatch
):
    """Cost-benefit considers both utilization and age, not just live bytes."""
    path = tmp_path / "benefit-policy.log"
    log = LFS_Log(str(path))

    log.segment_usage.segment_count = 3

    # Segment 0: moderately occupied, old.
    # Segment 1: more occupied, oldest.
    # Segment 2: mostly empty, but recently modified.
    live_bytes = [10_000, 20_000, 5_000]
    last_modified = [10, 0, 18]

    for i in range(3):
        log.segment_usage.entries[i].live_bytes = live_bytes[i]
        log.segment_usage.entries[i].last_modified = last_modified[i]

    monkeypatch.setattr(
        log,
        "_segment_live_bytes",
        lambda segment_index: live_bytes[segment_index],
    )

    # With benefit = ((1 - utilization) * age) / (1 + utilization),
    # segment 0 scores higher than segments 1 and 2.
    assert log._choose_cb_victim() == 1

    log._close()


def test_clean_dispatches_to_selected_policy_victim(tmp_path, monkeypatch):
    """clean() passes the chosen victim to clean_segments()."""
    path = tmp_path / "clean-dispatch.log"
    log = LFS_Log(str(path))

    selected = []

    monkeypatch.setattr(log, "_choose_greedy_victim", lambda: 2)
    monkeypatch.setattr(
        log,
        "clean_segments",
        lambda victims: selected.extend(victims),
    )

    log.clean(POLICY_GREEDY)

    assert selected == [2]

    log._close()
