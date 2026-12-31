"""Scratch kept by project: /share/<group>/<user> and similar layouts."""

from __future__ import annotations

import os

import pytest

if os.name != "posix":
    pytest.skip("The HPC side runs on Linux", allow_module_level=True)

from inkly.discovery import environment
from inkly.discovery.cli import summary
from inkly.discovery.profile import _scratch_template
from tests.test_cluster_probe import load_cluster


def places(existing, groups=("courses", "river-lab"), writable=lambda path: True):
    return environment.storage(
        "sam",
        "/home/sam",
        {},
        isdir=existing.__contains__,
        access=lambda path, mode: path in existing and writable(path),
        groups=groups,
    )


def found(result):
    return [place for place in result if place["source"] == "project folder"]


def test_your_folder_in_a_projects_scratch_is_found():
    result = places({"/share/river-lab", "/share/river-lab/sam"})
    assert [place["path"] for place in found(result)] == ["/share/river-lab/sam"]
    assert found(result)[0]["writable"] and "creatable" not in found(result)[0]
    assert _scratch_template({}, {"storage": result}) == "/share/river-lab/{user}"


def test_a_folder_people_make_themselves_can_be_made_by_the_job():
    result = places({"/share/river-lab"})
    assert found(result)[0]["creatable"] is True and not found(result)[0]["exists"]
    assert _scratch_template({}, {"storage": result}) == "/share/river-lab/{user}"


def test_a_project_folder_you_cannot_write_to_is_not_used():
    result = places({"/share/river-lab"}, writable=lambda path: False)
    assert _scratch_template({}, {"storage": result}) is None


def test_a_folder_that_exists_comes_before_one_to_make():
    result = places({"/share/courses", "/share/river-lab", "/share/river-lab/sam"})
    assert _scratch_template({}, {"storage": result}) == "/share/river-lab/{user}"


def test_nothing_is_added_for_groups_without_a_project_folder():
    assert found(places({"/scratch/sam"})) == []


def test_a_project_folder_stays_out_of_the_shareable_facts(monkeypatch):
    listed = [
        {
            "source": "project folder",
            "path": "/share/river-lab/sam",
            "template": "/share/river-lab/{user}",
            "exists": True,
            "writable": True,
        }
    ]
    monkeypatch.setattr(environment, "storage", lambda *_, **__: listed)
    facts, access, _ = load_cluster("riverbend", monkeypatch)
    assert "river-lab" not in str(facts["storage_conventions"])
    assert access["storage"] == listed
    assert "/share/river-lab/sam (writable)" in summary(facts, access)
