import io
import json
import unittest
import xml.etree.ElementTree as ET
import zipfile

import plates


def fixture(count):
    b = io.BytesIO()
    with zipfile.ZipFile(b, 'w') as z:
        cfg = {
            'filament_colour': ['#123456'] * 6,
            'filament_type': ['PLA'] * 6,
            'printable_area': ['0x0', '180x0', '180x180', '0x180'],
        }
        z.writestr(plates.PROJECT, json.dumps(cfg))
        objs = ''.join(
            f'<object id="{i}"><metadata key="extruder" value="{i}"/></object>' for i in range(1, 7)
        )
        r = ''.join(f'<object id="{i}"/>' for i in range(1, 7))
        shapes = ''.join(
            f'<item objectid="{i}" transform="1 0 0 0 1 0 0 0 1 {90 if i <= count else 306} 90 0"/>'
            for i in range(1, 7)
        )
        groups = [
            ''.join(
                f'<model_instance><metadata key="object_id" value="{i}"/><metadata key="instance_id" value="0"/></model_instance>'
                for i in indices
            )
            for indices in (range(1, count + 1), range(count + 1, 7))
        ]
        z.writestr(
            plates.MODELS,
            '<config>'
            + objs
            + ''.join(
                f'<plate><metadata key="plater_id" value="{i}"/>{group}</plate>'
                for i, group in enumerate(groups, 1)
            )
            + '</config>',
        )
        z.writestr(
            plates.MAIN,
            f'<model xmlns="{plates.CORE}"><resources>{r}</resources><build>{shapes}</build></model>',
        )
        z.writestr("Metadata/plate_1.gcode", "Never copy this")
        z.writestr("Auxiliaries/old.GCODE", "Never copy this")
    return b, cfg


class PlateTests(unittest.TestCase):
    def test_six_plate_mini_layout_survives_repeated_exports(self):
        """A1 mini beds are 216 mm apart. U1 beds are 324 mm apart in both axes."""
        source = io.BytesIO()
        main = ET.Element('model', xmlns=plates.CORE)
        resources = ET.SubElement(main, 'resources')
        build = ET.SubElement(main, 'build')
        models = ET.Element('config')
        for i in range(1, 7):
            ET.SubElement(resources, 'object', id=str(i))
            ET.SubElement(models, 'object', id=str(i))
        # Two groups of pieces share their mesh within a plate. Keep their XY spacing,
        # rotation and Z, as well as the off-centre placement of the first three parts.
        centres = [(90, 68), (306, 73), (522, 73), (90, -126), (306, -126), (522, -126)]
        rotation = '0 1 0 -1 0 0 0 0 1'
        for i, (x, y) in enumerate(centres, 1):
            plate = ET.SubElement(models, 'plate')
            plates.meta_set(plate, 'plater_id', i)
            for j, dx in enumerate([0] if i <= 4 else [-20, 0, 20]):
                inst = ET.SubElement(plate, 'model_instance')
                plates.meta_set(inst, 'object_id', i)
                plates.meta_set(inst, 'instance_id', j)
                ET.SubElement(build, 'item', objectid=str(i), transform=f'{rotation} {x + dx} {y} 2.7')
        cfg = {
            'filament_colour': ['#123456'],
            'filament_type': ['PLA'],
            'printable_area': ['0x0', '180x0', '180x180', '0x180'],
        }
        with zipfile.ZipFile(source, 'w') as z:
            z.writestr(plates.PROJECT, json.dumps(cfg))
            z.writestr(plates.MODELS, plates.tree(models))
            z.writestr(plates.MAIN, plates.tree(main))
        dest = dict(cfg, printable_area=['0.5x1', '270.5x1', '270.5x271', '0.5x271'])
        with zipfile.ZipFile(source) as z:
            project = plates.read_project(z)
            args = (b'<config/>', {'1': project.filaments[0]}, {'PLA': 'test'})
            for attempt in range(2):
                result = io.BytesIO()
                plates.convert_combined(z, result, dest, *args, project=project)
                with self.subTest(attempt=attempt), zipfile.ZipFile(result) as output:
                    items = plates.xml(output, plates.MAIN).findall('{*}build/{*}item')
                    self.assertEqual(
                        [i.get('transform') for i in items],
                        [
                            f'{rotation} {x} {y} 2.7'
                            for x, y in [
                                (135.5, 114),
                                (459.5, 119),
                                (783.5, 119),
                                (135.5, -188),
                                (439.5, -188),
                                (459.5, -188),
                                (479.5, -188),
                                (763.5, -188),
                                (783.5, -188),
                                (803.5, -188),
                            ]
                        ],
                    )
            split = io.BytesIO()
            summary = plates.convert(z, split, dest, dest, *args, project=project)
            with (
                zipfile.ZipFile(split) as bundle,
                zipfile.ZipFile(io.BytesIO(bundle.read(summary[5]['file']))) as last,
            ):
                items = plates.xml(last, plates.MAIN).findall('{*}build/{*}item')
                self.assertEqual(
                    [i.get('transform') for i in items],
                    [f'{rotation} {x} 136 2.7' for x in (115.5, 135.5, 155.5)],
                )

    def test_plain_and_split_paint_preserve_topology(self):
        self.assertEqual(plates.parse_paint(b'2C', {5: 1}), ({5}, b'4'))
        self.assertEqual(plates.parse_paint(b'84D', {1: 1, 2: 4}), ({1, 2}, b'1C4D'))
        with self.assertRaises(plates.Unsupported):
            plates.parse_paint(b'2C', {1: 1})
        with self.assertRaises(plates.Unsupported):
            plates.parse_paint(b'42C')

    def test_limit_is_per_plate_and_original_slots_are_rebased(self):
        b, cfg = fixture(3)
        with zipfile.ZipFile(b) as z:
            fs, ps = plates.inspect(z)
            self.assertEqual([p['used'] for p in ps], [[1, 2, 3], [4, 5, 6]])
            out = io.BytesIO()
            opts = {f['id']: f for f in fs}
            result = plates.convert(z, out, cfg, cfg, b'<config/>', opts, {'PLA': 'test'})
        self.assertEqual(result[1]['mapping'], {4: 1, 5: 2, 6: 3})
        with (
            zipfile.ZipFile(out) as bundle,
            zipfile.ZipFile(io.BytesIO(bundle.read(result[1]['file']))) as plate,
        ):
            root = ET.fromstring(plate.read(plates.MAIN))
            self.assertEqual([x.get('transform').split()[9] for x in root.find('{*}build')], ['90'] * 3)
            self.assertFalse(any(n.lower().endswith('.gcode') for n in plate.namelist()))

    def test_combined_preserves_names_instances_and_many_logical_slots(self):
        b, source = fixture(3)
        dest = dict(
            source,
            printable_area=['0.5x1', '270.5x1', '270.5x271', '0.5x271'],
            printer_settings_id='Snapmaker U1 (0.4 nozzle)',
        )
        with zipfile.ZipFile(b) as z:
            fs, _ = plates.inspect(z)
            out = io.BytesIO()
            result = plates.convert_combined(
                z, out, dest, b'<config/>', {f['id']: f for f in fs}, {'PLA': 'test'}
            )
        self.assertEqual(result, {1: {1, 2, 3}, 2: {4, 5, 6}})
        with zipfile.ZipFile(out) as z:
            self.assertIn(plates.SLICE, z.namelist())
            self.assertEqual(plates.settings(z)['printer_settings_id'], 'Snapmaker U1 (0.4 nozzle)')
            self.assertEqual(len(plates.settings(z)['filament_colour']), 6)
            root = plates.xml(z, plates.MODELS)
            self.assertEqual([plates.metas(p)['plater_id'] for p in root.findall('plate')], ['1', '2'])
            xs = [i.get('transform').split()[9] for i in plates.xml(z, plates.MAIN).find('{*}build')]
            self.assertEqual(xs, ['135.5'] * 3 + ['459.5'] * 3)
            self.assertFalse(any(n.lower().endswith('.gcode') for n in z.namelist()))

    def test_prime_tower_categories_follow_materials_and_padding(self):
        profiles = {kind: kind for kind in ('PLA', 'PETG-HF', 'ABS', 'TPU', 'PETG')}
        colors = {str(i): {'type': kind, 'color': '#123456'} for i, kind in enumerate(profiles, 1)}
        with zipfile.ZipFile('u1_template.3mf') as z:
            base = plates.settings(z)
        base[plates.ADHESION] = ['100']  # A singleton default cannot cover later slots.
        config = plates.material_config(base, [4, 3, 2, 1, 5], colors, profiles, None)
        self.assertEqual(config[plates.ADHESION], ['600', '200', '300', '100', '300'])
        self.assertEqual(len(config['nozzle_diameter']), 4)
        self.assertEqual(config['enable_prime_tower'], '1')
        split = plates.material_config(base, [2, 4], colors, profiles, None)
        self.assertEqual(split[plates.ADHESION], ['300', '600', '100', '100'])

    def test_use_categories_from_custom_filament_presets(self):
        options = [{'type': 'Custom'}, {'type': 'PLA'}]
        profile = {'filament_type': ['PLA', 'Custom'], plates.ADHESION: ['101', '402']}
        self.assertEqual(plates._adhesion_categories(options, profile), ['402', '101'])
        profile[plates.ADHESION] = ['100']
        with self.assertRaisesRegex(plates.Unsupported, 'Custom'):
            plates._adhesion_categories(options, profile)

    def test_too_many_on_one_plate_never_discards_a_colour(self):
        b, cfg = fixture(5)
        with zipfile.ZipFile(b) as z:
            items, _ = plates.inspect(z)
            with self.assertRaisesRegex(plates.Unsupported, 'plate 1'):
                plates.convert(
                    z,
                    io.BytesIO(),
                    cfg,
                    cfg,
                    b'<config/>',
                    {f['id']: f for f in items},
                    {'PLA': 'test'},
                )
            with self.assertRaisesRegex(plates.Unsupported, 'plate 1'):
                plates.convert_combined(
                    z, io.BytesIO(), cfg, b'<config/>', {f['id']: f for f in items}, {'PLA': 'test'}
                )


if __name__ == '__main__':
    unittest.main()
