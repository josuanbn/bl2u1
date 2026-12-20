"""End-to-end conversions with generated 3MFs and no native slicer."""

import io
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from werkzeug.http import parse_options_header

import orca_verify
import plates
from test_duplicates import fixture as duplicate_fixture
from test_layers import scheduled_project
from test_plates import fixture


def project_with_slots(slots):
    """Assign the six test objects to the requested project slots."""
    source, _ = fixture(3)
    out = io.BytesIO()
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(out, 'w') as target:
        for name in original.namelist():
            data = original.read(name)
            if name == plates.MODELS:
                models = plates.xml(original, name)
                for obj, slot in zip(models.findall('object'), slots):
                    plates.meta_set(obj, 'extruder', slot)
                plates.meta_set(models.find('object'), 'enable_support', 1)
                plates.meta_set(models.find('plate'), 'plater_name', 'First')
                data = plates.tree(models)
            target.writestr(name, data)
    out.seek(0)
    return out


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # App startup normally cleans up old files. Leave existing uploads alone.
        with patch('os.listdir', return_value=[]), patch('threading.Timer'):
            import app
        cls.server = app

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        for override in (
            patch.object(self.server, 'UPLOAD_FOLDER', folder.name),
            patch.dict(os.environ, {'BL2U1_ORCA': ''}),
        ):
            override.start()
            self.addCleanup(override.stop)
        self.client = self.server.app.test_client()

    def analyze(self, data, filename='my project.3mf'):
        data.seek(0)
        return self.client.post('/analyze', data={'file': (data, filename)})

    def request_for(self, slots):
        response = self.analyze(project_with_slots(slots))
        self.assertEqual(response.status_code, 200, response.get_json())
        info = response.get_json()
        self.assertEqual(info['plates'][0]['name'], 'First')
        colors = {f['id']: f for f in info['filaments']}
        colors['1']['type'] = 'ABS'
        return {'session_id': info['session_id'], 'colors': colors}

    def download(self, request, ext, stem='my project'):
        response = self.client.post('/convert', json=request)
        info = response.get_json()
        self.assertEqual(response.status_code, 200, info)
        self.assertEqual(info['download_name'], f'{stem}-U1.{ext}')
        with self.client.get(info['download_url']) as download:
            _, params = parse_options_header(download.headers['Content-Disposition'])
            self.assertEqual(params['filename'], info['download_name'])
            return zipfile.ZipFile(io.BytesIO(download.data))

    def test_download_names_survive_a_worker_change(self):
        stem = "PlayBook'd - Four in a Row Mini"
        info = self.analyze(project_with_slots([1, 2, 3, 1, 4, 5]), stem + '.3mf').get_json()
        request = {'session_id': info['session_id'], 'colors': {f['id']: f for f in info['filaments']}}
        with (
            patch.dict('sys.modules') as modules,
            patch('os.listdir', return_value=[]),
            patch('threading.Timer'),
        ):
            modules.pop('app')
            import app as worker
        with patch.object(worker, 'UPLOAD_FOLDER', str(self.folder)):
            self.client = worker.app.test_client()
            self.download(request, '3mf', stem).close()
            self.download({**request, 'mode': 'separate'}, 'zip', stem).close()

    def test_single_plate_download_preserves_unicode_and_strips_paths(self):
        stem = 'Café 東京 v2.1'
        info = self.analyze(duplicate_fixture(), '../folder\\' + stem + '.3MF').get_json()
        request = {'session_id': info['session_id'], 'colors': {f['id']: f for f in info['filaments']}}
        self.download(request, '3mf', stem).close()
        self.assertEqual(self.server._download_stem('../.3mf'), 'converted')
        self.assertNotIn('\n', self.server._download_stem('bad\r\nheader.3mf'))
        self.assertLessEqual(len(self.server._download_stem('雪' * 100 + '.3mf').encode()), 248)

    def test_split_maps_shared_slots_and_preserves_local_support_override(self):
        request = self.request_for([1, 2, 3, 1, 4, 5])
        request['mode'] = 'separate'
        with self.download(request, 'zip') as bundle:
            self.assertIn(b'Bambu 5 -> U1 3', bundle.read('Filament-map.txt'))
            with zipfile.ZipFile(io.BytesIO(bundle.read('Plate-01-First.3mf'))) as first:
                cfg = plates.settings(first)
                self.assertEqual(cfg['enable_support'], '0')
                obj = plates.xml(first, plates.MODELS).find('object')
                self.assertEqual(plates.metas(obj)['enable_support'], '1')
                profiles = self.server.PROFILE_SETTINGS
                abs_index = profiles['filament_type'].index('ABS')
                for key in ('overhang_fan_speed', 'slow_down_layer_time', 'required_nozzle_HRC'):
                    self.assertEqual(cfg[key][0], profiles[key][abs_index])

    def test_combined_without_orca_for_contiguous_slots(self):
        request = self.request_for([1, 2, 3, 1, 1, 2])
        with self.download(request, '3mf') as output:
            fs, plan = plates.inspect(output)
            self.assertEqual(len(fs), 6)
            self.assertEqual([p['used'] for p in plan], [[1, 2, 3], [1, 2]])
            self.assertEqual(plan[0]['name'], 'First')

    def test_analyze_reports_duplicates_and_defaults_to_a_single_project(self):
        info = self.analyze(duplicate_fixture()).get_json()
        self.assertEqual(info['skipped_duplicates'], ['9'])
        self.assertEqual(info['recommended_mode'], 'combined')
        with scheduled_project() as source:
            info = self.analyze(source.fp).get_json()
        self.assertEqual(info['recommended_mode'], 'combined')
        self.assertEqual(info['plates'][0]['changes'], [[1.6399999856948853, 6]])
        self.assertEqual(info['plates'][0]['used'], [1, 2, 3, 6])
        self.assertEqual(info['skipped_duplicates'], [])

    def test_disjoint_palettes_keep_their_slots_without_a_local_slicer(self):
        request = self.request_for([1, 2, 2, 5, 6, 6])
        with self.download(request, '3mf') as output:
            cfg = plates.settings(output)
            self.assertEqual(cfg[plates.ADHESION], ['200'] + ['100'] * 5)
            self.assertEqual(cfg['enable_prime_tower'], '1')
            self.assertEqual([p['used'] for p in plates.inspect(output)[1]], [[1, 2], [5, 6]])

    def test_incomplete_categories_offer_zip_without_publishing_a_partial_file(self):
        request = self.request_for([1, 2, 2, 5, 6, 6])
        with patch.object(plates, '_adhesion_categories', return_value=['100']):
            response = self.client.post('/convert', json=request)
        self.assertEqual(response.status_code, 400)
        self.assertIn('ZIP', response.get_json()['error'])
        self.assertCountEqual(
            [p.name for p in self.folder.iterdir()],
            [request['session_id'] + suffix for suffix in ('_input.3mf', '_name.txt')],
        )

    def test_one_tool_with_a_tower_blocks_download_despite_a_successful_slicer_summary(self):
        self.assert_second_plate_rejected([1, 1, 1], ['2'])

    def test_good_multicolor_plate_does_not_mask_dropped_switches_on_the_next_plate(self):
        self.assert_second_plate_rejected([1, 2, 2], ['1', '2'])

    def assert_second_plate_rejected(self, first_slots, expected_slices):
        request = self.request_for(first_slots + [5, 6, 6])
        sliced = []
        # Both summaries claim two colors. Only plate 1 actually selects both tools.
        gcode = {
            '1': b'T0\n; WIPE_TOWER_START\nT1\n; filament used [mm] = 10, 20, 0, 0, 0, 0\n',
            '2': b'T4\n; WIPE_TOWER_START\nT4\n; filament used [mm] = 0, 0, 0, 0, 21, 12\n',
        }

        def fake_run(command, **opts):
            out = Path(command[command.index('--outputdir') + 1])
            if '--export-3mf' in command:
                shutil.copyfile(command[-1], out / command[command.index('--export-3mf') + 1])
            else:
                plate = command[command.index('--slice') + 1]
                sliced.append(plate)
                (out / f'plate_{plate}.gcode').write_bytes(gcode[plate])
            return subprocess.CompletedProcess(command, 0)

        with (
            patch.object(orca_verify, 'executable', return_value='orca'),
            patch.object(orca_verify.subprocess, 'run', side_effect=fake_run),
        ):
            response = self.client.post('/convert', json=request)
        self.assertEqual(sliced, expected_slices)
        self.assertEqual(response.status_code, 400)
        self.assertRegex(response.get_json()['error'], 'prime tower on plate 2.*ZIP')
        self.assertCountEqual(
            [p.name for p in self.folder.iterdir()],
            [request['session_id'] + suffix for suffix in ('_input.3mf', '_name.txt')],
        )
        with self.download({**request, 'mode': 'separate'}, 'zip') as bundle:
            self.assertIn('Filament-map.txt', bundle.namelist())

    def test_refuse_dropped_slots_and_invalid_modes(self):
        request = self.request_for([1, 2, 3, 1, 4, 5])
        self.assertEqual(
            self.client.post('/convert', json={**request, 'mode': 'other'}).status_code, 400
        )
        del request['colors']['5']
        self.assertEqual(self.client.post('/convert', json=request).status_code, 400)

    def test_validate_archive_before_reading_palette(self):
        for name in ('../invalid', plates.PROJECT):
            data = io.BytesIO()
            with zipfile.ZipFile(data, 'w') as z:
                z.writestr(name, '[]')
            response = self.analyze(data)
            self.assertEqual(response.status_code, 400)
            if name.startswith('..'):
                self.assertIn('archive paths', response.get_json()['error'])
        self.assertFalse(list(self.folder.iterdir()))
