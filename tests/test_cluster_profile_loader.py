from pathlib import Path

import pytest

import inkly.cluster_profile as cluster_profile


def test_profile_is_selected_from_hostname(tmp_path, monkeypatch):
    profile_path = tmp_path / "cuttlefish.toml"
    profile_path.write_text(
        """
schema_version = 1
name = "Cuttlefish"
host_patterns = ["cuttlefish*"]
scheduler = "slurm"
"""
    )

    monkeypatch.delenv("INKLY_CLUSTER_PROFILE", raising=False)
    monkeypatch.delenv("INKLY_CLUSTER_PROFILE_NAME", raising=False)
    monkeypatch.setattr(cluster_profile, "PROFILE_DIR", tmp_path)
    monkeypatch.setattr(
        cluster_profile.socket,
        "gethostname",
        lambda: "cuttlefish",
    )

    profile = cluster_profile.resolve_cluster_profile()

    assert profile is not None
    assert profile["name"] == "Cuttlefish"
    assert profile["scheduler"] == "slurm"


def test_explicit_profile_path_overrides_hostname(tmp_path, monkeypatch):
    profile_path = tmp_path / "custom.toml"
    profile_path.write_text(
        """
schema_version = 1
name = "CustomCluster"
host_patterns = []
scheduler = "slurm"
"""
    )

    monkeypatch.setenv("INKLY_CLUSTER_PROFILE", str(profile_path))
    monkeypatch.setattr(
        cluster_profile.socket,
        "gethostname",
        lambda: "something-else",
    )

    profile = cluster_profile.resolve_cluster_profile()

    assert profile is not None
    assert profile["name"] == "CustomCluster"
    assert Path(profile["_profile_path"]) == profile_path


EXAMPLE = (
    Path(__file__).resolve().parent / "fixtures/cluster_profiles/example-hpc.toml"
).read_text()
SHADOW = """
schema_version = 1
name = "Shadow"
host_patterns = ["cuttlefish*"]
scheduler = "slurm"
"""


@pytest.fixture
def clusters(tmp_path, monkeypatch):
    """A bundled Cuttlefish profile, and an empty personal profile folder."""
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    (bundled / "cuttlefish.toml").write_text(
        'schema_version = 1\nname = "Cuttlefish"\n'
        'host_patterns = ["cuttlefish*"]\nscheduler = "slurm"\n'
    )
    home = tmp_path / "home"
    personal = home / ".inkly" / "cluster_profiles"
    personal.mkdir(parents=True, mode=0o700)
    (home / ".inkly").chmod(0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("INKLY_CLUSTER_PROFILE", raising=False)
    monkeypatch.delenv("INKLY_CLUSTER_PROFILE_NAME", raising=False)
    monkeypatch.setattr(cluster_profile, "PROFILE_DIR", bundled)
    return personal


def on_host(monkeypatch, name):
    monkeypatch.setattr(cluster_profile.socket, "gethostname", lambda: name)


def add(personal, name, text, mode=0o600):
    path = personal / name
    path.write_text(text)
    path.chmod(mode)
    return path


def test_user_profile_covers_a_cluster_inkly_does_not_ship(clusters, monkeypatch):
    add(clusters, "example-hpc.toml", EXAMPLE)
    on_host(monkeypatch, "login2.example-hpc.test")
    profile = cluster_profile.resolve_cluster_profile()
    assert profile["name"] == "Example HPC"
    assert cluster_profile.user_profile_dir() == clusters


def test_bundled_profile_wins_over_a_user_profile(clusters, monkeypatch):
    add(clusters, "shadow.toml", SHADOW)
    on_host(monkeypatch, "cuttlefish")
    assert cluster_profile.resolve_cluster_profile()["name"] == "Cuttlefish"


def test_no_matching_profile(clusters, monkeypatch):
    add(clusters, "example-hpc.toml", EXAMPLE)
    on_host(monkeypatch, "login1.other.test")
    assert cluster_profile.resolve_cluster_profile() is None


@pytest.mark.parametrize("mode", [0o620, 0o602])
def test_user_profile_writable_by_others_is_ignored(clusters, monkeypatch, mode):
    add(clusters, "example-hpc.toml", EXAMPLE, mode)
    on_host(monkeypatch, "login2.example-hpc.test")
    assert cluster_profile.resolve_cluster_profile() is None


def test_user_profile_folder_writable_by_others_is_ignored(clusters, monkeypatch):
    add(clusters, "example-hpc.toml", EXAMPLE)
    clusters.chmod(0o777)
    on_host(monkeypatch, "login2.example-hpc.test")
    assert cluster_profile.resolve_cluster_profile() is None


def test_symlinked_user_profile_is_ignored(clusters, monkeypatch, tmp_path):
    target = tmp_path / "elsewhere.toml"
    target.write_text(EXAMPLE)
    target.chmod(0o600)
    (clusters / "example-hpc.toml").symlink_to(target)
    on_host(monkeypatch, "login2.example-hpc.test")
    assert cluster_profile.resolve_cluster_profile() is None


def test_host_patterns_must_be_a_list(clusters, monkeypatch):
    add(clusters, "loose.toml", SHADOW.replace('["cuttlefish*"]', '"*"'))
    on_host(monkeypatch, "login1.other.test")
    assert cluster_profile.resolve_cluster_profile() is None


def test_profile_name_finds_a_user_profile(clusters, monkeypatch):
    add(clusters, "example-hpc.toml", EXAMPLE)
    monkeypatch.setenv("INKLY_CLUSTER_PROFILE_NAME", "example-hpc")
    on_host(monkeypatch, "anything")
    assert cluster_profile.resolve_cluster_profile()["name"] == "Example HPC"
