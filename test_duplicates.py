"""Only redundant off-plate build items may be omitted during import."""

import io
import json
import unittest
import zipfile

import plates

IDENTITY = '1 0 0 0 1 0 0 0 1'
PATH = '3D/Objects/part.model'


def fixture(
    *,
    xy='60 -60',
    orientation=IDENTITY,
    z='0',
    slot='2',
    mesh_id='8',
    printable='1',
    extra='',
    extra_item='',
    source='50 50',
    component='0 0 0',
    empty_plate=False,
):
    output = io.BytesIO()
    cfg = {
        'filament_colour': ['#123456', '#abcdef'],
        'filament_type': ['PLA', 'PLA'],
        'printable_area': ['0x0', '100x0', '100x100', '0x100'],
    }
    with zipfile.ZipFile(output, 'w') as archive:
        archive.writestr(plates.PROJECT, json.dumps(cfg))
        archive.writestr(
            plates.MAIN,
            f'''<model xmlns="{plates.CORE}" xmlns:p="{plates.PROD}">
            <resources>
            <object id="7" p:UUID="a"><components>
              <component p:UUID="b" p:path="/{PATH}" objectid="8" transform="{IDENTITY} {component}"/>
            </components></object>
            <object id="9" p:UUID="c"><components>
              <component p:UUID="d" p:path="/{PATH}" objectid="{mesh_id}" transform="{IDENTITY} {component}"/>
            </components></object>
            {extra}
            </resources>
            <build>
              <item objectid="7" printable="1" p:UUID="e" transform="{IDENTITY} {source} 0"/>
              <item objectid="9" printable="{printable}" p:UUID="f" transform="{orientation} {xy} {z}"/>
              {extra_item}
            </build>
            </model>''',
        )
        archive.writestr(
            PATH,
            f'''<model xmlns="{plates.CORE}"><resources><object id="8"><mesh>
              <vertices><vertex x="-10" y="-5" z="0"/><vertex x="10" y="-5" z="0"/>
              <vertex x="0" y="5" z="0"/></vertices>
              <triangles><triangle v1="0" v2="1" v3="2" paint_color="4"/></triangles>
            </mesh></object></resources></model>''',
        )
        second = '<plate><metadata key="plater_id" value="2"/></plate>' if empty_plate else ''
        archive.writestr(
            plates.MODELS,
            f'''<config>
            <object id="7"><metadata key="extruder" value="2"/><part id="8"/></object>
            <object id="9"><metadata key="extruder" value="{slot}"/><part id="8"/></object>
            <plate><metadata key="plater_id" value="1"/>
            <model_instance><metadata key="object_id" value="7"/><metadata key="instance_id" value="0"/></model_instance></plate>
            {second}
            <assemble><assemble_item object_id="9"/><assemble_item object_id="7"/></assemble>
            </config>''',
        )
    return output


class DuplicateTests(unittest.TestCase):
    def test_reject_variable_heights_on_either_copy(self):
        for index in (1, 2):
            data = fixture()
            with zipfile.ZipFile(data, 'a') as archive:
                archive.writestr(plates.HEIGHTS, f'object_id={index}|0;0.2;1;0.16')
            with (
                zipfile.ZipFile(data) as source,
                self.assertRaisesRegex(plates.Unsupported, "assigned"),
            ):
                plates.read_project(source)

    def test_omit_only_redundant_copy_preserving_shared_geometry(self):
        data = fixture(empty_plate=True)
        before = data.getvalue()
        with zipfile.ZipFile(data) as source:
            project = plates.read_project(source)
            self.assertEqual(project.skipped_duplicates, ['9'])
            self.assertEqual(project.count, 2)
            self.assertEqual([p['used'] for p in project.plates], [[1, 2]])
            self.assertEqual([e.get('id') for e in project.models.findall('object')], ['7'])
            self.assertEqual([e.get('object_id') for e in project.models.find('assemble')], ['7'])
            self.assertEqual([e.get('id') for e in project.main.find('{*}resources')], ['7'])
            self.assertEqual([e.get('objectid') for e in project.main.find('{*}build')], ['7'])
            colors = {f['id']: f for f in project.filaments}
            for combined in [True, False]:
                out = io.BytesIO()
                args = (b'<config/>', colors, {'PLA': 'test'})
                if combined:
                    plates.convert_combined(source, out, project.config, *args)
                else:
                    plates.convert(source, out, project.config, project.config, *args)
                with zipfile.ZipFile(out) as converted:
                    self.assertIn(PATH, converted.namelist())
                    reread = plates.read_project(converted)
                    self.assertEqual(reread.skipped_duplicates, [])
                    self.assertEqual(len(reread.main.find('{*}build')), 1)
        self.assertEqual(data.getvalue(), before)

    def test_refuse_any_overlap_including_touching_or_empty_plates(self):
        for case in [
            {'xy': '40 40'},
            {'xy': '109 50'},
            {'xy': '110 50'},
            {'xy': '120 50', 'component': '-16 0 0'},
            {'xy': '170 50', 'empty_plate': True},
            {'source': '-20 40'},
        ]:
            with (
                self.subTest(case=case),
                zipfile.ZipFile(fixture(**case)) as source,
                self.assertRaises(plates.Unsupported),
            ):
                plates.read_project(source)

    def test_refuse_different_settings_geometry_and_ambiguous_references(self):
        for case in [
            {'orientation': '-1 0 0 0 1 0 0 0 1'},
            {'z': '1'},
            {'slot': '1'},
            {'mesh_id': '88'},
            {'printable': '0'},
            {'xy': 'nan 0'},
            {'extra': '<object id="10"><components><component objectid="9"/></components></object>'},
            {'extra_item': '<item objectid="9"/>'},
        ]:
            with (
                self.subTest(case=case),
                zipfile.ZipFile(fixture(**case)) as source,
                self.assertRaises(plates.Unsupported),
            ):
                plates.read_project(source)
