"""Use a locally installed Snapmaker Orca; never send a project to a printer."""

import base64
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path

from plates import (
    ADHESION,
    HEIGHTS,
    MAIN,
    MODELS,
    PROD,
    Unsupported,
    meta_set,
    metas,
    read_height_profiles,
    read_tool_changes,
    settings,
    tree,
    xml,
)

FALLBACK = "Try the optional ZIP of separate plates instead."

# The CLI can abort on a headless re-save when a plate lacks these previews.
# A 64 × 64 transparent RGBA PNG stands in only for missing images.
_BLANK_PREVIEW = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAAAJ0lEQVR4nO3BAQ0A"
    "AADCoPdPbQ43oAAAAAAAAAAAAAAAAAAAAIB3A0BAAAGP8slRAAAAAElFTkSuQmCC"
)
_PREVIEWS = {
    "thumbnail_file": "plate",
    "thumbnail_no_light_file": "plate_no_light",
    "top_file": "top",
    "pick_file": "pick",
}


def _prepare_draft(src, dest):
    """Supply missing previews only on the temporary copy given to Orca."""
    with zipfile.ZipFile(src) as source:
        models = xml(source, MODELS)
        names = set(source.namelist())
        missing = set()
        changed = False
        for number, plate in enumerate(models.findall("plate"), 1):
            metadata = metas(plate)
            for key, stem in _PREVIEWS.items():
                path = (metadata.get(key) or "").removeprefix("/")
                if not (
                    path in names
                    and path.startswith("Metadata/")
                    and path.endswith(".png")
                    and ".." not in path.split("/")
                    and "\\" not in path
                ):
                    path = f"Metadata/{stem}_{number}.png"
                if path not in names:
                    missing.add(path)
                elif metadata.get(key) == path:
                    continue
                meta_set(plate, key, path)
                changed = True
        if not changed:
            shutil.copyfile(src, dest)
            return

        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as target:
            for name in source.namelist():
                if name == MODELS:
                    target.writestr(name, tree(models))
                else:
                    with source.open(name) as reader, target.open(name, "w") as writer:
                        shutil.copyfileobj(reader, writer)
            for path in sorted(missing):
                target.writestr(path, _BLANK_PREVIEW)


def executable():
    """Use only a slicer explicitly configured by the operator."""
    configured = os.environ.get('BL2U1_ORCA')
    if not configured:
        return None
    path = Path(configured).expanduser().resolve()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise Unsupported("The configured Snapmaker Orca executable is unavailable. " + FALLBACK)
    return str(path)


def _check_categories(cfg):
    """A missing category can suppress a tool change even with valid face paint."""
    categories = cfg.get(ADHESION)
    if not isinstance(categories, list) or len(categories) != len(cfg['filament_colour']):
        raise Unsupported("Incomplete prime tower filament settings. " + FALLBACK)
    return categories


def _layer_signature(z, cfg):
    """Compare the same layer settings after Orca renumbers objects and rounds floats."""
    changes = {
        n: [(round(height, 4), slot) for height, slot in events]
        for n, events in read_tool_changes(z).items()
    }
    curves = {}
    if HEIGHTS in z.namelist():
        main = xml(z, MAIN)
        ids = dict.fromkeys(item.get('objectid') for item in main.findall('{*}build/{*}item'))
        resources = {o.get('id'): o for o in main.findall('{*}resources/{*}object')}
        for key, values in read_height_profiles(z, ids).items():
            uid = resources[key].get(f'{{{PROD}}}UUID') or key
            if uid in curves:
                raise Unsupported("Ambiguous variable layer height assignments. " + FALLBACK)
            curves[uid] = tuple(round(float(v), 5) for v in values)
    grid = ()
    if changes or curves:
        grid = (float(cfg['initial_layer_print_height']), float(cfg['layer_height']))
    return changes, curves, grid


def _check_tool_changes(gcode, changes, plate):
    """Check the tool commands independently of Orca's filament summary and log."""
    pending = {(round(height, 4), slot) for height, slot in changes or ()}
    has_tower = False
    selected = set()
    height = None
    read_height = False
    active = None
    with gcode.open('rb') as lines:
        for raw in lines:
            line = raw.strip()
            if read_height:
                match = re.fullmatch(rb';([0-9]+(?:[.][0-9]+)?)', line)
                height = round(float(match[1]), 4) if match else None
                read_height = False
            if line.startswith(b'; WIPE_TOWER_START'):
                has_tower = True
            elif pending and line == b';AFTER_LAYER_CHANGE':
                read_height = True
            elif line.startswith(b'T'):
                match = re.fullmatch(rb'T(\d+)\s*(?:;.*)?', line)
                if match:
                    slot = int(match[1]) + 1
                    selected.add(slot)
                    if slot != active:
                        pending.discard((height, slot))
                    active = slot
                    if len(selected) >= 2 and not pending:
                        return
    if has_tower and len(selected) < 2:
        raise Unsupported(
            f"Snapmaker Orca generated a prime tower on plate {plate} but selected fewer than "
            "two tools. " + FALLBACK
        )
    if pending:
        raise Unsupported("Snapmaker Orca did not retain all layer tool changes. " + FALLBACK)


def native_check(src, dest, expected):
    """Normalize the unsliced 3MF and check the actual mixed-colour output."""
    exe = executable()
    if not exe:
        with zipfile.ZipFile(src) as source:
            _check_categories(settings(source))
        shutil.copyfile(src, dest)
        return
    deadline = time.monotonic() + 180
    with tempfile.TemporaryDirectory(prefix='bl2u1-orca-') as work:
        root = Path(work)
        input_file = root / 'draft.3mf'
        _prepare_draft(src, input_file)
        config = root / 'config'
        config.mkdir()
        normalized = root / 'normalized.3mf'

        def run(args):
            duration = deadline - time.monotonic()
            if duration <= 0:
                raise Unsupported("Snapmaker Orca took too long to check this project. " + FALLBACK)
            try:
                # Orca can return success after skipping a planned tool change.
                with tempfile.TemporaryFile(dir=work) as log:
                    p = subprocess.run(
                        [exe, '--debug', '2', '--allow-newer-file', '--datadir', str(config)] + args,
                        cwd=work,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        timeout=duration,
                        check=False,
                    )
                    log.seek(0)
                    if any(b'emitting an empty tool change result' in line for line in log):
                        raise Unsupported(
                            "Snapmaker Orca skipped a prime tower tool change. " + FALLBACK
                        )
            except subprocess.TimeoutExpired:
                raise Unsupported(
                    "Snapmaker Orca took too long to check this project. " + FALLBACK
                ) from None
            if p.returncode:
                raise Unsupported("Snapmaker Orca could not verify that project or plate. " + FALLBACK)

        run(['--outputdir', work, '--export-3mf', normalized.name, str(input_file)])
        if not normalized.is_file():
            raise Unsupported("Snapmaker Orca did not export an editable project. " + FALLBACK)

        def structure(path):
            with zipfile.ZipFile(path) as z:
                if any(x.lower().endswith('.gcode') for x in z.namelist()):
                    raise Unsupported("Unexpected machine instructions in the project export.")
                cfg = settings(z)
                return _layer_signature(z, cfg), (
                    cfg['printer_settings_id'],
                    cfg['filament_colour'],
                    cfg['filament_settings_id'],
                    _check_categories(cfg),
                    cfg.get('enable_prime_tower'),
                    [
                        (
                            metas(p).get('plater_id'),
                            metas(p).get('plater_name'),
                            len(p.findall('model_instance')),
                        )
                        for p in xml(z, MODELS).findall('plate')
                    ],
                )

        layers, layout = structure(input_file)
        new_layers, new_layout = structure(normalized)
        if layers != new_layers:
            raise Unsupported(
                "Snapmaker Orca changed the layer heights or tool assignments. " + FALLBACK
            )
        changes, _, _ = layers
        if layout != new_layout:
            raise Unsupported(
                "Snapmaker Orca changed the palette or layout when reopening the project. " + FALLBACK
            )
        failed = []
        for plate, ids in expected.items():
            if len(ids) < 2 and plate not in changes:
                continue
            out = root / f'check-{plate}'
            out.mkdir()
            run(['--slice', str(plate), '--outputdir', str(out), str(normalized)])
            gcode = out / f'plate_{plate}.gcode'
            used = set()
            if gcode.is_file():
                _check_tool_changes(gcode, changes.get(plate), plate)
                # The slicer's final summary lists material consumption by logical slot.
                with open(gcode, 'rb') as f:
                    f.seek(max(0, gcode.stat().st_size - 1024 * 1024))
                    match = re.search(
                        rb'^; filament used \[mm\] = ([0-9., ]+)\s*$', f.read(), re.MULTILINE
                    )
                if match:
                    used = {i for i, v in enumerate(match[1].split(b','), 1) if float(v) > 0}
            if used != ids:
                failed.append(str(plate))
            if gcode.exists():
                gcode.unlink()
        if failed:
            raise Unsupported(
                "Snapmaker Orca did not retain all expected colours on plate(s) "
                + ', '.join(failed)
                + ". "
                + FALLBACK
            )
        shutil.copyfile(normalized, dest)
