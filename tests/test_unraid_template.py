"""The Unraid template and the README's Unraid install steps."""
import re
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(name):
    return (ROOT / name).read_text(encoding="utf-8")


def _template():
    return ET.fromstring((ROOT / "unraid-template.xml").read_bytes())


def test_template_parses_as_xml():
    root = _template()
    assert root.tag == "Container"
    assert root.findtext("Name") == "usher"


def test_template_date_is_the_changelog_date_of_the_first_release_it_lists():
    root = _template()
    newest = re.match(r"### v(\d+\.\d+\.\d+)\s", root.findtext("Changes"))
    assert newest, "Changes does not start with a version heading"
    dated = re.search(rf"^## \[{re.escape(newest[1])}\] - (\S+)$",
                      _read("CHANGELOG.md"), re.M)
    assert dated, f"CHANGELOG.md has no release {newest[1]}"
    assert root.findtext("Date") == dated[1]


def test_template_description_names_an_encrypted_usher_backup_and_a_plain_zip():
    text = _template().findtext("Description")
    assert "encrypted backup ZIP" not in text
    assert "encrypted `.usher-backup` file" in text
    assert "plain ZIP" in text


def test_readme_unraid_steps_use_the_user_templates_folder():
    steps = _read("README.md").split("## Install (Unraid)")[1].split("\n## ")[0]
    assert "Template Repositories" not in steps
    assert "/boot/config/plugins/dockerMan/templates-user/my-usher.xml" in steps
    assert "User templates" in steps
    assert "first install only" in steps
