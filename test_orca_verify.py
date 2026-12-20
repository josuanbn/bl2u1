import tempfile
import unittest
import zipfile
from pathlib import Path

import orca_verify
import plates


class PreviewTests(unittest.TestCase):
    def test_fill_missing_previews_without_replacing_existing_images(self):
        with tempfile.TemporaryDirectory() as directory:
            src = Path(directory) / "original.3mf"
            draft = Path(directory) / "draft.3mf"
            with zipfile.ZipFile(src, "w") as z:
                z.writestr(
                    plates.MODELS,
                    """<config>
                    <plate><metadata key="plater_name" value="First"/></plate>
                    <plate>
                        <metadata key="thumbnail_file" value="/Metadata/custom.png"/>
                        <metadata key="thumbnail_no_light_file" value="Metadata/missing.png"/>
                        <metadata key="top_file" value="../outside.png"/>
                    </plate>
                </config>""",
                )
                z.writestr(plates.MAIN, b"<model/>")
                z.writestr("Metadata/custom.png", b"existing image")
                z.writestr("Metadata/pick_2.png", b"existing pick")
            before = src.read_bytes()
            orca_verify._prepare_draft(src, draft)
            self.assertEqual(src.read_bytes(), before)
            with zipfile.ZipFile(draft) as z:
                self.assertEqual(len(z.namelist()), len(set(z.namelist())))
                self.assertEqual(z.read(plates.MAIN), b"<model/>")
                first, second = map(plates.metas, plates.xml(z, plates.MODELS).findall("plate"))
                self.assertEqual(first["plater_name"], "First")
                self.assertEqual(z.read(second["thumbnail_file"]), b"existing image")
                self.assertEqual(z.read(second["pick_file"]), b"existing pick")
                self.assertEqual(second["top_file"], "Metadata/top_2.png")
                for key in ("thumbnail_file", "thumbnail_no_light_file", "top_file", "pick_file"):
                    self.assertTrue(z.read(first[key]).startswith(b"\x89PNG\r\n\x1a\n"))
                    self.assertIn(second[key], z.namelist())

            # A complete archive should bypass the rewrite entirely.
            again = Path(directory) / "copy.3mf"
            orca_verify._prepare_draft(draft, again)
            self.assertEqual(again.read_bytes(), draft.read_bytes())
