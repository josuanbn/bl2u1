import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import orca_verify
import plates
from test_layers import SCHEDULE


class LayerVerificationTests(unittest.TestCase):
    def test_success_exit_with_empty_tool_change_rejects_export(self):
        def fake_run(command, **opts):
            self.assertIn('--debug', command)
            opts['stdout'].write(b'[warning] WipeTower2: emitting an empty tool change result\n')
            return orca_verify.subprocess.CompletedProcess(command, 0)

        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(orca_verify, 'executable', return_value='orca'),
            patch.object(orca_verify.subprocess, 'run', side_effect=fake_run),
        ):
            dest = Path(folder) / 'out.3mf'
            with self.assertRaisesRegex(plates.Unsupported, 'skipped.*ZIP'):
                orca_verify.native_check('u1_template.3mf', dest, {1: {5, 6}})
            self.assertFalse(dest.exists())

    def test_native_renumbering_and_rounding_preserve_curves_on_the_same_part(self):
        def signature(key, uuid, step='0.16', last='0.10', schedule=SCHEDULE):
            data = io.BytesIO()
            with zipfile.ZipFile(data, 'w') as z:
                z.writestr(
                    plates.MAIN,
                    f'''<model xmlns="{plates.CORE}" xmlns:p="{plates.PROD}">
                    <resources><object id="{key}" p:UUID="{uuid}"/></resources>
                    <build><item objectid="{key}"/></build></model>''',
                )
                z.writestr(
                    plates.HEIGHTS,
                    f'layer_heights_profile_format_version=2\nobject_id={key}|0;0.2;1;{last}',
                )
                z.writestr(plates.LAYERS, schedule)
            with zipfile.ZipFile(data) as z:
                return orca_verify._layer_signature(
                    z, {'layer_height': step, 'initial_layer_print_height': '0.20'}
                )

        original = signature(86, 'a')
        rounded = SCHEDULE.replace('1.6399999856948853', '1.64')
        self.assertEqual(original, signature(2, 'a', last='0.1000001', schedule=rounded))
        self.assertNotEqual(original, signature(86, 'b'))
        self.assertNotEqual(original, signature(86, 'a', step='0.20'))
        self.assertNotEqual(original, signature(86, 'a', last='0.12'))
        self.assertNotEqual(original, signature(86, 'a', schedule=rounded.replace('1.64', '1.80')))

    def test_check_actual_tool_transitions_at_scheduled_heights(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'plate.gcode'
            path.write_bytes(b'T1\n;AFTER_LAYER_CHANGE\n;1.64\nT0\n;AFTER_LAYER_CHANGE\n;1.8\nT0\n')
            orca_verify._check_tool_changes(path, [(1.63999998, 1)], 6)
            for event in [(1.64, 2), (1.80, 1), (1.48, 1)]:
                with self.subTest(event=event), self.assertRaisesRegex(plates.Unsupported, 'ZIP'):
                    orca_verify._check_tool_changes(path, [event], 6)


class PrimeTowerTests(unittest.TestCase):
    def check_slice(self, data, schedule=None):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'plate_3.gcode'
            path.write_bytes(data)
            orca_verify._check_tool_changes(path, schedule, 3)

    def test_tower_with_one_tool_rejects_repeated_selections_and_ignores_comments(self):
        with self.assertRaisesRegex(plates.Unsupported, 'prime tower on plate 3.*ZIP'):
            self.check_slice(
                b'T4\n; WIPE_TOWER_START\n; T5\nM109 T5 S220\nT4 ; select again\n; WIPE_TOWER_START\n'
            )

    def test_tower_without_tool_selection_is_incomplete(self):
        with self.assertRaisesRegex(plates.Unsupported, 'prime tower on plate 3'):
            self.check_slice(b'; WIPE_TOWER_START\n; toolchange #1\n')

    def test_single_color_without_tower_and_commented_tool_changes(self):
        self.check_slice(b'T0\n; enable_prime_tower = 1\nT0\n')
        self.check_slice(b' T4 ; first\r\n ; WIPE_TOWER_START\r\n\tT5; second\r\n')

    def test_two_tools_do_not_bypass_scheduled_switches(self):
        data = b'T4\n; WIPE_TOWER_START\nT5\n;AFTER_LAYER_CHANGE\n;1.64\nT4 ; switch back\n'
        self.check_slice(data, [(1.64, 5)])
        with self.assertRaisesRegex(plates.Unsupported, 'layer tool changes'):
            self.check_slice(data, [(1.64, 6)])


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
