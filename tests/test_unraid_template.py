"""The Unraid template must keep matching the image (port, folders, variables)."""
import re
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).parent.parent
ATTRIBUTES = {"Name", "Target", "Default", "Mode", "Description", "Type", "Display", "Required", "Mask"}


def test_template_matches_the_image():
    root = ET.parse(ROOT / "templates" / "plateshelf.xml").getroot()
    configs = root.findall("Config")
    assert all(set(c.attrib) == ATTRIBUTES for c in configs)
    targets = {kind: {c.get("Target") for c in configs if c.get("Type") == kind} for kind in ("Port", "Path", "Variable")}
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert targets["Port"] == set(re.findall(r"^EXPOSE (\d+)", dockerfile, re.M))
    assert targets["Path"] == set(re.findall(r"(?:LIBRARY|DATA)_DIR=(\S+)", dockerfile))
    documented = (ROOT / ".env.example").read_text()
    assert all(re.search(rf"^(# )?{name}=", documented, re.M) for name in targets["Variable"])


def test_linked_pictures_exist():
    for file in ("templates/plateshelf.xml", "ca_profile.xml"):
        for el in ET.parse(ROOT / file).getroot():
            if el.tag in ("Icon", "Screenshot", "TemplateURL"):
                assert (ROOT / el.text.split("/plateshelf/main/", 1)[1]).is_file(), el.text


def test_profile_is_filled():
    assert ET.parse(ROOT / "ca_profile.xml").getroot().findtext("Profile").strip()
