"""A Bambu tool-change record is declarative. No user G-code is copied."""

import io
import json
import unittest
import zipfile

import plates
from test_plates import fixture

LAYER = '<layer top_z="1.6399999856948853" type="2" extruder="6" color="#123456" extra="" gcode="tool_change"/>'
SCHEDULE = f"""<custom_gcodes_per_layer>
    <plate><plate_info id="1"/>{LAYER}<mode value="MultiAsSingle"/></plate>
    <plate><plate_info id="12"/><mode value="MultiAsSingle"/></plate>
</custom_gcodes_per_layer>"""


def scheduled_project(schedule=SCHEDULE, count=3, *, heights=None, override=None, **settings):
    blank, cfg = fixture(count)
    cfg.update({'layer_height': '0.16', 'initial_layer_print_height': '0.2'})
    cfg.update(settings)
    data = io.BytesIO()
    with zipfile.ZipFile(blank) as src, zipfile.ZipFile(data, 'w') as z:
        for name in src.namelist():
            content = src.read(name)
            if name == plates.PROJECT:
                content = json.dumps(cfg)
            elif name == plates.MODELS and override:
                models = plates.xml(src, name)
                plates.meta_set(models.find('object'), override, '0.1')
                content = plates.tree(models)
            z.writestr(name, content)
        z.writestr(plates.LAYERS, schedule)
        if heights is not None:
            z.writestr(plates.HEIGHTS, heights)
    return zipfile.ZipFile(data)


class LayerTests(unittest.TestCase):
    def setUp(self):
        with zipfile.ZipFile('u1_template.3mf') as base:
            self.config = plates.settings(base)
        self.colors = {str(i): {'type': 'PLA', 'color': '#123456'} for i in range(1, 7)}
        self.colors['6']['color'] = '#987654'
        self.args = (b'<config/>', self.colors, {'PLA': 'test'})

    def assert_change(self, z, number, slot):
        self.assertEqual(plates.read_tool_changes(z), {number: [(1.6399999856948853, slot)]})
        cfg = plates.settings(z)
        self.assertEqual(cfg['layer_height'], '0.16')
        self.assertEqual(cfg['initial_layer_print_height'], '0.2')
        layer = plates.xml(z, plates.LAYERS).find('plate/layer')
        self.assertEqual(layer.get('color'), '#987654')
        self.assertEqual(cfg['filament_colour'][slot - 1], '#987654FF')

    def test_combined_keeps_slot_order_and_uses_edited_color(self):
        out = io.BytesIO()
        with scheduled_project() as z:
            self.assertEqual(plates.inspect(z)[1][0]['used'], [1, 2, 3, 6])
            expected = plates.convert_combined(z, out, self.config, *self.args)
        self.assertEqual(expected[1], {1, 2, 3, 6})
        with zipfile.ZipFile(out) as z:
            self.assert_change(z, 1, 6)

    def test_split_rebases_plate_and_preserves_only_its_own_schedule(self):
        schedule = SCHEDULE.replace('id="1"', 'id="2"').replace('extruder="6"', 'extruder="3"')
        self.colors['3']['color'] = '#987654'
        out = io.BytesIO()
        with scheduled_project(schedule) as z:
            result = plates.convert(z, out, self.config, self.config, *self.args)
        with zipfile.ZipFile(out) as bundle:
            with zipfile.ZipFile(io.BytesIO(bundle.read(result[0]['file']))) as first:
                self.assertNotIn(plates.LAYERS, first.namelist())
                # Retain one common layer grid for the entire kit, even on a plate without a change.
                self.assertEqual(plates.settings(first)['layer_height'], '0.16')
            with zipfile.ZipFile(io.BytesIO(bundle.read(result[1]['file']))) as second:
                self.assert_change(second, 1, 1)

    def test_scheduled_slot_counts_toward_the_four_tool_limit(self):
        with scheduled_project(count=4) as z, self.assertRaisesRegex(plates.Unsupported, "plate 1"):
            plates.convert_combined(z, io.BytesIO(), self.config, *self.args)

    def test_height_profile_follows_the_object_when_splitting(self):
        curve = 'object_id=4|0;0.2;0.2;0.16;1;0.1'
        header = 'layer_heights_profile_format_version=2\n'
        out = io.BytesIO()
        with scheduled_project(heights=curve, wall_loops='3', sparse_infill_density='10%') as z:
            result = plates.convert(z, out, self.config, self.config, *self.args)
        with zipfile.ZipFile(out) as bundle:
            with zipfile.ZipFile(io.BytesIO(bundle.read(result[0]['file']))) as first:
                self.assertNotIn(plates.HEIGHTS, first.namelist())
            with zipfile.ZipFile(io.BytesIO(bundle.read(result[1]['file']))) as second:
                self.assertEqual(second.read(plates.HEIGHTS).decode().strip(), header + curve)
                self.assertEqual(plates.settings(second)['wall_loops'], '3')
                self.assertEqual(plates.settings(second)['sparse_infill_density'], '10%')
                self.assertEqual(set(plates.read_project(second).height_profiles), {'4'})

    def test_legacy_index_and_explicit_id_use_different_lookups(self):
        curve = 'object_id=2|0;0.2;1;0.16'
        ids = {'4': [], '9': [], '2': []}
        for header, expected in [
            ('', '9'),
            ('layer_heights_profile_format_version=1\n', '9'),
            ('layer_heights_profile_format_version=2\n', '2'),
        ]:
            with scheduled_project(heights=header + curve) as z:
                self.assertEqual(list(plates.read_height_profiles(z, ids)), [expected])

    def test_reject_ambiguous_or_incompatible_height_profiles(self):
        for profile in [
            'object_id=1|0;0.2;1;0.16',  # This plate also has a scheduled switch.
            'object_id=7|0;0.2;1;0.16',
            'object_id=4|0;0.2;2;0.16;1;0.16',
            'object_id=4|0;0.2;1;0.01',
            'object_id=4|0;0.2;1;0.16\nobject_id=4|0;0.1;1;0.2',
            'object_id=4|0;0.2;1;NaN',
            'object_id=4|0;0.2;1',
        ]:
            with (
                self.subTest(profile=profile),
                scheduled_project(heights=profile) as z,
                self.assertRaises(plates.Unsupported),
            ):
                plates.convert_combined(z, io.BytesIO(), self.config, *self.args)

    def test_reject_object_commands_and_conflicting_layer_heights(self):
        for key in ['machine_start_gcode', 'post_process', 'layer_height']:
            with (
                self.subTest(key=key),
                scheduled_project(override=key) as z,
                self.assertRaises(plates.Unsupported),
            ):
                plates.read_project(z)

    def test_refuse_custom_commands_and_invalid_records(self):
        for old, new in [
            ('tool_change', 'pause'),
            ('type="2"', 'type="4"'),
            ('extra=""', 'extra="unexpected"'),
            ('#123456', 'invalid'),
            ('<layer ', '<layer unknown="1" '),
            ('1.6399999856948853', 'NaN'),
            ('extruder="6"', 'extruder="7"'),
            ('id="1"', 'id="3"'),
            ('MultiAsSingle', 'Unknown'),
            (LAYER, LAYER + LAYER),
            (LAYER, '<command/>'),
            (LAYER, LAYER + 'raw text'),
        ]:
            with (
                self.subTest(value=new),
                scheduled_project(SCHEDULE.replace(old, new)) as z,
                self.assertRaises(plates.Unsupported),
            ):
                plates.inspect(z)

    def test_refuse_an_unrepresentable_layer_schedule(self):
        for settings in [
            {'layer_height': '0.04'},
            {'initial_layer_print_height': '0.4'},
            {'layer_height': '0.2'},  # The 1.64 mm change falls between layers.
            {'initial_layer_print_height': 'invalid'},
        ]:
            with (
                self.subTest(settings=settings),
                scheduled_project(**settings) as z,
                self.assertRaises(plates.Unsupported),
            ):
                plates.convert_combined(z, io.BytesIO(), self.config, *self.args)
