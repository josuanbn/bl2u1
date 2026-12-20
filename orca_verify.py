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

from plates import MODELS, Unsupported, meta_set, metas, settings, tree, xml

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


def native_check(src, dest, expected):
    """Normalize the unsliced 3MF and check the actual mixed-colour output."""
    exe = executable()
    if not exe:
        if any(len(s) > 1 and s != set(range(1, len(s) + 1)) for s in expected.values()):
            raise Unsupported(
                "This server needs Snapmaker Orca to verify this project's shared colors. " + FALLBACK
            )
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
                p = subprocess.run(
                    [exe, '--allow-newer-file', '--datadir', str(config)] + args,
                    cwd=work,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=duration,
                    check=False,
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
                return (
                    cfg['printer_settings_id'],
                    cfg['filament_colour'],
                    cfg['filament_settings_id'],
                    [
                        (
                            metas(p).get('plater_id'),
                            metas(p).get('plater_name'),
                            len(p.findall('model_instance')),
                        )
                        for p in xml(z, MODELS).findall('plate')
                    ],
                )

        if structure(input_file) != structure(normalized):
            raise Unsupported(
                "Snapmaker Orca changed the palette or layout when reopening the project. " + FALLBACK
            )
        failed = []
        for plate, ids in expected.items():
            if len(ids) < 2:
                continue
            out = root / f'check-{plate}'
            out.mkdir()
            run(['--slice', str(plate), '--outputdir', str(out), str(normalized)])
            gcode = out / f'plate_{plate}.gcode'
            used = set()
            if gcode.is_file():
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
