"""The page's routes run the code of an update: Hermes imports ``dashboard/plugin_api.py`` again after one, and
that import must not answer from the package an earlier import left in ``sys.modules``."""
import importlib.util
import json
import re
import shutil

import pytest

from fb_fakes import ROOT


def load_routes(folder):
    spec = importlib.util.spec_from_file_location("hermes_dashboard_plugin_forgebruecke", folder / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def running_version(routes):
    return json.loads(routes.settings(refresh=True).body)["version"]


@pytest.fixture
def copy(tmp_path, monkeypatch):
    pytest.importorskip("hermes_cli.config")
    pytest.importorskip("fastapi")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    folder = tmp_path / "forgebruecke"
    shutil.copytree(ROOT, folder, ignore=shutil.ignore_patterns("tests", "docs", "__pycache__"))
    return folder


def release(folder, version):
    for name in ("version.py", "plugin.yaml", "dashboard/manifest.json"):
        path = folder / name
        path.write_text(re.sub(r'(?im)^(\s*"?version"?\s*[=:]\s*)"[^"]+"', rf'\g<1>"{version}"',
                               path.read_text(encoding="utf-8"), count=1), encoding="utf-8")


def test_the_routes_run_the_updated_code_and_the_old_import_keeps_its_own(copy):
    release(copy, "1.0.0")
    before = load_routes(copy)
    assert running_version(before) == "1.0.0"
    release(copy, "2.0.0")
    after = load_routes(copy)
    assert running_version(after) == "2.0.0"
    assert running_version(before) == "1.0.0"


def test_a_release_changes_what_hermes_watches_to_load_the_routes_again(copy):
    revision = pytest.importorskip("hermes_cli.plugins_revision")
    release(copy, "1.0.0")
    before = revision.source_digest(copy / "dashboard")
    release(copy, "2.0.0")
    assert revision.source_digest(copy / "dashboard") != before
