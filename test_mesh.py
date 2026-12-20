"""Regression tests for component IDs scoped to an external 3MF resource."""

import io
import unittest
import zipfile

import plates
import test_plates

SHARED = '3D/Objects/shared.model'


def fixture(first_id='10', extra=''):
    original, config = test_plates.fixture(3)
    output = io.BytesIO()
    with zipfile.ZipFile(original) as src, zipfile.ZipFile(output, 'w') as z:
        for path in src.namelist():
            data = src.read(path)
            if path == plates.MAIN:
                model = data.decode()
                for obj_id, ref in [(1, first_id), (2, '10'), (4, '11')]:
                    model = model.replace(
                        f'<object id="{obj_id}"/>',
                        f'<object id="{obj_id}"><components><component xmlns:p="{plates.PROD}" '
                        f'p:path="/{SHARED}" objectid="{ref}"/></components></object>',
                    )
                data = model.encode()
            z.writestr(path, data)
        z.writestr(
            SHARED,
            f'''<m:model xmlns:m="{plates.CORE}">
            <m:resources>
                <m:object id="10"><m:mesh><m:triangles>
                    <m:triangle paint_color="4"/>
                </m:triangles></m:mesh></m:object>
                <m:object id="11"><m:mesh><m:triangles>
                    <m:triangle paint_color="1C"/><m:triangle paint_color="2C"/>
                </m:triangles></m:mesh></m:object>
                {extra}
            </m:resources><m:build/>
        </m:model>''',
        )
    return output, config


class SharedMeshTests(unittest.TestCase):
    def test_combined_keeps_shared_mesh_with_distinct_plate_colours(self):
        source, cfg = fixture()
        output = io.BytesIO()
        with zipfile.ZipFile(source) as z:
            filaments, _ = plates.inspect(z)
            expected = plates.convert_combined(
                z,
                output,
                cfg,
                b'<config/>',
                {f['id']: f for f in filaments},
                {'PLA': 'test'},
            )
        self.assertEqual(expected, {1: {1, 2, 3}, 2: {4, 5, 6}})
        with zipfile.ZipFile(output) as z:
            self.assertEqual([p['used'] for p in plates.inspect(z)[1]], [[1, 2, 3], [4, 5, 6]])

    def test_split_keeps_only_referenced_objects_and_rebases_their_paint(self):
        source, cfg = fixture(extra='<m:object id="12"/>')
        output = io.BytesIO()
        with zipfile.ZipFile(source) as z:
            filaments, plan = plates.inspect(z)
            self.assertEqual([p['used'] for p in plan], [[1, 2, 3], [4, 5, 6]])
            summary = plates.convert(
                z,
                output,
                cfg,
                cfg,
                b'<config/>',
                {f['id']: f for f in filaments},
                {'PLA': 'test'},
            )
        with zipfile.ZipFile(output) as bundle:
            for i, expected in enumerate([['4'], ['4', '8']]):
                with zipfile.ZipFile(io.BytesIO(bundle.read(summary[i]['file']))) as plate:
                    mesh = plates.xml(plate, SHARED)
                    self.assertEqual([o.get('id') for o in mesh.findall('.//{*}object')], [str(10 + i)])
                    self.assertEqual(
                        [t.get('paint_color') for t in mesh.findall('.//{*}triangle')], expected
                    )
                    self.assertEqual(plates.inspect(plate)[1][0]['used'], [1, 2, 3])

    def test_missing_or_ambiguous_object_is_rejected(self):
        for kwargs in [{'first_id': '99'}, {'extra': '<m:object id="11"/>'}, {'extra': '<m:object/>'}]:
            with (
                self.subTest(kwargs=kwargs),
                zipfile.ZipFile(fixture(**kwargs)[0]) as z,
                self.assertRaisesRegex(plates.Unsupported, 'external mesh'),
            ):
                plates.inspect(z)

    def test_nested_component_is_rejected_even_with_a_prefix(self):
        source, _ = fixture(
            extra='<m:object id="12"><m:components><m:component objectid="10"/></m:components></m:object>'
        )
        with zipfile.ZipFile(source) as z, self.assertRaisesRegex(plates.Unsupported, 'Nested'):
            plates.inspect(z)
