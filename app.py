import logging
import os
import re
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
import zlib
from tempfile import TemporaryDirectory
from threading import Timer

from flask import Flask, jsonify, render_template, request, send_file
from werkzeug.exceptions import RequestEntityTooLarge

import orca_verify
import plates

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
UPLOAD_FOLDER = 'uploads'
FILAMENT_PROFILES_FILE = 'filament_types.3mf'
MAX_FILE_AGE_HOURS = 8
DEFAULT_FILAMENT_PROFILE = 'Snapmaker PLA SnapSpeed @U1'

app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 200 * 1024 * 1024  # 200 MB

try:
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
except OSError as e:
    raise RuntimeError(f"Cannot create upload directory: {e}") from e

_SESSION_RE = re.compile(r'^[0-9a-f]{32}$')
_COLOR_RE = re.compile(r'^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$')

# ---------------------------------------------------------------------------
# Filament profiles (loaded once at startup)
# ---------------------------------------------------------------------------
AVAILABLE_FILAMENTS: list[dict] = []
try:
    with zipfile.ZipFile(FILAMENT_PROFILES_FILE, 'r') as z:
        PROFILE_SETTINGS = plates.settings(z)
        types = PROFILE_SETTINGS['filament_type']
        ids = PROFILE_SETTINGS['filament_settings_id']
        if 'PLA' not in types or len(types) != len(ids):
            raise ValueError("Incomplete U1 material profiles")
        AVAILABLE_FILAMENTS = [{'type': t, 'settings_id': sid} for t, sid in zip(types, ids)]
    logger.info("Loaded %d filament profiles", len(AVAILABLE_FILAMENTS))
except (OSError, LookupError, TypeError, ValueError, zipfile.BadZipFile, zlib.error) as e:
    PROFILE_SETTINGS = None
    logger.warning("Could not load filament profiles (%s) -- using fallback defaults", e)
    AVAILABLE_FILAMENTS = [
        {'type': 'PLA', 'settings_id': DEFAULT_FILAMENT_PROFILE},
        {'type': 'PETG', 'settings_id': 'Snapmaker PETG HF'},
        {'type': 'ABS', 'settings_id': 'Generic ABS'},
        {'type': 'TPU', 'settings_id': 'Generic TPU'},
    ]

PROJECT_ERRORS = (
    ValueError,
    TypeError,
    ET.ParseError,
    zipfile.BadZipFile,
    zlib.error,
    RecursionError,
    LookupError,
    OverflowError,
)


# ---------------------------------------------------------------------------
# Background cleanup (every hour instead of on every request)
# ---------------------------------------------------------------------------
def cleanup_old_files() -> None:
    now = time.time()
    cutoff = MAX_FILE_AGE_HOURS * 3600
    try:
        for name in os.listdir(UPLOAD_FOLDER):
            path = os.path.join(UPLOAD_FOLDER, name)
            if os.path.isfile(path) and (now - os.path.getmtime(path)) > cutoff:
                os.remove(path)
                logger.debug("Deleted old upload: %s", name)
    except OSError as e:
        logger.error("Cleanup error: %s", e)


def _schedule_cleanup(interval: int = 3600) -> None:
    cleanup_old_files()
    t = Timer(interval, _schedule_cleanup, [interval])
    t.daemon = True  # don't prevent process exit
    t.start()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _safe_path(filename: str) -> str | None:
    safe_dir = os.path.realpath(UPLOAD_FOLDER)
    candidate = os.path.realpath(os.path.join(safe_dir, filename))
    return candidate if candidate.startswith(safe_dir + os.sep) else None


def _download_stem(filename: str) -> str:
    """Preserve the display name. Only the session ID is used for storage."""
    stem = filename.replace('\\', '/').rsplit('/', 1)[-1].rsplit('.', 1)[0]
    stem = re.sub(r'[\x00-\x1f\x7f-\x9f<>:"|?*\u202a-\u202e\u2066-\u2069]', '_', stem)
    # Leave room for -U1.3mf or -U1.zip on filesystems with a 255-byte limit.
    return stem.encode('utf-8')[:248].decode('utf-8', 'ignore').strip(' .') or 'converted'


def _download_name(output_name: str) -> str:
    # Analyze, convert and download may run in three different server processes.
    path = _safe_path(f'{output_name[:32]}_name.txt')
    stem = 'converted'
    if path:
        try:
            with open(path, encoding='utf-8') as f:
                stem = f.read()
        except FileNotFoundError:
            pass  # A download created before names were stored alongside uploads.
    return f'{stem}-U1{os.path.splitext(output_name)[1]}'


_schedule_cleanup()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.errorhandler(RequestEntityTooLarge)
def handle_file_too_large(_e):
    return jsonify({'error': 'File is too large. Maximum size is 200 MB.'}), 413


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/filament-types')
def get_filament_types():
    return jsonify(AVAILABLE_FILAMENTS)


@app.route('/analyze', methods=['POST'])
def analyze():
    if 'file' not in request.files:
        return jsonify({'error': 'No file uploaded'}), 400

    file = request.files['file']
    if not file.filename:
        return jsonify({'error': 'No file selected'}), 400
    if not file.filename.lower().endswith('.3mf'):
        return jsonify({'error': 'Only .3mf files are accepted'}), 400

    session_id = uuid.uuid4().hex  # 32 hex chars, full 128-bit entropy
    input_filename = f'{session_id}_input.3mf'
    filepath = _safe_path(input_filename)
    name_path = _safe_path(f'{session_id}_name.txt')
    if filepath is None or name_path is None:
        return jsonify({'error': 'Internal path error'}), 500

    file.save(filepath)

    # Validate ZIP magic bytes
    with open(filepath, 'rb') as f:
        magic = f.read(4)
    if magic != b'PK\x03\x04':
        os.remove(filepath)
        return jsonify({'error': 'Uploaded file is not a valid 3MF/ZIP archive'}), 400

    try:
        with zipfile.ZipFile(filepath) as source:
            project = plates.read_project(source)
    except PROJECT_ERRORS as error:
        os.remove(filepath)
        return jsonify({'error': f'Cannot analyze this Bambu project: {error}'}), 400
    try:
        with open(name_path, 'x', encoding='utf-8') as f:
            f.write(_download_stem(file.filename))
    except OSError:
        os.remove(filepath)
        return jsonify({'error': 'Could not save the project name.'}), 500
    return jsonify(
        session_id=session_id,
        filaments=project.filaments,
        plates=project.plan(),
        skipped_duplicates=project.skipped_duplicates,
        recommended_mode='combined',
    )


@app.route('/convert', methods=['POST'])
def convert():
    data = request.get_json(silent=True)
    if not data or not isinstance(data, dict):
        return jsonify({'error': 'Invalid JSON body'}), 400

    session_id = data.get('session_id', '')
    if not isinstance(session_id, str) or not _SESSION_RE.fullmatch(session_id):
        return jsonify({'error': 'Invalid session ID'}), 400
    input_path = _safe_path(f'{session_id}_input.3mf')
    if input_path is None or not os.path.isfile(input_path):
        return jsonify({'error': 'Session expired or file not found. Please re-upload.'}), 404
    user_colors = data.get('colors')
    if not isinstance(user_colors, dict):
        return jsonify({'error': '"colors" must be a JSON object'}), 400
    mode = data.get('mode', 'combined')
    if mode not in ('combined', 'separate'):
        return jsonify({'error': 'Invalid export mode'}), 400
    try:
        with zipfile.ZipFile(input_path) as source:
            project = plates.read_project(source)
            if set(user_colors) != {f['id'] for f in project.filaments}:
                raise plates.Unsupported(
                    "Keep all project filaments. Only four can be used on any one plate."
                )
            profiles = {f['type']: f['settings_id'] for f in AVAILABLE_FILAMENTS}
            for c in user_colors.values():
                if (
                    not isinstance(c, dict)
                    or not isinstance(c.get('color'), str)
                    or not _COLOR_RE.fullmatch(c['color'])
                    or not isinstance(c.get('type'), str)
                    or c['type'] not in profiles
                ):
                    raise plates.Unsupported("Every project slot needs a valid color and U1 material.")
            single = len(project.plates) == 1
            ext = 'zip' if mode == 'separate' and not single else '3mf'
            output_name = f'{session_id}_U1_Ready.{ext}'
            output_path = _safe_path(output_name)
            if output_path is None:
                return jsonify({'error': 'Internal path error'}), 500
            with (
                TemporaryDirectory(dir=UPLOAD_FOLDER) as work,
                zipfile.ZipFile('u1_template.3mf') as base,
            ):
                scratch = os.path.join(work, 'output')
                args = (base.read(plates.SLICE), user_colors, profiles, PROFILE_SETTINGS)
                if mode == 'separate' or single:
                    with zipfile.ZipFile('u1_template_supports.3mf') as supports:
                        plates.convert(
                            source,
                            scratch,
                            plates.settings(base),
                            plates.settings(supports),
                            *args,
                            project=project,
                        )
                else:
                    draft = os.path.join(work, 'draft.3mf')
                    application = next(
                        (
                            m.text
                            for m in plates.xml(base, plates.MAIN).findall('{*}metadata')
                            if m.get('name') == 'Application'
                        ),
                        None,
                    )
                    expected = plates.convert_combined(
                        source,
                        draft,
                        plates.settings(base),
                        *args,
                        application=application,
                        project=project,
                    )
                    orca_verify.native_check(draft, scratch, expected)
                os.replace(scratch, output_path)
        return jsonify(
            {
                'download_url': f'/download/{output_name}',
                'skipped_duplicates': project.skipped_duplicates,
                'download_name': _download_name(output_name),
            }
        )
    except PROJECT_ERRORS as error:
        return jsonify({'error': f'Cannot convert this Bambu project: {error}'}), 400
    except OSError:
        logger.exception("Failed writing converted project")
        return jsonify({'error': 'Could not write the converted file.'}), 500


@app.route('/download/<filename>')
def download_file(filename: str):
    # Strict allowlist: only session-prefixed output files
    if not re.fullmatch(r'[0-9a-f]{32}_U1_Ready\.(?:3mf|zip)', filename):
        return jsonify({'error': 'Invalid filename'}), 400
    filepath = _safe_path(filename)
    if filepath is None or not os.path.exists(filepath):
        return jsonify({'error': 'File not found'}), 404
    return send_file(filepath, as_attachment=True, download_name=_download_name(filename))


if __name__ == '__main__':
    debug = os.environ.get('FLASK_DEBUG', 'false').lower() == 'true'
    app.run(debug=debug, port=8080)
