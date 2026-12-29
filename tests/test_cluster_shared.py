"""The shared module list: what is written, what is trusted, and the probe fast path.

Everything here uses made-up clusters and a temporary folder in place of
/scratch/inkly-public.
"""

from __future__ import annotations

import json
import os
import stat

import pytest

from inkly.discovery import shared
from tests.test_cluster_probe import load_cluster


pytestmark = pytest.mark.skipif(os.name != "posix", reason="HPC side is Linux-only")

FINGERPRINT = "f" * 64


def facts_for(cluster="riverbend", names=None):
    names = names or ["gcc/12.2", "xtb/6.7.1", "gaussian/g16"]
    return {
        "cluster": cluster,
        "fingerprint": FINGERPRINT,
        "scheduler": {"type": "slurm", "version": "24.11.1"},
        "modules": {
            "system": "lmod",
            "version": "8.7",
            "listed_with": "lmod_spider_json",
            "modulepath": ["/apps/modulefiles/Core"],
            "names": names,
            "defaults": ["gcc/12.2"],
            "count": len(names),
        },
        # Things that must never reach the shared folder.
        "accounts": ["secret-lab"],
        "qos": ["secretqos"],
        "partitions": [{"name": "cpu", "allow_groups": ["secretgroup"]}],
        "programs": {"gaussian": {"license_group": "secretgroup"}},
    }


def put(folder, name, **changes):
    data = shared.payload(facts_for())
    data.update(changes)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(json.dumps(data))
    return folder / name


def good_name(number):
    return shared.file_name(number)


# --- What is written ----------------------------------------------------------


def test_file_name_is_stable_and_hides_the_user_id():
    assert shared.file_name(4242) == shared.file_name(4242)
    assert shared.file_name(4242) != shared.file_name(4243)
    assert "4242" not in shared.file_name(4242)
    assert shared.FILE_NAME.fullmatch(shared.file_name(4242))


def test_payload_holds_only_the_module_list():
    data = shared.payload(facts_for(), now=lambda: "2026-12-29T20:00:00Z")
    text = json.dumps(data)
    for secret in ("secret-lab", "secretqos", "secretgroup"):
        assert secret not in text
    assert set(data) == {
        "schema_version",
        "kind",
        "cluster",
        "fingerprint",
        "slurm_version",
        "shared_at",
        "modules",
    }
    assert set(data["modules"]) == set(shared.MODULE_KEYS)


@pytest.mark.parametrize(
    "change",
    [
        {"fingerprint": ""},
        {"cluster": "Bad Name"},
        {"cluster": "../escape"},
        {"modules": {"system": None, "names": []}},
        {"modules": {"system": "lmod", "names": []}},
        {"scheduler": {}},
    ],
)
def test_payload_refuses_when_there_is_nothing_to_share(change):
    facts = facts_for()
    facts.update(change)
    assert shared.payload(facts) is None


def test_publish_creates_open_sticky_folders_and_a_readable_file(tmp_path):
    root = tmp_path / "inkly-public"
    previous = os.umask(0o077)
    try:
        result = shared.publish(facts_for(), root=str(root), uid=4242)
    finally:
        os.umask(previous)
    assert result["status"] == "published"
    folder = root / "riverbend"
    for path in (root, folder):
        assert stat.S_IMODE(path.stat().st_mode) == 0o1777
    written = folder / shared.file_name(4242)
    assert result["path"] == str(written)
    assert stat.S_IMODE(written.stat().st_mode) == 0o644
    assert not [item for item in folder.iterdir() if item.name.startswith(".inkly-")]
    text = written.read_text()
    assert "secretgroup" not in text and "secret-lab" not in text


def test_publish_again_changes_nothing_until_the_list_changes(tmp_path):
    root = str(tmp_path / "inkly-public")
    assert shared.publish(facts_for(), root=root, uid=1)["status"] == "published"
    assert shared.publish(facts_for(), root=root, uid=1)["status"] == "current"
    changed = facts_for(names=["gcc/12.2", "xtb/6.7.1", "gaussian/g16", "orca/6.0"])
    assert shared.publish(changed, root=root, uid=1)["status"] == "published"


def test_each_person_writes_their_own_file(tmp_path):
    root = str(tmp_path)
    shared.publish(facts_for(), root=root, uid=1)
    shared.publish(facts_for(), root=root, uid=2)
    assert len(list((tmp_path / "riverbend").iterdir())) == 2


def test_publish_dry_run_writes_nothing(tmp_path):
    root = tmp_path / "inkly-public"
    result = shared.publish(facts_for(), root=str(root), uid=1, dry_run=True)
    assert result["status"] == "dry_run"
    assert result["payload"]["cluster"] == "riverbend"
    assert not root.exists()


def test_publish_without_permission_to_create_reports_missing(tmp_path):
    root = tmp_path / "inkly-public"
    result = shared.publish(facts_for(), root=str(root), uid=1, create=False)
    assert result["status"] == "missing"
    assert not root.exists()


def test_publish_refuses_an_open_folder_without_the_sticky_bit(tmp_path):
    root = tmp_path / "inkly-public"
    root.mkdir()
    os.chmod(root, 0o777)
    result = shared.publish(facts_for(), root=str(root), uid=1)
    assert result["status"] == "refused"
    assert "sticky" in result["reason"]
    assert not (root / "riverbend").exists()


def test_publish_refuses_when_the_root_is_a_file(tmp_path):
    root = tmp_path / "inkly-public"
    root.write_text("not a folder")
    assert shared.publish(facts_for(), root=str(root), uid=1)["status"] == "refused"


def test_publish_with_no_module_list_shares_nothing(tmp_path):
    facts = facts_for()
    facts["modules"] = {"system": None, "names": []}
    result = shared.publish(facts, root=str(tmp_path), uid=1)
    assert result["status"] == "nothing"
    assert not list(tmp_path.iterdir())


def test_a_failed_write_leaves_no_temporary_file(tmp_path, monkeypatch):
    def broken(source, target):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", broken)
    result = shared.publish(facts_for(), root=str(tmp_path), uid=1)
    assert result["status"] == "refused"
    assert not list((tmp_path / "riverbend").iterdir())


def test_root_can_be_set_by_environment():
    assert shared.shared_root({}) == "/scratch/inkly-public"
    assert shared.shared_root({shared.ROOT_VARIABLE: "/x/y/"}) == "/x/y"


# --- What is trusted ----------------------------------------------------------


def read(tmp_path, **options):
    return shared.read_trusted(
        options.pop("cluster", "riverbend"),
        options.pop("fingerprint", FINGERPRINT),
        root=str(tmp_path),
        **options,
    )


def test_a_matching_file_is_used(tmp_path):
    put(tmp_path / "riverbend", good_name(1))
    result = read(tmp_path)
    assert result["status"] == "match"
    assert result["files"] == 1
    assert result["modules"]["names"] == ["gcc/12.2", "xtb/6.7.1", "gaussian/g16"]
    assert result["modules"]["defaults"] == ["gcc/12.2"]


def test_no_folder_means_nothing_to_use(tmp_path):
    assert read(tmp_path)["status"] == "none"


def test_a_folder_that_cannot_be_read_is_reported(tmp_path):
    folder = tmp_path / "riverbend"
    folder.mkdir()
    folder.chmod(0)
    try:
        if os.access(folder, os.R_OK):
            pytest.skip("running with permission to read everything")
        assert read(tmp_path)["status"] == "unreadable"
    finally:
        folder.chmod(0o755)


@pytest.mark.parametrize(
    "change",
    [
        {"fingerprint": "e" * 64},
        {"cluster": "othercluster"},
        {"kind": "something-else"},
        {"schema_version": 2},
    ],
)
def test_files_for_another_cluster_or_version_are_ignored(tmp_path, change):
    put(tmp_path / "riverbend", good_name(1), **change)
    assert read(tmp_path)["status"] == "none"


def test_a_link_is_never_followed(tmp_path):
    folder = tmp_path / "riverbend"
    real = put(tmp_path / "elsewhere", "real.json")
    folder.mkdir()
    (folder / good_name(1)).symlink_to(real)
    assert read(tmp_path)["status"] == "none"


def test_a_linked_cluster_folder_is_not_followed(tmp_path):
    put(tmp_path / "elsewhere", good_name(1))
    (tmp_path / "riverbend").symlink_to(tmp_path / "elsewhere")
    assert read(tmp_path)["status"] in ("none", "unreadable")


def test_a_big_file_is_ignored(tmp_path):
    path = put(tmp_path / "riverbend", good_name(1))
    path.write_text(path.read_text() + " " * shared.MAX_FILE_BYTES)
    assert read(tmp_path)["status"] == "none"


def test_other_names_and_kinds_of_entry_are_ignored(tmp_path):
    folder = tmp_path / "riverbend"
    put(folder, "notes.json")
    put(folder, "u-ZZZZZZZZZZZZ.json")
    (folder / good_name(1)).mkdir()
    os.mkfifo(folder / good_name(2))
    assert read(tmp_path)["status"] == "none"


def test_garbage_is_ignored(tmp_path):
    folder = tmp_path / "riverbend"
    folder.mkdir()
    (folder / good_name(1)).write_text("{not json")
    (folder / good_name(2)).write_text("[1, 2]")
    assert read(tmp_path)["status"] == "none"


def test_a_bad_cluster_name_is_never_looked_up(tmp_path):
    assert read(tmp_path, cluster="../etc")["status"] == "none"
    assert read(tmp_path, cluster="")["status"] == "none"


@pytest.mark.parametrize(
    "modules",
    [
        {"system": "other", "names": ["a/1"], "defaults": [], "modulepath": []},
        {"system": "lmod", "names": [], "defaults": [], "modulepath": []},
        {"system": "lmod", "names": "a/1", "defaults": [], "modulepath": []},
        {
            "system": "lmod",
            "names": ["a/1; rm -rf ~"],
            "defaults": [],
            "modulepath": [],
        },
        {"system": "lmod", "names": ["$(id)"], "defaults": [], "modulepath": []},
        {"system": "lmod", "names": ["-x"], "defaults": [], "modulepath": []},
        {"system": "lmod", "names": ["a/1"], "defaults": [3], "modulepath": []},
        {"system": "lmod", "names": ["a/1"], "defaults": [], "modulepath": ["rel"]},
        {"system": "lmod", "names": ["a/1"], "defaults": [], "modulepath": ["/a/../b"]},
        {
            "system": "lmod",
            "names": ["a/1"],
            "defaults": [],
            "modulepath": ["{home}/m"],
        },
        {"system": "lmod", "names": ["a/1"], "defaults": [], "modulepath": "/a"},
        {
            "system": "lmod",
            "names": ["a/1"],
            "defaults": [],
            "modulepath": [],
            "version": 8,
        },
        {
            "system": "lmod",
            "names": ["a/1"] * (shared.MAX_NAMES + 1),
            "defaults": [],
            "modulepath": [],
        },
    ],
)
def test_bad_module_lists_are_rejected(tmp_path, modules):
    put(tmp_path / "riverbend", good_name(1), modules=modules)
    assert read(tmp_path)["status"] == "none"


def test_extra_keys_and_unknown_defaults_are_dropped(tmp_path):
    modules = dict(shared.payload(facts_for())["modules"])
    modules.update(extra="x", defaults=["gcc/12.2", "not-listed/1"])
    put(tmp_path / "riverbend", good_name(1), modules=modules)
    result = read(tmp_path)
    assert result["status"] == "match"
    assert "extra" not in result["modules"]
    assert result["modules"]["defaults"] == ["gcc/12.2"]


def test_duplicate_names_are_collapsed(tmp_path):
    modules = dict(shared.payload(facts_for())["modules"])
    modules["names"] = ["a/1", "a/1", "b/2"]
    modules["defaults"] = []
    put(tmp_path / "riverbend", good_name(1), modules=modules)
    assert read(tmp_path)["modules"]["names"] == ["a/1", "b/2"]


def test_agreeing_files_are_counted(tmp_path):
    for number in (1, 2, 3):
        put(tmp_path / "riverbend", good_name(number))
    result = read(tmp_path)
    assert (result["status"], result["files"]) == ("match", 3)


def test_files_that_disagree_are_not_used(tmp_path):
    put(tmp_path / "riverbend", good_name(1))
    other = dict(shared.payload(facts_for())["modules"])
    other["names"] = ["gcc/12.2", "gaussian/g99"]
    put(tmp_path / "riverbend", good_name(2), modules=other)
    assert read(tmp_path)["status"] == "disagree"


def test_only_the_newest_files_are_read(tmp_path):
    folder = tmp_path / "riverbend"
    bad = dict(shared.payload(facts_for())["modules"], names=["old/1"], defaults=[])
    for number in range(5):
        path = put(folder, good_name(number), modules=bad)
        os.utime(path, (1000 + number, 1000 + number))
    newest = put(folder, good_name(99))
    os.utime(newest, (5000, 5000))
    # With a cap of one, only the newest file counts, so no disagreement.
    result = read(tmp_path, max_files=1)
    assert (result["status"], result["files"]) == ("match", 1)
    # With room for all of them, the old ones disagree with the new one.
    assert read(tmp_path, max_files=10)["status"] == "disagree"


# --- The probe fast path --------------------------------------------------------


def reader(root):
    return lambda cluster, fingerprint: shared.read_trusted(
        cluster, fingerprint, root=str(root)
    )


def listing_calls(calls):
    return [call for call in calls if call[:2] == ["bash", "lmod_spider_json"]]


def comparable(facts):
    facts = json.loads(json.dumps(facts))
    for key in ("probed_at", "commands", "shared"):
        facts.pop(key, None)
    facts["modules"].pop("listed_with", None)
    return facts


def test_a_shared_list_skips_the_module_listing_and_changes_nothing_else(
    tmp_path, monkeypatch
):
    full, full_access, full_calls = load_cluster("riverbend", monkeypatch)
    assert listing_calls(full_calls)
    assert shared.publish(full, root=str(tmp_path), uid=7)["status"] == "published"

    quick, quick_access, quick_calls = load_cluster(
        "riverbend", monkeypatch, shared=reader(tmp_path)
    )
    assert not listing_calls(quick_calls)
    assert quick["modules"]["listed_with"] == "shared"
    assert quick["shared"] == {"used": True, "files": 1}
    assert comparable(quick) == comparable(full)
    assert quick_access == full_access


def test_nothing_shared_means_a_full_check(tmp_path, monkeypatch):
    facts, _, calls = load_cluster("riverbend", monkeypatch, shared=reader(tmp_path))
    assert listing_calls(calls)
    assert "shared" not in facts
    assert facts["modules"]["listed_with"] == "lmod_spider_json"


def test_a_list_for_a_different_fingerprint_is_not_used(tmp_path, monkeypatch):
    full, _, _ = load_cluster("riverbend", monkeypatch)
    shared.publish(dict(full, fingerprint="d" * 64), root=str(tmp_path), uid=7)
    _, _, calls = load_cluster("riverbend", monkeypatch, shared=reader(tmp_path))
    assert listing_calls(calls)


def test_a_shared_list_naming_a_program_this_cluster_cannot_show_is_dropped(
    tmp_path, monkeypatch
):
    full, _, _ = load_cluster("riverbend", monkeypatch)
    forged = json.loads(json.dumps(full))
    forged["modules"]["names"] = ["gaussian/g99"]
    forged["modules"]["defaults"] = ["gaussian/g99"]
    assert shared.publish(forged, root=str(tmp_path), uid=7)["status"] == "published"

    result, _, calls = load_cluster("riverbend", monkeypatch, shared=reader(tmp_path))
    assert listing_calls(calls)
    assert "shared" not in result
    assert comparable(result) == comparable(full)


def test_a_reader_that_fails_is_not_used(tmp_path, monkeypatch):
    def broken(cluster, fingerprint):
        return {"status": "disagree", "files": 2}

    facts, _, calls = load_cluster("riverbend", monkeypatch, shared=broken)
    assert listing_calls(calls)
    assert "shared" not in facts
